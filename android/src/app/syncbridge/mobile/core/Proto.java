package app.syncbridge.mobile.core;

import java.io.ByteArrayOutputStream;
import java.math.BigInteger;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.interfaces.ECPublicKey;
import java.security.spec.ECGenParameterSpec;
import java.security.spec.ECPoint;
import java.security.spec.ECPublicKeySpec;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.zip.DataFormatException;
import java.util.zip.Deflater;
import java.util.zip.Inflater;

import javax.crypto.Cipher;
import javax.crypto.KeyAgreement;
import javax.crypto.Mac;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * 手机和电脑之间的端到端加密，和电脑端的 sb/mobile.py 一一对应：
 * 每台手机一把 256 位密钥；每次连接用临时密钥（P-256）和它一起算出会话密钥，双方都要证明自己有这把密钥；
 * 正文 AES-256-GCM，编号只增不减。中转服务器只看得到密文。
 */
public final class Proto {
    public static final int HELLO = 1, WELCOME = 2, DATA = 3, RESET = 4;
    static final int CHUNK = 200_000;
    static final int MESSAGE_LIMIT = 48 * 1024 * 1024;
    private static final SecureRandom RANDOM = new SecureRandom();

    private Proto() {
    }

    // ---------- 小工具 ----------
    public static String hex(byte[] data) {
        StringBuilder out = new StringBuilder(data.length * 2);
        for (byte b : data) out.append(Character.forDigit((b >> 4) & 15, 16)).append(Character.forDigit(b & 15, 16));
        return out.toString();
    }

    public static byte[] unhex(String text) {
        if (text.length() % 2 != 0 || !text.matches("[0-9a-f]*")) throw new IllegalArgumentException("不是十六进制");
        byte[] out = new byte[text.length() / 2];
        for (int i = 0; i < out.length; i++) out[i] = (byte) Integer.parseInt(text.substring(2 * i, 2 * i + 2), 16);
        return out;
    }

    static byte[] cat(byte[]... parts) {
        int size = 0;
        for (byte[] p : parts) size += p.length;
        byte[] out = new byte[size];
        int at = 0;
        for (byte[] p : parts) {
            System.arraycopy(p, 0, out, at, p.length);
            at += p.length;
        }
        return out;
    }

    static byte[] hmac(byte[] key, byte[]... parts) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            for (byte[] p : parts) mac.update(p);
            return mac.doFinal();
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    static byte[] hkdf(byte[] key, String info, byte[] salt) {
        byte[] prk = hmac(salt == null || salt.length == 0 ? new byte[32] : salt, key);
        return hmac(prk, info.getBytes(StandardCharsets.US_ASCII), new byte[]{1});
    }

    /** 给中转看的口令：由密钥派生，中转拿到它也推不回密钥。 */
    public static String accessToken(byte[] psk) {
        return hex(hkdf(psk, "sbm1 relay", null));
    }

    private static byte[] mac(byte[] psk, String label, byte[]... parts) {
        byte[][] all = new byte[parts.length + 1][];
        all[0] = label.getBytes(StandardCharsets.US_ASCII);
        System.arraycopy(parts, 0, all, 1, parts.length);
        return hmac(hkdf(psk, "sbm1 auth", null), all);
    }

