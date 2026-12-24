package app.syncbridge.mobile;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.KeyguardManager;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.CompoundButton;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

import app.syncbridge.mobile.core.Link;

/** 这台手机自己的设置：连接情况、通知、打开时验证、解除绑定。 */
public class SettingsActivity extends Activity implements Hub.Watcher {
    private Checklist steps;
    private boolean started;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        final int pad = Math.round(22 * getResources().getDisplayMetrics().density);
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(pad, pad * 2, pad, pad);
        box.addView(text("手机设置", 24, pad));
        box.addView(text("经 " + Store.server(this) + " 连到电脑。服务器只转交密文，看不到内容。", 14, pad));

        // 连接情况：一段一段列出来，哪一段不通、往返多慢，不用打开对话台也看得到
        box.addView(text("连接情况", 16, pad));
        boolean night = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        steps = new Checklist(this, Steps.SETTINGS, night);
        box.addView(steps, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        Button probe = button("重新检测");
        probe.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Link link = Hub.link();
                if (link != null) link.probe();
                else Hub.start(SettingsActivity.this);
                render(Hub.now());
            }
        });
        box.addView(probe);

        Switch notify = toggle("对话等确认、做完时通知我", Store.flag(this, "notify", true), pad);
        notify.setOnCheckedChangeListener(new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton view, boolean on) {
                Store.set(SettingsActivity.this, "notify", on);
                Hub.syncService(SettingsActivity.this);
                if (on && Build.VERSION.SDK_INT >= 33
                        && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
                    requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
            }
        });
        box.addView(notify);
        box.addView(text("打开后，同桥在后台和电脑保持连接，通知栏里会一直有一条「保持连接」。"
                + "手机长时间不动时系统可能推迟通知，可以把同桥设成不受省电限制。", 13, pad));
        Button battery = button("省电设置");
        battery.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                try {
                    startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
                } catch (RuntimeException ignored) {
                }
            }
        });
        box.addView(battery);

        boolean secure = getSystemService(KeyguardManager.class).isDeviceSecure();
        Switch lock = toggle("打开同桥时验证指纹或锁屏密码", secure && Store.flag(this, "lock", true), pad);
        lock.setEnabled(secure);
        lock.setOnCheckedChangeListener(new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton view, boolean on) {
                Store.set(SettingsActivity.this, "lock", on);
            }
        });
        box.addView(lock);
        box.addView(text(secure ? "这台手机能操作你的电脑，包括终端。建议开着：离开一分钟以上再回来要重新验证。"
                : "这台手机没有设置锁屏密码，没法验证。任何拿到手机的人都能操作你的电脑，建议先给手机设锁屏。", 13, pad));

        Button reload = button("重新载入页面");
        reload.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                MainActivity.reload = true;
                finish();
            }
        });
        box.addView(reload);

        Button unpair = button("解除绑定");
        unpair.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                new AlertDialog.Builder(SettingsActivity.this).setTitle("解除绑定？")
                        .setMessage("这台手机上的密钥会被删除，之后要重新扫码才能用。电脑上的「设置 → 手机」里也请把这台手机删掉。")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("解除", new DialogInterface.OnClickListener() {
                            @Override
                            public void onClick(DialogInterface d, int w) {
                                Hub.stop();
                                Store.clear(SettingsActivity.this);
                                Hub.syncService(SettingsActivity.this);
                                startActivity(new Intent(SettingsActivity.this, MainActivity.class)
                                        .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TASK | Intent.FLAG_ACTIVITY_NEW_TASK));
                                finish();
                            }
                        }).show();
            }
        });
        box.addView(unpair);
        Button update = button("检查更新");
        update.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Updater.check(SettingsActivity.this, true);
            }
        });
        box.addView(update);
        box.addView(text("版本 " + BuildFlags.VERSION + "。新版本放在电脑上的同桥里，连上电脑时会问你要不要更新。", 12, pad));
        ScrollView scroll = new ScrollView(this);
        scroll.addView(box);
        setContentView(scroll);
    }

    private TextView text(String value, int size, int pad) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setPadding(0, pad / 3, 0, pad / 2);
        return view;
    }

    private Switch toggle(String label, boolean on, int pad) {
        Switch view = new Switch(this);
        view.setText(label);
        view.setTextSize(16);
        view.setChecked(on);
        view.setPadding(0, pad / 2, 0, 0);
        view.setLayoutParams(new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return view;
    }

    @Override
    protected void onResume() {
        super.onResume();
        Updater.resume(this);      // 从「允许安装应用」的设置回来，接着装
    }

    // ---------- 连接情况：这一页开着就跟着刷新 ----------
    @Override
    protected void onStart() {
        super.onStart();
        Hub.peek(this);
        Hub.start(this);        // 没开通知时对话台一退到后面连接就停了：这一页要看连接情况，先接着连
        started = true;
        steps.removeCallbacks(tick);
        steps.post(tick);
    }

    @Override
    protected void onStop() {
        super.onStop();
        started = false;
        steps.removeCallbacks(tick);
        Hub.peek(null);
        // 回对话台时它已经先回到前面了，连接留着；是整个应用退到后台、又没开通知，才关
        if (!Hub.visible() && !Store.flag(this, "notify", true)) Hub.stop();
    }

    @Override
    public void state(int state) {
        render(Hub.health);
    }

    @Override
    public void health(Link.Health health) {
        render(Hub.health);     // 不用传进来的那份：它排着队到界面线程，可能已经不是最新的
    }

    private void render(Link.Health h) {
        int state = Hub.state;
        if (h != null && h.state != state) h = null;        // 细情况还没跟上粗状态：先只按粗状态说
        steps.show(h == null ? Steps.settings(state, "", "", -1, -1, 0)
                : Steps.settings(state, h.step, h.why, h.relayMs, h.hostMs, h.waitingMs));
    }

    /** 等回应等了多久这类数一直在变，通道不一定每次都报：开着时每秒问一次。 */
    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            if (!started) return;
            render(Hub.now());
            steps.postDelayed(this, 1000);
        }
    };

    private Button button(String label) {
        Button view = new Button(this);
        view.setText(label);
        view.setLayoutParams(new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return view;
    }
}
