package app.syncbridge.mobile.core;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ConnectException;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.net.UnknownHostException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

import javax.net.ssl.SSLException;

/** 手机到电脑的加密通道：握手、收发、断线重连。不依赖安卓，电脑上也能跑，方便和真的电脑端对着测。 */
public final class Link {
    public static final int OFF = 0, CONNECTING = 1, ONLINE = 2, PC_OFFLINE = 3, ERROR = 4, REVOKED = 5;
    private static final String[] STATES = {"off", "connecting", "online", "pc_offline", "error", "revoked"};
    // 前台时多久探一次中转、多久量一次到电脑的往返；后台多久问候一次电脑；一次问候最多等多久
    private static final long PROBE_EVERY = 10_000, PING_EVERY = 15_000, PING_IDLE = 45_000, PING_GIVE_UP = 20_000;
    // 往返超过多少毫秒算慢；问候发出去多久没回音算慢
    private static final long SLOW = 800, STUCK = 5000;

    public interface Listener {
        void state(int state);

        void note(String thread, String title, String text);

        /** 电脑发来新密钥。必须先存好再返回，之后就只认新密钥了。 */
        void rekey(byte[] psk);

        /** 连接的细情况变了：卡在哪一步、往返多少毫秒。和 state 一样，多半在通道自己的线程上回调（也可能在调 start、stop、netChanged 的那条线程上），里面别做慢事。 */
        void health(Health health);
    }

    public interface Reply {
        void done(int status, String type, byte[] body);

        void fail();

        /** 这条请求走到哪了："relay" 中转收下了，"host" 电脑收到了（旧版电脑不报这一步）。 */
        default void stage(String stage) {
        }
    }

    /** 上层告诉通道本机有没有网。不设就当有网。 */
    public interface Net {
        boolean online();
    }

    /** 某一刻的连接情况。字段和电脑远程端产出的完全一样。 */
    public static final class Health {
        public final int state;
        public final String step, code, why;
        public final long relayMs, hostMs, hostSeen;        // 没有为 -1
        public final long okAt, since, waitingMs;

        Health(int state, String step, String code, String why, long relayMs, long hostMs, long hostSeen,
               long okAt, long since, long waitingMs) {
            this.state = state;
            this.step = step;
            this.code = code;
            this.why = why;
            this.relayMs = relayMs;
            this.hostMs = hostMs;
            this.hostSeen = hostSeen;
            this.okAt = okAt;
            this.since = since;
            this.waitingMs = waitingMs;
        }

        /** 给页面的那份：键名两种客户端一样，没量到的数写成 null。 */
        public String json() {
            return Json.write(Json.obj("state", STATES[state], "step", step, "code", code, "why", why,
                    "relay_ms", known(relayMs), "host_ms", known(hostMs), "host_seen", known(hostSeen),
                    "ok_at", okAt, "since", since, "waiting_ms", waitingMs));
        }

        private static Object known(long value) {
            return value < 0 ? null : (Object) value;
        }

        boolean same(Health other) {
            return other != null && state == other.state && step.equals(other.step) && code.equals(other.code)
                    && why.equals(other.why) && relayMs == other.relayMs && hostMs == other.hostMs
                    && hostSeen == other.hostSeen && okAt == other.okAt && since == other.since
                    && waitingMs == other.waitingMs;
        }
    }

    private static final class Piece {
        final long generation;
        final byte[] plain;
        final int request;                  // 这是哪条请求的最后一片；不是最后一片为 0

        Piece(long generation, byte[] plain, int request) {
            this.generation = generation;
            this.plain = plain;
            this.request = request;
        }
    }

    private static final class Answer {
        final int status;
        final byte[] body;
        final boolean hostOnline, hostTold; // 电脑在不在线；中转这次有没有明说（旧中转只在取信时说）
        final long hostSeen;                // 中转说电脑几秒前来过；没说为 -1

        Answer(int status, byte[] body, String host, long hostSeen) {
            this.status = status;
            this.body = body;
            this.hostOnline = !"0".equals(host);
            this.hostTold = host != null;
            this.hostSeen = hostSeen;
        }
    }

    /** 一条还没答完的请求。 */
    private static final class Call {
        final Reply reply;
        final AtomicInteger stage = new AtomicInteger();    // 报到哪一步了：0 还没报，1 中转收下，2 电脑收到

        Call(Reply reply) {
            this.reply = reply;
        }
    }

    /** 中转回了个不该有的状态码。 */
    private static final class Status extends IOException {
        final int status;

        Status(int status) {
            super("中转回应 " + status);
            this.status = status;
        }
    }

