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
    private LinearLayout loading;
    private TextView loadingText;
    private LinearLayout lock;
    private boolean loaded, asking;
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
        loading.addView(name);
        android.widget.ProgressBar spin = new android.widget.ProgressBar(this);
        spin.setIndeterminate(true);
        spin.setPadding(0, dp(20), 0, dp(14));
        loading.addView(spin, new LinearLayout.LayoutParams(dp(64), dp(98)));
        loadingText = new TextView(this);
        loadingText.setText("正在连接电脑…");
        loadingText.setTextColor(night ? Color.rgb(160, 160, 170) : Color.rgb(110, 110, 120));
        loadingText.setTextSize(14);
        loadingText.setGravity(Gravity.CENTER);
        loading.addView(loadingText);
        root.addView(loading, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        banner = new TextView(this);
        banner.setTextColor(fore);
        banner.setBackgroundColor(night ? Color.rgb(58, 42, 12) : Color.rgb(253, 240, 216));
        banner.setGravity(Gravity.CENTER);
        banner.setTextSize(14);
        int pad = dp(10);
        banner.setPadding(pad, pad, pad, pad);
        banner.setOnClickListener(new View.OnClickListener() {      // 连不上时页面出不来，从这里也能进手机设置、解除绑定
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, SettingsActivity.class));
            }
        });
        root.addView(banner, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM));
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
        String text = state == Link.ONLINE ? null : state == Link.PC_OFFLINE ? "电脑上的同桥没在运行，或者没打开手机端"
                : state == Link.ERROR ? "连不上服务器，正在重试…" : "正在连接电脑…";
        banner.setVisibility(text == null ? View.GONE : View.VISIBLE);
        if (text != null) banner.setText(text + "\n点这里打开手机设置");
        if (loading.getVisibility() == View.VISIBLE) loadingText.setText(text == null ? "正在打开对话台…" : text);
        if (state == Link.ONLINE) Updater.check(this, false);       // 连上电脑就问一次有没有新版本
        if (state == Link.ONLINE && (!loaded || reload)) {
            loaded = true;
            reload = false;
            showLoading("正在打开对话台…");
            web.loadUrl(ORIGIN + "/" + (wanted == null ? "" : "?thread=" + Uri.encode(wanted)));
            wanted = null;
        }
    }

    private final Runnable hideLoading = new Runnable() {
        @Override
        public void run() {
            loading.setVisibility(View.GONE);
        }
    };

    private void showLoading(String text) {
        web.removeCallbacks(hideLoading);
        loadingText.setText(text);
        loading.setVisibility(View.VISIBLE);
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
            }));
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
                js("__sbDl(" + id + ",false," + Json.quote("和电脑的连接断了") + ")");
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
                    js("__sbDl(" + id + ",false," + Json.quote("和电脑的连接断了") + ")");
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
        }

        /** 页面文件到了。新页面会自己说画好了（SBNative.ready）；旧版电脑上的页面不会说，就现在收起。最多等 10 秒。 */
        @Override
        public void onPageFinished(WebView view, String url) {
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
            if (link == null) return plain(503, "还没连上电脑");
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
            try {
                done.await(60, TimeUnit.SECONDS);
            } catch (InterruptedException ignored) {
            }
            if (got[2] == null) return plain(503, "和电脑的连接断了");
            int status = (Integer) got[0];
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
            + "try{window.sbMobile=window.top.sbMobile}catch(e){}return}"
            + "var N=window.SBNative,pending=new Map(),seq=0;"
            + "window.__sbRes=function(id,status,type){var p=pending.get(id),body=N.take(id);if(!p)return;pending.delete(id);"
            + "p.resolve(new Response(body,{status:status,headers:{'Content-Type':type}}))};"
            + "window.__sbErr=function(id){var p=pending.get(id);if(!p)return;pending.delete(id);"
            + "p.reject(new TypeError('和电脑的连接断了'))};"
            + "window.fetch=function(input,init){init=init||{};"
            + "var url=new URL(typeof input==='string'?input:input.url,location.href);"
            + "if(url.origin!==location.origin)return Promise.reject(new TypeError('不能访问别的网站'));"
            + "return new Promise(function(resolve,reject){var signal=init.signal,id=++seq;"
            + "if(signal&&signal.aborted)return reject(new DOMException('已取消','AbortError'));"
            + "pending.set(id,{resolve:resolve,reject:reject});"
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
        if (web == null || !loaded) {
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
        if (loaded) web.evaluateJavascript("openThread(" + Json.quote(thread) + ").catch(function(){})", null);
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
        Hub.visible = true;
        Hub.watch(this);
        Hub.start(this);
        state(Hub.state);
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
        Hub.visible = false;
        if (lock.getVisibility() != View.VISIBLE) leftAt = SystemClock.elapsedRealtime();
        if (!Store.flag(this, "notify", true)) Hub.stop();      // 没开通知就不在后台留着连接，省电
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
