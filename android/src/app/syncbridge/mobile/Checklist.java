package app.syncbridge.mobile;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.LinearLayout;
import android.widget.TextView;

/** 连接的分步清单：一行 = 记号 + 名字 + 右边的数，卡住时下面多一行原因。打开画面和手机设置页共用。 */
final class Checklist extends LinearLayout {
    private final Mark[] marks;
    private final TextView[] names, values, details;
    private final int fore, grey, dim, good, bad;
    private Steps.Row[] shown;

    Checklist(Context c, String[] labels, boolean night) {
        super(c);
        setOrientation(VERTICAL);
        fore = night ? Color.rgb(232, 232, 236) : Color.rgb(24, 24, 27);
        grey = night ? Color.rgb(160, 160, 170) : Color.rgb(110, 110, 120);
        dim = night ? Color.rgb(96, 96, 106) : Color.rgb(176, 176, 186);
        good = night ? Color.rgb(74, 201, 126) : Color.rgb(22, 140, 70);
        bad = night ? Color.rgb(240, 150, 80) : Color.rgb(196, 84, 20);
        int n = labels.length;
        marks = new Mark[n];
        names = new TextView[n];
        values = new TextView[n];
        details = new TextView[n];
        for (int i = 0; i < n; i++) {
            LinearLayout row = new LinearLayout(c);
            row.setOrientation(HORIZONTAL);
            row.setGravity(Gravity.CENTER_VERTICAL);
            row.setPadding(0, px(7), 0, px(7));
            marks[i] = new Mark(c);
            LayoutParams mark = new LayoutParams(px(18), px(18));
            mark.setMarginEnd(px(12));
            row.addView(marks[i], mark);
            names[i] = text(c, labels[i], 16);
            row.addView(names[i], new LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1));
            values[i] = text(c, "", 14);
            values[i].setGravity(Gravity.END);
            row.addView(values[i], new LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
            addView(row, new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
            details[i] = text(c, "", 13);
            details[i].setPadding(px(30), 0, 0, px(6));
            details[i].setVisibility(GONE);
            addView(details[i], new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        }
        Steps.Row idle = new Steps.Row(Steps.TODO, "", "");
        Steps.Row[] first = new Steps.Row[n];
        for (int i = 0; i < n; i++) first[i] = idle;
        show(first);
    }

    private int px(int dp) {
        return Math.round(dp * getResources().getDisplayMetrics().density);
    }

    private static TextView text(Context c, String value, int size) {
        TextView view = new TextView(c);
        view.setText(value);
        view.setTextSize(size);
        return view;
    }

    /** 每秒都会被叫到：没变的行不重设，免得闪。 */
    void show(Steps.Row[] rows) {
        for (int i = 0; i < marks.length; i++) {
            Steps.Row row = rows[i];
            if (shown != null && row.same(shown[i])) continue;
            int tint = row.mark == Steps.DONE ? good : row.mark == Steps.STUCK ? bad : row.mark == Steps.TODO ? dim : fore;
            marks[i].set(row.mark, tint);
            marks[i].setContentDescription(row.mark == Steps.DONE ? "通了" : row.mark == Steps.STUCK ? "卡住了"
                    : row.mark == Steps.DOING ? "正在进行" : "还没轮到");
            names[i].setTextColor(row.mark == Steps.TODO ? dim : fore);
            values[i].setText(row.value);
            values[i].setTextColor(row.mark == Steps.STUCK ? bad : grey);
            details[i].setText(row.detail);
            details[i].setTextColor(row.mark == Steps.STUCK ? bad : grey);
            details[i].setVisibility(row.detail.isEmpty() ? GONE : VISIBLE);
        }
        shown = rows;
    }

    /** 记号自己画，不靠字体里有没有对勾和叉：通过是对勾，卡住是叉，正在进行是转着的弧，没轮到是小圈。 */
    private static final class Mark extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path path = new Path();
        private final RectF box = new RectF();
        private int mark = Steps.TODO;

        Mark(Context c) {
            super(c);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeCap(Paint.Cap.ROUND);
            paint.setStrokeJoin(Paint.Join.ROUND);
        }

        void set(int mark, int color) {
            this.mark = mark;
            paint.setColor(color);
            invalidate();
        }

        @Override
        protected void onDraw(Canvas canvas) {
            float w = getWidth(), h = getHeight();
            paint.setStrokeWidth(w / 9f);
            if (mark == Steps.DONE) {
                path.rewind();
                path.moveTo(w * .18f, h * .54f);
                path.lineTo(w * .42f, h * .76f);
                path.lineTo(w * .84f, h * .26f);
                canvas.drawPath(path, paint);
            } else if (mark == Steps.STUCK) {
                canvas.drawLine(w * .24f, h * .24f, w * .76f, h * .76f, paint);
                canvas.drawLine(w * .76f, h * .24f, w * .24f, h * .76f, paint);
            } else if (mark == Steps.DOING) {
                box.set(w * .14f, h * .14f, w * .86f, h * .86f);
                canvas.drawArc(box, SystemClock.uptimeMillis() % 1000 * .36f, 270, false, paint);
                postInvalidateOnAnimation();        // 只有画在屏幕上时才会接着转
            } else {
                canvas.drawCircle(w / 2, h / 2, w * .2f, paint);
            }
        }
    }
}