    private final String url, room, dev, name;
    private final byte[] ids;
    private final Listener listener;
    private volatile byte[] psk;
    private volatile boolean running, notify, active, recheck;
    private volatile Proto.Session session;
    private volatile long generation, pingAt, pollBegan;
    private volatile int state = OFF;
    private volatile Net net;
    private volatile HttpURLConnection polling;         // 收信线程此刻挂着的那次长轮询，别的线程要能掐断它
    private final LinkedBlockingQueue<Piece> queue = new LinkedBlockingQueue<>();
    private final Map<Integer, Call> pending = new ConcurrentHashMap<>();
    private final AtomicInteger numbers = new AtomicInteger(), requests = new AtomicInteger();
    private volatile Thread receiver, sender, prober, ticker;

    // ---- 连接情况的底账：都由 facts 这把锁护着，卡在哪一步是从这些事实推出来的 ----
    private final Object facts = new Object();
    private int fixed = OFF;                            // 没在跑时状态定在这（OFF / REVOKED）；在跑为 -1
    private String step = "relay";
    private long since = System.currentTimeMillis();
    private boolean offline, reached, hostSure;         // 本机没网；和中转说上过话；中转说过电脑在线
    private String[] recvFail, probeFail;               // 连中转出的错 {原因, 一句话}：收信时碰到的、单独探出来的；没错为 null
    private int probeFails;                             // 单独探中转连着失败了几次
    private long probeFailAt;                           // 最近一次探不通是什么时候（nanoTime）
    private String hostFail;                            // host_unknown / host_silent；电脑在为 null
    private long relayMs = -1, hostMs = -1, hostSeen = -1, okAt, pingSent;
    private int pingWait, pings;                        // 在等回音的那次问候的编号；没在等为 0
    private long waitFrom;                              // 第一个没等到回音的问候是什么时候发的（nanoTime）；电脑有动静就清零
    // ---- 通知上层：谁抢到 telling 谁去送，保证一个个按先后送到，又不用拿着锁回调 ----
    private final AtomicReference<Health> fresh = new AtomicReference<>();
    private final AtomicBoolean telling = new AtomicBoolean(), probing = new AtomicBoolean();
    private Health told;
    private int toldState = OFF;
    private final Object wake = new Object(), pace = new Object();
    private boolean hurried, resting, probeNow;

    public Link(Proto.Pairing pairing, String name, boolean notify, Listener listener) {
        url = pairing.url.replaceAll("/+$", "");
        room = pairing.room;
        dev = pairing.dev;
        psk = pairing.psk;
        ids = pairing.ids();
        this.name = name;
        this.notify = notify;
        this.listener = listener;
    }

    public int state() {
        return state;
    }

    /** 此刻的连接情况。任何线程可调，永不为 null。 */
    public Health health() {
        synchronized (facts) {
            return snapshot();
        }
    }

    public void net(Net net) {
        this.net = net;
    }

    public synchronized void start() {
        if (running) return;
        running = true;
        boolean off = noNet();
        synchronized (wake) {
            hurried = false;
        }
        synchronized (facts) {
            fixed = -1;
            offline = off;
            reached = hostSure = false;
            recvFail = probeFail = null;
            probeFails = 0;
            hostFail = null;
        }
        refresh();
        receiver = new Thread(this::receive, "sb-recv");
        sender = new Thread(this::send, "sb-send");
        receiver.setDaemon(true);
        sender.setDaemon(true);
        receiver.start();
        sender.start();
        if (active) watch();
    }

    public synchronized void stop() {
        if (!running) return;
        running = false;
        reset();
        receiver.interrupt();
        sender.interrupt();
        synchronized (pace) {
            pace.notifyAll();               // 探中转、数秒的两条线程也收工
        }
        cut(polling);                       // 挂着的长轮询不用等它自己超时
        synchronized (facts) {
            if (fixed != REVOKED) fixed = OFF;
        }
        refresh();
    }

    /** 前台（有人盯着界面）就勤快点：单独探中转、常量往返；退到后台恢复省电的慢节奏。 */
    public synchronized void active(boolean on) {
        if (active == on) return;
        active = on;
        if (on && running) watch();
        synchronized (pace) {
            pace.notifyAll();
        }
        if (on) rouse();                    // 没网时后台歇得久，回到前台马上再看一眼
    }

    /** 现在就检测一次：探中转；探通了、有会话的话也量一次到电脑的往返。 */
    public void probe() {
        if (!running) return;
        recheck = true;                     // 中转不通的时候硬去问候电脑，只会白白把会话耗掉：等探通了再问
        Thread busy = prober;
        if (active && busy != null && busy.isAlive()) {
            synchronized (pace) {
                probeNow = true;
                pace.notifyAll();
            }
        } else if (probing.compareAndSet(false, true)) {    // 后台没有常驻的探测线程，临时起一条
            Thread once = new Thread(() -> {
                try {
                    do {
                        probeRelay();
                    } while (wanted());
                } finally {
                    probing.set(false);
                }
            }, "sb-probe");
            once.setDaemon(true);
            once.start();
        } else {                            // 已经有一条在探：让它探完再探一次，不一人一条地起线程
            synchronized (pace) {
                probeNow = true;
            }
        }
    }

