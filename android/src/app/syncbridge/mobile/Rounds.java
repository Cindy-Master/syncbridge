package app.syncbridge.mobile;

import app.syncbridge.mobile.core.Link;

/**
 * 连接是一条条换的（解绑重绑、停了再起）。上一条收尾时晚到的回报不能算到新这一条头上——
 * 尤其是「绑定失效」：旧连接停下时还在路上的一次请求被中转拒了，会让刚绑好的新连接被当成失效。
 * 每起一条、每停一条都翻一页；一条连接的回报带着自己那一页的页码，页码过期的不往下传。
 * 「看页码」和「往下传」是一气呵成的，中间翻不了页。不碰安卓，电脑上能直接核对。
 */
final class Rounds {
    private int now;

    /** 翻一页，返回新页码。 */
    synchronized int next() {
        return ++now;
    }

    /** 翻一页，并在翻页的同一刻做这件事（比如把状态记成「没在连」）。做的事要短，里面不能再去拿别的锁。 */
    synchronized int next(Runnable with) {
        now++;
        with.run();
        return now;
    }

    synchronized boolean current(int mine) {
        return mine == now;
    }

    /**
     * 给页码是 mine 的那条连接的回报把门：状态和连接情况过期了就丢。inner 里这两样要短，不能再去拿别的锁。
     * 通知和换密钥原样往下传，和以前一样（那是电脑确实发来的东西，不是这条连接自己的状态）。
     */
    Link.Listener guard(final int mine, final Link.Listener inner) {
        return new Link.Listener() {
            @Override
            public void state(int state) {
                synchronized (Rounds.this) {
                    if (mine == now) inner.state(state);
                }
            }

            @Override
            public void health(Link.Health health) {
                synchronized (Rounds.this) {
                    if (mine == now) inner.health(health);
                }
            }

            @Override
            public void note(String thread, String title, String text) {
                inner.note(thread, title, text);
            }

            @Override
            public void rekey(byte[] psk) {
                inner.rekey(psk);
            }
        };
    }
}
