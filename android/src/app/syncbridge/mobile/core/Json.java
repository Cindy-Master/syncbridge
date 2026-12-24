package app.syncbridge.mobile.core;

import java.util.LinkedHashMap;
import java.util.Map;

/** 只认一层的 JSON 对象：值是字符串、数字、真假或空。通道里的消息头和绑定码都是这种，够用，也不用带第三方库。 */
public final class Json {
    private final String s;
    private int at;

    private Json(String s) {
        this.s = s;
    }

    public static Map<String, Object> parse(String text) {
        Json j = new Json(text);
        Map<String, Object> out = new LinkedHashMap<>();
        j.skip();
        j.expect('{');
        j.skip();
        if (j.peek() == '}') {
            j.at++;
        } else {
            while (true) {
                j.skip();
                String key = j.string();
                j.skip();
                j.expect(':');
                j.skip();
                out.put(key, j.value());
                j.skip();
                char c = j.next();
                if (c == '}') break;
                if (c != ',') throw new IllegalArgumentException("JSON 不对");
            }
        }
        j.skip();
        if (j.at != text.length()) throw new IllegalArgumentException("JSON 后面还有东西");
        return out;
    }

    private char peek() {
        if (at >= s.length()) throw new IllegalArgumentException("JSON 不完整");
        return s.charAt(at);
    }

    private char next() {
        char c = peek();
        at++;
        return c;
    }

    private void expect(char c) {
        if (next() != c) throw new IllegalArgumentException("JSON 不对");
    }

    private void skip() {
        while (at < s.length() && " \t\r\n".indexOf(s.charAt(at)) >= 0) at++;
    }

    private Object value() {
        char c = peek();
        if (c == '"') return string();
        if (s.startsWith("true", at)) {
            at += 4;
            return Boolean.TRUE;
        }
        if (s.startsWith("false", at)) {
            at += 5;
            return Boolean.FALSE;
        }
        if (s.startsWith("null", at)) {
            at += 4;
            return null;
        }
        int start = at;
        while (at < s.length() && "+-0123456789.eE".indexOf(s.charAt(at)) >= 0) at++;
        if (start == at) throw new IllegalArgumentException("不支持嵌套的 JSON");
        String number = s.substring(start, at);
        if (number.matches("-?\\d{1,18}")) return Long.parseLong(number);
        return Double.parseDouble(number);
    }

    private String string() {
        expect('"');
        StringBuilder out = new StringBuilder();
        while (true) {
            char c = next();
            if (c == '"') return out.toString();
            if (c != '\\') {
                out.append(c);
                continue;
            }
            c = next();
            switch (c) {
                case 'n': out.append('\n'); break;
                case 't': out.append('\t'); break;
                case 'r': out.append('\r'); break;
                case 'b': out.append('\b'); break;
                case 'f': out.append('\f'); break;
                case 'u':
                    if (at + 4 > s.length()) throw new IllegalArgumentException("JSON 不完整");
                    out.append((char) Integer.parseInt(s.substring(at, at + 4), 16));
                    at += 4;
                    break;
                default: out.append(c);
            }
        }
    }

    public static String quote(String text) {
        StringBuilder out = new StringBuilder(text.length() + 2).append('"');
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '"' || c == '\\') out.append('\\').append(c);
            else if (c == '\n') out.append("\\n");
            else if (c == '\r') out.append("\\r");
            else if (c == '\t') out.append("\\t");
            else if (c < 0x20 || c == 0x2028 || c == 0x2029 || c == '<') out.append(String.format("\\u%04x", (int) c));
            else out.append(c);
        }
        return out.append('"').toString();
    }

    public static String write(Map<String, Object> map) {
        StringBuilder out = new StringBuilder("{");
        for (Map.Entry<String, Object> e : map.entrySet()) {
            if (out.length() > 1) out.append(',');
            out.append(quote(e.getKey())).append(':');
            Object v = e.getValue();
            out.append(v instanceof String ? quote((String) v) : String.valueOf(v));
        }
        return out.append('}').toString();
    }

    /** 方便写：obj("t", "req", "i", 3) */
    public static Map<String, Object> obj(Object... pairs) {
        Map<String, Object> out = new LinkedHashMap<>();
        for (int i = 0; i < pairs.length; i += 2) out.put((String) pairs[i], pairs[i + 1]);
        return out;
    }
}