    /** 临时探测的那条线程：探的时候又有人要探吗。 */
    private boolean wanted() {
        synchronized (pace) {
            boolean again = probeNow;
            probeNow = false;
            return again && running && !active;
        }
    }

    /** 系统说网络变了：马上重查有没有网，掐掉可能已经死了的长轮询重新连。 */
    public void netChanged() {
        if (!running) return;
        boolean off = offline();
        hurry();
        if (!off) probe();
    }

    /** 要不要在对话等确认、做完时收到通知。 */
    public void notify(boolean on) {
        notify = on;
        if (session != null) about();
    }

    /** 向电脑上的同桥发一个请求。马上返回编号；结果经 reply 送回（不在调用的线程上）。 */
    public int request(String method, String path, byte[] body, Reply reply) {
        int id = requests.incrementAndGet();
        if (session == null) {
            reply.fail();
            return id;
        }
        pending.put(id, new Call(reply));
        Map<String, Object> head = Json.obj("t", "req", "i", (long) id, "m", method, "p", path);
        if ("POST".equals(method)) head.put("a", 1L);       // 要电脑收到时回一声；旧版电脑不认识这个，照常处理
        message(head, body, id);
        return id;
    }

    public void cancel(int id) {
        if (pending.remove(id) != null && session != null) message(Json.obj("t", "cancel", "i", (long) id), new byte[0]);
    }

    private void about() {
        message(Json.obj("t", "about", "name", name, "notify", notify), new byte[0]);
    }

    private void message(Map<String, Object> head, byte[] body) {
        message(head, body, 0);
    }

    /** request 不为 0：这是那条请求，最后一片送到中转后要报一声。 */
    private void message(Map<String, Object> head, byte[] body, int request) {
        long now = generation;
        List<byte[]> pieces = Proto.Session.split(numbers.incrementAndGet(), head, body);
        for (int i = 0; i < pieces.size(); i++) queue.add(new Piece(now, pieces.get(i), i == pieces.size() - 1 ? request : 0));
    }

    /** 这条通道作废：没答完的请求全部算失败，下一圈重新握手。 */
    private synchronized void reset() {
        session = null;
        generation++;
        queue.clear();
        synchronized (facts) {
            pingWait = 0;
            waitFrom = 0;
        }
        List<Call> waiting = new ArrayList<>(pending.values());
        pending.clear();
        for (Call call : waiting) call.reply.fail();
    }

    // ---------- 连接情况 ----------
    /** 按手头的事实重算卡在哪一步（从前往后第一个没过的），变了就通知。任何线程可调。 */
    private void refresh() {
        synchronized (facts) {
            String at;
            if (fixed >= 0) {
                state = fixed;
                at = step;
            } else if (offline) {
                state = ERROR;
                at = "net";
            } else if (recvFail != null || probeFail != null) {
                state = ERROR;
                at = "relay";
            } else if (!reached) {              // 第一次还没试完
                state = CONNECTING;
                at = "relay";
            } else if (hostFail != null) {
                state = PC_OFFLINE;
                at = "host";
            } else if (session == null) {
                state = CONNECTING;
                at = "handshake";
            } else {
                state = ONLINE;
                at = "ready";
            }
            if (!at.equals(step)) {
                step = at;
                since = System.currentTimeMillis();
            }
        }
        tell();
    }

    /** 把此刻的情况拍下来。要拿着 facts。原因和那句话是现算的：等了几秒、慢不慢都跟着时间变。 */
    private Health snapshot() {
        long now = System.currentTimeMillis();
        // 从第一个没等到回音的问候算起：中间放弃旧的、换发新的也不重算，不然「慢」会隔一阵消失一下
        long waiting = waitFrom == 0 ? 0 : (System.nanoTime() - waitFrom) / 1_000_000;
        String code = "", why = "";
        if (fixed >= 0) {
            // 停了，或者被解除绑定：只留着最后卡在哪一步
        } else if (step.equals("net")) {
            code = "no_network";
            why = "手机没有连上网络";
        } else if (step.equals("relay")) {
            String[] fail = recvFail != null ? recvFail : probeFail;
            if (fail != null) {
                code = fail[0];
                why = fail[1];
            }
        } else if (step.equals("host")) {
            code = hostFail == null ? "host_silent" : hostFail;
            why = "中转通了，但电脑没有连上中转：电脑没开机、同桥没开，或者电脑断网了" + ago(hostSeen);
        } else if (step.equals("handshake")) {
            long seconds = (now - since) / 1000;
            code = "handshake_wait";
            why = (hostSure ? "电脑在线，正在建立加密连接" : "正在等电脑回应") + (seconds > 0 ? "（已等 " + seconds + " 秒）" : "");
        } else {
            long ms = hostMs >= 0 ? hostMs : relayMs;
            if (waiting > STUCK) {
                code = "slow";
                why = "网络慢，已经等了 " + waiting / 1000 + " 秒还没有回应";
            } else if (ms >= SLOW) {
                code = "slow";
                why = "网络慢，往返 " + ms / 1000 + "." + ms % 1000 / 100 + " 秒";
            }
        }
        return new Health(state, step, code, why, relayMs, hostMs, hostSeen, okAt, since, waiting);
    }

