package app.syncbridge.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import app.syncbridge.mobile.core.Link;
import app.syncbridge.mobile.core.Proto;

/** 整个应用共用的一条到电脑的连接。界面和后台服务都从这里拿。 */
final class Hub {
    interface Watcher {
        void state(int state);

        /** 连接的细情况变了：卡在哪一步、往返多少毫秒。只关心通没通的界面不用管。 */
        default void health(Link.Health health) {
        }
    }

    static final String KEEP = "keep", NOTE = "note";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static Context app;
    private static Link link;
    private static Watcher watcher, peeker;
    static volatile int state = Link.OFF;
    /** 最近一次的连接情况；连接没起来时是 null。 */
    static volatile Link.Health health;
    private static volatile boolean visible;
    // 每起一条、每停一条连接翻一页：上一条连接收尾时晚到的回报（状态、连接情况）不能盖掉新连接的
    private static final Rounds ROUNDS = new Rounds();
    private static boolean netWatched;
    private static volatile Network netHas;         // 系统最近报给我们的那张网；没报过或者报了丢了是 null
    private static volatile String netNow = "";

    private Hub() {
    }

    static synchronized Link link() {
        return link;
    }

    static synchronized void watch(Watcher w) {
        watcher = w;
    }

    /** 手机设置页开着时也要跟着刷新连接情况。它不算「对话台在前面」：通知照发。 */
    static synchronized void peek(Watcher w) {
        peeker = w;
        pace();
    }

    static synchronized boolean peeking() {
        return peeker != null;
    }

    /** 对话台在不在前面。在前面就不发通知，并且勤一点检测连接；退到后台恢复原来的慢节奏，省电。 */
    static synchronized void visible(boolean on) {
        visible = on;
        pace();
    }

    static boolean visible() {
        return visible;
    }

    private static synchronized void pace() {
        if (link != null) link.active(visible || peeker != null);
    }

    /**
     * 现在就问一次通道，拿此刻的连接情况（等回应等了多久这类数一直在变）。连接没起来时是 null。
     * 只给调用的人用，不记进 health：那个只由通道按先后报上来的写，免得旧的盖掉新的。
     */
    static Link.Health now() {
        Link current = link();
        return current == null ? null : current.health();
    }

    static synchronized void start(Context context) {
        app = context.getApplicationContext();
        if (link != null) return;
        Proto.Pairing pairing = Store.load(app);
        if (pairing == null) return;
        channels(app);
        final Context c = app;
        final int mine = ROUNDS.next();
        // 测试版连本机的中转（经数据线转过来），不走手机的网络
        final boolean local = pairing.url.startsWith("http://127.0.0.1");
        // 状态和连接情况经 ROUNDS 把门：这条连接被换掉以后它再报什么都到不了这里
        link = new Link(pairing, Build.MANUFACTURER + " " + Build.MODEL, Store.flag(c, "notify", true), ROUNDS.guard(mine, new Link.Listener() {
            @Override
            public void state(final int next) {
                state = next;
                announce(mine, next);
            }

            @Override
            public void health(final Link.Health next) {
                health = next;
                MAIN.post(new Runnable() {
                    @Override
                    public void run() {
                        Watcher w, p;
                        synchronized (Hub.class) {
                            w = watcher;
                            p = peeker;
                        }
                        if (!ROUNDS.current(mine)) return;
                        if (w != null) w.health(next);
                        if (p != null && p != w) p.health(next);
                    }
                });
            }

            @Override
            public void note(String thread, String title, String text) {
                if (!visible && Store.flag(c, "notify", true)) show(c, thread, title, text);
            }

            @Override
            public void rekey(byte[] psk) {
                Store.savePsk(c, psk);
            }
        }));
        link.net(new Link.Net() {
            @Override
            public boolean online() {
                return local || hasNet(c);
            }
        });
        watchNet(c);
        link.active(visible || peeker != null);
        health = link.health();
        link.start();
    }

