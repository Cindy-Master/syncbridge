package app.syncbridge.mobile;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.SurfaceTexture;
import android.hardware.Camera;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.TextureView;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import app.syncbridge.mobile.core.Link;
import app.syncbridge.mobile.core.Proto;

/** 绑定电脑：扫电脑上的二维码，或者粘贴绑定码。 */
@SuppressWarnings("deprecation")       // 老相机接口够用，代码少一半
public class PairActivity extends Activity implements Hub.Watcher, TextureView.SurfaceTextureListener {
    private TextView status;
    private EditText input;
    private Button scan, bind;
    private TextureView preview;
    private Camera camera;
    private volatile boolean busy, done;
    private boolean trying;         // 绑定码已经交上去、正在连：这期间连接情况变了要跟着改字
    private final ExecutorService worker = Executors.newSingleThreadExecutor();

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        int pad = Math.round(22 * getResources().getDisplayMetrics().density);
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(pad, pad * 2, pad, pad);
        box.addView(text("绑定电脑", 24));
        box.addView(text("在电脑上的同桥里打开「设置 → 手机」，点「绑定一台手机」，然后扫屏幕上的二维码。"
                + "二维码只能用一次，等于这台电脑的钥匙。", 15));
        scan = new Button(this);
        scan.setText("扫二维码");
        scan.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) openCamera();
                else requestPermissions(new String[]{Manifest.permission.CAMERA}, 2);
            }
        });
        box.addView(scan);
        preview = new TextureView(this);
        preview.setSurfaceTextureListener(this);
        preview.setVisibility(View.GONE);
        int side = getResources().getDisplayMetrics().widthPixels - 2 * pad;
        box.addView(preview, new LinearLayout.LayoutParams(side, side * 4 / 3));
        box.addView(text("扫不了的话，在电脑上点「复制绑定码」，发到手机后粘贴在这里：", 15));
        input = new EditText(this);
        input.setHint("SBM1.…");
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        input.setMaxLines(4);
        box.addView(input);
        bind = new Button(this);
        bind.setText("绑定");
        bind.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                submit(input.getText().toString());
            }
        });
        box.addView(bind);
        status = text("", 15);
        box.addView(status);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(box);
        setContentView(scroll);
        Hub.watch(this);
    }

    private TextView text(String value, int size) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setGravity(Gravity.START);
        view.setPadding(0, 0, 0, Math.round(14 * getResources().getDisplayMetrics().density));
        view.setLayoutParams(new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return view;
    }

    private void submit(String code) {
        if (done) return;
        Proto.Pairing pairing;
        try {
            pairing = Proto.parsePairing(code, BuildFlags.DEBUG);
        } catch (IllegalArgumentException e) {
            status.setText(e.getMessage());
            return;
        }
        closeCamera();
        input.setText("");
        bind.setEnabled(false);
        scan.setEnabled(false);
        status.setText("正在连接电脑…");
        Hub.stop();
        Store.save(this, pairing);
        Hub.watch(this);
        trying = true;
        Hub.start(this);
    }

    @Override
    public void state(int state) {
        if (done || Store.load(this) == null) return;
        if (state == Link.ONLINE) {
            done = true;
            Hub.syncService(this);
            startActivity(new Intent(this, MainActivity.class));
            finish();
        } else if (state == Link.REVOKED) {
            trying = false;
            Hub.stop();
            Store.clear(this);
            bind.setEnabled(true);
            scan.setEnabled(true);
            status.setText("绑定码不对，或者已经用过、过期了。请在电脑上重新生成一个。");
        } else {
            explain();
        }
    }

    /** 状态没变、原因变了（比如从「手机没网」变成「连不上中转」）也要改字。 */
    @Override
    public void health(Link.Health health) {
        if (trying && !done) explain();
    }

    /** 连不上时说具体卡在哪：用的就是 Hub 那条连接报上来的原因；它没给原因就还是原来那句。 */
    private void explain() {
        int state = Hub.state;
        Link.Health h = Hub.health;
        String text = Steps.pairing(state, h != null && h.state == state ? h.why : "");     // 原因还没跟上状态时不拿旧的配
        if (text != null && !text.contentEquals(status.getText())) status.setText(text);
    }

    // ---------- 相机 ----------
    @Override
    public void onRequestPermissionsResult(int request, String[] names, int[] results) {
        if (request == 2 && results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) openCamera();
        else if (request == 2) status.setText("没有相机权限，可以改用粘贴绑定码。");
    }

    private void openCamera() {
        preview.setVisibility(View.VISIBLE);
        if (preview.isAvailable()) startPreview(preview.getSurfaceTexture());
    }

    private void startPreview(SurfaceTexture surface) {
        if (camera != null) return;
        try {
            camera = Camera.open();
            if (camera == null) throw new RuntimeException("没有后置相机");
            Camera.Parameters params = camera.getParameters();
            Camera.Size best = null;
            for (Camera.Size size : params.getSupportedPreviewSizes())
                if (size.width <= 1920 && (best == null || size.width * size.height > best.width * best.height)) best = size;
            if (best != null) params.setPreviewSize(best.width, best.height);
            List<String> modes = params.getSupportedFocusModes();
            if (modes != null && modes.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE))
                params.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE);
            camera.setParameters(params);
            camera.setDisplayOrientation(90);
            camera.setPreviewTexture(surface);
            final Camera.Size size = camera.getParameters().getPreviewSize();
            camera.setPreviewCallback(new Camera.PreviewCallback() {
                @Override
                public void onPreviewFrame(final byte[] frame, Camera unused) {
                    if (busy || done) return;
                    busy = true;
                    worker.execute(new Runnable() {
                        @Override
                        public void run() {
                            final String found = Scan.decode(frame, size.width, size.height);
                            busy = false;
                            if (found != null && found.startsWith("SBM1.")) runOnUiThread(new Runnable() {
                                @Override
                                public void run() {
                                    submit(found);
                                }
                            });
                        }
                    });
                }
            });
            camera.startPreview();
            status.setText("把电脑上的二维码放进画面里");
        } catch (Exception e) {
            closeCamera();
            status.setText("相机打不开，可以改用粘贴绑定码。");
        }
    }

    private void closeCamera() {
        if (camera != null) {
            try {
                camera.setPreviewCallback(null);
                camera.stopPreview();
            } catch (RuntimeException ignored) {
            }
            camera.release();
            camera = null;
        }
        preview.setVisibility(View.GONE);
    }

    @Override
    public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
        if (preview.getVisibility() == View.VISIBLE) startPreview(surface);
    }

    @Override
    public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
    }

    @Override
    public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
        closeCamera();
        return true;
    }

    @Override
    public void onSurfaceTextureUpdated(SurfaceTexture surface) {
    }

    @Override
    protected void onPause() {
        super.onPause();
        closeCamera();
    }

    @Override
    protected void onDestroy() {
        worker.shutdownNow();
        super.onDestroy();
    }
}