    private static String ago(long seconds) {
        if (seconds < 0) return "";
        if (seconds < 60) return "（上次在线 " + seconds + " 秒前）";
        if (seconds < 3600) return "（上次在线 " + seconds / 60 + " 分钟前）";
        if (seconds < 86400) return "（上次在线 " + seconds / 3600 + " 小时前）";
        return "（上次在线 " + seconds / 86400 + " 天前）";
    }

    /** 有变化就告诉上层。几条线程都会来报：谁抢到谁送，没抢到的把最新的留下就走，所以不会乱序，也不会互相等。 */
    private void tell() {
        synchronized (facts) {
            fresh.set(snapshot());
        }
        while (fresh.get() != null && telling.compareAndSet(false, true)) {
            try {
                Health next = fresh.getAndSet(null);
                if (next == null) continue;
                if (next.state != toldState) {
                    toldState = next.state;
                    listener.state(next.state);
                }
                if (!next.same(told)) {
                    told = next;
                    listener.health(next);
                }
            } finally {
                telling.set(false);
            }
        }
    }

    private boolean noNet() {
        Net asked = net;
        try {
            return asked != null && !asked.online();
        } catch (RuntimeException e) {
            return false;                       // 问不出来就当有网，照常去试
        }
    }

    /** 问上层有没有网并记下来，变了就通知。返回 true 是没网。 */
    private boolean offline() {
        boolean off = noNet(), changed;
        synchronized (facts) {
            changed = offline != off;
            offline = off;
            if (changed) reached = false;       // 网断过或换过：中转通不通要重新试出来
        }
        if (changed) refresh();
        return off;
    }

    /** 叫收信线程别等了：歇着就起来，挂在长轮询上就掐断，马上重来。 */
    private void hurry() {
        HttpURLConnection conn = polling;   // 先认准此刻挂着的是哪一次，最后只掐它：收信线程醒得快、已经新建了连接的话，不会误伤新的
        synchronized (wake) {
            hurried = true;
            wake.notifyAll();
        }
        cut(conn);
    }

    /** 收信线程要是在歇着（等下一次重试）就叫它起来；正连着、正挂着的不动它。 */
    private void rouse() {
        synchronized (wake) {
            if (!resting) return;
            hurried = true;
            wake.notifyAll();
        }
    }

    /** 掐断一次长轮询。关连接可能要动网络，调用的可能是界面线程，所以另起一条线程去关。发消息用的连接不在这里，不受影响。 */
    private void cut(final HttpURLConnection conn) {
        if (conn == null) return;
        Thread cutter = new Thread(() -> {
            try {
                conn.disconnect();
            } catch (RuntimeException ignored) {
            }
        }, "sb-cut");
        cutter.setDaemon(true);
        cutter.start();
    }

    /** 收信线程被人叫过吗。 */
    private boolean hurried(boolean clear) {
        synchronized (wake) {
            boolean was = hurried;
            if (clear) hurried = false;
            return was;
        }
    }

    /** 连中转出的错归个类：{机器看的原因, 给人看的一句话}。 */
    private static String[] classify(Exception error) {
        for (Throwable e = error; e != null; e = e.getCause()) {
            if (e instanceof Status) return oddStatus(((Status) e).status);
            if (e instanceof UnknownHostException) return new String[]{"dns", "连不上中转服务器（找不到服务器的地址）"};
            if (e instanceof SocketTimeoutException) return new String[]{"timeout", "连不上中转服务器（连接超时）"};
            if (e instanceof ConnectException) return new String[]{"refused", "连不上中转服务器（对方拒绝连接）"};
            if (e instanceof SSLException) return new String[]{"tls", "连不上中转服务器（安全连接建立失败）"};
        }
        return new String[]{"io", "连不上中转服务器（网络出错）"};
    }

    private static String[] oddStatus(int status) {
        String why = status == 502 || status == 503 || status == 504 ? "中转服务器上的转发程序没在运行"
                : status >= 500 ? "中转服务器出错了" : "中转服务器的回应不对";
        return new String[]{"relay_http_" + status, why + "（" + status + "）"};
    }

