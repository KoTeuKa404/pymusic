package org.koteuka404.pymusic;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.drawable.ColorDrawable;
import android.widget.SeekBar;
import java.util.Arrays;

/** Native touch/keyboard/accessibility semantics, with a segmented chapter track. */
public final class ChapterSeekBar extends SeekBar {
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private int[] starts = new int[0];

    public ChapterSeekBar(Context context) {
        super(context);
        setProgressDrawable(new ColorDrawable(0x00000000));
    }

    public void setChapterStarts(String csv) {
        String[] fields = csv == null ? new String[0] : csv.split(",", 257);
        int[] result = new int[Math.min(fields.length, 256)];
        int count = 0;
        for (int i = 0; i < result.length; i++) {
            try {
                int value = Integer.parseInt(fields[i]);
                if (value > 0) result[count++] = value;
            } catch (NumberFormatException ignored) {}
        }
        starts = Arrays.copyOf(result, count);
        Arrays.sort(starts);
        invalidate();
    }

    @Override
    protected synchronized void onDraw(Canvas canvas) {
        int duration = Math.max(1, getMax());
        float density = getResources().getDisplayMetrics().density;
        float left = getPaddingLeft();
        float width = Math.max(0f, getWidth() - left - getPaddingRight());
        float center = getHeight() / 2f;
        float half = 1.5f * density;
        float played = left + width * Math.min(duration, Math.max(0, getProgress())) / duration;
        float last = left;
        for (int start : starts) {
            if (start <= 0 || start >= duration) continue;
            float next = left + width * start / duration;
            if (next <= last) continue;
            drawSegment(canvas, last, next, played, center, half, density,
                    last > left, true);
            last = next;
        }
        drawSegment(canvas, last, left + width, played, center, half, density,
                last > left, false);
        super.onDraw(canvas);
    }

    private void drawSegment(Canvas canvas, float left, float right, float played,
                             float center, float half, float density,
                             boolean gapLeft, boolean gapRight) {
        float gap = Math.min(1.5f * density, (right-left)/4f);
        if (gapLeft) left += gap;
        if (gapRight) right -= gap;
        if (right <= left) return;
        paint.setColor(0x61FFFFFF);
        canvas.drawRect(left, center-half, right, center+half, paint);
        if (played > left) {
            paint.setColor(0xFFFF0033);
            canvas.drawRect(left, center-half, Math.min(right, played), center+half, paint);
        }
    }
}
