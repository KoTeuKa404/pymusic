from __future__ import annotations

from jnius import autoclass, cast, PythonJavaClass, java_method
from android.runnable import run_on_ui_thread

from kivy.clock import Clock
from collections import deque
import time

import ytdlp_helpers as ydlh
from chapter_timeline import chapter_title
try:
    import media_android as ma
except Exception:
    ma = None


def _log(msg: str):
    try:
        if ma is not None and hasattr(ma, "log"):
            ma.log(msg)
        else:
            print(msg)
    except Exception:
        pass

PythonActivity = autoclass("org.kivy.android.PythonActivity")
MediaPlayer = autoclass("android.media.MediaPlayer")
SurfaceViewClass = autoclass("android.view.SurfaceView")
Color = autoclass("android.graphics.Color")
ColorStateList = autoclass("android.content.res.ColorStateList")
FrameLayout = autoclass("android.widget.FrameLayout")
FrameLayoutLayoutParams = autoclass("android.widget.FrameLayout$LayoutParams")
LinearLayout = autoclass("android.widget.LinearLayout")
LinearLayoutLayoutParams = autoclass("android.widget.LinearLayout$LayoutParams")
TextView = autoclass("android.widget.TextView")
ImageButton = autoclass("android.widget.ImageButton")
SeekBar = autoclass("org.koteuka404.pymusic.ChapterSeekBar")
R_draw = autoclass("android.R$drawable")
Gravity = autoclass("android.view.Gravity")
Uri = autoclass("android.net.Uri")
HashMap = autoclass("java.util.HashMap")
WebView = autoclass("android.webkit.WebView")
WebViewClient = autoclass("android.webkit.WebViewClient")
WebChromeClient = autoclass("android.webkit.WebChromeClient")
View = autoclass("android.view.View")
GradientDrawable = autoclass("android.graphics.drawable.GradientDrawable")
ClipDrawable = autoclass("android.graphics.drawable.ClipDrawable")
LayerDrawable = autoclass("android.graphics.drawable.LayerDrawable")
R_id = autoclass("android.R$id")
String = autoclass("java.lang.String")


_NATIVE_BRIDGE_UNRESOLVED = object()
_native_bridge_cache = _NATIVE_BRIDGE_UNRESOLVED


def _native_transport_bridge():
    """Cache Java class lookup, including unsupported/non-Java environments."""
    global _native_bridge_cache
    if _native_bridge_cache is _NATIVE_BRIDGE_UNRESOLVED:
        try:
            _native_bridge_cache = autoclass("org.koteuka404.pymusic.NativeTransportBridge")
        except Exception as exc:
            _native_bridge_cache = None
            print("[JAVA-CTRL] unavailable:", exc)
    return _native_bridge_cache


