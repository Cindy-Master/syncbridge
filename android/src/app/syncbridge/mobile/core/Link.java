package app.syncbridge.mobile.core;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicInteger;

/** 手机到电脑的加密通道：握手、收发、断线重连。不依赖安卓，电脑上也能跑，方便和真的电脑端对着测。 */
public final class Link {
    public static final int OFF = 0, CONNECTING = 1, ONLINE = 2, PC_OFFLINE = 3, ERROR = 4, REVOKED = 5;

    public interface Listener {
        void state(int state);

        void note(String thread, String title, String text);

        /** 电脑发来新密钥。必须先存好再返回，之后就只认新密钥了。 */
        void rekey(byte[] psk);
    }

    public interface Reply {
        void done(int status, String type, byte[] body);

        void fail();
    }

    private static final class Piece {
        final long generation;
        final byte[] plain;

        Piece(long generation, byte[] plain) {
            this.generation = generation;
            this.plain = plain;
        }
    }

    private static final class Answer {
        final int status;
        final byte[] body;
        final boolean hostOnline;

        Answer(int status, byte[] body, boolean hostOnline) {
            this.status = status;
            this.body = body;
            this.hostOnline = hostOnline;
        }
    }

    private final String url, room, dev, name;
    private final byte[] ids;
    private final Listener listener;
    private volatile byte[] psk;
    private volatile boolean running, notify;
    private volatile Proto.Session session;
    private volatile long generation;
    private volatile int state = OFF;
    private final LinkedBlockingQueue<Piece> queue = new LinkedBlockingQueue<>();
    private final Map<Integer, Reply> pending = new ConcurrentHashMap<>();
    private final AtomicInteger numbers = new AtomicInteger(), requests = new AtomicInteger();
    private Thread receiver, sender;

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

    public synchronized void start() {
        if (running) return;
        running = true;
        setState(CONNECTING);
        receiver = new Thread(this::receive, "sb-recv");
        sender = new Thread(this::send, "sb-send");
        receiver.setDaemon(true);
        sender.setDaemon(true);
        receiver.start();
        sender.start();
    }

    public synchronized void stop() {
        if (!running) return;
        running = false;
        reset();
        receiver.interrupt();
        sender.interrupt();
        if (state != REVOKED) setState(OFF);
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
        pending.put(id, reply);
        message(Json.obj("t", "req", "i", (long) id, "m", method, "p", path), body);
        return id;
    }

    public void cancel(int id) {
        if (pending.remove(id) != null && session != null) message(Json.obj("t", "cancel", "i", (long) id), new byte[0]);
    }

    private void about() {
        message(Json.obj("t", "about", "name", name, "notify", notify), new byte[0]);
    }

    private void message(Map<String, Object> head, byte[] body) {
        long now = generation;
        for (byte[] piece : Proto.Session.split(numbers.incrementAndGet(), head, body)) queue.add(new Piece(now, piece));
    }

    private void setState(int next) {
        if (state == next) return;
        state = next;
        listener.state(next);
    }

    /** 这条通道作废：没答完的请求全部算失败，下一圈重新握手。 */
    private synchronized void reset() {
        session = null;
        generation++;
        queue.clear();
        List<Reply> waiting = new ArrayList<>(pending.values());
        pending.clear();
        for (Reply reply : waiting) reply.fail();
    }

    // ---------- 和中转的 HTTP ----------
    private Answer post(String path, byte[] body, int readSeconds) throws IOException {
        HttpURLConnection conn = (HttpURLConnection) new URL(url + path).openConnection(Proxy.NO_PROXY);
        try {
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
            return new Answer(status, got.toByteArray(), !"0".equals(conn.getHeaderField("X-Host")));
        } finally {
            conn.disconnect();
        }
    }

