package app.syncbridge.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.PendingIntent;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.widget.Toast;

import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Map;

import app.syncbridge.mobile.core.Json;
import app.syncbridge.mobile.core.Link;

/**
 * 自己更新：电脑上的同桥放着最新的安卓安装包（android/build.py --publish 放进去的），
 * 手机经加密通道问它版本号，比自己新就问一声，同意了就下载、核对、交给系统安装。
 * 系统只认同一把签名的更新，签名不对装不上；第一次要用户允许同桥「安装应用」。
 */
final class Updater {
    static final String ACTION = "app.syncbridge.mobile.INSTALLED";
    private static final String META = "/api/app/android", APK = "/api/app/android.apk";
    private static boolean asked;          // 这次打开只自动问一次
    private static byte[] waiting;         // 下好了、等用户允许「安装应用」再装的
    private static String waitingName;

    private Updater() {
    }

    static long mine(Activity a) {
        try {
            PackageInfo info = a.getPackageManager().getPackageInfo(a.getPackageName(), 0);
            return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
        } catch (Exception e) {
            return 0;
        }
    }

    /** manual：用户在设置里点的「检查更新」，没有新版也说一声，「以后再说」过的版本也照问。 */
    static void check(final Activity a, final boolean manual) {
        if (!manual && asked) return;
        Link link = Hub.link();
        if (link == null) {
            if (manual) toast(a, "还没连上电脑，连上再查");
            return;
        }
        asked = true;
        link.request("GET", META, new byte[0], new Link.Reply() {
            @Override
            public void done(int status, String type, byte[] body) {
                final Map<String, Object> info;
                try {
                    info = status == 200 ? Json.parse(new String(body, StandardCharsets.UTF_8)) : null;
                } catch (RuntimeException e) {
                    if (manual) toast(a, "电脑回的版本信息看不懂");
                    return;
                }
                Object code = info == null ? null : info.get("versionCode");
                final long latest = code instanceof Number ? ((Number) code).longValue() : 0;
                final String name = info == null || !(info.get("versionName") instanceof String) ? "" : (String) info.get("versionName");
                final String sha = info == null || !(info.get("sha256") instanceof String) ? "" : (String) info.get("sha256");
                if (latest <= mine(a)) {
                    if (manual) toast(a, latest == 0 ? "电脑上还没有放新的安装包" : "已经是最新的了");
                    return;
                }
                if (!manual && Store.number(a, "skip-update") == latest) return;
                a.runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (a.isFinishing()) return;
                        new AlertDialog.Builder(a).setTitle("同桥有新版本")
                                .setMessage("电脑上有新的同桥安卓版（" + name + "，现在是 " + BuildFlags.VERSION + "）。"
                                        + "从电脑下载后交给系统安装，装好后同桥会关掉，再点开就是新版本。")
                                .setNegativeButton("以后再说", new DialogInterface.OnClickListener() {
                                    @Override
                                    public void onClick(DialogInterface d, int w) {
                                        Store.setNumber(a, "skip-update", latest);
                                    }
                                })
                                .setPositiveButton("更新", new DialogInterface.OnClickListener() {
                                    @Override
                                    public void onClick(DialogInterface d, int w) {
                                        download(a, name, sha);
                                    }
                                }).show();
                    }
                });
            }

            @Override
            public void fail() {
                if (manual) toast(a, "和电脑的连接断了");
            }
        });
    }

    private static void download(final Activity a, final String name, final String sha) {
        Link link = Hub.link();
        if (link == null) {
            toast(a, "和电脑的连接断了");
            return;
        }
        toast(a, "正在从电脑下载新版本…");
        link.request("GET", APK, new byte[0], new Link.Reply() {
            @Override
            public void done(int status, String type, byte[] body) {
                if (status != 200 || body.length < 1000) {
                    toast(a, "电脑没把安装包发过来");
                    return;
                }
                if (!sha.isEmpty() && !sha.equalsIgnoreCase(sha256(body))) {
                    toast(a, "安装包下载得不完整，没装");
                    return;
                }
                a.runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        install(a, body, name);
                    }
                });
            }

            @Override
            public void fail() {
                toast(a, "和电脑的连接断了，没下载完");
            }
        });
    }

    /** 交给系统安装。还没允许同桥「安装应用」就先带用户去开，回来（onResume）再接着装。 */
    static void install(Activity a, byte[] apk, String name) {
        if (Build.VERSION.SDK_INT >= 26 && !a.getPackageManager().canRequestPackageInstalls()) {
            waiting = apk;
            waitingName = name;
            toast(a, "先允许同桥安装应用：打开开关后按返回");
            try {
                a.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + a.getPackageName())));
            } catch (RuntimeException e) {
                toast(a, "打不开「安装未知应用」的设置，到系统设置里给同桥打开");
            }
            return;
        }
        waiting = null;
        try {
            PackageInstaller installer = a.getPackageManager().getPackageInstaller();
            PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
            params.setAppPackageName(a.getPackageName());
            if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
            int id = installer.createSession(params);
            try (PackageInstaller.Session session = installer.openSession(id)) {
                try (OutputStream out = session.openWrite("tongqiao.apk", 0, apk.length)) {
                    out.write(apk);
                    session.fsync(out);
                }
                Intent back = new Intent(a, MainActivity.class).setAction(ACTION).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
                int flags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
                session.commit(PendingIntent.getActivity(a, 7, back, flags).getIntentSender());
            }
        } catch (IOException | RuntimeException e) {
            toast(a, "没装上：" + e.getMessage());
        }
    }

    /** 从「安装未知应用」的设置回来：开了就接着装。 */
    static void resume(Activity a) {
        if (waiting != null && (Build.VERSION.SDK_INT < 26 || a.getPackageManager().canRequestPackageInstalls())) {
            install(a, waiting, waitingName);
        }
    }

    /** 系统装的结果回到 MainActivity.onNewIntent：要用户确认就把确认页打开。 */
    static void result(Activity a, Intent intent) {
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            Intent confirm = intent.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirm != null) a.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        } else if (status != PackageInstaller.STATUS_SUCCESS) {
            String why = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
            toast(a, status == PackageInstaller.STATUS_FAILURE_ABORTED ? "取消了更新" : "没装上" + (why == null ? "" : "：" + why));
        }
    }

    private static String sha256(byte[] data) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(data);
            StringBuilder out = new StringBuilder();
            for (byte b : d) out.append(String.format("%02x", b));
            return out.toString();
        } catch (NoSuchAlgorithmException e) {
            return "";
        }
    }

    private static void toast(final Activity a, final String text) {
        a.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                Toast.makeText(a, text, Toast.LENGTH_LONG).show();
            }
        });
    }
}
