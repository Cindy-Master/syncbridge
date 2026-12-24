package app.syncbridge.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

import app.syncbridge.mobile.core.Proto;

/** 绑定信息和开关。连电脑的密钥用系统密钥库里一把导不出来的钥匙加密后才落盘，备份和别的应用都拿不走。 */
final class Store {
    private static final String ALIAS = "sb-psk";

    private Store() {
    }

    private static SharedPreferences prefs(Context c) {
        return c.getApplicationContext().getSharedPreferences("sb", Context.MODE_PRIVATE);
    }

    private static SecretKey key() throws Exception {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        KeyStore.Entry entry = store.getEntry(ALIAS, null);
        if (entry instanceof KeyStore.SecretKeyEntry) return ((KeyStore.SecretKeyEntry) entry).getSecretKey();
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build());
        return generator.generateKey();
    }

    private static String seal(byte[] psk) {
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.ENCRYPT_MODE, key());
            byte[] iv = cipher.getIV(), body = cipher.doFinal(psk);
            byte[] out = new byte[iv.length + body.length];
            System.arraycopy(iv, 0, out, 0, iv.length);
            System.arraycopy(body, 0, out, iv.length, body.length);
            return Base64.encodeToString(out, Base64.NO_WRAP);
        } catch (Exception e) {
            throw new IllegalStateException("系统密钥库不可用", e);
        }
    }

    static Proto.Pairing load(Context c) {
        SharedPreferences p = prefs(c);
        String url = p.getString("url", null), sealed = p.getString("psk", null);
        if (url == null || sealed == null) return null;
        try {
            byte[] raw = Base64.decode(sealed, Base64.NO_WRAP);
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, raw, 0, 12));
            return new Proto.Pairing(url, p.getString("room", ""), p.getString("dev", ""), cipher.doFinal(raw, 12, raw.length - 12));
        } catch (Exception e) {
            return null;        // 钥匙没了（比如恢复了别的手机的数据）：当作没绑定
        }
    }

    static void save(Context c, Proto.Pairing pairing) {
        prefs(c).edit().putString("url", pairing.url).putString("room", pairing.room).putString("dev", pairing.dev)
                .putString("psk", seal(pairing.psk)).commit();
    }

    /** 电脑换发的新密钥。先同步写进磁盘再返回。 */
    static void savePsk(Context c, byte[] psk) {
        prefs(c).edit().putString("psk", seal(psk)).commit();
    }

    static void clear(Context c) {
        prefs(c).edit().remove("url").remove("room").remove("dev").remove("psk").commit();
        try {
            KeyStore store = KeyStore.getInstance("AndroidKeyStore");
            store.load(null);
            store.deleteEntry(ALIAS);
        } catch (Exception ignored) {
        }
    }

    static String server(Context c) {
        String url = prefs(c).getString("url", "");
        return url.replaceFirst("^https?://", "").replaceFirst("/.*$", "");
    }

    static boolean flag(Context c, String name, boolean fallback) {
        return prefs(c).getBoolean(name, fallback);
    }

    static void set(Context c, String name, boolean value) {
        prefs(c).edit().putBoolean(name, value).apply();
    }

    static long number(Context c, String name) {
        return prefs(c).getLong(name, 0);
    }

    static void setNumber(Context c, String name, long value) {
        prefs(c).edit().putLong(name, value).apply();
    }
}