    private void pause(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
        }
    }

    private void receive() {
        long ack = 0, helloAt = 0, pingAt = 0, backoff = 1000;
        boolean hostOnline = true;
        Proto.Hello hello = null;
        while (running) {
            try {
                long now = System.currentTimeMillis();
                if (session == null && hostOnline && now - helloAt > 8000) {
                    hello = Proto.hello(psk, ids);
                    helloAt = now;
                    int status = post("/dev/send", Proto.pack(java.util.Collections.singletonList(hello.first)), 20).status;
                    if (status == 403) {
                        revoked();
                        return;
                    }
                } else if (session != null && now - pingAt > 45_000) {
                    pingAt = now;        // 电脑上的同桥重启过的话，这一下会换来「请重新握手」
                    message(Json.obj("t", "ping"), new byte[0]);
                }
                Answer answer = post("/dev/recv?ack=" + ack, new byte[0], 45);
                if (!running) return;
                if (answer.status == 403) {
                    revoked();
                    return;
                }
                if (answer.status == 409) {          // 中转不认识这台电脑：电脑没开，或中转刚重启
                    hostOnline = true;
                    helloAt = 0;
                    if (session != null) reset();
                    setState(PC_OFFLINE);
                    pause(3000);
                    continue;
                }
                if (answer.status != 200) throw new IOException("中转回应 " + answer.status);
                backoff = 1000;
                boolean back = answer.hostOnline && !hostOnline;
                hostOnline = answer.hostOnline;
                if (back) helloAt = 0;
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
                if (session == null) setState(hostOnline ? CONNECTING : PC_OFFLINE);
                else if (!hostOnline) setState(PC_OFFLINE);
                else setState(ONLINE);
            } catch (IOException | GeneralSecurityException | RuntimeException e) {
                if (!running) return;
                if (session == null || backoff > 4000) setState(ERROR);
                pause(backoff);
                backoff = Math.min(30_000, backoff * 2);
            }
        }
    }

    private void revoked() {
        running = false;
        reset();
        setState(REVOKED);
        sender.interrupt();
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
            about();
            setState(ONLINE);
            return null;
        }
        if (now == null || !now.owns(frame)) return hello;
        if (frame[0] == Proto.RESET) throw new GeneralSecurityException("电脑要求重新握手");
        if (frame[0] != Proto.DATA) return hello;
        byte[] plain = now.open(frame);
        if (plain == null) return hello;
        Proto.Message message = now.join(plain);
        if (message == null) return hello;
        String kind = message.text("t");
        if (kind.equals("res")) {
            Reply reply = pending.remove((int) message.number("i"));
            if (reply != null) reply.done((int) message.number("s"), message.text("c"), message.body);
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

    private void send() {
        while (running) {
            try {
                Piece piece = queue.take();
                Proto.Session now = session;
                if (now == null || piece.generation != generation) continue;
                List<byte[]> frames = new ArrayList<>();
                int size = 0;
                while (piece != null && piece.generation == generation) {
                    frames.add(now.seal(piece.plain));
                    size += piece.plain.length;
                    piece = size < 1_000_000 ? queue.poll() : null;
                }
                byte[] raw = Proto.pack(frames);
                boolean sent = false;
                for (int attempt = 0; attempt < 5 && running && !sent && now == session; attempt++) {
                    try {
                        int status = post("/dev/send", raw, 30).status;
                        if (status == 403) {
                            revoked();
                            return;
                        }
                        sent = status == 204;
                    } catch (IOException e) {
                        // 网络抖了一下：同样的密文再送一遍，电脑按编号去重
                    }
                    if (!sent) pause(1000L * (attempt + 1));
                }
                if (!sent && now == session) reset();
            } catch (InterruptedException e) {
                // stop() 叫醒的
            } catch (GeneralSecurityException | RuntimeException e) {
                reset();
            }
        }
    }

    /** 测试和排错用：把一段字节按 UTF-8 变成文字。 */
    public static String text(byte[] body) {
        return new String(body, StandardCharsets.UTF_8);
    }
}