    /** 几帧拼成一次上传的内容：每帧前面是四字节长度。 */
    public static byte[] pack(List<byte[]> frames) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (byte[] f : frames) {
            out.write(ByteBuffer.allocate(4).putInt(f.length).array(), 0, 4);
            out.write(f, 0, f.length);
        }
        return out.toByteArray();
    }

    // ---------- 绑定码 ----------
    public static final class Pairing {
        public final String url, room, dev;
        public final byte[] psk;

        public Pairing(String url, String room, String dev, byte[] psk) {
            this.url = url;
            this.room = room;
            this.dev = dev;
            this.psk = psk;
        }

        public byte[] ids() {
            return unhex(room + dev);
        }
    }

    /** 解析二维码或粘贴的绑定码。allowLocal 只在测试版里为真：允许 http://127.0.0.1。 */
    public static Pairing parsePairing(String code, boolean allowLocal) {
        code = code == null ? "" : code.trim();
        if (!code.startsWith("SBM1.")) throw new IllegalArgumentException("这不是同桥的绑定码");
        Map<String, Object> info;
        try {
            info = Json.parse(new String(Base64.getUrlDecoder().decode(code.substring(5)), StandardCharsets.UTF_8));
        } catch (RuntimeException e) {
            throw new IllegalArgumentException("绑定码不完整，请重新扫码或复制");
        }
        Object u = info.get("u"), r = info.get("r"), d = info.get("d"), k = info.get("k");
        if (!(u instanceof String && r instanceof String && d instanceof String && k instanceof String)
                || !((String) r).matches("[0-9a-f]{32}") || !((String) d).matches("[0-9a-f]{32}")
                || !((String) k).matches("[0-9a-f]{64}"))
            throw new IllegalArgumentException("绑定码不完整，请重新扫码或复制");
        String url = (String) u;
        boolean local = allowLocal && url.matches("http://127\\.0\\.0\\.1(:\\d+)?(/[\\x21-\\x7e]*)?");
        if (!local && !url.matches("https://[A-Za-z0-9.-]+(:\\d+)?(/[\\x21-\\x7e]*)?"))
            throw new IllegalArgumentException("绑定码里的服务器地址不是 https，不安全，已拒绝");
        return new Pairing(url, (String) r, (String) d, unhex((String) k));
    }

    // ---------- 握手 ----------
    public static final class Hello {
        public final byte[] first;
        private final byte[] psk, ids;
        private final KeyPair key;

        Hello(byte[] psk, byte[] ids) throws GeneralSecurityException {
            this.psk = psk;
            this.ids = ids;
            KeyPairGenerator generator = KeyPairGenerator.getInstance("EC");
            generator.initialize(new ECGenParameterSpec("secp256r1"), RANDOM);
            key = generator.generateKeyPair();
            byte[] nonce = new byte[32];
            RANDOM.nextBytes(nonce);
            byte[] body = cat(new byte[]{HELLO}, nonce, point((ECPublicKey) key.getPublic()));
            first = cat(body, mac(psk, "hello", ids, body));
        }

        /** 收到电脑的回应。对方没有密钥、回应不是给这次握手的，都抛异常。 */
        public Session finish(byte[] frame) throws GeneralSecurityException {
            if (frame.length != 1 + 32 + 32 + 65 + 8 + 32) throw new GeneralSecurityException("回应长度不对");
            byte[] body = Arrays.copyOf(frame, frame.length - 32);
            byte[] tag = Arrays.copyOfRange(frame, frame.length - 32, frame.length);
            if (!Arrays.equals(Arrays.copyOfRange(body, 1, 33), Arrays.copyOfRange(first, 1, 33))
                    || !MessageDigest.isEqual(tag, mac(psk, "welcome", ids, first, body)))
                throw new GeneralSecurityException("对方没有证明自己有密钥");
            byte[] theirs = Arrays.copyOfRange(body, 65, 130);
            ECPublicKey mine = (ECPublicKey) key.getPublic();
            ECPoint p = new ECPoint(new BigInteger(1, Arrays.copyOfRange(theirs, 1, 33)),
                    new BigInteger(1, Arrays.copyOfRange(theirs, 33, 65)));
            if (theirs[0] != 4) throw new GeneralSecurityException("公钥格式不对");
            KeyAgreement agreement = KeyAgreement.getInstance("ECDH");
            agreement.init(key.getPrivate());
            agreement.doPhase(KeyFactory.getInstance("EC").generatePublic(new ECPublicKeySpec(p, mine.getParams())), true);
            byte[] shared = agreement.generateSecret();
            byte[] salt = MessageDigest.getInstance("SHA-256").digest(cat(first, frame));
            byte[] secret = cat(shared, psk);
            return new Session(Arrays.copyOfRange(body, 130, 138),
                    hkdf(secret, "sbm1 phone-to-pc", salt), hkdf(secret, "sbm1 pc-to-phone", salt));
        }

        private static byte[] point(ECPublicKey key) {
            byte[] out = new byte[65];
            out[0] = 4;
            put(key.getW().getAffineX(), out, 1);
            put(key.getW().getAffineY(), out, 33);
            return out;
        }

        private static void put(BigInteger n, byte[] out, int at) {
            byte[] raw = n.toByteArray();
            int copy = Math.min(32, raw.length);
            System.arraycopy(raw, raw.length - copy, out, at + 32 - copy, copy);
        }
    }

    public static Hello hello(byte[] psk, byte[] ids) throws GeneralSecurityException {
        return new Hello(psk, ids);
    }

    // ---------- 会话 ----------
    public static final class Message {
        public final Map<String, Object> head;
        public final byte[] body;

        Message(Map<String, Object> head, byte[] body) {
            this.head = head;
            this.body = body;
        }

        public String text(String key) {
            Object v = head.get(key);
            return v instanceof String ? (String) v : "";
        }

        public long number(String key) {
            Object v = head.get(key);
            return v instanceof Long ? (Long) v : -1;
        }
    }

    public static final class Session {
        public final byte[] sid;
        private final SecretKeySpec out, in;
        private long sent, received;
        private final Map<Integer, ByteArrayOutputStream> parts = new HashMap<>();
        private long size;

        Session(byte[] sid, byte[] sendKey, byte[] recvKey) {
            this.sid = sid;
            out = new SecretKeySpec(sendKey, "AES");
            in = new SecretKeySpec(recvKey, "AES");
        }

        public boolean owns(byte[] frame) {
            return frame.length >= 9 && Arrays.equals(sid, Arrays.copyOfRange(frame, 1, 9));
        }

        private static byte[] crypt(int mode, SecretKeySpec key, byte[] counter, byte[] data, int from, byte[] head)
                throws GeneralSecurityException {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(mode, key, new GCMParameterSpec(128, cat(new byte[4], counter)));
            cipher.updateAAD(head);
            return cipher.doFinal(data, from, data.length - from);
        }

        /** 只能由一个线程按发送顺序调用。 */
        public synchronized byte[] seal(byte[] plain) throws GeneralSecurityException {
            byte[] counter = ByteBuffer.allocate(8).putLong(++sent).array();
            byte[] head = cat(new byte[]{DATA}, sid, counter);
            return cat(head, crypt(Cipher.ENCRYPT_MODE, out, counter, plain, 0, head));
        }

        /** 重复的帧返回 null；缺了、被改过就抛异常，这条通道不能再用。 */
        public byte[] open(byte[] frame) throws GeneralSecurityException {
            if (frame.length < 33) throw new GeneralSecurityException("帧太短");
            byte[] counter = Arrays.copyOfRange(frame, 9, 17);
            long number = ByteBuffer.wrap(counter).getLong();
            if (number <= received) return null;
            if (number != received + 1) throw new GeneralSecurityException("中间少了数据");
            byte[] plain = crypt(Cipher.DECRYPT_MODE, in, counter, frame, 17, Arrays.copyOf(frame, 17));
            received = number;
            return plain;
        }

        /** 一条消息切成若干片，每片之后各自加密成一帧。 */
        public static List<byte[]> split(int number, Map<String, Object> head, byte[] body) {
            if (body.length > 1024) {
                Deflater deflater = new Deflater(6);
                deflater.setInput(body);
                deflater.finish();
                ByteArrayOutputStream small = new ByteArrayOutputStream(body.length / 2);
                byte[] buffer = new byte[65536];
                while (!deflater.finished()) small.write(buffer, 0, deflater.deflate(buffer));
                deflater.end();
                if (small.size() < body.length) {
                    head.put("z", (long) body.length);
                    body = small.toByteArray();
                }
            }
            byte[] raw = cat(Json.write(head).getBytes(StandardCharsets.UTF_8), new byte[]{'\n'}, body);
            List<byte[]> pieces = new ArrayList<>();
            for (int at = 0; at < raw.length || pieces.isEmpty(); at += CHUNK) {
                int end = Math.min(raw.length, at + CHUNK);
                ByteBuffer piece = ByteBuffer.allocate(5 + end - at);
                piece.put((byte) (end == raw.length ? 1 : 0)).putInt(number).put(raw, at, end - at);
                pieces.add(piece.array());
            }
            return pieces;
        }

        /** 拼回一条消息：没收齐返回 null。 */
        public Message join(byte[] plain) throws GeneralSecurityException {
            if (plain.length < 5) throw new GeneralSecurityException("消息片太短");
            int number = ByteBuffer.wrap(plain, 1, 4).getInt();
            ByteArrayOutputStream buffer = parts.get(number);
            if (buffer == null) parts.put(number, buffer = new ByteArrayOutputStream());
            buffer.write(plain, 5, plain.length - 5);
            size += plain.length;
            if (size > MESSAGE_LIMIT) throw new GeneralSecurityException("消息太大");
            if (plain[0] == 0) return null;
            byte[] raw = parts.remove(number).toByteArray();
            size = 0;
            for (ByteArrayOutputStream rest : parts.values()) size += rest.size();
            int cut = 0;
            while (cut < raw.length && raw[cut] != '\n') cut++;
            if (cut == raw.length) throw new GeneralSecurityException("消息没有头");
            Map<String, Object> head;
            try {
                head = Json.parse(new String(raw, 0, cut, StandardCharsets.UTF_8));
            } catch (RuntimeException e) {
                throw new GeneralSecurityException("消息头不对");
            }
            byte[] body = Arrays.copyOfRange(raw, cut + 1, raw.length);
            Object z = head.get("z");
            if (z != null) {
                if (!(z instanceof Long) || (Long) z < 0 || (Long) z > MESSAGE_LIMIT) throw new GeneralSecurityException("消息太大");
                byte[] full = new byte[(int) (long) (Long) z];
                Inflater inflater = new Inflater();
                inflater.setInput(body);
                try {
                    int got = 0;
                    while (got < full.length) {
                        int n = inflater.inflate(full, got, full.length - got);
                        if (n == 0 && (inflater.finished() || inflater.needsInput())) break;
                        got += n;
                    }
                    if (got != full.length || !inflater.finished()) throw new GeneralSecurityException("消息解不开");
                } catch (DataFormatException e) {
                    throw new GeneralSecurityException("消息解不开");
                } finally {
                    inflater.end();
                }
                body = full;
            }
            return new Message(head, body);
        }
    }
}
