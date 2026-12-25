package app.syncbridge.mobile;

import java.util.Locale;

import app.syncbridge.mobile.core.Link;

/**
 * 连接走到哪一步、每一行该显示什么。只算不画，不碰安卓界面，所以在电脑上也能直接跑着核对。
 * 打开画面四行：手机网络、中转服务器、电脑、打开对话台；手机设置页前三行相同，第四行是往返耗时。
 */
final class Steps {
    static final int DONE = 0, DOING = 1, STUCK = 2, TODO = 3;
    static final String[] OPENING = {"手机网络", "中转服务器", "电脑", "打开对话台"};
    static final String[] SETTINGS = {"手机网络", "中转服务器", "电脑", "往返耗时"};
    /** 等过这么久就多说一句、给出按钮：让人知道不是死机 */
    static final long PATIENCE = 8000;
    /** 首页没取到，自动再取的间隔：头一次隔 3 秒，一直取不到就越隔越久（3、6、12、24 秒），到 30 秒封顶 */
    static final long RETRY = 3000, RETRY_MOST = 30_000;
    /** 用户自己点「重新检测」不等上面的间隔，但离上一次开始取至少这么久：防连点 */
    static final long TAP = 1000;
    static final String LOST = "和电脑的连接断了";

    static final class Row {
        final int mark;
        final String value, detail;

        Row(int mark, String value, String detail) {
            this.mark = mark;
            this.value = value;
            this.detail = detail;
        }

        boolean same(Row other) {
            return other != null && mark == other.mark && value.equals(other.value) && detail.equals(other.detail);
        }
    }

    private Steps() {
    }

    /**
     * 卡在（或正走到）第几行：0 手机网络，1 中转服务器，2 电脑，3 打开对话台。
     * 粗状态和细步骤对不上时信粗状态（细步骤可能还没跟上），细步骤只用来分清「没网」和「连不上中转」。
     * 「中转通了、在等电脑回应」算在电脑那一行上，不算电脑已经在线：电脑要是其实没开，
     * 中转最长要过 25 秒才告诉手机，这段时间里不能先打一个对勾。
     */
    static int at(int state, String step) {
        if (state == Link.ONLINE) return 3;
        if (state == Link.PC_OFFLINE) return 2;
        if (state == Link.ERROR) return "net".equals(step) ? 0 : 1;
        if (state != Link.CONNECTING) return 0;
        // 正在连、又不知道走到哪了：从第一行算起，不把没查过的说成通过
        return "relay".equals(step) ? 1 : "host".equals(step) || "handshake".equals(step) || "ready".equals(step) ? 2 : 0;
    }

    /** 这一步是过不去了（要人去看看），还是只是正在走。 */
    static boolean stuck(int state) {
        return state == Link.ERROR || state == Link.PC_OFFLINE;
    }

    /** 快慢档：0 好，1 慢，2 很慢。和页面用同一组数：往返 800 毫秒以内算好，3 秒以上或者 5 秒没等到回应算很慢。 */
    static int speed(long hostMs, long relayMs, long waitingMs) {
        long ms = hostMs >= 0 ? hostMs : relayMs;
        if (ms > 3000 || waitingMs > 5000) return 2;
        return ms >= 800 ? 1 : 0;
    }

    static String time(long ms) {
        if (ms < 1000) return ms + " 毫秒";
        if (ms < 10_000) return String.format(Locale.US, "%.1f 秒", ms / 1000.0);
        return ms / 1000 + " 秒";
    }

    /** 卡住时写在那一行下面的原因。通道给了就用通道的（它知道是超时还是被拒绝），没给才用笼统的。 */
    static String reason(int at, String why) {
        if (why != null && !why.isEmpty()) return why;
        return at == 0 ? "手机没有连上网络" : at == 1 ? "连不上中转服务器，正在重试…" : "电脑上的同桥没在运行，或者没打开手机端";
    }

    private static Row passed(int row, long relayMs) {
        return new Row(DONE, row == 0 ? "正常" : row == 1 ? (relayMs >= 0 ? time(relayMs) : "已连上") : "在线", "");
    }

    private static Row failed(int row, String why) {
        return new Row(STUCK, row == 0 ? "没有网络" : row == 1 ? "连不上" : "不在线", reason(row, why));
    }