    /** 收信线程刚和中转说上话：之前连不上的记录作废。ms 是这次往返的毫秒数，没量为 -1。 */
    private void relayFine(long ms) {
        synchronized (facts) {
            reached = true;
            recvFail = probeFail = null;
            probeFails = 0;
            if (ms >= 0) relayMs = ms;
        }
        refresh();
    }

    /** 问候电脑一声，顺便量往返。同一时刻只留一个在等回音的；force 是不管上一个，重新发。 */
    private void ping(boolean force) {
        if (session == null) return;
        int n;
        synchronized (facts) {
            long now = System.nanoTime();
            if (!force && pingWait != 0 && now - pingSent <= PING_GIVE_UP * 1_000_000) return;
            n = pingWait = pings = pings % 1_000_000 + 1;
            pingSent = now;
            if (waitFrom == 0) waitFrom = now;
        }
        pingAt = System.currentTimeMillis();
        message(Json.obj("t", "ping", "n", (long) n), new byte[0]);
    }

    /** 电脑回了问候。旧版电脑的回音不带编号，那就算在正等着的那个头上。 */
    private void pong(long n) {
        synchronized (facts) {
            if (pingWait == 0 || (n >= 0 && n != pingWait)) return;
            long ms = (System.nanoTime() - pingSent) / 1_000_000;
            if (ms <= PING_GIVE_UP) hostMs = ms;
            pingWait = 0;
        }
    }

    /**
     * 报一下这条请求走到哪了（1 中转收下，2 电脑收到）。每步只报一次；在通道自己的线程上，不拿锁。
     * 两步由两条线程报：电脑的回执几乎和中转的 204 同时到的话，上层可能先收到 host 再收到 relay，要自己按先后过滤。
     */
    private void stage(int id, int level) {
        Call call = pending.get(id);
        if (call == null) return;
        int before;
        do {
            before = call.stage.get();
            if (before >= level) return;
        } while (!call.stage.compareAndSet(before, level));
        try {
            if (before < 1) call.reply.stage("relay");
            if (level > 1) call.reply.stage("host");
        } catch (RuntimeException ignored) {
            // 上层报进度时出的错，不能连累通道
        }
    }

    // ---------- 前台时的两条小线程 ----------
    private void watch() {
        prober = new Thread(this::probeLoop, "sb-probe");
        ticker = new Thread(this::tickLoop, "sb-tick");
        prober.setDaemon(true);
        ticker.setDaemon(true);
        prober.start();
        ticker.start();
    }

    /** 每十秒探一次中转。 */
    private void probeLoop() {
        Thread me = Thread.currentThread();
        while (running && active && prober == me) {
            long began = System.currentTimeMillis();
            long next = probeRelay();
            long due = next == PROBE_EVERY ? began + next : System.currentTimeMillis() + next;
            synchronized (pace) {
                long left = due - System.currentTimeMillis();
                try {
                    if (!probeNow && left > 0 && running && active && prober == me) pace.wait(left);
                } catch (InterruptedException ignored) {
                }
                probeNow = false;
            }
        }
    }

    /** 每秒看一眼：该问候电脑了就问候；正在等的秒数变了就通知上层。 */
    private void tickLoop() {
        Thread me = Thread.currentThread();
        while (running && active && ticker == me) {
            // 中转不通的时候不去问候电脑：问候发不出去，发送那头连着失败几次就会把会话作废
            if (session != null && System.currentTimeMillis() - pingAt > PING_EVERY && calm()) ping(false);
            tell();
            long left = untilNextSecond();
            synchronized (pace) {
                try {
                    if (running && active && ticker == me) pace.wait(left);
                } catch (InterruptedException ignored) {
                }
            }
        }
    }

    /** 离下一个整秒还有多少毫秒，从开始等的那一刻算起。踩着整秒报，界面上「已等 N 秒」才一格一格走，不跳数。 */
    private long untilNextSecond() {
        synchronized (facts) {
            long passed = waitFrom != 0 ? (System.nanoTime() - waitFrom) / 1_000_000 : System.currentTimeMillis() - since;
            return 1000 - Math.floorMod(passed, 1000L) + 20;
        }
    }

    /** 此刻没有任何「连不上中转」的迹象。 */
    private boolean calm() {
        synchronized (facts) {
            return !offline && recvFail == null && probeFail == null && probeFails == 0;
        }
    }

