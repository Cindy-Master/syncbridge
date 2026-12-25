package app.syncbridge.mobile;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.KeyguardManager;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ContentValues;
import android.content.ClipboardManager;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Color;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Environment;
import android.provider.MediaStore;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import app.syncbridge.mobile.core.Json;
import app.syncbridge.mobile.core.Link;

/**
 * 主界面。手机上显示的就是电脑上那个页面：页面的每个请求都经加密通道交给电脑上的同桥，
 * 这个窗口不直接连任何网站（.invalid 是保留域名，永远解析不到）。
 */
public class MainActivity extends Activity implements Hub.Watcher {
    static final String HOST = "tongqiao.invalid", ORIGIN = "https://" + HOST;
    private static final String CSP = "default-src 'self' 'unsafe-inline'; img-src 'self' data: blob:";
    static volatile boolean reload;
    private static long leftAt;
    private static boolean unlockedOnce;

    private WebView web;
    private TextView banner;
    // 打开时先挡在页面前面：连电脑、取页面这几秒原来是一整片白屏。页面画出对话列表后叫 SBNative.ready() 收起
    // 上面是一张分步清单：手机网络 → 中转服务器 → 电脑 → 打开对话台，卡在哪一行一眼看得出
    private LinearLayout loading;
    private Checklist steps;
    private LinearLayout actions;
    private LinearLayout lock;
    private boolean asking, started;
    private boolean watching;           // 页面说了它自己会提示连接情况（新版页面）：原生横幅就不叠在上面
    private long pageAt;                // 开始取页面的时刻（开机后的毫秒数）
    // 首页取到没有、没取到之后什么时候再取，都记在这本账上；opening 是这一次要打开的对话（没取到重取时还要）
    private final Steps.Home home = new Steps.Home();
    private String opening;
    private String bannerText, pushed;  // 横幅上现在的字、上次告诉页面的连接情况：没变就不重设
    private String wanted;
    private ValueCallback<Uri[]> chooser;
    private final Map<Integer, String> bodies = new ConcurrentHashMap<>();
    private final Map<Integer, Integer> calls = new ConcurrentHashMap<>();

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        if (Store.load(this) == null) {
            startActivity(new Intent(this, PairActivity.class));
            finish();
            return;
        }
        wanted = getIntent().getStringExtra("thread");
        boolean night = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        int back = night ? Color.rgb(11, 11, 13) : Color.WHITE, fore = night ? Color.rgb(232, 232, 236) : Color.rgb(24, 24, 27);
        getWindow().setStatusBarColor(back);
        getWindow().setNavigationBarColor(back);
        if (!night) getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(back);
        web = new WebView(this);
        web.setBackgroundColor(back);
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        loading = new LinearLayout(this);
        loading.setOrientation(LinearLayout.VERTICAL);
        loading.setGravity(Gravity.CENTER);
        loading.setBackgroundColor(back);
        TextView name = new TextView(this);
        name.setText("同桥");
        name.setTextColor(fore);
        name.setTextSize(24);
        name.setGravity(Gravity.CENTER);
        name.setPadding(0, 0, 0, dp(22));
        loading.addView(name);
        steps = new Checklist(this, Steps.OPENING, night);
        // 清单不随屏幕拉得太宽：横过来、平板上也是手机竖屏那么宽
        android.util.DisplayMetrics screen = getResources().getDisplayMetrics();
        loading.addView(steps, new LinearLayout.LayoutParams(
                Math.min(dp(320), Math.min(screen.widthPixels, screen.heightPixels) - dp(64)), ViewGroup.LayoutParams.WRAP_CONTENT));
        actions = new LinearLayout(this);
        actions.setOrientation(LinearLayout.HORIZONTAL);
        actions.setGravity(Gravity.CENTER);
        actions.setPadding(0, dp(14), 0, 0);
        Button probe = new Button(this);
        probe.setText("重新检测");
        probe.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Link link = Hub.link();
                if (link != null) link.probe();
                else Hub.start(MainActivity.this);
                if (home.error != null) open(Hub.state, true);      // 连着、只是页面没取到：不等自动再取的间隔，这就取
                Toast.makeText(MainActivity.this, "正在重新检测…", Toast.LENGTH_SHORT).show();
            }
        });
        actions.addView(probe, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        Button settings = new Button(this);
        settings.setText("手机设置");
        settings.setOnClickListener(new View.OnClickListener() {      // 连不上时页面出不来，从这里也能进手机设置、解除绑定
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, SettingsActivity.class));
            }
        });
        actions.addView(settings, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        actions.setVisibility(View.INVISIBLE);      // 先占着位置：出现时清单不跳
        loading.addView(actions, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        root.addView(loading, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        banner = new TextView(this);
        banner.setTextColor(fore);
        banner.setBackgroundColor(night ? Color.rgb(58, 42, 12) : Color.rgb(253, 240, 216));
        banner.setGravity(Gravity.CENTER);
        banner.setTextSize(14);
        int pad = dp(10);
        banner.setPadding(pad, pad, pad, pad);
        banner.setVisibility(View.GONE);
        banner.setOnClickListener(new View.OnClickListener() {      // 页面还在但连接断了：从这里进手机设置，看连接情况、解除绑定
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, SettingsActivity.class));
            }
        });
        root.addView(banner, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM));
        // 横幅不压在页面上（底下正好是输入框）：它多高，页面就让出多高。量好高度后再改，不在排版中途改
        banner.addOnLayoutChangeListener(new View.OnLayoutChangeListener() {
            @Override
            public void onLayoutChange(View v, int l, int t, int r, int b, int ol, int ot, int or, int ob) {
                final int height = b - t;
                banner.post(new Runnable() {
                    @Override
                    public void run() {
                        if (banner.getVisibility() == View.VISIBLE) lift(height);
                    }
                });
            }
        });
        lock = new LinearLayout(this);
        lock.setOrientation(LinearLayout.VERTICAL);
        lock.setGravity(Gravity.CENTER);
        lock.setBackgroundColor(back);
        lock.setClickable(true);
        TextView locked = new TextView(this);
        locked.setText("同桥已锁定");
        locked.setTextColor(fore);
        locked.setTextSize(18);
        locked.setPadding(0, 0, 0, dp(16));
        lock.addView(locked);
        Button unlock = new Button(this);
        unlock.setText("解锁");
        unlock.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                prompt();
            }
        });
        lock.addView(unlock, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        lock.setVisibility(View.GONE);
        root.addView(lock, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setGeolocationEnabled(false);
        s.setSupportMultipleWindows(false);
        s.setTextZoom(100);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);
        WebView.setWebContentsDebuggingEnabled(BuildFlags.DEBUG);
        web.addJavascriptInterface(new Bridge(), "SBNative");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (chooser != null) chooser.onReceiveValue(null);
                chooser = callback;
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                        .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try {
                    startActivityForResult(pick, 7);
                } catch (RuntimeException e) {
                    chooser = null;
                    return false;
                }
                return true;
            }
        });

        Hub.watch(this);
        Hub.start(this);
        Hub.syncService(this);
        if (Build.VERSION.SDK_INT >= 33 && Store.flag(this, "notify", true)
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                && !Store.flag(this, "asked-notify", false)) {
            Store.set(this, "asked-notify", true);
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        state(Hub.state);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    // ---------- 连接状态 ----------
    @Override
    public void state(int state) {
        if (web == null) return;
        if (state == Link.REVOKED) {
            if (asking) return;
            asking = true;
            new AlertDialog.Builder(this).setTitle("绑定已失效").setCancelable(false)
                    .setMessage("这台手机的绑定在电脑上被解除了，或者绑定码过期前没连上。要继续用需要重新扫码绑定。")
                    .setPositiveButton("重新绑定", new DialogInterface.OnClickListener() {
                        @Override
                        public void onClick(DialogInterface d, int w) {
                            unpair();
                        }
                    }).show();
            return;
        }
        if (state == Link.ONLINE) Updater.check(this, false);       // 连上电脑就问一次有没有新版本
        open(state, false);
        render(Hub.health);
    }

    /**
     * 该取页面了就取：刚连上、有人要求重新载入、或者上次没取到（隔一阵再取，越隔越久，见 Steps.Home）。
     * force：用户点了「重新检测」，不等那个间隔。
     */
    private void open(int state, boolean force) {
        long now = SystemClock.elapsedRealtime();
        if (!home.due(state, reload, force, now)) return;
        home.begin(now);
        reload = false;
        pageAt = now;
        pushed = null;
        showLoading();
        web.loadUrl(ORIGIN + "/" + (wanted == null ? "" : "?thread=" + Uri.encode(wanted)));
        opening = wanted;
        wanted = null;
    }

    /**
     * 首页没取到（在取页面的线程上叫，mine 是那一次的序号）。不把一页错误文字亮给人看：回到分步清单，第四行写原因；
     * 账上记成没取过，连接还在或者再连上时会自动重新取，不用去手机设置里点「重新载入页面」。
     * 账只在界面线程上动。这里先排上队再把空页交回去，所以一定排在这张空页「加载完成」的回调前面。
     */
    private WebResourceResponse homeFailed(final int mine, final String why) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                // 过期的回报不认：后面已经又取过一次了，那一次也许已经取到、页面正显示着
                if (web == null || !home.failed(mine, why, SystemClock.elapsedRealtime())) return;
                if (wanted == null) wanted = opening;       // 那次要打开的对话，重取时还要
                showLoading();
                render(Hub.health);
            }
        });
        return plain(503, "");
    }

    /**
     * 连接的细情况变了。页面只由 state() 加载，这里只管把话说清楚，并告诉页面。
     * 不用传进来的那份：它是排着队到界面线程的，可能已经不是最新的了。
     */
    @Override
    public void health(Link.Health health) {
        if (web == null) return;
        render(Hub.health);
        push(Hub.health);
    }

    /** 把清单（打开画面还在时）和横幅（页面已经出来后）照这份连接情况写一遍。 */
    private void render(Link.Health h) {
        if (web == null) return;
        int state = Hub.state;
        if (h != null && h.state != state) h = null;        // 细情况还没跟上粗状态：先只按粗状态说，不拿旧原因配新状态
        String step = h == null ? "" : h.step, why = h == null ? "" : h.why;
        long relay = h == null ? -1 : h.relayMs, host = h == null ? -1 : h.hostMs, waiting = h == null ? 0 : h.waitingMs;
        if (loading.getVisibility() == View.VISIBLE) {
            long waited = h == null || h.since <= 0 ? -1 : System.currentTimeMillis() - h.since;
            long now = SystemClock.elapsedRealtime(), page = home.loaded && pageAt > 0 ? now - pageAt : -1;
            String failed = home.error;
            steps.show(Steps.opening(state, step, why, relay, waited, page, failed, home.left(now)));
            actions.setVisibility(Steps.help(state, waited, page, failed != null) ? View.VISIBLE : View.INVISIBLE);
            banner(null);       // 清单已经把话说了，不再叠一条横幅
        } else {
            banner(Steps.banner(watching, state, step, why, host, relay, waiting));
        }
    }

    private void banner(String text) {
        if (text == null ? bannerText == null : text.equals(bannerText)) return;       // 每秒都会来：字没变就不动，免得闪
        bannerText = text;
        banner.setVisibility(text == null ? View.GONE : View.VISIBLE);
        if (text == null) {
            lift(0);
            return;
        }
        boolean thin = text.indexOf('\n') < 0;      // 只有一行的是「很慢」：细一点，少挡页面
        int pad = dp(thin ? 4 : 10);
        banner.setTextSize(thin ? 12 : 14);
        banner.setPadding(dp(10), pad, dp(10), pad);
        banner.setText(text);
    }

    /** 页面从底下让出这么高（像素）给横幅。 */
    private void lift(int height) {
        if (web == null) return;
        FrameLayout.LayoutParams at = (FrameLayout.LayoutParams) web.getLayoutParams();
        if (at.bottomMargin == height) return;
        at.bottomMargin = height;
        web.setLayoutParams(at);
    }

    /** 告诉页面现在的连接情况（页面上的连接指示靠它）。和上次一样就不说。 */
    private void push(Link.Health health) {
        if (web == null || !home.loaded || health == null) return;
        String json = health.json();
        if (json.equals(pushed)) return;
        pushed = json;
        web.evaluateJavascript("window.__sbHealth&&__sbHealth(" + json + ")", null);
    }

    /** 开着的时候定时看一眼：打开画面每秒走一次秒数；页面出来后两秒一次，够发现「等回应等了很久」。 */
    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            if (web == null || !started) return;
            if (home.error != null) open(Hub.state, false);     // 页面没取到：到时候了就再取
            Link.Health now = Hub.now();
            render(now);
            push(now);
            web.postDelayed(this, loading.getVisibility() == View.VISIBLE ? 1000 : 2000);
        }
    };

    private final Runnable hideLoading = new Runnable() {
        @Override
        public void run() {
            loading.setVisibility(View.GONE);
            render(Hub.health);
        }
    };

    private void showLoading() {
        web.removeCallbacks(hideLoading);
        loading.setVisibility(View.VISIBLE);
    }

    /** 请求没成时告诉页面的那句话：断在哪一段就说哪一段。现问通道，不用上次报上来的那份。 */
    private static String lost() {
        Link.Health h = Hub.now();
        return h == null ? Steps.LOST : Steps.failure(h.state, h.why);
    }

    void unpair() {
        Hub.stop();
        Store.clear(this);
        Hub.syncService(this);
        startActivity(new Intent(this, PairActivity.class));
        finish();
    }

    // ---------- 页面和电脑之间的请求 ----------
    private final class Bridge {
        @JavascriptInterface
        public void request(final int id, String method, String path, String body) {
            Link link = Hub.link();
            if (link == null || path == null || !path.startsWith("/") || !("GET".equals(method) || "POST".equals(method))) {
                js("__sbErr(" + id + ")");
                return;
            }
            calls.put(id, link.request(method, path, (body == null ? "" : body).getBytes(StandardCharsets.UTF_8), new Link.Reply() {
                @Override
                public void done(int status, String type, byte[] data) {
                    bodies.put(id, new String(data, StandardCharsets.UTF_8));
                    js("__sbRes(" + id + "," + (status >= 200 && status <= 599 ? status : 502) + "," + Json.quote(type) + ")");
                }

                @Override
                public void fail() {
                    js("__sbErr(" + id + ")");
                }

                /** 这条请求走到哪了：中转收下了、电脑收到了。页面发消息时靠它显示进度。 */
                @Override
                public void stage(String stage) {
                    js("window.__sbStage&&__sbStage(" + id + "," + Json.quote(stage) + ")");
                }
            }));
        }

        /** 现在的连接情况（JSON）。还没有就是 null。 */
        @JavascriptInterface
        public String health() {
            Link.Health h = Hub.now();
            return h == null ? "null" : h.json();
        }

        /** 页面说它自己会提示连接情况（给 sbLink.onhealth 赋了回调），或者不再提示了。 */
        @JavascriptInterface
        public void watching(final boolean on) {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    watching = on;
                    render(Hub.health);
                }
            });
        }

        /** 页面上点了「重新检测」。 */
        @JavascriptInterface
        public void probe() {
            Link link = Hub.link();
            if (link != null) link.probe();
        }

        @JavascriptInterface
        public void cancel(int id) {
            Integer call = calls.remove(id);
            Link link = Hub.link();
            if (call != null && link != null) link.cancel(call);
        }

        @JavascriptInterface
        public String take(int id) {
            calls.remove(id);
            String body = bodies.remove(id);
            return body == null ? "" : body;
        }

        /** 页面画出对话列表（或要打开的那个对话）了：收起打开时的等待画面。 */
        @JavascriptInterface
        public void ready() {
            runOnUiThread(hideLoading);
        }

        @JavascriptInterface
        public void settings() {
            startActivity(new Intent(MainActivity.this, SettingsActivity.class));
        }

        @JavascriptInterface
        public void open(String url) {
            external(url);
        }

        /** 把电脑上的一个文件下载到手机的「下载/同桥」里，再用手机上的应用打开。path 是发给电脑的地址。 */
        @JavascriptInterface
        public void download(final int id, String path, final String name) {
            Link link = Hub.link();
            if (link == null || path == null || !path.startsWith("/api/desk/local-file?")) {
                js("__sbDl(" + id + ",false," + Json.quote(lost()) + ")");
                return;
            }
            link.request("GET", path, new byte[0], new Link.Reply() {
                @Override
                public void done(int status, String type, byte[] data) {
                    if (status != 200) {
                        String why = "电脑没把文件发过来";
                        try {
                            Object err = ((Map<?, ?>) Json.parse(new String(data, StandardCharsets.UTF_8))).get("error");
                            if (err instanceof String) why = (String) err;
                        } catch (RuntimeException ignored) {
                        }
                        js("__sbDl(" + id + ",false," + Json.quote(why) + ")");
                        return;
                    }
                    String mime = type == null || type.isEmpty() ? "application/octet-stream" : type.split(";")[0].trim();
                    String saved = save(name, mime, data);
                    js("__sbDl(" + id + "," + (saved != null) + "," + Json.quote(saved != null ? saved : "存不到手机里：手机空间可能不够") + ")");
                }

                @Override
                public void fail() {
                    js("__sbDl(" + id + ",false," + Json.quote(lost()) + ")");
                }
            });
        }

        @JavascriptInterface
        public void copy(String text) {
            getSystemService(ClipboardManager.class).setPrimaryClip(ClipData.newPlainText("同桥", text));
        }
    }

    /** 存进「下载/同桥」（安卓 10 起不用存储权限），存好就用手机上的应用打开。返回给页面看的一句话；存不了返回 null。 */
    private String save(String name, String mime, byte[] data) {
        String safe = name == null ? "" : name.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]", "_").trim();
        if (safe.isEmpty() || safe.startsWith(".")) safe = "文件" + safe;
        ContentValues values = new ContentValues();
        values.put(MediaStore.Downloads.DISPLAY_NAME, safe);
        values.put(MediaStore.Downloads.MIME_TYPE, mime);
        values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/同桥");
        values.put(MediaStore.Downloads.IS_PENDING, 1);
        Uri uri;
        try {
            uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
            if (uri == null) return null;
            try (OutputStream out = getContentResolver().openOutputStream(uri)) {
                if (out == null) return null;
                out.write(data);
            }
            values.clear();
            values.put(MediaStore.Downloads.IS_PENDING, 0);
            getContentResolver().update(uri, values, null, null);
        } catch (IOException | RuntimeException e) {
            return null;
        }
        final String where = "已存到手机的「下载/同桥」：" + safe;
        // 安装包不在这里打开：要让同桥有「安装应用」的权限才行，这个权限不要。到文件管理里点它装
        if (mime.equals("application/vnd.android.package-archive")) return where + "，到文件管理里点它安装";
        final String shown = safe;
        final Intent view = new Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime)
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
        final boolean[] opened = {false};
        final CountDownLatch done = new CountDownLatch(1);
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                try {
                    startActivity(Intent.createChooser(view, "打开 " + shown).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                    opened[0] = true;
                } catch (ActivityNotFoundException | SecurityException ignored) {
                }
                done.countDown();
            }
        });
        try {
            done.await(5, TimeUnit.SECONDS);
        } catch (InterruptedException ignored) {
        }
        return opened[0] ? where : where + "（手机上没有能打开这类文件的应用）";
    }

    private void js(final String code) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (web != null) web.evaluateJavascript(code, null);
            }
        });
    }

    private void external(String url) {
        if (url == null || !url.matches("(?i)https?://[^\\s]+") || HOST.equals(Uri.parse(url).getHost())) return;
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        } catch (RuntimeException e) {
            Toast.makeText(this, "没有能打开网址的应用", Toast.LENGTH_SHORT).show();
        }
    }

    private static WebResourceResponse plain(int status, String text) {
        return new WebResourceResponse("text/plain", "utf-8", status, "sb", new HashMap<String, String>(),
                new ByteArrayInputStream(text.getBytes(StandardCharsets.UTF_8)));
    }

    private final class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri url = request.getUrl();
            if ("https".equals(url.getScheme()) && HOST.equals(url.getHost())) return false;
            external(url.toString());
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap icon) {
            bodies.clear();
            calls.clear();
            watching = false;       // 新页面要自己重新说；旧版页面不会说，横幅照旧由这边显示
        }

        /** 页面文件到了。新页面会自己说画好了（SBNative.ready）；旧版电脑上的页面不会说，就现在收起。最多等 10 秒。 */
        @Override
        public void onPageFinished(WebView view, String url) {
            pushed = null;      // 新页面还没听过连接情况：下一次照说，不因为「和上次一样」省掉
            if (home.error != null) return;     // 到的是首页没取到时垫的那张空页：清单留着
            view.evaluateJavascript("!!window.SB_SAYS_READY", new ValueCallback<String>() {
                @Override
                public void onReceiveValue(String value) {
                    if (!"true".equals(value)) hideLoading.run();
                    else web.postDelayed(hideLoading, 10_000);
                }
            });
        }

        /** 页面、脚本、图片这些浏览器自己发起的读取。除了发往电脑的，一律不放行。 */
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri url = request.getUrl();
            Link link = Hub.link();
            if (!"https".equals(url.getScheme()) || !HOST.equals(url.getHost()) || !"GET".equals(request.getMethod()))
                return plain(403, "不能访问别的网站");
            // 首页（主框架取 "/" 的那一次）没取到要另外处理；脚本、图片、内嵌页这些照旧
            boolean first = request.isForMainFrame() && "/".equals(url.getEncodedPath());
            final int mine = home.seq;      // 这是第几次取首页：回报时带上，过期的不认
            if (link == null) return first ? homeFailed(mine, "还没连上电脑") : plain(503, "还没连上电脑");
            String path = url.getEncodedPath() + (url.getEncodedQuery() == null ? "" : "?" + url.getEncodedQuery());
            final CountDownLatch done = new CountDownLatch(1);
            final Object[] got = new Object[3];
            link.request("GET", path, new byte[0], new Link.Reply() {
                @Override
                public void done(int status, String type, byte[] body) {
                    got[0] = status;
                    got[1] = type;
                    got[2] = body;
                    done.countDown();
                }

                @Override
                public void fail() {
                    done.countDown();
                }
            });
            boolean answered = false;       // 等到了结果（成了或者断了），不是干等一分钟
            try {
                answered = done.await(60, TimeUnit.SECONDS);
            } catch (InterruptedException ignored) {
            }
            if (got[2] == null) return first ? homeFailed(mine, Steps.pageError(answered ? 0 : -1, lost())) : plain(503, lost());
            int status = (Integer) got[0];
            if (first && (status < 200 || status > 299)) return homeFailed(mine, Steps.pageError(status, ""));
            if (first) runOnUiThread(new Runnable() {      // 取到了：之前没取到的事翻篇，再取不到时间隔从头算
                @Override
                public void run() {
                    home.arrived(mine);
                }
            });
            String type = (String) got[1];
            byte[] body = (byte[]) got[2];
            String mime = type.split(";")[0].trim();
            boolean text = mime.startsWith("text/") || mime.contains("json") || mime.contains("javascript");
            if (mime.equals("text/html")) {
                String html = new String(body, StandardCharsets.UTF_8);
                int head = html.indexOf("<head>");
                if (head >= 0) html = html.substring(0, head + 6) + "<script>" + PAGE + "</script>" + html.substring(head + 6);
                body = html.getBytes(StandardCharsets.UTF_8);
            }
            Map<String, String> headers = new HashMap<>();
            headers.put("Content-Security-Policy", CSP);
            headers.put("Cache-Control", "no-store");
            headers.put("X-Content-Type-Options", "nosniff");
            return new WebResourceResponse(mime.isEmpty() ? "application/octet-stream" : mime, text ? "utf-8" : null,
                    status >= 200 && status < 300 || status >= 400 && status <= 599 ? status : 502, "sb", headers,
                    new ByteArrayInputStream(body));
        }
    }

    /**
     * 放进每个页面开头的脚本：页面里的 fetch 改走加密通道；内嵌的同步设置页借用外层页面的；
     * 外部链接交给系统浏览器；复制交给系统剪贴板。
     */
    private static final String PAGE = "(function(){"
            + "if(window.top!==window){window.fetch=function(a,b){return window.top.fetch(a,b)};"
            + "try{window.sbMobile=window.top.sbMobile}catch(e){}"
            + "try{window.sbLink=window.top.sbLink}catch(e){}return}"
            + "var N=window.SBNative,pending=new Map(),seq=0,last=null,heard=null;"
            // 连接情况：原生那边每次变化叫 __sbHealth；页面只认 sbLink
            + "window.sbLink={kind:'phone',"
            + "health:function(){if(last)return last;try{return JSON.parse(N.health())}catch(e){return null}},"
            + "probe:function(){N.probe&&N.probe()}};"
            // 页面给 onhealth 赋了回调 = 它自己会提示连接情况：告诉原生，原生的横幅就不叠在上面；赋回 null 再告诉一次
            + "Object.defineProperty(window.sbLink,'onhealth',{enumerable:true,get:function(){return heard},"
            + "set:function(f){heard=typeof f==='function'?f:null;try{N.watching&&N.watching(!!heard)}catch(e){}}});"
            + "window.__sbHealth=function(h){last=h;var f=heard;if(f)try{f(h)}catch(e){}};"
            // 一条请求走到哪了（中转收下、电脑收到）：只有调用时给了 sbStage 的才回报
            + "window.__sbStage=function(id,stage){var p=pending.get(id);if(p&&p.stage)try{p.stage(stage)}catch(e){}};"
            + "window.__sbRes=function(id,status,type){var p=pending.get(id),body=N.take(id);if(!p)return;pending.delete(id);"
            + "p.resolve(new Response(body,{status:status,headers:{'Content-Type':type}}))};"
            // 请求没成：断在哪一段就说哪一段。原因现问原生，不用上次推过来的那份（多半还是「连着」）。
            // 通道是先报请求失败、后改状态的：这一刻要是还显示连着，等 300 毫秒再问一次；还是连着就说原来那句
            + "function reason(){var h;try{h=JSON.parse(N.health())}catch(e){h=last}return h&&h.state!=='online'&&h.why||''}"
            + "window.__sbErr=function(id){var p=pending.get(id);if(!p)return;var why=reason();"
            + "if(why){pending.delete(id);return p.reject(new TypeError(why))}"
            // 等的这一小会儿里它还留在 pending 里：页面这时取消的话照常以「已取消」结束；阶段不再回报
            + "p.stage=null;"
            + "setTimeout(function(){if(pending.delete(id))p.reject(new TypeError(reason()||'和电脑的连接断了'))},300)};"
            + "window.fetch=function(input,init){init=init||{};"
            + "var url=new URL(typeof input==='string'?input:input.url,location.href);"
            + "if(url.origin!==location.origin)return Promise.reject(new TypeError('不能访问别的网站'));"
            + "return new Promise(function(resolve,reject){var signal=init.signal,id=++seq;"
            + "if(signal&&signal.aborted)return reject(new DOMException('已取消','AbortError'));"
            + "pending.set(id,{resolve:resolve,reject:reject,stage:typeof init.sbStage==='function'?init.sbStage:null});"
            + "if(signal)signal.addEventListener('abort',function(){if(pending.delete(id)){N.cancel(id);"
            + "reject(new DOMException('已取消','AbortError'))}},{once:true});"
            + "N.request(id,String(init.method||'GET').toUpperCase(),url.pathname+url.search,"
            + "typeof init.body==='string'?init.body:'')})};"
            + "var dl=new Map(),dseq=0;"
            + "window.__sbDl=function(id,ok,msg){var p=dl.get(id);if(!p)return;dl.delete(id);ok?p.resolve(msg):p.reject(new Error(msg))};"
            + "window.sbMobile={settings:function(){N.settings()},"
            + "download:function(path,name){return new Promise(function(resolve,reject){var id=++dseq;"
            + "dl.set(id,{resolve:resolve,reject:reject});N.download(id,String(path),String(name||''))})}};"
            + "window.open=function(u){N.open(String(new URL(u,location.href)));return null};"
            + "document.addEventListener('click',function(e){var a=e.target&&e.target.closest&&e.target.closest('a[href]');"
            + "if(a&&/^https?:/.test(a.href)&&a.origin!==location.origin){e.preventDefault();N.open(a.href)}},true);"
            + "if(navigator.clipboard)navigator.clipboard.writeText=function(t){N.copy(String(t));return Promise.resolve()};"
            + "})();";

    // ---------- 返回键、选文件、通知点进来 ----------
    @Override
    public void onBackPressed() {
        if (web == null || !home.loaded) {
            moveTaskToBack(true);
            return;
        }
        web.evaluateJavascript("(window.sbBack?sbBack():false)===true", new ValueCallback<String>() {
            @Override
            public void onReceiveValue(String handled) {
                if (!"true".equals(handled)) moveTaskToBack(true);
            }
        });
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        if (request != 7 || chooser == null) return;
        Uri[] files = null;
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                files = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < files.length; i++) files[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) {
                files = new Uri[]{data.getData()};
            }
        }
        chooser.onReceiveValue(files);
        chooser = null;
    }

    @Override
    protected void onResume() {
        super.onResume();
        Updater.resume(this);      // 从「允许安装应用」的设置回来，接着装
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        String thread = intent.getStringExtra("thread");
        if (thread == null || web == null) return;
        if (home.loaded) web.evaluateJavascript("openThread(" + Json.quote(thread) + ").catch(function(){})", null);
        else wanted = thread;
    }

    // ---------- 锁 ----------
    private boolean wantsLock() {
        // 测试版不锁：它的页面本来就能经 adb 调试，锁挡不住什么，反而让真机自动测试过不去
        return !BuildFlags.DEBUG && Store.flag(this, "lock", true) && getSystemService(KeyguardManager.class).isDeviceSecure();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (web == null) return;
        Hub.visible(true);
        Hub.watch(this);
        Hub.start(this);
        state(Hub.state);
        started = true;
        web.removeCallbacks(tick);
        web.post(tick);
        // 不禁截屏：用户要能截图（2026-12-22 用户要求去掉）
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_SECURE);
        if (wantsLock()) {
            if (!unlockedOnce || SystemClock.elapsedRealtime() - leftAt > 60_000) {
                lock.setVisibility(View.VISIBLE);
                prompt();
            }
        } else {
            lock.setVisibility(View.GONE);
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (web == null) return;
        started = false;
        web.removeCallbacks(tick);
        Hub.visible(false);
        if (lock.getVisibility() != View.VISIBLE) leftAt = SystemClock.elapsedRealtime();
        // 没开通知就不在后台留着连接，省电。手机设置页盖在上面时先留着：它要显示连接情况，由它走的时候再关
        if (!Store.flag(this, "notify", true) && !Hub.peeking()) Hub.stop();
    }

    private void prompt() {
        BiometricPrompt.Builder builder = new BiometricPrompt.Builder(this).setTitle("解锁同桥").setSubtitle("验证后才能操作电脑");
        if (Build.VERSION.SDK_INT >= 30)
            builder.setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_WEAK | BiometricManager.Authenticators.DEVICE_CREDENTIAL);
        else builder.setDeviceCredentialAllowed(true);
        builder.build().authenticate(new CancellationSignal(), getMainExecutor(), new BiometricPrompt.AuthenticationCallback() {
            @Override
            public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult result) {
                unlockedOnce = true;
                leftAt = SystemClock.elapsedRealtime();
                lock.setVisibility(View.GONE);
            }
        });
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            Hub.watch(null);
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