    /** waitedMs：进入这一步多久了，不知道给 -1。 */
    private static Row trying(int state, int row, String why, long waitedMs) {
        if (state != Link.CONNECTING) return new Row(TODO, "", "");     // 连接没起来（或绑定失效）：没有哪一行在走
        if (row == 0) return new Row(DOING, "正在检查…", "");
        if (row == 1) return new Row(DOING, "正在连接…", "");
        // 等电脑回应：右边走秒数，下面是通道的说法（它知道电脑是确实在线、还是只是在等）
        return new Row(DOING, waitedMs < 1000 ? "正在连接…" : "已等 " + waitedMs / 1000 + " 秒", bare(why));
    }

    /** 通道的说法句尾自带「（已等 N 秒）」：界面自己走秒数（或者不会跟着刷新）的地方去掉它，免得两处对不上、或者停在一个旧数上。 */
    private static String bare(String why) {
        return why == null ? "" : why.replaceFirst("（已等[^（）]*）$", "");
    }

    /**
     * 打开画面的四行。waitedMs：进入当前这一步多久了（不知道给 -1）；pageMs：开始取页面多久了（还没开始给 -1）；
     * pageError：上一次取页面没取到的原因，没有这回事给 null；retryMs：离自动再取还有多久。
     */
    static Row[] opening(int state, String step, String why, long relayMs, long waitedMs, long pageMs, String pageError, long retryMs) {
        int at = at(state, step);
        Row[] rows = new Row[4];
        for (int i = 0; i < 4; i++) {
            if (i < at) rows[i] = passed(i, relayMs);
            else if (i > at) rows[i] = new Row(TODO, "", "");
            else if (stuck(state)) rows[i] = failed(i, why);
            else if (i < 3) rows[i] = trying(state, i, why, waitedMs);
            // 连着，但页面没取到：这一行卡住。连接本身断了的话，卡住的是前面那一行，这里灰着
            else if (pageError != null && !pageError.isEmpty()) rows[i] = new Row(STUCK, "没取到",
                    pageError + "。" + (retryMs > 0 ? (retryMs + 999) / 1000 + " 秒后自动再试" : "马上再试"));
            else rows[i] = new Row(DOING, pageMs < 0 ? "正在取页面…" : "正在取页面…（" + pageMs / 1000 + " 秒）",
                        pageMs > PATIENCE ? "网络比较慢，再等等" : "");
        }
        return rows;
    }

    /** 打开画面要不要摆出「重新检测」「手机设置」：卡住了、页面没取到，或者等得太久。 */
    static boolean help(int state, long waitedMs, long pageMs, boolean pageFailed) {
        return stuck(state) || pageFailed || (state == Link.ONLINE ? pageMs : waitedMs) > PATIENCE;
    }

    /** 连着 fails 次没取到之后，隔多久自动再取。 */
    static long retryAfter(int fails) {
        return Math.min(RETRY_MOST, RETRY << Math.min(Math.max(fails, 1) - 1, 4));
    }

    /**
     * 首页（对话台那张页面）取到没有、没取到之后什么时候再取。只记账，不碰界面。
     * 除了 seq 给取页面的线程读，别的都只在界面线程上用。时刻都是开机后的毫秒数。
     */
    static final class Home {
        /**
         * 第几次取。取页面的线程一进来就记下它，回报时对一下：不是当前这一次的回报一律不认。
         * 不然上一次卡了一分钟才失败的回报，会把后来已经取到、正显示着的页面重新盖掉。
         */
        volatile int seq;
        boolean loaded;             // 取过了（或者正在取）
        String error;               // 上一次没取到的原因；没有这回事是 null
        int fails;                  // 连着几次没取到；取到一次就清零
        long failedAt, triedAt;     // 上次没取到、上次开始取的时刻

        /**
         * 现在该不该取。连着才取；还没取过、有人要求重新载入（reload）、上次没取到，都算该取。
         * 没取到过的话要等够间隔；force 是用户点了「重新检测」：不等间隔，只防连点。
         */
        boolean due(int state, boolean reload, boolean force, long now) {
            if (state != Link.ONLINE || (loaded && !reload)) return false;
            if (fails == 0) return true;
            return force ? now - triedAt >= TAP : now - failedAt >= retryAfter(fails);
        }

        /** 开始取一次。返回这一次的序号。 */
        int begin(long now) {
            loaded = true;
            error = null;
            triedAt = now;
            return ++seq;
        }