    /** 单独探一次中转：量往返，也好早点发现到不了（长轮询要挂很久才知道）。返回过多少毫秒该再探。 */
    private long probeRelay() {
        boolean wasOff;
        synchronized (facts) {
            wasOff = offline;
        }
        if (offline()) {
            if (!wasOff) hurry();               // 刚发现没网：收信线程要是还挂在一条死连接上，别让它干等
            return PROBE_EVERY;
        }
        String[] fail = null;
        int patience;                           // 连着的时候上一次刚探不通、这是紧接着补探的那一次：少等一会儿，真断了好早点报
        synchronized (facts) {
            patience = probeFails == 1 && probeFail == null ? 3000 : 5000;
        }
        long began = System.nanoTime(), ms = -1;
        try {
            HttpURLConnection conn = (HttpURLConnection) new URL(url + "/ping").openConnection(Proxy.NO_PROXY);
            try {
                conn.setConnectTimeout(patience);
                conn.setReadTimeout(patience);
                conn.setInstanceFollowRedirects(false);
                conn.setUseCaches(false);
                int status = conn.getResponseCode();
                InputStream in = status < 400 ? conn.getInputStream() : conn.getErrorStream();
                if (in != null) {               // 回应读完再断开：这条连接才留得下来接着用，量出的往返不会次次都含建连接的时间
                    byte[] buffer = new byte[1024];
                    for (int n, got = 0; got < 4096 && (n = in.read(buffer)) > 0; ) got += n;
                    in.close();
                }
                if (status >= 500) fail = oddStatus(status);
                else ms = (System.nanoTime() - began) / 1_000_000;
            } finally {
                conn.disconnect();
            }
        } catch (IOException | RuntimeException e) {
            fail = classify(e);
        }
        long took = (System.nanoTime() - began) / 1_000_000;
        if (!running) return PROBE_EVERY;
        if (fail != null && offline()) return PROBE_EVERY;      // 探不通是因为没网
        HttpURLConnection hung = polling;       // 收信线程此刻挂着的长轮询（没挂着为 null），和它挂了多久
        long hungAt = pollBegan, hungFor = (System.nanoTime() - hungAt) / 1_000_000;
        boolean down, lost = false, stale = false;
        synchronized (facts) {
            if (fail != null) {
                probeFails++;
                probeFailAt = System.nanoTime();
                // 连着的时候，一次探不通可能只是这一下慢了，消息照常在走：先不喊断线，紧接着再探一次，连着两次才算。
                // 还没连上的时候一次就报，那时候要快。
                if (session == null || probeFails >= 2) {
                    probeFail = fail;
                    relayMs = -1;
                }
                down = probeFail != null;
            } else {
                down = probeFail != null;       // 之前探出过连不上：现在通了
                stale = down && hung != null && hungAt - probeFailAt < 0;   // 那次长轮询是断之前挂上的，多半已经死了
                probeFails = 0;
                probeFail = null;
                relayMs = ms;
                reached = true;
                // 收信线程出过错，但已经重新挂上长轮询、挂稳了：中转是通的，把它那条出错记录销掉就行，不去动它。
                // （动它的话，中转空信箱要挂二十几秒才回，隔十秒掐一次就永远等不到回应）
                if (recvFail != null && hung != null && !stale && hungFor >= 1000) recvFail = null;
                lost = recvFail != null;
            }
        }
        refresh();
        if (fail != null) return down ? 3000 : took < 1000 ? 1000 : 0;     // 不通的时候勤一点探，通了好早知道
        if (stale) hurry();                     // 掐掉那次死的，重新挂
        else if (down || lost) rouse();         // 中转又通了：收信线程要是在等下一次重试，别等了
        boolean greet = recheck;
        recheck = false;
        if (greet || down) ping(true);          // 中转探通了，这才问候电脑：回音能让长轮询马上回来，早点知道到电脑也通
        return lost ? 1500 : PROBE_EVERY;       // 收信线程刚重新挂上的话，过一会儿再来确认它挂稳了
    }

    // ---------- 和中转的 HTTP ----------
    /** poll：这是收信线程的长轮询，记下来，别的线程叫它重来时好掐断。 */
    private Answer post(String path, byte[] body, int readSeconds, boolean poll) throws IOException {
        HttpURLConnection conn = (HttpURLConnection) new URL(url + path).openConnection(Proxy.NO_PROXY);
        try {
            if (poll) {
                polling = conn;
                pollBegan = System.nanoTime();
                if (hurried(false)) throw new IOException("被叫去重连");
            }
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(10_000);
            conn.setReadTimeout(readSeconds * 1000);
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            conn.setRequestProperty("Authorization", "Bearer " + Proto.accessToken(psk));
            conn.setRequestProperty("X-Room", room);
            conn.setRequestProperty("X-Dev", dev);
            conn.setRequestProperty("Content-Type", "application/octet-stream");
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(body.length);
            try (OutputStream out = conn.getOutputStream()) {
                out.write(body);
            }
            // 连接还没建好时掐不到它，这里再看一眼，免得漏掉一次「重来」白挂二十几秒
            if (poll && hurried(false)) throw new IOException("被叫去重连");
            int status = conn.getResponseCode();
            InputStream in = status < 400 ? conn.getInputStream() : conn.getErrorStream();
            ByteArrayOutputStream got = new ByteArrayOutputStream();
            if (in != null) {
                byte[] buffer = new byte[65536];
                for (int n; (n = in.read(buffer)) > 0; ) {
                    got.write(buffer, 0, n);
                    if (got.size() > 4 * 1024 * 1024) throw new IOException("回应太大");
                }
                in.close();
            }
            return new Answer(status, got.toByteArray(), conn.getHeaderField("X-Host"),
                    seconds(conn.getHeaderField("X-Host-Seen")));
        } finally {
            if (poll) polling = null;
            conn.disconnect();
        }
    }