class AndroidVideoPlayer:

    def __init__(self):
        self.player = None
        self.surface_view = None
        self.screen_w_px = None
        self.screen_h_px = None
        self.pending_bounds: tuple[int, int, int, int] | None = None
        # лічильник викликів play - щоб не було старих "хвостів"
        self._play_gen = 0
        self._prepared = False
        self._surface_ready_to_show = False
        self._pending_start_pos_ms = None
        self._start_pos_provider = None
        self._start_paused = False
        self._on_prepared_cb = None
        self._on_error_cb = None
        # Retain Java callback proxies across a bounded number of retired
        # MediaPlayers; their already-queued native callbacks may still fire.
        self._retired_video_listeners = deque(maxlen=64)
        self._prepared_listener = None
        self._video_size_listener = None
        self._error_listener = None
        self._tap_listener = None
        self._button_tap_listener = None
        self._tap_callback = None
        self._frame_bounds: tuple[int, int, int, int] | None = None
        self._video_size: tuple[int, int] | None = None
        self._video_cache_enabled = False
        self.controls_overlay = None
        self._controls_touch_views = []
        self._controls_visible = False
        self._native_play_button = None
        self._native_playing = False
        self._native_seek_bar = None
        self._native_seek_listener = None
        self._native_seek_callback = None
        self._native_seek_dragging = False
        self._native_current_time = None
        self._native_total_time = None
        self._native_chapters = []
        # An Android SurfaceView can exist while its native Surface has been
        # destroyed (especially after GONE/INVISIBLE during navigation).
        # Never attach MediaPlayer to a released Surface.
        self._surface_attach_rebuild_gen = -1
        self._surface_retry_limit = 42

    class _OnPreparedListener(PythonJavaClass):
        __javainterfaces__ = ['android/media/MediaPlayer$OnPreparedListener']
        __javacontext__ = 'app'

        def __init__(self, owner, gen):
            super().__init__()
            self._owner = owner
            self._gen = gen

        @java_method('(Landroid/media/MediaPlayer;)V')
        def onPrepared(self, mp):
            try:
                self._owner._on_prepared(mp, self._gen)
            except Exception:
                pass

    class _OnVideoSizeChangedListener(PythonJavaClass):
        __javainterfaces__ = ['android/media/MediaPlayer$OnVideoSizeChangedListener']
        __javacontext__ = 'app'

        def __init__(self, owner, gen):
            super().__init__()
            self._owner = owner
            self._gen = gen

        @java_method('(Landroid/media/MediaPlayer;II)V')
        def onVideoSizeChanged(self, mp, width, height):
            try:
                self._owner._on_video_size_changed(int(width), int(height), self._gen)
            except Exception:
                pass

    class _OnErrorListener(PythonJavaClass):
        __javainterfaces__ = ['android/media/MediaPlayer$OnErrorListener']
        __javacontext__ = 'app'

        def __init__(self, owner, gen):
            super().__init__()
            self._owner = owner
            self._gen = gen

        @java_method('(Landroid/media/MediaPlayer;II)Z')
        def onError(self, mp, what, extra):
            try:
                return self._owner._on_error(mp, what, extra, self._gen)
            except Exception:
                return True

    @staticmethod
    def _classify_surface_gesture(dx, dy, elapsed, density):
        density = max(0.1, float(density))
        if (0.05 <= elapsed < 0.95 and abs(dx) >= 80 * density
                and abs(dx) > abs(dy) * 1.8):
            return "swipe_left" if dx < 0 else "swipe_right"
        if elapsed < 0.65 and max(abs(dx), abs(dy)) <= 14 * density:
            return "tap"
        return None

    class _OnTouchListener(PythonJavaClass):
        __javainterfaces__ = ['android/view/View$OnTouchListener']
        __javacontext__ = 'app'

        def __init__(self, owner, surface=True):
            super().__init__()
            self._owner = owner
            self._surface = surface
            self._down = None
            self._moved = False

        @java_method('(Landroid/view/View;Landroid/view/MotionEvent;)Z')
        def onTouch(self, view, event):
            try:
                action = int(event.getAction()) & 0xFF
                if not self._surface:
                    # Preserve immediate fallback transport for the actual
                    # buttons; only picture gestures need tap disambiguation.
                    if action != 0:
                        return True
                    x = float(event.getRawX())
                else:
                    x = float(event.getRawX())
                    y = float(event.getRawY())
                    density = float(view.getResources().getDisplayMetrics().density)
                    if action == 0:
                        self._down = (x, y, time.monotonic())
                        self._moved = False
                        return True
                    if action in (3, 5, 6) or int(event.getPointerCount()) != 1:
                        self._down = None
                        return True
                    if self._down is None:
                        return True
                    down_x, down_y, started = self._down
                    if action == 2:
                        if max(abs(x-down_x), abs(y-down_y)) > 14 * density:
                            self._moved = True
                        return True
                    if action != 1:
                        return True
                    self._down = None
                    gesture = self._owner._classify_surface_gesture(
                        x-down_x, y-down_y, time.monotonic()-started, density)
                    cb = getattr(self._owner, "_tap_callback", None)
                    if gesture in ("swipe_left", "swipe_right"):
                        if callable(cb):
                            cb(gesture)
                        return True
                    if gesture != "tap" or self._moved:
                        return True
                    x = down_x
                frame = getattr(self._owner, "_frame_bounds", None)
                if frame:
                    left, _top, frame_w, _frame_h = frame
                    width = float(frame_w or view.getWidth() or 1)
                    x -= float(left)
                else:
                    width = float(view.getWidth() or 1)
                    x = float(event.getX() or 0)
                zone = "left" if x < width / 3.0 else (
                    "right" if x > width * 2.0 / 3.0 else "center")
                cb = getattr(self._owner, "_tap_callback", None)
                if callable(cb):
                    cb(zone)
            except Exception:
                self._down = None
            return True

    class _OnSeekBarChangeListener(PythonJavaClass):
        __javainterfaces__ = ['android/widget/SeekBar$OnSeekBarChangeListener']
        __javacontext__ = 'app'

        def __init__(self, owner):
            super().__init__()
            self._owner = owner

        @java_method('(Landroid/widget/SeekBar;IZ)V')
        def onProgressChanged(self, seek_bar, progress, from_user):
            if from_user:
                self._owner._set_native_time_text(current_ms=int(progress or 0))

        @java_method('(Landroid/widget/SeekBar;)V')
        def onStartTrackingTouch(self, seek_bar):
            self._owner._native_seek_dragging = True
            self._owner._style_youtube_seekbar(seek_bar)
            try:
                self._owner._set_native_time_text(current_ms=int(seek_bar.getProgress() or 0))
            except Exception:
                pass

        @java_method('(Landroid/widget/SeekBar;)V')
        def onStopTrackingTouch(self, seek_bar):
            self._owner._native_seek_dragging = False
            self._owner._style_youtube_seekbar(seek_bar)
            try:
                cb = self._owner._native_seek_callback
                if callable(cb):
                    cb(int(seek_bar.getProgress() or 0))
            except Exception:
                pass

    def set_tap_callback(self, callback):
        self._tap_callback = callback
        try:
            if self.surface_view is not None:
                self._bind_surface_tap()
        except Exception:
            pass

    def set_seek_callback(self, callback):
        self._native_seek_callback = callback

    @staticmethod
    def _format_time_ms(value_ms: int) -> str:
        total_seconds = max(0, int(value_ms or 0) // 1000)
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    @run_on_ui_thread
    def set_native_chapters(self, chapters):
        self._native_chapters = list(chapters)
        if self._native_seek_bar is not None:
            self._native_seek_bar.setChapterStarts(",".join(str(start) for start, _ in chapters))
        self._set_native_time_text()

    def _set_native_time_text(self, current_ms=None, total_ms=None):
        # Keep the most recent values until Android has created the TextViews.
        if current_ms is not None:
            self._pymusic_timeline_current_ms = max(0, int(current_ms or 0))
        if total_ms is not None:
            self._pymusic_timeline_total_ms = max(0, int(total_ms or 0))
        try:
            position = int(getattr(self, "_pymusic_timeline_current_ms", 0))
            duration = int(getattr(self, "_pymusic_timeline_total_ms", 0))
            title = chapter_title(self._native_chapters, position)
            text = self._format_time_ms(position) + " / " + self._format_time_ms(duration)
            if title:
                text += "  •  " + title
            if self._native_current_time is not None:
                self._native_current_time.setText(String(text))
        except Exception:
            pass

    def _bind_surface_tap(self):
        """Tap the video to reveal native controls or invoke transport.

        The native SurfaceView covers ONLY the video frame. It cannot steal
        gestures from the playlist below it. An active touch listener here is
        essential because the transparent native controls overlay is
        intentionally not itself clickable.
        """
        try:
            if self.surface_view is None:
                return
            if self._tap_listener is None:
                self._tap_listener = self._OnTouchListener(self)
            self.surface_view.setClickable(True)
            self.surface_view.setFocusable(False)
            self.surface_view.setOnTouchListener(self._tap_listener)
        except Exception as exc:
            print("[VIDEO-TOUCH] surface tap binding failed:", exc)

    def _bind_controls_tap(self):
        """Android ImageButtons use direct Java ACTION_DOWN transport.

        Do not bind the full-frame transparent overlay: it must never cover
        Kivy's playlist gestures. If the Java bridge is unavailable, fall back
        to the button-only Python listener rather than breaking playback.
        """
        try:
            controls = list(getattr(self, "_controls_touch_views", []) or [])
            bridge = _native_transport_bridge()
            if bridge is not None:
                for index, button in enumerate(controls[:3]):
                    if button is not None:
                        bridge.bindTransportButton(button, (-1, 0, 1)[index])
            else:
                if self._button_tap_listener is None:
                    self._button_tap_listener = self._OnTouchListener(self, surface=False)
                for button in controls[:3]:
                    if button is not None:
                        button.setClickable(True)
                        button.setOnTouchListener(self._button_tap_listener)
            for frame in [self.controls_overlay, *controls[3:]]:
                if frame is not None:
                    frame.setOnTouchListener(None)
                    frame.setClickable(False)
                    frame.setLongClickable(False)
                    frame.setFocusable(False)
            self._bind_surface_tap()
        except Exception as exc:
            print("[JAVA-CTRL] bind controls failed:", exc)

    def _style_control_text(self, tv, text: str):
        try:
            tv.setText(text)
            tv.setTextColor(Color.WHITE)
            tv.setTextSize(22.0 if text != "▶/Ⅱ" else 20.0)
            tv.setGravity(Gravity.CENTER)
            tv.setClickable(True)
            bg = GradientDrawable()
            bg.setShape(GradientDrawable.RECTANGLE)
            bg.setColor(Color.argb(220, 0, 0, 0))
            bg.setStroke(2, Color.argb(235, 255, 255, 255))
            bg.setCornerRadius(44.0)
            tv.setBackground(bg)
            tv.setAlpha(1.0)
        except Exception:
            try:
                tv.setBackgroundColor(Color.argb(220, 0, 0, 0))
                tv.setTextColor(Color.WHITE)
                tv.setAlpha(1.0)
            except Exception:
                pass

    def _style_control_icon(self, btn, icon_res):
        try:
            btn.setImageResource(icon_res)
            btn.setColorFilter(Color.WHITE)
            btn.setPadding(20, 16, 20, 16)
            btn.setClickable(True)
            btn.setFocusable(False)
            btn.setBackgroundColor(Color.TRANSPARENT)
            btn.setAlpha(1.0)
        except Exception:
            try:
                btn.setBackgroundColor(Color.TRANSPARENT)
                btn.setColorFilter(Color.WHITE)
                btn.setAlpha(1.0)
            except Exception:
                pass

    @staticmethod
    def _native_dp_px(activity, dp_value):
        try:
            density = float(activity.getResources().getDisplayMetrics().density or 1.0)
        except Exception:
            density = 1.0
        return max(1, int(round(float(dp_value) * density)))

    def _style_youtube_seekbar(self, seek_bar):
        """Use Android's own track, red tint, and a small red drag thumb."""
        try:
            activity = PythonActivity.mActivity
            seek_bar.setProgressTintList(ColorStateList.valueOf(Color.TRANSPARENT))
            seek_bar.setProgressBackgroundTintList(ColorStateList.valueOf(Color.TRANSPARENT))
            try:
                seek_bar.setSecondaryProgressTintList(ColorStateList.valueOf(Color.TRANSPARENT))
            except Exception:
                pass
            active = bool(getattr(self, "_native_seek_dragging", False))
            thumb_size = self._native_dp_px(activity, 15 if active else 12)
            thumb = GradientDrawable()
            thumb.setShape(GradientDrawable.OVAL)
            thumb.setColor(Color.argb(255, 255, 0, 51))
            thumb.setSize(thumb_size, thumb_size)
            seek_bar.setThumb(thumb)
            seek_bar.setThumbOffset(thumb_size // 2)
            seek_bar.setSplitTrack(False)
            hit_height = self._native_dp_px(activity, 32)
            seek_bar.setMinHeight(hit_height)
            seek_bar.setMaxHeight(hit_height)
            inset = self._native_dp_px(activity, 7)
            seek_bar.setPadding(inset, 0, inset, 0)
            seek_bar.setClickable(True)
            seek_bar.setFocusable(False)
            seek_bar.setVisibility(View.VISIBLE)
            seek_bar.setAlpha(1.0)
            seek_bar.requestLayout()
            seek_bar.invalidate()
        except Exception as exc:
            print("[VIDEO] native timeline style failed:", exc)

    def _apply_native_timeline(self):
        """Configure time labels and SeekBar once inside the native overlay."""
        try:
            overlay = self.controls_overlay
            seek_bar = self._native_seek_bar
            current = self._native_current_time
            total = self._native_total_time
            if overlay is None or seek_bar is None:
                return
            parent = seek_bar.getParent()
            if parent is None:
                return
            # getParent() exposes ViewParent; the actual container is a LinearLayout.
            row = cast('android.widget.LinearLayout', parent)
            activity = PythonActivity.mActivity
            px = self._native_dp_px
            if current is not None:
                current.setVisibility(View.VISIBLE)
                current.setTextColor(Color.WHITE)
                current.setTextSize(12.0)
                current.setSingleLine(True)
                current.setEllipsize(autoclass("android.text.TextUtils$TruncateAt").END)
                current.setGravity(Gravity.LEFT | Gravity.CENTER_VERTICAL)
                current.setShadowLayer(3.0, 0.0, 1.0, Color.argb(220, 0, 0, 0))
                current.setLayoutParams(LinearLayoutLayoutParams(-1, px(activity, 22)))
            seek_bar.setLayoutParams(LinearLayoutLayoutParams(-1, px(activity, 26)))
            if total is not None:
                total.setVisibility(View.GONE)
            row.setOrientation(LinearLayout.VERTICAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            row.setPadding(px(activity, 4), 0, px(activity, 4), 0)
            row.setVisibility(View.VISIBLE)
            row.setAlpha(1.0)
            params = row.getLayoutParams()
            if params is not None:
                params.width = FrameLayoutLayoutParams.MATCH_PARENT
                params.height = px(activity, 48)
                params.gravity = Gravity.BOTTOM
                params.bottomMargin = 0
                row.setLayoutParams(params)
            self._style_youtube_seekbar(seek_bar)
            self._set_native_time_text(
                current_ms=int(getattr(self, "_pymusic_timeline_current_ms", 0) or 0),
                total_ms=int(getattr(self, "_pymusic_timeline_total_ms", 0) or 0),
            )
            row.bringToFront()
            overlay.bringToFront()
            row.requestLayout()
            overlay.requestLayout()
        except Exception as exc:
            print("[VIDEO] native timeline apply failed:", exc)

    @run_on_ui_thread
    def set_native_playing(self, playing: bool):
        self._native_playing = bool(playing)
        try:
            if self._native_play_button is not None:
                self._native_play_button.setImageResource(
                    R_draw.ic_media_pause if self._native_playing else R_draw.ic_media_play
                )
                self._native_play_button.setColorFilter(Color.WHITE)
                self._native_play_button.invalidate()
        except Exception:
            pass

    def _tune_native_transport_spacing(self):
        """Give the three native ImageButtons independent touch targets."""
        controls = list(getattr(self, "_controls_touch_views", []) or [])
        if len(controls) < 3:
            return
        frame = getattr(self, "_frame_bounds", None)
        frame_w = int(frame[2]) if frame else 540
        margin = max(18, min(38, int(max(0, frame_w - 324) / 6)))
        for button in controls[:3]:
            try:
                params = button.getLayoutParams()
                if params is not None:
                    params.setMargins(margin, 0, margin, 0)
                    button.setLayoutParams(params)
            except Exception:
                pass

    def _bring_controls_or_surface_front(self):
        self._tune_native_transport_spacing()
        try:
            ov = self.controls_overlay
            if ov is not None and self._controls_visible:
                ov.setAlpha(1.0)
                ov.setVisibility(0)
                ov.bringToFront()
                ov.requestLayout()
                ov.invalidate()
                return
        except Exception:
            pass
        # Never bring the SurfaceView to the front when buttons are hidden.
        # MIUI may retain that native layer above the transparent controls
        # overlay, leaving video playing but all button touch targets gone.
        # Android renders SurfaceView below normal View children already.

    @run_on_ui_thread
    def _ensure_controls_overlay(self):
        try:
            if self.controls_overlay is not None:
                try:
                    attached = self.controls_overlay.getParent() is not None
                except Exception:
                    attached = False
                if not attached:
                    # Activity recreation invalidated the old native
                    # window; do not bind controls to detached Java Views.
                    self.controls_overlay = None
                    self._controls_touch_views = []
                    self._native_play_button = None
                    self._native_seek_bar = None
                    self._native_current_time = None
                    self._native_total_time = None
                else:
                    self._bind_controls_tap()
                    self._apply_native_timeline()
                    # Reconcile requested visibility after rotation/resume.
                    try:
                        self.controls_overlay.setVisibility(
                            View.VISIBLE if self._controls_visible else 4
                        )
                        if self._controls_visible:
                            self._bring_controls_or_surface_front()
                    except Exception:
                        pass
                    return

            activity = PythonActivity.mActivity
            overlay = FrameLayout(activity)
            try:
                # Як у YouTube: контролам не потрібна суцільна темна плашка,
                # лише самі іконки + тонкий progress унизу.
                overlay.setBackgroundColor(Color.TRANSPARENT)
                overlay.setAlpha(1.0)
                overlay.setClickable(False)
                overlay.setFocusable(False)
            except Exception:
                pass

            bar = LinearLayout(activity)
            try:
                bar.setOrientation(LinearLayout.HORIZONTAL)
                bar.setGravity(Gravity.CENTER)
                bar.setClickable(False)
            except Exception:
                pass

            control_icons = (
                R_draw.ic_media_rew,
                R_draw.ic_media_pause if self._native_playing else R_draw.ic_media_play,
                R_draw.ic_media_ff,
            )
            for idx, icon_res in enumerate(control_icons):
                btn = ImageButton(activity)
                self._style_control_icon(btn, icon_res)
                # Extra horizontal space: on phones the native icon drawables can
                # look almost glued together if the button boxes are too small.
                lp = LinearLayoutLayoutParams(116 if idx == 1 else 104, 76)
                try:
                    lp.setMargins(28, 0, 28, 0)
                except Exception:
                    pass
                bar.addView(btn, lp)
                self._controls_touch_views.append(btn)
                if idx == 1:
                    self._native_play_button = btn

            bar_params = FrameLayoutLayoutParams(
                FrameLayoutLayoutParams.WRAP_CONTENT,
                FrameLayoutLayoutParams.WRAP_CONTENT,
            )
            bar_params.gravity = Gravity.CENTER
            bar_params.bottomMargin = 0
            overlay.addView(bar, bar_params)

            progress_row = LinearLayout(activity)
            progress_row.setOrientation(LinearLayout.VERTICAL)
            progress_row.setGravity(Gravity.CENTER_VERTICAL)
            progress_row.setPadding(10, 0, 10, 0)

            current_time = TextView(activity)
            current_time.setText(String("0:00"))
            current_time.setTextColor(Color.argb(210, 255, 255, 255))
            current_time.setTextSize(12.0)
            current_time.setGravity(Gravity.CENTER)
            self._native_current_time = current_time

            seek_bar = SeekBar(activity)
            seek_bar.setMax(1)
            seek_bar.setProgress(0)
            seek_bar.setChapterStarts(",".join(str(start) for start, _ in self._native_chapters))
            try:
                seek_bar.setSplitTrack(False)
            except Exception:
                pass
            self._style_youtube_seekbar(seek_bar)
            self._native_seek_listener = self._OnSeekBarChangeListener(self)
            seek_bar.setOnSeekBarChangeListener(self._native_seek_listener)
            self._native_seek_bar = seek_bar

            total_time = TextView(activity)
            total_time.setText(String("0:00"))
            total_time.setTextColor(Color.argb(150, 255, 255, 255))
            total_time.setTextSize(12.0)
            total_time.setGravity(Gravity.CENTER)
            self._native_total_time = total_time

            progress_row.addView(current_time, LinearLayoutLayoutParams(-1, 42))
            progress_row.addView(seek_bar, LinearLayoutLayoutParams(-1, 42))
            total_time.setVisibility(View.GONE)
            progress_row.addView(total_time, LinearLayoutLayoutParams(0, 0))

            progress_params = FrameLayoutLayoutParams(
                FrameLayoutLayoutParams.MATCH_PARENT,
                36,
            )
            progress_params.gravity = Gravity.BOTTOM
            progress_params.bottomMargin = 2
            overlay.addView(progress_row, progress_params)
            self._controls_touch_views.append(bar)

            params = FrameLayoutLayoutParams(1, 1)
            params.gravity = Gravity.TOP | Gravity.LEFT
            activity.addContentView(overlay, params)
            # _ensure_controls_overlay is invoked asynchronously on the
            # Android UI thread. If set_native_controls_visible(True) arrived
            # before this overlay was created, do not discard that request.
            overlay.setVisibility(View.VISIBLE if self._controls_visible else 4)
            self.controls_overlay = overlay
            self._bind_controls_tap()
            self._apply_native_timeline()
            self._bring_controls_or_surface_front()
        except Exception as e:
            print("[VIDEO] controls overlay create err:", e)

    @run_on_ui_thread
    def create_surface(self):
        activity = PythonActivity.mActivity

        # REUSE EXISTING VIEW only while still attached to Activity. A
        # detached SurfaceView's Holder must not be used for setDisplay().
        if self.surface_view is not None:
            try:
                if self.surface_view.getParent() is None:
                    self.surface_view = None
            except Exception:
                self.surface_view = None
        if self.surface_view is not None:
            try:
                sv = self.surface_view
                if self._frame_bounds:
                    self._apply_surface_bounds()
                else:
                    # INVISIBLE keeps destroying native surfaces on some
                    # Android 13 devices. Retain a visible 1px placeholder
                    # until real frame bounds arrive.
                    sv.setVisibility(View.VISIBLE)
                parent = sv.getParent()
                if parent is not None:
                    try:
                        parent.bringChildToFront(sv)
                    except Exception:
                        pass
                    try:
                        parent.requestLayout()
                    except Exception:
                        try:
                            sv.requestLayout()
                        except Exception:
                            pass
                    try:
                        parent.invalidate()
                    except Exception:
                        try:
                            sv.invalidate()
                        except Exception:
                            pass
                self._ensure_controls_overlay()
                self._bring_controls_or_surface_front()
            except Exception as e:
                print("[VIDEO] reuse surface_view err:", e)
            return

        # CREATE NEW SURFACE
        sv = SurfaceViewClass(activity)
        try:
            sv.setClickable(False)
            sv.setFocusable(False)
            sv.setFocusableInTouchMode(False)
            # SurfaceView може перекривати Kivy/native overlay. Тримаємо його не on-top,
            # а контролам даємо окремий native overlay поверх.
            sv.setZOrderOnTop(False)
            sv.setZOrderMediaOverlay(False)
        except Exception:
            pass

        try:
            metrics = activity.getResources().getDisplayMetrics()
            screen_w = int(metrics.widthPixels)
            screen_h = int(metrics.heightPixels)
        except Exception:
            screen_w = 1080
            screen_h = 1920

        self.screen_w_px = screen_w
        self.screen_h_px = screen_h

        params = FrameLayoutLayoutParams(1, 1)
        params.gravity = Gravity.CENTER
        sv.setLayoutParams(params)

        try:
            sv.setBackgroundColor(Color.TRANSPARENT)
        except Exception:
            pass

        try:
            activity.addContentView(sv, params)
            try:
                parent = sv.getParent()
                if parent is not None:
                    try:
                        parent.bringChildToFront(sv)
                    except Exception:
                        pass
                    try:
                        parent.requestLayout()
                    except Exception:
                        pass
                    try:
                        parent.invalidate()
                    except Exception:
                        pass
            except Exception:
                pass
        except Exception as e:
            print("[VIDEO] addContentView error:", e)
            return

        # Don't immediately hide the new SurfaceView: visibility=INVISIBLE
        # may destroy the native Surface before MediaPlayer.setDisplay().
        sv.setVisibility(View.VISIBLE)

        self.surface_view = sv
        self._bind_surface_tap()
        self._ensure_controls_overlay()
        try:
            if getattr(self, "pending_bounds", None):
                pending = self.pending_bounds
                self.pending_bounds = None
                self.set_bounds(*pending)
        except Exception:
            pass

        print("[VIDEO] SurfaceView created, screen_px =", self.screen_w_px, self.screen_h_px)

    @run_on_ui_thread
    def play(
        self,
        video_url: str,
        headers: dict | None = None,
        loop: bool = False,
        start_pos_ms: int | None = None,
        start_pos_provider=None,
        start_paused: bool = False,
        on_prepared=None,
        on_error=None,
    ):
        if not video_url:
            print("[VIDEO] empty url")
            return

        self.create_surface()
        self._surface_ready_to_show = False
        try:
            # Не ховаємо SurfaceView через INVISIBLE до onPrepared.
            # На частині Android-прошивок такий SurfaceView не показує відеоряд взагалі.
            # Якщо bounds уже є — тримаємо surface видимим як у старій робочій версії.
            if self.surface_view is not None and self._frame_bounds:
                self.surface_view.setVisibility(View.VISIBLE)
        except Exception:
            pass

        # нове покоління play
        self._play_gen += 1
        gen = self._play_gen

        if self.player is not None:
            self._retain_video_listeners()
            try:
                self.player.stop()
            except Exception:
                pass
            try:
                self._detach_player_listeners(self.player)
                self.player.release()
            except Exception:
                pass
            self.player = None

        self.player = MediaPlayer()
        self._prepared = False
        self._surface_ready_to_show = False
        self._pending_start_pos_ms = start_pos_ms
        self._start_pos_provider = start_pos_provider
        self._start_paused = start_paused
        self._on_prepared_cb = on_prepared
        self._on_error_cb = on_error
        self._video_size = None

        try:
            print("[VIDEO] MediaPlayer setDataSource", video_url)

            is_local = video_url.startswith("/") or video_url.startswith("file://")
            used_headers = headers or {}

            if is_local:
                if video_url.startswith("/"):
                    uri = Uri.parse("file://" + video_url)
                else:
                    uri = Uri.parse(video_url)
                self.player.setDataSource(PythonActivity.mActivity, uri)
            else:
                jmap = None
                if used_headers:
                    try:
                        jmap = ydlh.py_headers_to_javamap(used_headers, HashMap)
                    except Exception as e:
                        print("[VIDEO] py_headers_to_javamap err:", e)
                        jmap = None

                try:
                    if jmap is not None:
                        self.player.setDataSource(video_url, jmap)
                    else:
                        self.player.setDataSource(video_url)
                except Exception as e:
                    print("[VIDEO] setDataSource(url, headers) failed, fallback:", e)
                    self.player.setDataSource(video_url)

            self.player.setLooping(loop)
            self.player.setVolume(0.0, 0.0)
            try:
                self.player.setVideoScalingMode(1)  # VIDEO_SCALING_MODE_SCALE_TO_FIT
            except Exception:
                pass
            try:
                self._prepared_listener = self._OnPreparedListener(self, gen)
                self.player.setOnPreparedListener(self._prepared_listener)
            except Exception:
                self._prepared_listener = None
            try:
                self._video_size_listener = self._OnVideoSizeChangedListener(self, gen)
                self.player.setOnVideoSizeChangedListener(self._video_size_listener)
            except Exception:
                self._video_size_listener = None

            try:
                self._error_listener = self._OnErrorListener(self, gen)
                self.player.setOnErrorListener(self._error_listener)
            except Exception:
                self._error_listener = None


            Clock.schedule_once(lambda dt: self._attach_and_prepare_when_surface_ready(gen), 0.05)
        except Exception as e:
            print("[VIDEO] play() error (setDataSource):", e)
            self._fail_video_play(gen, "setDataSource")

    def _on_prepared(self, mp, gen: int):
        if gen != self._play_gen:
            return
        if self.player is None or mp is None:
            return
        self._prepared = True
        pos_ms = None
        try:
            if callable(self._start_pos_provider):
                pos_ms = self._start_pos_provider()
        except Exception:
            pos_ms = None
        if pos_ms is None:
            pos_ms = self._pending_start_pos_ms
        try:
            if pos_ms is not None and int(pos_ms) > 0:
                mp.seekTo(int(pos_ms))
        except Exception:
            pass
        try:
            if not self._start_paused:
                mp.start()
        except Exception:
            pass
        try:
            self._surface_ready_to_show = True
            self._apply_surface_bounds()
        except Exception:
            pass
        try:
            if self.surface_view is not None:
                self.surface_view.setVisibility(View.VISIBLE)
        except Exception:
            pass
        try:

            if callable(self._on_prepared_cb):
                self._on_prepared_cb()
        except Exception:
            pass

    def _on_video_size_changed(self, width: int, height: int, gen: int):
        if gen != self._play_gen:
            return
        if width <= 0 or height <= 0:
            return
        self._video_size = (int(width), int(height))
        self._apply_surface_bounds()

    @run_on_ui_thread
    def _fail_video_play(self, gen: int, reason: str):
        """Release a failed native decoder before the next stream attempt."""
        if gen != self._play_gen:
            return
        callback = getattr(self, "_on_error_cb", None)
        _log(f"[VIDEO] native playback failed gen={gen} reason={reason}")
        # stop() runs on the same Android UI thread. The generation changes
        # before the recovery callback can start another MediaPlayer.
        self.stop()
        if callable(callback):
            Clock.schedule_once(
                lambda _dt: callback(reason), 0.05
            )

    def _on_error(self, mp, what, extra, gen: int):
        if gen != self._play_gen:
            return True

        # Preserve the current stream through an actual network outage. The
        # owner will initiate a new extraction when connectivity returns.
        try:
            offline = ma is not None and not bool(ma.is_network_available())
        except Exception:
            offline = False
        if offline:
            self._prepared = False
            self._surface_ready_to_show = False
            _log(
                f"[VIDEO] offline MediaPlayer error preserved "
                f"what={what} extra={extra} gen={gen}"
            )
            return True

        _log(f"[VIDEO] MediaPlayer error what={what} extra={extra}")
        self._fail_video_play(gen, f"MediaPlayer({what},{extra})")
        return True

    def _fit_rect_to_video(self, left, top, width, height):
        """Render full viewport; MediaPlayer applies aspect-correct scaling."""
        return int(left), int(top), max(1, int(width)), max(1, int(height))

    @run_on_ui_thread
    def _apply_surface_bounds(self) -> None:
        try:
            if self.player is not None:
                try:
                    self.player.setVideoScalingMode(2)
                except Exception:
                    pass
            if self.surface_view is None or not self._frame_bounds:
                return

            left, top, width, height = self._frame_bounds
            if width <= 0 or height <= 0:
                print("[VIDEO] set_bounds skip, non positive size:", width, height)
                return

            left, top, width, height = self._fit_rect_to_video(left, top, width, height)
            sv = self.surface_view
            params = FrameLayoutLayoutParams(int(width), int(height))
            params.leftMargin = int(left)
            params.topMargin = int(top)
            sv.setLayoutParams(params)
            sv.setVisibility(View.VISIBLE)

            parent = sv.getParent()
            if parent is not None:
                try:
                    parent.bringChildToFront(sv)
                except Exception:
                    pass
                try:
                    parent.requestLayout()
                except Exception:
                    try:
                        sv.requestLayout()
                    except Exception:
                        pass
                try:
                    parent.invalidate()
                except Exception:
                    try:
                        sv.invalidate()
                    except Exception:
                        pass

            try:
                self._ensure_controls_overlay()
                ov = self.controls_overlay
                if ov is not None:
                    ov_params = FrameLayoutLayoutParams(int(width), int(height))
                    ov_params.leftMargin = int(left)
                    ov_params.topMargin = int(top)
                    ov.setLayoutParams(ov_params)
                    ov.setVisibility(0 if self._controls_visible else 4)
                    try:
                        ov.setAlpha(1.0)
                        ov.bringToFront()
                    except Exception:
                        pass
                    try:
                        ov.requestLayout()
                        ov.invalidate()
                    except Exception:
                        pass
            except Exception as e:
                print("[VIDEO] controls bounds err:", e)

            self._bring_controls_or_surface_front()
            print(f"[VIDEO] surface applied left={left}, top={top}, w={width}, h={height}, video_size={self._video_size}")
        except Exception as e:
            print(f"[VIDEO] apply bounds error: {e}")

    def _attach_and_prepare_when_surface_ready(self, gen: int):
        """Wait until Android has a real, valid Surface before setDisplay().

        SurfaceView's Java object outlives its underlying Surface on
        Android 13. Calling setDisplay() on a released holder produced
        'The surface has been released' and silently killed video controls.
        """
        def _attempt(_dt=0, attempt=0):
            if gen != self._play_gen or self.player is None:
                return

            @run_on_ui_thread
            def on_android_ui():
                if gen != self._play_gen or self.player is None:
                    return
                try:
                    if self.surface_view is None:
                        self.create_surface()
                        raise RuntimeError("surface view pending")
                    sv = self.surface_view
                    if sv.getParent() is None:
                        raise RuntimeError("surface view detached")
                    sv.setVisibility(View.VISIBLE)
                    # Restore real dimensions after stop() shrank the old
                    # view to 1x1; a 1x1 holder may never become usable.
                    if self._frame_bounds:
                        self._apply_surface_bounds()
                    holder = sv.getHolder()
                    native_surface = holder.getSurface() if holder else None
                    if native_surface is None or not bool(native_surface.isValid()):
                        raise RuntimeError("native surface not valid yet")

                    self.player.setDisplay(holder)
                    self._bring_controls_or_surface_front()
                    print(f"[VIDEO] native surface attached gen={gen} retries={attempt}")
                    self.player.prepareAsync()
                    return
                except Exception as exc:
                    if gen != self._play_gen:
                        return
                    if attempt < int(self._surface_retry_limit):
                        if attempt in (0, 10, 25):
                            print(f"[VIDEO] waiting for valid surface attempt={attempt}: {exc}")
                        Clock.schedule_once(
                            lambda dt, n=attempt + 1: _attempt(dt, n), 0.08
                        )
                        return
                    print(f"[VIDEO] surface unavailable; cancelling video gen={gen}: {exc}")
                    # Keep audio and thumbnail alive, and offer a bounded
                    # fallback to another stream if attachment never succeeds.
                    self._fail_video_play(gen, "native surface unavailable")

            on_android_ui()

        Clock.schedule_once(lambda _dt: _attempt(_dt, 0), 0)

    @run_on_ui_thread
    def hide_native_views(self):
        """Cheap visual hide for navigation; MediaPlayer release runs later."""
        try:
            if self.surface_view is not None:
                self.surface_view.setVisibility(View.GONE)
        except Exception:
            pass
        try:
            if self.controls_overlay is not None:
                self.controls_overlay.setVisibility(View.GONE)
        except Exception:
            pass
        self._controls_visible = False

    def _retain_video_listeners(self):
        callbacks = tuple(
            value for value in (
                self._prepared_listener,
                self._video_size_listener,
                self._error_listener,
            ) if value is not None
        )
        if callbacks:
            self._retired_video_listeners.append(callbacks)

    @staticmethod
    def _detach_player_listeners(player):
        """Detach Java callbacks before releasing a native MediaPlayer."""
        for method in ("setOnPreparedListener", "setOnVideoSizeChangedListener", "setOnErrorListener"):
            try:
                getattr(player, method)(None)
            except Exception:
                pass

    @run_on_ui_thread
    def stop(self):
        self._play_gen += 1
        self._prepared = False
        self._surface_ready_to_show = False
        try:
            if self.player is not None:
                self._retain_video_listeners()
                try:
                    self.player.stop()
                except Exception:
                    pass
                try:
                    self._detach_player_listeners(self.player)
                    self.player.release()
                except Exception:
                    pass
                self.player = None
        except Exception:
            pass

        try:
            if self.surface_view is not None:
                self.surface_view.setVisibility(View.GONE)
                try:
                    self.surface_view.setLayoutParams(FrameLayoutLayoutParams(1, 1))
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if self.controls_overlay is not None:
                self.controls_overlay.setVisibility(View.GONE)
                try:
                    self.controls_overlay.setLayoutParams(FrameLayoutLayoutParams(1, 1))
                except Exception:
                    pass
        except Exception:
            pass
        self._controls_visible = False
        self._on_error_cb = None
        self._prepared_listener = None
        self._video_size_listener = None
        self._error_listener = None

    @run_on_ui_thread
    def seek_to(self, ms: int):
        try:
            if self.player is None:
                return
            if self._prepared:
                self.player.seekTo(int(ms))
            else:
                self._pending_start_pos_ms = int(ms)
        except Exception:
            pass

    def get_current_position(self) -> int | None:
        try:
            if self.player is None or not self._prepared:
                return None
            return int(self.player.getCurrentPosition() or 0)
        except Exception:
            return None

    @run_on_ui_thread
    def set_bounds(self, left: int, top: int, width: int, height: int) -> None:
        try:
            if self.surface_view is None:
                self.pending_bounds = (left, top, width, height)
                print("[VIDEO] set_bounds stored pending:", self.pending_bounds)
                return

            if width <= 0 or height <= 0:
                print("[VIDEO] set_bounds skip, non positive size:", width, height)
                return

            self._frame_bounds = (int(left), int(top), int(width), int(height))
            self._apply_surface_bounds()
        except Exception as e:
            print(f"[VIDEO] set_bounds error: {e}")

    @run_on_ui_thread
    def set_native_controls_visible(self, visible: bool) -> None:
        self._controls_visible = bool(visible)
        # Hiding the video must not create a fresh native FrameLayout while
        # Kivy is transitioning to WebView or the search screen.
        if not visible and self.controls_overlay is None:
            return
        try:
            self._ensure_controls_overlay()
            if self.controls_overlay is not None:
                self.controls_overlay.setVisibility(0 if visible else 4)
                self.controls_overlay.setAlpha(1.0)
                for view in list(getattr(self, "_controls_touch_views", []) or []):
                    try:
                        view.setAlpha(1.0)
                    except Exception:
                        pass
                self._bring_controls_or_surface_front()
                if visible:
                    self._apply_native_timeline()
        except Exception as e:
            print("[VIDEO] controls visible err:", e)

    @run_on_ui_thread
    def set_native_progress(self, position_ms: int, duration_ms: int) -> None:
        try:
            if self._native_seek_bar is None or self._native_seek_dragging:
                return
            duration_ms = max(1, int(duration_ms or 1))
            position_ms = max(0, min(int(position_ms or 0), duration_ms))
            self._native_seek_bar.setMax(duration_ms)
            self._native_seek_bar.setProgress(position_ms)
            self._set_native_time_text(current_ms=position_ms, total_ms=duration_ms)
        except Exception:
            pass

    @run_on_ui_thread
    def pause(self):
        try:
            if self.player and self.player.isPlaying():
                self.player.pause()
                print("[VIDEO] paused")
        except Exception:
            pass

    @run_on_ui_thread
    def resume(self):
        try:
            if self.player and not self.player.isPlaying():
                self.player.start()
                print("[VIDEO] resumed")
        except Exception:
            pass


class AndroidWebVideoPlayer:
    is_embed = True

    def __init__(self):
        self.webview = None
        self.screen_w_px = None
        self.screen_h_px = None
        self.pending_bounds: tuple[int, int, int, int] | None = None
        self._play_gen = 0
        self._current_video_id = None
        self._web_client = None
        self._use_full_page = False
        self._current_mode = "full"

    class _WebUiClient(PythonJavaClass):
        __javabase__ = 'android/webkit/WebViewClient'
        __javacontext__ = 'app'

        @java_method('(Landroid/webkit/WebView;Ljava/lang/String;)V')
        def onPageFinished(self, view, url):
            try:
                js = (
                    "try{"
                    "var css='html,body{margin:0!important;padding:0!important;width:100%!important;height:100%!important;"
                    "overflow:hidden!important;background:#000!important;}'"
                    "+'#player, ytm-player, .player-container{position:absolute!important;left:0;top:0;"
                    "width:100%!important;height:100%!important;background:#000!important;}'"
                    "+'video{width:100%!important;height:100%!important;object-fit:contain!important;background:#000!important;}';"
                    "var s=document.getElementById('pymusic-hide');"
                    "if(!s){s=document.createElement('style');s.id='pymusic-hide';document.documentElement.appendChild(s);}"
                    "s.textContent=css;"
                    "var v=document.querySelector('video');if(v){v.muted=true;v.volume=0;}"
                    "}catch(e){}"
                )
                if view is not None:
                    view.evaluateJavascript(js, None)
            except Exception:
                pass

    def _extract_video_id(self, url: str | None) -> str | None:
        if not url:
            return None
        try:
            u = str(url)
            if "youtu.be/" in u:
                part = u.split("youtu.be/", 1)[1]
                return part.split("?", 1)[0].split("&", 1)[0]
            if "watch?v=" in u:
                part = u.split("watch?v=", 1)[1]
                return part.split("&", 1)[0]
            if "/shorts/" in u:
                part = u.split("/shorts/", 1)[1]
                return part.split("?", 1)[0].split("&", 1)[0]
            if "/embed/" in u:
                part = u.split("/embed/", 1)[1]
                return part.split("?", 1)[0].split("&", 1)[0]
        except Exception:
            return None
        return None

    @run_on_ui_thread
    def create_surface(self):
        activity = PythonActivity.mActivity
        if self.webview is not None:
            try:
                self.webview.setVisibility(View.VISIBLE)
                parent = self.webview.getParent()
                if parent is not None:
                    try:
                        parent.bringChildToFront(self.webview)
                    except Exception:
                        pass
            except Exception:
                pass
            return

        wv = WebView(activity)
        try:
            metrics = activity.getResources().getDisplayMetrics()
            self.screen_w_px = int(metrics.widthPixels)
            self.screen_h_px = int(metrics.heightPixels)
        except Exception:
            self.screen_w_px = 1080
            self.screen_h_px = 1920

        params = FrameLayoutLayoutParams(
            FrameLayoutLayoutParams.MATCH_PARENT,
            FrameLayoutLayoutParams.MATCH_PARENT
        )
        params.gravity = Gravity.CENTER
        wv.setLayoutParams(params)
        try:
            wv.setBackgroundColor(Color.BLACK)
        except Exception:
            pass

        try:
            settings = wv.getSettings()
            settings.setJavaScriptEnabled(True)
            settings.setDomStorageEnabled(True)
            try:
                settings.setMediaPlaybackRequiresUserGesture(False)
            except Exception:
                pass
        except Exception:
            pass

        try:
            self._web_client = self._WebUiClient()
            wv.setWebViewClient(self._web_client)
        except Exception:
            pass
        try:
            wv.setWebChromeClient(WebChromeClient())
        except Exception:
            pass

        try:
            activity.addContentView(wv, params)
            parent = wv.getParent()
            if parent is not None:
                try:
                    parent.bringChildToFront(wv)
                except Exception:
                    pass
        except Exception:
            pass

        wv.setVisibility(View.VISIBLE)
        self.webview = wv
        try:
            if getattr(self, "pending_bounds", None):
                pending = self.pending_bounds
                self.pending_bounds = None
                self.set_bounds(*pending)
        except Exception:
            pass

    def _html(self, video_id: str, start_sec: int, allow_fallback: bool) -> str:
        return f"""<!doctype html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<style>
html,body,#player{{margin:0;width:100%;height:100%;background:#000;overflow:hidden;}}
</style>
</head>
<body>
<div id="player"></div>
<script src="https://www.youtube.com/iframe_api"></script>
<script>
var player=null;
var currentVid='{video_id}';
var currentStart={start_sec};
var allowFallback={'true' if allow_fallback else 'false'};
var pymusicReady=false;
var pymusicStartTs=Date.now();
function fallbackUrl(vid,start){{
  var s = start||0;
  return 'https://m.youtube.com/watch?v=' + vid + '&playsinline=1&autoplay=1&start=' + s;
}}
function forceFallback(){{
  if(!allowFallback) return;
  try{{ window.location.replace(fallbackUrl(currentVid, currentStart)); }}catch(e){{ window.location.href=fallbackUrl(currentVid, currentStart); }}
}}
function handleError(e){{
  var code = e && e.data;
  if(code===101 || code===150 || code===152){{
    forceFallback();
  }}
}}
var _unmuted=false;
function tryUnmute(){{
  if(_unmuted || !player) return;
  try{{ player.unMute(); _unmuted=true; }}catch(e){{}}
}}
function onYouTubeIframeAPIReady() {{
  player = new YT.Player('player', {{
    videoId: '{video_id}',
    playerVars: {{
      'autoplay': 1,
      'controls': 1,
      'playsinline': 1,
      'mute': 1,
      'rel': 0,
      'modestbranding': 1,
      'iv_load_policy': 3,
      'fs': 0
    }},
    events: {{
      'onReady': function(e) {{
        pymusicReady=true;
        try{{ player.mute(); }}catch(e){{}}
        try{{ player.seekTo({start_sec}, true); }}catch(e){{}}
        try{{ player.playVideo(); }}catch(e){{}}
        try{{ setTimeout(tryUnmute, 1500); }}catch(e){{}}
        try{{ document.addEventListener('touchstart', tryUnmute, {{once:true, passive:true}}); }}catch(e){{}}
        try{{ document.addEventListener('click', tryUnmute, {{once:true}}); }}catch(e){{}}
        try{{
          var checks=0;
          var iv=setInterval(function(){{
            checks++;
            var st=-1;
            try{{ st=player.getPlayerState(); }}catch(e){{}}
            if(st===1||st===2||st===3){{ clearInterval(iv); return; }}
            if(checks>6){{ clearInterval(iv); forceFallback(); }}
          }}, 500);
        }}catch(e){{}}
      }},
      'onError': handleError
    }}
  }});
}}
setTimeout(function(){{
  if(!pymusicReady){{ forceFallback(); }}
}}, 3000);
window.pymusicLoad=function(vid,start){{
  currentVid = vid;
  currentStart = start||0;
  if(!player) {{
    window.location.href = fallbackUrl(currentVid, currentStart);
    return;
  }}
  try{{ player.loadVideoById(vid, currentStart); player.mute(); setTimeout(tryUnmute, 1500); }}catch(e){{}}
}};
window.pymusicSeek=function(sec){{ try{{ if(player) player.seekTo(sec,true); }}catch(e){{}} }};
window.pymusicPlay=function(){{ try{{ if(player) player.playVideo(); }}catch(e){{}} }};
window.pymusicPause=function(){{ try{{ if(player) player.pauseVideo(); }}catch(e){{}} }};
</script>
</body>
</html>
"""

    @run_on_ui_thread
    def play(self, video_url: str, start_pos_ms: int | None = None, start_pos_provider=None):
        vid = self._extract_video_id(video_url)
        if not vid:
            print("[VIDEO] embed: no video id")
            return

        self.create_surface()
        self._play_gen += 1
        gen = self._play_gen
        self._current_video_id = vid

        start_ms = None
        try:
            if callable(start_pos_provider):
                start_ms = int(start_pos_provider() or 0)
        except Exception:
            start_ms = None
        if start_ms is None:
            start_ms = int(start_pos_ms or 0)
        start_sec = max(0, int(start_ms / 1000))

        if self.webview is None:
            return
        try:
            self.webview.setVisibility(View.VISIBLE)
        except Exception:
            pass

        if self._use_full_page:
            self._current_mode = "full"
            url = f"https://m.youtube.com/watch?v={vid}&playsinline=1&autoplay=1&start={start_sec}"
            try:
                self.webview.loadUrl(url)
            except Exception:
                pass
        else:
            self._current_mode = "iframe"
            html = self._html(vid, start_sec, False)
            try:
                self.webview.loadDataWithBaseURL("https://www.youtube.com", html, "text/html", "utf-8", None)
            except Exception:
                try:
                    self.webview.loadData(html, "text/html", "utf-8")
                except Exception:
                    pass

    @run_on_ui_thread
    def seek_to(self, ms: int):
        if self.webview is None:
            return
        sec = max(0, int(ms / 1000))
        try:
            self.webview.evaluateJavascript(f"pymusicSeek({sec});", None)
        except Exception:
            pass
        try:
            self.webview.evaluateJavascript(
                f"var v=document.querySelector('video');if(v){{v.currentTime={sec};}}",
                None
            )
        except Exception:
            pass

    @run_on_ui_thread
    def pause(self):
        if self.webview is None:
            return
        try:
            self.webview.evaluateJavascript("pymusicPause();", None)
        except Exception:
            pass
        try:
            self.webview.evaluateJavascript(
                "var v=document.querySelector('video');if(v){v.pause();}",
                None
            )
        except Exception:
            pass

    @run_on_ui_thread
    def resume(self):
        if self.webview is None:
            return
        try:
            self.webview.evaluateJavascript("pymusicPlay();", None)
        except Exception:
            pass
        try:
            self.webview.evaluateJavascript(
                "var v=document.querySelector('video');if(v){v.play();}",
                None
            )
        except Exception:
            pass

    @run_on_ui_thread
    def stop(self):
        self._play_gen += 1
        if self.webview is None:
            return
        try:
            self.webview.loadUrl("about:blank")
        except Exception:
            pass
        try:
            self.webview.setVisibility(View.GONE)
        except Exception:
            pass

    @run_on_ui_thread
    def set_bounds(self, left: int, top: int, width: int, height: int) -> None:
        try:
            if self.webview is None:
                self.pending_bounds = (left, top, width, height)
                print("[VIDEO] set_bounds stored pending:", self.pending_bounds)
                return

            if width <= 0 or height <= 0:
                print("[VIDEO] set_bounds skip, non positive size:", width, height)
                return

            params = FrameLayoutLayoutParams(int(width), int(height))
            params.leftMargin = int(left)
            params.topMargin = int(top)
            self.webview.setLayoutParams(params)

            parent = self.webview.getParent()
            if parent is not None:
                try:
                    parent.bringChildToFront(self.webview)
                except Exception:
                    pass
                try:
                    parent.requestLayout()
                except Exception:
                    pass
                try:
                    parent.invalidate()
                except Exception:
                    pass
        except Exception as e:
            print(f"[VIDEO] set_bounds error: {e}")