    static synchronized void stop() {
        final boolean was = state != Link.OFF;
        // 先翻页再停：这条连接收尾时报的（包括停下之后才被中转拒掉的那种「绑定失效」）一律不认，状态就定在「没在连」
        final int now = ROUNDS.next(new Runnable() {
            @Override
            public void run() {
                state = Link.OFF;
                health = null;
            }
        });
        if (link != null) link.stop();
        link = null;
        if (was) announce(now, Link.OFF);       // 连接自己报的「停了」已经不认了，这里替它告诉界面
    }

    /** 到界面线程上告诉界面状态变了。轮到它时连接已经又换过一条的话就不说了。 */
    private static void announce(final int mine, final int next) {
        MAIN.post(new Runnable() {
            @Override
            public void run() {
                Watcher w, p;
                synchronized (Hub.class) {
                    w = watcher;
                    p = peeker;
                }
                if (!ROUNDS.current(mine)) return;
                if (w != null) w.state(next);
                if (p != null && p != w) p.state(next);
            }
        });
    }

    /**
     * 手机现在有没有网。通道每一圈都会来问，说没网它就不去连了，所以拿不准时一律当有：
     * 宁可白连一次（连不上它会说连不上中转），也不能明明有网却不连。
     */
    private static boolean hasNet(Context c) {
        if (netHas != null) return true;
        try {
            ConnectivityManager manager = c.getSystemService(ConnectivityManager.class);
            Network network = manager.getActiveNetwork();
            if (network == null) return false;
            NetworkCapabilities caps = manager.getNetworkCapabilities(network);
            return caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET);
        } catch (RuntimeException e) {
            return true;
        }
    }

    /**
     * 系统说网络变了（断了、来了、从无线换到流量）就叫通道马上重查、重连，不等挂着的那次读取超时。
     * 只认「换了一张网」和「没网了」：信号强弱这类变化来得很勤，每次都重连反而添乱。整个应用只登记一次。
     */
    private static void watchNet(Context c) {
        if (netWatched) return;
        try {
            ConnectivityManager manager = c.getSystemService(ConnectivityManager.class);
            netNow = String.valueOf(manager.getActiveNetwork());       // 登记时系统会先报一次现在这张网，不算变化
            manager.registerDefaultNetworkCallback(new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    netHas = network;
                    changed(String.valueOf(network));
                }

                @Override
                public void onLost(Network network) {
                    if (!network.equals(netHas) && netHas != null) return;     // 丢的是早就换掉的那张
                    netHas = null;
                    changed("null");
                }
            });
            netWatched = true;
        } catch (RuntimeException ignored) {
            // 系统不让登记：通道照样靠自己的检测发现断网，只是慢一点
        }
    }

    private static void changed(String now) {
        if (now.equals(netNow)) return;
        netNow = now;
        Link current = link();
        if (current != null) current.netChanged();
    }

    /** 开着通知就起一个前台服务把连接留住；关了就停掉。 */
    static void syncService(Context c) {
        Intent service = new Intent(c, KeepService.class);
        boolean want = Store.load(c) != null && Store.flag(c, "notify", true);
        Link now = link();
        if (now != null) now.notify(want);
        try {
            if (want) c.startForegroundService(service);
            else c.stopService(service);
        } catch (RuntimeException ignored) {
            // 系统不让在后台起服务时，等下次打开界面再起
        }
    }

    static void channels(Context c) {
        NotificationManager manager = c.getSystemService(NotificationManager.class);
        NotificationChannel keep = new NotificationChannel(KEEP, "保持连接", NotificationManager.IMPORTANCE_MIN);
        keep.setShowBadge(false);
        manager.createNotificationChannel(keep);
        manager.createNotificationChannel(new NotificationChannel(NOTE, "对话进展", NotificationManager.IMPORTANCE_HIGH));
    }

    private static void show(Context c, String thread, String title, String text) {
        Intent open = new Intent(c, MainActivity.class).putExtra("thread", thread)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent tap = PendingIntent.getActivity(c, thread.hashCode(), open,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification note = new Notification.Builder(c, NOTE).setSmallIcon(R.drawable.ic_note)
                .setContentTitle(title).setContentText(text).setAutoCancel(true).setContentIntent(tap).build();
        try {
            c.getSystemService(NotificationManager.class).notify(thread.hashCode(), note);
        } catch (SecurityException ignored) {
            // 用户没给通知权限
        }
    }
}