    private static long seconds(String text) {
        return text != null && text.matches("\\d{1,9}") ? Long.parseLong(text) : -1;
    }

    private void pause(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
        }
    }

    /** 收信线程歇一会儿；有人叫（hurry、rouse）就提前起来。 */
    private void rest(long ms) {
        synchronized (wake) {
            resting = true;
            try {
                if (!hurried && running) wake.wait(ms);
            } catch (InterruptedException ignored) {
            }
            resting = false;
            hurried = false;
        }
    }

    private void receive() {
        long ack = 0, helloAt = 0, backoff = 1000;
        boolean hostOnline = true;
        Proto.Hello hello = null;
        while (running) {
            try {
                if (offline()) {                     // 没网就不白试了；网回来时上层会叫（netChanged）。不叫的话前台隔两秒再看，后台省电，隔半分钟
                    recheck = true;
                    rest(active ? 2000 : 30_000);
                    continue;
                }
                long now = System.currentTimeMillis();
                if (session == null && hostOnline && now - helloAt > 8000) {
                    hello = Proto.hello(psk, ids);
                    helloAt = now;
                    long began = System.nanoTime();
                    Answer said = post("/dev/send", Proto.pack(java.util.Collections.singletonList(hello.first)), 20, false);
                    if (said.status == 403) {
                        revoked();
                        return;
                    }
                    if (said.status == 204) {
                        if (said.hostTold) {         // 新中转收下问候时就说了电脑在不在：不在就马上报，不用等取信挂满二十几秒
                            hostOnline = said.hostOnline;
                            synchronized (facts) {
                                hostFail = hostOnline ? null : "host_silent";
                                hostSure = hostOnline;
                                hostSeen = said.hostSeen;
                            }
                        }
                        relayFine((System.nanoTime() - began) / 1_000_000);
                    }
                } else if (!active && session != null && now - pingAt > PING_IDLE) {
                    ping(false);         // 电脑上的同桥重启过的话，这一下会换来「请重新握手」。前台时由数秒的那条线程来问候
                }
                Answer answer = post("/dev/recv?ack=" + ack, new byte[0], 45, true);
                if (!running) return;
                if (answer.status == 403) {
                    revoked();
                    return;
                }
                if (answer.status == 409) {          // 中转不认识这台电脑：电脑没开，或中转刚重启
                    hostOnline = true;
                    helloAt = 0;
                    if (session != null) reset();
                    synchronized (facts) {
                        hostFail = "host_unknown";
                        hostSure = false;
                        hostSeen = -1;
                    }
                    relayFine(-1);
                    rest(3000);
                    continue;
                }
                if (answer.status != 200) throw new Status(answer.status);
                backoff = 1000;
                boolean back = answer.hostOnline && !hostOnline;
                hostOnline = answer.hostOnline;
                if (back) helloAt = 0;
                synchronized (facts) {
                    reached = true;
                    recvFail = probeFail = null;
                    probeFails = 0;
                    hostFail = hostOnline ? null : "host_silent";
                    hostSure = hostOnline;
                    hostSeen = answer.hostSeen;
                }
                ByteBuffer data = ByteBuffer.wrap(answer.body);
                while (data.remaining() >= 12) {
                    ack = data.getLong();
                    int size = data.getInt();
                    if (size < 1 || size > data.remaining()) break;
                    byte[] frame = new byte[size];
                    data.get(frame);
                    try {
                        hello = frame(frame, hello);
                    } catch (GeneralSecurityException e) {
                        if (session != null && session.owns(frame)) {
                            reset();
                            helloAt = 0;
                        }
                    }
                }
                refresh();
            } catch (IOException | GeneralSecurityException | RuntimeException e) {
                if (!running) return;
                if (hurried(true)) {                 // 不是真出错，是被叫来马上重连的
                    if (session == null) helloAt = 0;
                    continue;
                }
                // 这里不往会话里发东西试探：真断着的时候发不出去，发送那头连着失败几次就把会话作废了，本来熬得过去的也熬不过。
                // 只记一笔，等单独探中转探通了再问候电脑。
                recheck = true;
                if (session == null || backoff > 4000) {
                    String[] fail = classify(e);
                    synchronized (facts) {
                        recvFail = fail;
                    }
                    refresh();
                }
                if (active) {                        // 前台时马上单独探一次中转：真断了几秒内能报出来，通了也能早点知道
                    synchronized (pace) {
                        probeNow = true;
                        pace.notifyAll();
                    }
                }
                rest(backoff);
                backoff = Math.min(30_000, backoff * 2);
            }
        }
    }

    private void revoked() {
        running = false;
        reset();
        synchronized (facts) {
            fixed = REVOKED;
        }
        refresh();
        sender.interrupt();
        synchronized (pace) {
            pace.notifyAll();
        }
    }

    private Proto.Hello frame(byte[] frame, Proto.Hello hello) throws GeneralSecurityException {
        Proto.Session now = session;
        if (frame[0] == Proto.WELCOME && now == null && hello != null) {
            Proto.Session fresh;
            try {
                fresh = hello.finish(frame);
            } catch (GeneralSecurityException stale) {
                return hello;                        // 给上一次握手的回应，不理
            }
            synchronized (this) {
                generation++;
                queue.clear();
                session = fresh;
            }
            heard();
            about();
            refresh();
            return null;
        }
        if (now == null || !now.owns(frame)) return hello;
        if (frame[0] == Proto.RESET) throw new GeneralSecurityException("电脑要求重新握手");
        if (frame[0] != Proto.DATA) return hello;
        byte[] plain = now.open(frame);
        if (plain == null) return hello;
        heard();
        Proto.Message message = now.join(plain);
        if (message == null) return hello;
        String kind = message.text("t");
        if (kind.equals("res")) {
            Call call = pending.remove((int) message.number("i"));
            if (call != null) call.reply.done((int) message.number("s"), message.text("c"), message.body);
        } else if (kind.equals("got")) {             // 电脑收到这条请求了，结果还在后头
            stage((int) message.number("i"), 2);
        } else if (kind.equals("pong")) {
            pong(message.number("n"));
        } else if (kind.equals("note")) {
            listener.note(message.text("thread"), message.text("title"), message.text("text"));
        } else if (kind.equals("rekey") && message.text("k").matches("[0-9a-f]{64}")) {
            byte[] fresh = Proto.unhex(message.text("k"));
            listener.rekey(fresh);
            psk = fresh;
            message(Json.obj("t", "rekeyed"), new byte[0]);
        }
        return hello;
    }

    /** 电脑发来的东西解开了、是真的：记下时刻；电脑有动静了，「等了多久」也就此清零。 */
    private void heard() {
        synchronized (facts) {
            okAt = System.currentTimeMillis();
            waitFrom = 0;
        }
    }

    private void send() {
        while (running) {
            try {
                Piece piece = queue.take();
                Proto.Session now = session;
                if (now == null || piece.generation != generation) continue;
                List<byte[]> frames = new ArrayList<>();
                List<Integer> whole = new ArrayList<>();      // 这一批里带着哪几条请求的最后一片
                int size = 0;
                while (piece != null && piece.generation == generation) {
                    frames.add(now.seal(piece.plain));
                    if (piece.request != 0) whole.add(piece.request);
                    size += piece.plain.length;
                    piece = size < 1_000_000 ? queue.poll() : null;
                }
                byte[] raw = Proto.pack(frames);
                boolean sent = false;
                for (int attempt = 0; attempt < 5 && running && !sent && now == session; attempt++) {
                    try {
                        long began = System.nanoTime();
                        Answer said = post("/dev/send", raw, 30, false);
                        if (said.status == 403) {
                            revoked();
                            return;
                        }
                        sent = said.status == 204;
                        if (sent) {
                            synchronized (facts) {
                                if (raw.length <= 4096) relayMs = (System.nanoTime() - began) / 1_000_000;   // 小包的往返才算数，大包主要是在传内容
                                if (said.hostSeen >= 0) hostSeen = said.hostSeen;     // 新中转顺带说的：电脑几秒前来过
                            }
                        }
                    } catch (IOException e) {
                        // 网络抖了一下：同样的密文再送一遍，电脑按编号去重
                    }
                    if (!sent) pause(1000L * (attempt + 1));
                }
                if (sent) {
                    for (int id : whole) stage(id, 1);
                } else if (now == session) {
                    reset();
                    refresh();
                }
            } catch (InterruptedException e) {
                // stop() 叫醒的
            } catch (GeneralSecurityException | RuntimeException e) {
                reset();
                refresh();
            }
        }
    }

    /** 测试和排错用：把一段字节按 UTF-8 变成文字。 */
    public static String text(byte[] body) {
        return new String(body, StandardCharsets.UTF_8);
    }
}
