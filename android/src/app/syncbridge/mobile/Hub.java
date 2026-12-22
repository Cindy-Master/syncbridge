package app.syncbridge.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import app.syncbridge.mobile.core.Link;
import app.syncbridge.mobile.core.Proto;

/** 整个应用共用的一条到电脑的连接。界面和后台服务都从这里拿。 */
final class Hub {
    interface Watcher {
        void state(int state);
    }

    static final String KEEP = "keep", NOTE = "note";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static Context app;
    private static Link link;
    private static Watcher watcher;
    static volatile int state = Link.OFF;
    static volatile boolean visible;

    private Hub() {
    }

    static synchronized Link link() {
        return link;
    }

    static synchronized void watch(Watcher w) {
        watcher = w;
    }

    static synchronized void start(Context context) {
        app = context.getApplicationContext();
        if (link != null) return;
        Proto.Pairing pairing = Store.load(app);
        if (pairing == null) return;
        channels(app);
        final Context c = app;
        link = new Link(pairing, Build.MANUFACTURER + " " + Build.MODEL, Store.flag(c, "notify", true), new Link.Listener() {
            @Override
            public void state(final int next) {
                state = next;
                MAIN.post(new Runnable() {
                    @Override
                    public void run() {
                        Watcher w;
                        synchronized (Hub.class) {
                            w = watcher;
                        }
                        if (w != null) w.state(next);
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
        });
        link.start();
    }

    static synchronized void stop() {
        if (link != null) link.stop();
        link = null;
        state = Link.OFF;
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
