package app.syncbridge.mobile;

import android.app.Notification;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;

/** 前台服务：只为了应用退到后台后连接不被系统掐掉，对话等确认、做完时才能通知到你。 */
public class KeepService extends Service {
    @Override
    public void onCreate() {
        super.onCreate();
        Hub.channels(this);
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification note = new Notification.Builder(this, Hub.KEEP).setSmallIcon(R.drawable.ic_note)
                .setContentTitle("同桥").setContentText("和电脑保持连接，对话等确认或做完时通知你")
                .setOngoing(true).setContentIntent(open).build();
        if (Build.VERSION.SDK_INT >= 34) startForeground(1, note, ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING);
        else startForeground(1, note);
        Hub.start(this);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (Store.load(this) == null) {
            stopSelf();
            return START_NOT_STICKY;
        }
        Hub.start(this);
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