        /** 序号是 mine 的那一次没取到。过期的（后面已经又取过）不认，返回 false。 */
        boolean failed(int mine, String why, long now) {
            if (mine != seq) return false;
            loaded = false;
            error = why;
            fails++;
            failedAt = now;
            return true;
        }

        /** 序号是 mine 的那一次取到了。过期的不认。 */
        boolean arrived(int mine) {
            if (mine != seq) return false;
            fails = 0;
            error = null;
            return true;
        }

        /** 离自动再取还有多久；没在等是 0。 */
        long left(long now) {
            return error == null ? 0 : Math.max(0, failedAt + retryAfter(fails) - now);
        }
    }

    /** 首页没取到的原因。status：电脑回的状态码；0 是请求中途断了（lost 是那时的原因），-1 是等了一分钟也没回。 */
    static String pageError(int status, String lost) {
        if (status == 0) return lost;
        if (status < 0) return "等了一分钟，电脑还没把页面发过来";
        return "电脑上的同桥没把页面发过来（" + status + "）";
    }

    /** 手机设置页「连接情况」的四行。 */
    static Row[] settings(int state, String step, String why, long relayMs, long hostMs, long waitingMs) {
        int at = at(state, step);
        Row[] rows = new Row[4];
        for (int i = 0; i < 3; i++) {
            if (i < at) rows[i] = passed(i, relayMs);
            else if (i > at) rows[i] = new Row(TODO, "", "");
            else if (stuck(state)) rows[i] = failed(i, why);
            else rows[i] = trying(state, i, why, -1);
        }
        if (state != Link.ONLINE) rows[3] = new Row(TODO, "", "");
        else if (waitingMs > 5000) rows[3] = new Row(STUCK, "很慢", "电脑已经 " + waitingMs / 1000 + " 秒没有回应");
        else if (hostMs < 0) rows[3] = new Row(DOING, "正在量…", "");
        else {
            int speed = speed(hostMs, relayMs, waitingMs);
            rows[3] = new Row(DONE, time(hostMs) + (speed == 0 ? "" : speed == 1 ? "（偏慢）" : "（很慢）"), "");
        }
        return rows;
    }

    /**
     * 页面已经显示出来以后，底部那条横幅写什么。null = 不显示。
     * 断了：原因 + 第二行的入口；连着但很慢：只有细细的一行，恢复了就没了。
     */
    static String banner(int state, String step, String why, long hostMs, long relayMs, long waitingMs) {
        if (state == Link.REVOKED) return null;
        if (state == Link.ONLINE) {
            if (speed(hostMs, relayMs, waitingMs) < 2) return null;
            if (waitingMs > 5000) return "网络很慢，电脑已经 " + waitingMs / 1000 + " 秒没有回应";
            return "网络很慢，往返 " + time(hostMs >= 0 ? hostMs : relayMs);
        }
        String text = stuck(state) ? reason(at(state, step), why) : why == null || why.isEmpty() ? "正在连接电脑…" : why;
        return text + "\n点这里打开手机设置";
    }

    /** 同上，但页面说了它自己会提示连接情况（新版页面）时不再叠一条：一件事不说两遍。旧版页面不会说，横幅照旧。 */
    static String banner(boolean pageTells, int state, String step, String why, long hostMs, long relayMs, long waitingMs) {
        return pageTells ? null : banner(state, step, why, hostMs, relayMs, waitingMs);
    }

    /** 绑定页连不上时写什么。通道给了原因就说具体的，没给保留原来那句；不用改字的状态返回 null。 */
    static String pairing(int state, String why) {
        boolean known = why != null && !why.isEmpty();
        if (state == Link.PC_OFFLINE) return (known ? why : "电脑上的同桥没在运行，或者没打开手机端") + "。打开后会自动连上…";
        if (state == Link.ERROR) return known ? why + "。正在重试…" : "连不上服务器，请检查手机的网络。正在重试…";
        if (state == Link.CONNECTING) return known ? bare(why) + "…" : "正在连接电脑…";
        return null;
    }

    /** 请求失败时告诉页面的那句话：断在哪一段就说哪一段；本来连着的（只是慢）就说连接断了。 */
    static String failure(int state, String why) {
        return state == Link.ONLINE || why == null || why.isEmpty() ? LOST : why;
    }
}
