package app.syncbridge.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.widget.Toast;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Map;

import app.syncbridge.mobile.core.Json;
import app.syncbridge.mobile.core.Link;

/**
 * 自己更新：电脑上的同桥放着最新的安卓安装包（android/build.py --publish 放进去的），
 * 手机经加密通道问它版本号，比自己新就问一声，同意了就下载、核对、用系统安装器打开。
 * 系统只认同一把签名的更新，签名不对装不上；第一次要用户允许同桥「安装应用」。
 */
final class Updater {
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
        // 用系统安装器打开安装包（文件管理器、浏览器装应用也是这样）。
        // 不用 PackageInstaller 会话：小米上实测确认页一打开就被当作「用户拒绝」关掉（INSTALL_FAILED_ABORTED）。
        File file = ApkProvider.file(a);
        file.getParentFile().mkdirs();
        try (FileOutputStream out = new FileOutputStream(file)) {
            out.write(apk);
        } catch (IOException e) {
            toast(a, "存不下安装包：" + e.getMessage());
            return;
        }
        try {
            a.startActivity(new Intent(Intent.ACTION_VIEW).setDataAndType(ApkProvider.uri(a), "application/vnd.android.package-archive")
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION));
        } catch (RuntimeException e) {
            toast(a, "打不开系统的安装器：" + e.getMessage());
        }
    }

    /** 从「安装未知应用」的设置回来：开了就接着装。 */
    static void resume(Activity a) {
        if (waiting == null) return;
        if (Build.VERSION.SDK_INT < 26 || a.getPackageManager().canRequestPackageInstalls()) {
            install(a, waiting, waitingName);
        } else {
            // 没打开就回来了：这次不装，也不再把人送回设置页（不然按返回会一直绕回去）
            waiting = null;
            toast(a, "没有允许同桥安装应用，这次没更新。以后可以在手机设置里点「检查更新」");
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
