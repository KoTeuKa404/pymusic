# media_android.py
# -*- coding: utf-8 -*-

import os
import sys
import threading, socket
import time
from collections import deque
import traceback
from datetime import datetime

from jnius import autoclass, cast, PythonJavaClass, java_method
from android.runnable import run_on_ui_thread
from kivy.clock import Clock

# ===================== Android / Java classes =====================

# Core
PythonActivity      = autoclass('org.kivy.android.PythonActivity')
Context             = autoclass('android.content.Context')
Build_VERSION       = autoclass('android.os.Build$VERSION')
Handler             = autoclass('android.os.Handler')
Looper              = autoclass('android.os.Looper')

# Media
MediaPlayer              = autoclass('android.media.MediaPlayer')
MediaSession             = autoclass('android.media.session.MediaSession')
PlaybackState            = autoclass('android.media.session.PlaybackState')
PlaybackStateBuilder     = autoclass('android.media.session.PlaybackState$Builder')
MediaMetadata            = autoclass('android.media.MediaMetadata')
MediaMetadataBuilder     = autoclass('android.media.MediaMetadata$Builder')
AudioManager             = autoclass('android.media.AudioManager')
AudioAttributes          = autoclass('android.media.AudioAttributes')
AudioAttributesBuilder   = autoclass('android.media.AudioAttributes$Builder')
KeyEvent                 = autoclass('android.view.KeyEvent')

# URIs / Intents / PendingIntents
Uri                 = autoclass('android.net.Uri')
Intent              = autoclass('android.content.Intent')
PendingIntent       = autoclass('android.app.PendingIntent')

# Notifications (platform, БЕЗ AndroidX)
NotificationManager = autoclass('android.app.NotificationManager')
NotificationBuilder = autoclass('android.app.Notification$Builder')
try:
    NotificationChannel = autoclass('android.app.NotificationChannel')
except Exception:
    NotificationChannel = None
try:
    MediaStyle = autoclass('android.app.Notification$MediaStyle')
except Exception:
    MediaStyle = None
Notification        = autoclass('android.app.Notification')
NotificationActionBuilder = autoclass('android.app.Notification$Action$Builder')
Icon                = autoclass('android.graphics.drawable.Icon')
String              = autoclass('java.lang.String')

# System drawables
R_draw              = autoclass('android.R$drawable')

# Power / Network
PowerManager        = autoclass('android.os.PowerManager')
WifiManager         = autoclass('android.net.wifi.WifiManager')
ConnectivityManager = autoclass('android.net.ConnectivityManager')
NetworkCapabilities = autoclass('android.net.NetworkCapabilities')

# Misc
try:
    BitmapFactory   = autoclass('android.graphics.BitmapFactory')
except Exception:
    BitmapFactory = None
try:
    Bitmap = autoclass('android.graphics.Bitmap')
except Exception:
    Bitmap = None

# Views / layout / surface
FrameLayout         = autoclass('android.widget.FrameLayout')
FrameLayoutLayoutParams = autoclass('android.widget.FrameLayout$LayoutParams')
VideoSurfaceView    = autoclass('android.view.SurfaceView')
View                = autoclass('android.view.View')
try:
    Color           = autoclass('android.graphics.Color')
except Exception:
    Color           = None
try:
    WindowManagerLayoutParams = autoclass('android.view.WindowManager$LayoutParams')
except Exception:
    WindowManagerLayoutParams = None
ViewGroup           = autoclass('android.view.ViewGroup')
ViewGroupLayoutParams = autoclass('android.view.ViewGroup$LayoutParams')
WebView             = autoclass('android.webkit.WebView')
WebViewClient        = autoclass('android.webkit.WebViewClient')
WebChromeClient      = autoclass('android.webkit.WebChromeClient')
CookieManager        = autoclass('android.webkit.CookieManager')
try:
    SDLActivity     = autoclass('org.libsdl.app.SDLActivity')
except Exception:
    SDLActivity     = None

# HashMap для headers
HashMap             = autoclass('java.util.HashMap')

# ===================== Persistent diagnostics =====================
#
# Keep this in media_android.py (not in another *_fix.py). App-specific
# external storage survives process crashes and can be read using adb pull:
# /sdcard/Android/data/org.koteuka404.pymusic/files/diagnostics/
#
# App-private fallback is still persisted; debug APK users can extract it
# with adb run-as if external storage is unavailable.
import faulthandler
import logging

_DIAGNOSTIC_LOCK = threading.RLock()
_DIAG_MAX_BYTES = 2 * 1024 * 1024
_SESSION_MAX_BYTES = 2 * 1024 * 1024
_CRASH_MAX_REPORTS = 30
_SESSION_MAX_FILES = 14
_SESSION_ID = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + str(os.getpid())

try:
    _ctx = PythonActivity.mActivity
    _external = _ctx.getExternalFilesDir(None)
    _internal = _ctx.getFilesDir()
    _base_path = _external.getAbsolutePath() if _external else _internal.getAbsolutePath()
    LOG_DIR = os.path.join(_base_path, "diagnostics")
    os.makedirs(LOG_DIR, exist_ok=True)
    if not os.path.isdir(LOG_DIR):
        raise OSError("diagnostics directory unavailable")
except Exception:
    LOG_DIR = os.path.join(os.environ.get("ANDROID_PRIVATE") or os.getcwd(), "diagnostics")
    os.makedirs(LOG_DIR, exist_ok=True)

LOG_PATH = os.path.join(LOG_DIR, "pymusic_diag.txt")
SESSION_LOG_PATH = os.path.join(LOG_DIR, "session_" + _SESSION_ID + ".log")
_FAULT_LOG_PATH = os.path.join(LOG_DIR, "native_fatal_" + _SESSION_ID + ".log")
DEBUG_VERBOSE = True

_diag_stream = None
_session_stream = None
_diag_bytes = 0
_session_bytes = 0
_faulthandler_file = None
_crash_hooks_installed = False
_kivy_crash_handler = None
_standard_logging_handler = None
_warnings_original = None


def _prune_diagnostics():
    """Bound disk usage while never deleting current session/fault files."""
    try:
        entries = [
            os.path.join(LOG_DIR, name)
            for name in os.listdir(LOG_DIR)
            if name.startswith(("session_", "crash_python_", "native_fatal_"))
            and os.path.isfile(os.path.join(LOG_DIR, name))
        ]
        sessions = sorted(
            (p for p in entries if os.path.basename(p).startswith("session_")),
            key=lambda p: os.path.getmtime(p), reverse=True,
        )
        reports = sorted(
            (p for p in entries if not os.path.basename(p).startswith("session_")),
            key=lambda p: os.path.getmtime(p), reverse=True,
        )
        for group, keep in ((sessions, _SESSION_MAX_FILES), (reports, _CRASH_MAX_REPORTS)):
            for path in group[keep:]:
                if path not in (SESSION_LOG_PATH, _FAULT_LOG_PATH):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
    except Exception:
        pass


def _append_diagnostic_locked(value):
    global _diag_stream, _diag_bytes
    if _diag_stream is None:
        _diag_bytes = os.path.getsize(LOG_PATH) if os.path.exists(LOG_PATH) else 0
        _diag_stream = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    data_bytes = len(value.encode("utf-8", "replace"))
    if _diag_bytes + data_bytes > _DIAG_MAX_BYTES:
        _diag_stream.close()
        for i in range(3, 0, -1):
            previous = LOG_PATH + ("." + str(i - 1) if i > 1 else "")
            target = LOG_PATH + "." + str(i)
            if os.path.exists(previous):
                os.replace(previous, target)
        _diag_stream = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        _diag_bytes = 0
    _diag_stream.write(value)
    _diag_bytes += data_bytes


def _append_session(value):
    """Capture both print/stderr and error stacks, rotating even in long sessions."""
    global _session_stream, _session_bytes
    if not value:
        return
    try:
        with _DIAGNOSTIC_LOCK:
            if _session_stream is None:
                _session_bytes = os.path.getsize(SESSION_LOG_PATH) if os.path.exists(SESSION_LOG_PATH) else 0
                _session_stream = open(SESSION_LOG_PATH, "a", encoding="utf-8", buffering=1)
            length = len(value.encode("utf-8", "replace"))
            if _session_bytes + length > _SESSION_MAX_BYTES:
                _session_stream.close()
                if os.path.exists(SESSION_LOG_PATH):
                    os.replace(SESSION_LOG_PATH, SESSION_LOG_PATH + ".1")
                _session_stream = open(SESSION_LOG_PATH, "a", encoding="utf-8", buffering=1)
                _session_bytes = 0
            _session_stream.write(value)
            _session_bytes += length
    except Exception:
        pass


def log(msg: str):
    """Keep the existing app diagnostics log bounded and crash-persistent."""
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        value = f"{stamp} {msg}\n"
        with _DIAGNOSTIC_LOCK:
            _append_diagnostic_locked(value)
        _append_session(value)
    except Exception:
        pass


def vlog(msg: str):
    if DEBUG_VERBOSE:
        log(msg)


def _write_python_crash(source, exc_type, exc_value, exc_tb):
    """One separate fsynced report per Python/Kivy/thread crash."""
    try:
        trace = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        header = (
            f"=== PyMusic {source} ===\n"
            f"time={timestamp} pid={os.getpid()} thread={threading.current_thread().name}\n"
        )
        report = header + trace + "\n"
        _append_session(report)
        log(f"[CRASH] {source}: {exc_type.__name__}: {exc_value}")
        path = os.path.join(
            LOG_DIR,
            "crash_python_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            + "_" + str(os.getpid()) + ".log",
        )
        with _DIAGNOSTIC_LOCK:
            with open(path, "w", encoding="utf-8") as target:
                target.write(report)
                target.flush()
                os.fsync(target.fileno())
            _prune_diagnostics()
    except Exception:
        pass


class _PyMusicOutputMirror:
    """Mirror console/logcat messages without replacing their original sink."""

    def __init__(self, original):
        self._original = original
        self._pymusic_mirror = True

    def write(self, value):
        if not isinstance(value, str):
            value = str(value)
        try:
            if self._original is not None:
                self._original.write(value)
        except Exception:
            pass
        _append_session(value)
        return len(value)

    def flush(self):
        try:
            if self._original is not None:
                self._original.flush()
        except Exception:
            pass
        try:
            with _DIAGNOSTIC_LOCK:
                if _session_stream is not None:
                    _session_stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._original, name)


class _PersistentPythonLogHandler(logging.Handler):
    """Capture logging.warning/error/exception even without print() output."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s [%(threadName)s]: %(message)s"
        ))

    def emit(self, record):
        try:
            # logging.Formatter.format appends exc_info and stack_info.
            line = self.format(record) + "\n"
            with _DIAGNOSTIC_LOCK:
                _append_diagnostic_locked(line)
            _append_session(line)
        except Exception:
            # A diagnostic handler must never recurse into logging or stop UI.
            pass


def _install_standard_python_logging():
    global _standard_logging_handler, _warnings_original
    if _standard_logging_handler is not None:
        return
    handler = _PersistentPythonLogHandler()
    logging.getLogger().addHandler(handler)
    # Kivy uses its own logger, which some versions configure without
    # propagating records to the Python root logger.
    kivy_logger = logging.getLogger("kivy")
    if not kivy_logger.propagate:
        kivy_logger.addHandler(handler)
    _standard_logging_handler = handler
    try:
        import warnings
        _warnings_original = warnings.showwarning

        def _record_warning(message, category, filename, lineno, file=None, line=None):
            try:
                detail = f"{filename}:{lineno}: {category.__name__}: {message}"
                _append_session("[PYTHON-WARNING] " + detail + "\n")
            except Exception:
                pass
            return _warnings_original(message, category, filename, lineno, file=file, line=line)

        warnings.showwarning = _record_warning
    except Exception:
        pass


def _install_crash_hooks():
    global _faulthandler_file, _crash_hooks_installed
    if _crash_hooks_installed:
        return
    _crash_hooks_installed = True
    _install_standard_python_logging()
    previous_sys_hook = sys.excepthook

    def _sys_excepthook(exc_type, exc_value, exc_tb):
        _write_python_crash("uncaught main exception", exc_type, exc_value, exc_tb)
        try:
            previous_sys_hook(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    sys.excepthook = _sys_excepthook

    if hasattr(threading, "excepthook"):
        previous_thread_hook = threading.excepthook

        def _thread_excepthook(args):
            _write_python_crash(
                "uncaught thread " + str(getattr(args.thread, "name", "unknown")),
                args.exc_type, args.exc_value, args.exc_traceback,
            )
            try:
                previous_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_excepthook

    if hasattr(sys, "unraisablehook"):
        previous_unraisable = sys.unraisablehook

        def _unraisable_hook(args):
            _write_python_crash(
                "unraisable exception " + str(getattr(args, "err_msg", "") or ""),
                args.exc_type, args.exc_value, args.exc_traceback,
            )
            try:
                previous_unraisable(args)
            except Exception:
                pass

        sys.unraisablehook = _unraisable_hook

    if not getattr(sys.stdout, "_pymusic_mirror", False) and sys.stdout is not None:
        sys.stdout = _PyMusicOutputMirror(sys.stdout)
    if not getattr(sys.stderr, "_pymusic_mirror", False) and sys.stderr is not None:
        sys.stderr = _PyMusicOutputMirror(sys.stderr)

    # The C-level signal handler needs its own never-rotated file descriptor.
    # It can save fatal Python/C extension stack traces for SIGSEGV/SIGABRT.
    try:
        _faulthandler_file = open(_FAULT_LOG_PATH, "a", buffering=1, encoding="utf-8")
        _faulthandler_file.write(
            f"PyMusic native fault capture started {datetime.now().isoformat()} pid={os.getpid()}\n"
        )
        _faulthandler_file.flush()
        faulthandler.enable(file=_faulthandler_file, all_threads=True)
        log("[CRASH] native faulthandler active")
    except Exception as exc:
        log(f"[CRASH] native faulthandler unavailable: {exc}")

    _prune_diagnostics()
    log(f"[CRASH] persistent diagnostics dir: {LOG_DIR}")
    log(f"[CRASH] session log: {SESSION_LOG_PATH}")
    log("[CRASH] Python logging WARNING/ERROR and warnings mirror active")


def install_kivy_exception_logging():
    """Capture Kivy Clock/UI exceptions without swallowing them."""
    global _kivy_crash_handler
    if _kivy_crash_handler is not None:
        return
    try:
        from kivy.base import ExceptionHandler, ExceptionManager

        class PyMusicKivyExceptionHandler(ExceptionHandler):
            def handle_exception(self, inst):
                _write_python_crash("Kivy UI/Clock exception", type(inst), inst, inst.__traceback__)
                return ExceptionManager.RAISE

        _kivy_crash_handler = PyMusicKivyExceptionHandler()
        ExceptionManager.add_handler(_kivy_crash_handler)
        log("[CRASH] Kivy exception logging active")
    except Exception as exc:
        log(f"[CRASH] Kivy exception hook unavailable: {exc}")


_install_crash_hooks()

# ===================== Globals / Context =====================

activity   = PythonActivity.mActivity
pm         = activity.getSystemService(Context.POWER_SERVICE)
wake_lock  = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, 'PyMusic::WakeLock')
wifi       = activity.getSystemService(Context.WIFI_SERVICE)
wifi_lock  = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "PyMusicWifiLock")

android_player = None   # основний плеєр для аудіо
is_playing     = False
_mp_prepared   = False
_mp_volume     = 1.0
_mp_state_lock = threading.RLock()
_mp_generation = 0
_mp_listeners = None  # Strong refs to PythonJavaClass callbacks for the active player.
# Android's MediaPlayer event queue can invoke a listener *after* release().
# Retain a bounded number of detached PythonJavaClass proxies until queued
# callbacks have drained; otherwise PyJNIus can reuse a dead proxy pointer.
_mp_retired_listeners = deque(maxlen=64)


def _mp_retire_listeners(listeners):
    if listeners:
        _mp_retired_listeners.append(listeners)


@run_on_ui_thread
def apply_light_system_bars():
    """Робить системний status/navigation bar світлим, щоб кнопки Android були видимі."""
    try:
        act = PythonActivity.mActivity
        window = act.getWindow()

        try:
            if WindowManagerLayoutParams is not None:
                window.clearFlags(
                    WindowManagerLayoutParams.FLAG_TRANSLUCENT_STATUS
                    | WindowManagerLayoutParams.FLAG_TRANSLUCENT_NAVIGATION
                )
                window.addFlags(WindowManagerLayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS)
        except Exception:
            pass

        try:
            if Color is not None:
                window.setStatusBarColor(Color.WHITE)
                window.setNavigationBarColor(Color.WHITE)
        except Exception:
            pass

        try:
            decor = window.getDecorView()
            flags = int(decor.getSystemUiVisibility() or 0)

            # Не ховаємо системні кнопки. Нам потрібен звичайний Android navigation bar.
            for name in (
                "SYSTEM_UI_FLAG_HIDE_NAVIGATION",
                "SYSTEM_UI_FLAG_FULLSCREEN",
                "SYSTEM_UI_FLAG_IMMERSIVE",
                "SYSTEM_UI_FLAG_IMMERSIVE_STICKY",
            ):
                try:
                    flags &= ~int(getattr(View, name))
                except Exception:
                    pass

            if Build_VERSION.SDK_INT >= 23:
                flags |= int(getattr(View, "SYSTEM_UI_FLAG_LIGHT_STATUS_BAR", 8192))
            if Build_VERSION.SDK_INT >= 26:
                flags |= int(getattr(View, "SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR", 16))

            decor.setSystemUiVisibility(flags)
        except Exception:
            pass

        try:
            log("[UI] light system bars applied")
        except Exception:
            pass
    except Exception as e:
        try:
            log(f"[UI] light system bars err: {e}")
        except Exception:
            pass

def _is_prepared():
    return bool(android_player) and bool(_mp_prepared)

# ===================== Video overlay (SurfaceView) =====================

_video_container = None
_video_surface   = None
_video_shown     = False

# ===================== WebView overlay (YouTube UI) =====================

_webview_container = None
_webview = None
_webview_client = None
_webview_shown = False
_webview_owner = None
_web_url_handler = None
_mode_handler = None

def _force_mobile_youtube_url(url: str | None) -> str | None:
    try:
        u = str(url or "").strip()
        if not u:
            return url
        from urllib.parse import urlparse, urlunparse
        p = urlparse(u)
        host = (p.netloc or "").lower()
        if host in ("youtube.com", "www.youtube.com"):
            p = p._replace(netloc="m.youtube.com")
            return urlunparse(p)
        if host == "youtu.be":
            vid = (p.path or "").strip("/")
            if vid:
                q = p.query or ""
                return f"https://m.youtube.com/watch?v={vid}" + (f"&{q}" if q else "")
        return u
    except Exception:
        return url


@run_on_ui_thread
def _webview_stop_media():
    try:
        if _webview is None:
            return
        js = (
            "(function(){"
            "try{"
            "var vids=document.querySelectorAll('video,audio');"
            "for(var i=0;i<vids.length;i++){"
            "try{vids[i].pause();}catch(e){}"
            "try{vids[i].muted=true;}catch(e){}"
            "try{vids[i].volume=0;}catch(e){}"
            "}"
            "}catch(e){}"
            "})();"
        )
        try:
            _webview.evaluateJavascript(js, None)
        except Exception:
            try:
                _webview.loadUrl("javascript:" + js)
            except Exception:
                pass
    except Exception as e:
        log(f"[WEB] stop media err: {e}")


def _set_sdl_surface_visible(show: bool):
    try:
        if SDLActivity is None:
            return
        surface = getattr(SDLActivity, "mSurface", None)
        if surface is None:
            return
        surface.setVisibility(View.VISIBLE if show else View.GONE)
    except Exception as e:
        log(f"[WEB] set SDL surface err: {e}")


def _set_surface_views_visible(show: bool):
    try:
        act = PythonActivity.mActivity
        root = act.getWindow().getDecorView()
    except Exception as e:
        log(f"[WEB] decor view err: {e}")
        return

    def _walk(v):
        try:
            name = str(v.getClass().getName())
            if "Surface" in name:
                v.setVisibility(View.VISIBLE if show else View.GONE)
        except Exception:
            pass
        try:
            count = v.getChildCount()
        except Exception:
            return
        for i in range(int(count)):
            try:
                _walk(v.getChildAt(i))
            except Exception:
                pass

    _walk(root)


def _dp(px: int) -> int:
    try:
        metrics = activity.getResources().getDisplayMetrics()
        return int(px * float(metrics.density))
    except Exception:
        return int(px)


def _dispatch_mode(mode: str):
    try:
        try:
            print(f"[WEB] mode {mode}")
        except Exception:
            pass
        log(f"[WEB] mode {mode}")
        # Never hide a native WebView before ScreenManager chooses the
        # destination. Swipe modes (e.g. "swipe_left") are not screen names,
        # and Web ↔ Shorts reuses the exact same Android WebView instance.
        # Eager hide here caused a white screen on the Redmi:
        # hidden -> shown -> hidden within ~50 ms. on_pre_leave owns hide.
        cb = _mode_handler
        if callable(cb):
            Clock.schedule_once(lambda dt: cb(mode), 0)
            return
        try:
            from kivy.app import App
            app = App.get_running_app()
            root = getattr(app, "root", None)
            if root and hasattr(root, "set_screen"):
                Clock.schedule_once(lambda dt: root.set_screen(mode), 0)
                return
        except Exception as e:
            log(f"[WEB] mode fallback err: {e}")
        log("[WEB] mode ignored (no handler)")
    except Exception as e:
        log(f"[WEB] mode dispatch err: {e}")


def _is_youtube_playback_browse_url(url: str) -> bool:
    """True only for Music albums/playlists/mixes. Channel/author browse URLs must open in WebView."""
    if not url:
        return False
    try:
        from urllib.parse import urlparse
        p = urlparse(str(url))
        path = p.path or ""
        marker = "/browse/"
        if marker not in path:
            return False
        browse_id = path.split(marker, 1)[1].split("/", 1)[0].split("?", 1)[0]
        if not browse_id:
            return False
        if browse_id.startswith("UC") or browse_id.startswith("@"):
            return False
        return browse_id.startswith(("MPRE", "OLAK5uy", "VL", "PL", "RD"))
    except Exception:
        u = str(url).lower()
        return (
            any(x in u for x in ("/browse/mpre", "/browse/olak5uy", "/browse/vl", "/browse/pl", "/browse/rd"))
            and "/browse/uc" not in u
        )


def _is_youtube_watch_url(url: str) -> bool:
    if not url:
        return False
    u = url.lower()
    return (
        "youtube.com/watch" in u
        or "m.youtube.com/watch" in u
        or "music.youtube.com/watch" in u
        or "youtube.com/playlist" in u
        or "m.youtube.com/playlist" in u
        or "music.youtube.com/playlist" in u
        or _is_youtube_playback_browse_url(url)
        or "youtu.be/" in u
        or "youtube.com/shorts/" in u
        or "m.youtube.com/shorts/" in u
        or "youtube.com/live/" in u
        or "m.youtube.com/live/" in u
    )


_web_dispatch_lock = threading.Lock()
_web_dispatch_last = ("", 0.0)


def _should_dispatch_webview_video(url: str) -> bool:
    """Collapse duplicate WebView/on_new_intent callbacks for one user tap."""
    global _web_dispatch_last
    try:
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(str(url or ""))
        query = parse_qs(parsed.query or "")
        video_id = str((query.get("v") or [""])[0] or "")
        playlist_id = str((query.get("list") or [""])[0] or "")
        # Identical playback intent with different tracking parameters is
        # still the same selection; a playlist ID changes that selection.
        key = ("watch", video_id, playlist_id) if video_id else (
            parsed.netloc.lower(), parsed.path, parsed.query
        )
        now = time.monotonic()
        with _web_dispatch_lock:
            old_key, old_ts = _web_dispatch_last
            if key == old_key and (now - old_ts) < 1.5:
                return False
            _web_dispatch_last = (key, now)
        return True
    except Exception:
        # On unexpected parsing failures, keep navigation functional.
        return True


def _dispatch_webview_video(url: str):
    try:
        if not _should_dispatch_webview_video(url):
            return
        try:
            print(f"[WEB] dispatch url {url}")
        except Exception:
            pass
        cb = _web_url_handler
        if cb is None and _webview_owner is not None:
            cb = getattr(_webview_owner, "_webview_play", None)
        if callable(cb):
            Clock.schedule_once(lambda dt: cb(url), 0)
        else:
            try:
                print("[WEB] dispatch skipped (no handler)")
            except Exception:
                pass
    except Exception as e:
        log(f"[WEB] dispatch err: {e}")


class _PyWebViewClient(PythonJavaClass):
    __javabase__ = 'android/webkit/WebViewClient'
    __javacontext__ = 'app'

    @java_method('(Landroid/webkit/WebView;Ljava/lang/String;)Z')
    def shouldOverrideUrlLoading(self, view, url):
        try:
            u = str(url) if url is not None else ""
            if _is_youtube_watch_url(u):
                log(f"[WEB] intercept {u}")
                _dispatch_webview_video(u)
                return True
        except Exception as e:
            log(f"[WEB] shouldOverrideUrlLoading err: {e}")
        return False


@run_on_ui_thread
def webview_create():
    global _webview_container, _webview, _webview_client
    try:
        if _webview_container is not None and _webview is not None:
            return
        act = PythonActivity.mActivity
        ctx = cast('android.content.Context', act)
        _webview_container = FrameLayout(ctx)
        lp = ViewGroupLayoutParams(ViewGroupLayoutParams.MATCH_PARENT,
                                   ViewGroupLayoutParams.MATCH_PARENT)
        _webview_container.setLayoutParams(lp)
        _webview_container.setVisibility(View.GONE)
        try:
            _webview_container.setBackgroundColor(0xFFFFFFFF)
        except Exception:
            pass

        _webview = WebView(ctx)
        web_lp = FrameLayoutLayoutParams(
            ViewGroupLayoutParams.MATCH_PARENT,
            ViewGroupLayoutParams.MATCH_PARENT
        )
        web_lp.topMargin = 0
        web_lp.bottomMargin = 0
        _webview.setLayoutParams(web_lp)

        settings = _webview.getSettings()
        settings.setJavaScriptEnabled(True)
        settings.setDomStorageEnabled(True)
        try:
            _webview.setLayerType(View.LAYER_TYPE_HARDWARE, None)
        except Exception:
            pass
        try:
            settings.setMediaPlaybackRequiresUserGesture(False)
        except Exception:
            pass
        try:
            settings.setJavaScriptCanOpenWindowsAutomatically(True)
        except Exception:
            pass
        try:
            settings.setUseWideViewPort(True)
            settings.setLoadWithOverviewMode(True)
        except Exception:
            pass

        try:
            cookies = CookieManager.getInstance()
            cookies.setAcceptCookie(True)
            if Build_VERSION.SDK_INT >= 21:
                cookies.setAcceptThirdPartyCookies(_webview, True)
        except Exception:
            pass

        _ensure_action_constants()
        try:
            java_pkg = os.environ.get("MEDIAKEY_JAVA_PACKAGE") or _ACTION_PREFIX
            JavaWvCb = autoclass(f"{java_pkg}.WebViewClientBridge")
            _webview_client = JavaWvCb(act, _webview)
            _webview.setWebViewClient(_webview_client)
            log("[WEB] WebViewClientBridge set")
        except Exception as e:
            log(f"[WEB] WebViewClientBridge err: {e}")
            _webview_client = None
        try:
            _webview.setWebChromeClient(WebChromeClient())
        except Exception:
            pass

        _webview_container.addView(_webview)
        act.addContentView(_webview_container, lp)
        try:
            _webview_container.bringToFront()
            _webview.bringToFront()
        except Exception:
            pass
        log("[WEB] WebView created")
    except Exception as e:
        log(f"[WEB] create err: {e}")


@run_on_ui_thread
def webview_show(url: str | None = None):
    global _webview_shown
    try:
        webview_create()
        if _webview_container is None or _webview is None:
            return
        try:
            lp = cast('android.widget.FrameLayout$LayoutParams', _webview.getLayoutParams())
            lp.bottomMargin = 0
            _webview.setLayoutParams(lp)
        except Exception:
            pass
        # State flags may be stale after Activity background/restore. Trust
        # the actual Android view tree rather than blindly skipping show.
        try:
            visible = _webview_container.getVisibility() == View.VISIBLE
        except Exception:
            visible = False
        # Always repair native z-order on return; another surface can have
        # covered this view even while its visibility flag remained VISIBLE.
        _webview_container.setVisibility(View.VISIBLE)
        _webview_shown = True
        try:
            _webview.resumeTimers()
            _webview.onResume()
        except Exception:
            pass
        try:
            _webview_container.bringToFront()
            _webview.bringToFront()
        except Exception:
            pass
        # WebView is a full-screen native View brought to front above SDL.
        # Keep the Kivy SDL surface alive underneath: setting it GONE causes
        # surfaceDestroyed/surfaceCreated and an expensive EGL/texture rebuild
        # on some phones every time users switch between UI and Web/YT.
        if url:
            _webview.loadUrl(_force_mobile_youtube_url(url) or url)
        elif str(_webview.getUrl() or "").strip().lower() in ("", "about:blank"):
            _webview.loadUrl("https://m.youtube.com/")
        log("[WEB] WebView shown")
    except Exception as e:
        log(f"[WEB] show err: {e}")


@run_on_ui_thread
def webview_hide():
    global _webview_shown
    try:
        # Screens change before the native UI thread always processes the
        # request; duplicate hide calls must not re-run JavaScript/media
        # cleanup or toggle SDL layers again.
        if _webview_container is None:
            return
        try:
            native_visible = _webview_container.getVisibility() == View.VISIBLE
        except Exception:
            native_visible = bool(_webview_shown)
        # After a navigation/lifecycle race _webview_shown can be false while
        # the full-screen Java View remains visible *above* Kivy+SurfaceView.
        # The entire video and all touch buttons then appear frozen.
        if native_visible:
            try:
                _webview_stop_media()
            except Exception:
                pass
        _webview_container.setVisibility(View.GONE)
        _webview_shown = False
        try:
            if _webview is not None:
                _webview.onPause()
                _webview.pauseTimers()
        except Exception:
            pass
        # SDL was never detached; simply hide the native WebView layer.
        log("[WEB] WebView hidden")
    except Exception as e:
        log(f"[WEB] hide err: {e}")


@run_on_ui_thread
def webview_set_background(background):
    # WebView timers are process-wide. Resume only when our native browser
    # is actually visible; hidden YouTube pages must not run JS timers.
    try:
        if _webview is None:
            return
        if background or not _webview_shown:
            _webview.onPause()
            _webview.pauseTimers()
        else:
            _webview.resumeTimers()
            _webview.onResume()
    except Exception:
        pass


@run_on_ui_thread
def webview_load(url: str):
    try:
        if _webview is None:
            webview_create()
        if _webview is None:
            return
        _webview.loadUrl(_force_mobile_youtube_url(url) or url)
    except Exception as e:
        log(f"[WEB] load err: {e}")


def bind_webview_action_router(owner):
    global _webview_owner
    _webview_owner = owner
    global _web_url_handler
    try:
        _web_url_handler = getattr(owner, "_webview_play", None)
    except Exception:
        _web_url_handler = None


def bind_mode_router(handler):
    global _mode_handler
    _mode_handler = handler


# окремий MediaPlayer тільки для відео (без звуку)
video_player          = None
_video_prepared_video = False
_video_listeners      = None

# ===================== AudioAttributes for "music" =====================

_audio_attrs = None


def _ensure_audio_attrs():
    """USAGE_MEDIA + CONTENT_TYPE_MUSIC used for player and MediaSession local playback."""
    global _audio_attrs
    if _audio_attrs is None:
        _audio_attrs = (AudioAttributesBuilder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build())
    return _audio_attrs

# ===================== Network check =====================

def is_network_available():
    """Only report offline when Android confirms no usable network.

    A previous fallback attempted TCP to 1.1.1.1:53, which many carriers
    block independently of HTTPS. That wrongly paused background playback.
    ACCESS_NETWORK_STATE is now explicitly declared in buildozer.spec.
    Unknown connectivity (permission/API/transient error) is *not* offline;
    let MediaPlayer handle actual HTTP failures instead.
    """
    try:
        cm = activity.getSystemService(Context.CONNECTIVITY_SERVICE)
        if cm is None:
            return True
        net = cm.getActiveNetwork()
        if net is not None:
            caps = cm.getNetworkCapabilities(net)
            if caps is None:
                return True
            try:
                if caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET):
                    return True
            except Exception:
                pass
            try:
                return bool(caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED))
            except Exception:
                return True

        # Fallback for API 21/22 and transient getActiveNetwork() == None.
        try:
            info = cm.getActiveNetworkInfo()
            if info is not None:
                return bool(info.isConnected())
        except Exception:
            # Older APIs/permission failure: unknown must not silently block
            # all streaming and network recovery forever.
            return True
        return False
    except Exception:
        # Do not use external DNS ports or hardcode Google DNS here.
        return True


def is_metered_connection() -> bool:
    """True for mobile/capped networks as reported by Android.

    Do not poll the internet or rely on Wi-Fi SSIDs; Android's metering
    policy also handles user-marked metered Wi-Fi and roaming.
    """
    try:
        cm = activity.getSystemService(Context.CONNECTIVITY_SERVICE)
        return bool(cm.isActiveNetworkMetered())
    except Exception:
        # Preserve the previous video defaults on unsupported devices.
        return False


# ===================== MediaPlayer listeners =====================

class OnCompletionListener(PythonJavaClass):
    __javainterfaces__ = ['android/media/MediaPlayer$OnCompletionListener']
    __javacontext__ = 'app'

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    @java_method('(Landroid/media/MediaPlayer;)V')
    def onCompletion(self, mp):
        threading.Thread(target=self.callback, daemon=True).start()


class OnPreparedListener(PythonJavaClass):
    __javainterfaces__ = ['android/media/MediaPlayer$OnPreparedListener']
    __javacontext__ = 'app'

    def __init__(self, callback, player):
        super().__init__()
        self.callback = callback
        # A JNI callback parameter is only valid during that callback. Keep
        # the Python-owned MediaPlayer proxy, never pass the borrowed mp to
        # a new thread after the JNI frame has returned.
        self.player = player

    @java_method('(Landroid/media/MediaPlayer;)V')
    def onPrepared(self, _mp):
        threading.Thread(target=self.callback, args=(self.player,), daemon=True).start()


class OnErrorListener(PythonJavaClass):
    __javainterfaces__ = ['android/media/MediaPlayer$OnErrorListener']
    __javacontext__ = 'app'

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    @java_method('(Landroid/media/MediaPlayer;II)Z')
    def onError(self, mp, what, extra):
        threading.Thread(target=lambda: self.callback(what, extra), daemon=True).start()
        return True


class OnInfoListener(PythonJavaClass):
    __javainterfaces__ = ['android/media/MediaPlayer$OnInfoListener']
    __javacontext__ = 'app'

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    @java_method('(Landroid/media/MediaPlayer;II)Z')
    def onInfo(self, mp, what, extra):
        threading.Thread(target=lambda: self.callback(what, extra), daemon=True).start()
        return False

# ===================== Wake/WiFi locks =====================

def _set_playback_foreground(active):
    try:
        service = autoclass("org.koteuka404.pymusic.PlaybackForegroundService")
        service.setPlaybackActive(activity, bool(active))
    except Exception as exc:
        log(f"[FGS] playback service unavailable: {type(exc).__name__}")


def acquire_wake_lock():
    _set_playback_foreground(True)
    try:
        if not wake_lock.isHeld():
            wake_lock.acquire()
        if not wifi_lock.isHeld():
            wifi_lock.acquire()
        log("[LOCK] acquired")
    except Exception as e:
        log(f"[LOCK] acquire error: {e}")


def release_wake_lock():
    _set_playback_foreground(False)
    try:
        if wake_lock.isHeld():
            wake_lock.release()
        if wifi_lock.isHeld():
            wifi_lock.release()
        log("[LOCK] released")
    except Exception as e:
        log(f"[LOCK] release error: {e}")

# ===================== MediaPlayer wrappers (audio) =====================

def _mp_detach_listeners(player):
    """Detach callbacks before releasing a MediaPlayer JNI proxy."""
    if player is None:
        return
    for name in ("setOnPreparedListener", "setOnCompletionListener",
                 "setOnErrorListener", "setOnInfoListener"):
        try:
            getattr(player, name)(None)
        except Exception:
            pass


@run_on_ui_thread
def _mp_create_set_source_and_prepare_async(audio_url, headers, on_prepared, on_completed, on_error, on_info,
                                            request_current=None, prepare_timeout=0.0):
    global android_player, _mp_prepared, is_playing, _mp_volume
    global _mp_listeners, _mp_generation
    # fast_track_switch_v9 can invalidate the current player from another
    # Python thread. Hold the same lock until this new player is registered.
    with _mp_state_lock:
        if request_current is not None and not request_current():
            return
        old_player = android_player
        old_listeners = _mp_listeners
        android_player = None
        _mp_listeners = None
        _mp_generation += 1
        generation = _mp_generation
        _mp_prepared = False
        is_playing = False
        if old_player is not None:
            _mp_detach_listeners(old_player)
            try:
                old_player.release()
            except Exception as exc:
                log(f"[MP] old player release error: {exc}")
        # Keep detached proxies for pending native events, including callbacks
        # already posted by MediaPlayer before release().
        _mp_retire_listeners(old_listeners)
        old_listeners = None

        player = None
        native_started = time.monotonic()
        try:
            player = MediaPlayer()
            android_player = player
            try:
                player.setAudioAttributes(_ensure_audio_attrs())
            except Exception as exc:
                log(f"[MP] setAudioAttributes err: {exc}")
            try:
                player.setVolume(float(_mp_volume), float(_mp_volume))
            except Exception:
                pass

            # Claim prepare/error exactly once. A late native callback from
            # a timed-out source cannot start a replacement track.
            prepare_lock = threading.Lock()
            prepare_state = {"status": "pending"}
            prepare_done = threading.Event()

            def is_current():
                return (android_player is player and _mp_generation == generation
                        and (request_current is None or request_current()))

            def prepared_callback(_stable_player):
                global _mp_prepared
                with prepare_lock:
                    if not is_current() or prepare_state["status"] != "pending":
                        return
                    prepare_state["status"] = "ready"
                    _mp_prepared = True
                    prepare_done.set()
                log(
                    f"[LATENCY] native MediaPlayer prepared in "
                    f"{time.monotonic() - native_started:.2f}s"
                )
                if on_prepared:
                    on_prepared(player)

            def completed_callback():
                if is_current() and prepare_state["status"] == "ready" and on_completed:
                    on_completed()

            def error_callback(what, extra, *, timeout=False):
                global _mp_prepared
                with prepare_lock:
                    if not is_current() or prepare_state["status"] == "failed":
                        return
                    if timeout and prepare_state["status"] != "pending":
                        return
                    prepare_state["status"] = "failed"
                    _mp_prepared = False
                    prepare_done.set()
                log(
                    f"[LATENCY] native error after "
                    f"{time.monotonic() - native_started:.2f}s "
                    f"what={what} extra={extra}"
                )
                if on_error and is_current():
                    on_error(what, extra)

            def info_callback(what, extra):
                if is_current() and prepare_state["status"] != "failed" and on_info:
                    on_info(what, extra)

            def prepare_watchdog():
                if not prepare_done.wait(float(prepare_timeout)):
                    error_callback(-110, -110, timeout=True)

            prepared = OnPreparedListener(prepared_callback, player)
            completed = OnCompletionListener(completed_callback)
            error = OnErrorListener(error_callback)
            info = OnInfoListener(info_callback)
            # Do not store Python attributes on a Java proxy. Keeping strong
            # Python refs prevents premature proxy reuse/callback confusion.
            _mp_listeners = (prepared, completed, error, info)
            player.setOnPreparedListener(prepared)
            player.setOnCompletionListener(completed)
            player.setOnErrorListener(error)
            player.setOnInfoListener(info)

            ctx = cast('android.content.Context', PythonActivity.mActivity)
            if headers:
                player.setDataSource(ctx, Uri.parse(audio_url), headers)
            else:
                player.setDataSource(ctx, Uri.parse(audio_url))
            player.prepareAsync()
            if prepare_timeout > 0:
                threading.Thread(target=prepare_watchdog, name="pymusic-native-prepare-timeout",
                                 daemon=True).start()
            log(
                f"[media_android] MediaPlayer preparing async "
                f"source_setup={time.monotonic() - native_started:.2f}s"
            )
        except Exception as exc:
            log(f"[MP] prepareAsync error: {exc}")
            if player is not None:
                _mp_detach_listeners(player)
                try:
                    player.release()
                except Exception:
                    pass
            if android_player is player:
                _mp_retire_listeners(_mp_listeners)
                android_player = None
                _mp_listeners = None
                _mp_prepared = False
            if on_error and (request_current is None or request_current()):
                # setDataSource/prepareAsync can fail synchronously, without
                # the native OnErrorListener ever being called.
                threading.Thread(target=lambda: on_error(-1004, 0),
                                 name="pymusic-source-setup-failed", daemon=True).start()


@run_on_ui_thread
def _mp_set_looping(expected_player, enabled_provider):
    """Apply the latest repeat intent only to the same prepared decoder."""
    with _mp_state_lock:
        if expected_player is None or android_player is not expected_player or not _mp_prepared:
            return
        try:
            enabled = bool(enabled_provider())
            if bool(expected_player.isLooping()) != enabled:
                expected_player.setLooping(enabled)
                log(f"[MP] local repeat={enabled}")
        except Exception as exc:
            log(f"[MP] setLooping err: {type(exc).__name__}")


@run_on_ui_thread
def _mp_pause():
    global android_player, is_playing
    if android_player and android_player.isPlaying():
        android_player.pause()
        is_playing = False
        vlog("[MP] pause()")


@run_on_ui_thread
def _mp_start():
    global android_player, is_playing, _mp_prepared
    if android_player and _mp_prepared:
        try:
            android_player.start()
            is_playing = True
            vlog("[MP] start()")
        except Exception as e:
            log(f"[MP] start err: {e}")
    else:
        log("[MP] start ignored (not prepared)")


@run_on_ui_thread
def _mp_set_volume(vol: float):
    global android_player, _mp_volume
    try:
        _mp_volume = float(vol)
        if android_player:
            android_player.setVolume(_mp_volume, _mp_volume)
    except Exception as e:
        log(f"[MP] setVolume err: {e}")


@run_on_ui_thread
def _mp_seek_to(ms):
    global android_player, _mp_prepared
    if android_player and _mp_prepared:
        try:
            android_player.seekTo(int(ms))
            vlog(f"[MP] seekTo {ms}ms")
        except Exception as e:
            log(f"[MP] seek err: {e}")
    else:
        log("[MP] seek ignored (not prepared)")


@run_on_ui_thread
def _mp_reset_release():
    global android_player, is_playing, _mp_prepared, _mp_listeners, _mp_generation
    with _mp_state_lock:
        player, listeners = android_player, _mp_listeners
        android_player = None
        _mp_listeners = None
        _mp_generation += 1
        is_playing = False
        _mp_prepared = False
        if player is not None:
            _mp_detach_listeners(player)
            try:
                player.release()
                log("[media_android] MediaPlayer released")
            except Exception as exc:
                log(f"[MP] release err: {exc}")
        # Keep listeners alive until Android's queued JNI events have drained.
        _mp_retire_listeners(listeners)
        listeners = None

# ===================== Notifications / MediaStyle =====================

_ACTION_PREFIX = None
ACTION_PREV = None
ACTION_PLAY = None
ACTION_PAUSE = None
ACTION_TOGGLE = None
ACTION_NEXT = None
ACTION_REPEAT = None
ACTION_FAVORITE = None
ACTION_SEEK = None
ACTION_WEB_URL = None
ACTION_WEB_MODE = None
ACTION_OPEN_PLAYER = None


def _ensure_action_constants():
    global _ACTION_PREFIX, ACTION_PREV, ACTION_PLAY, ACTION_PAUSE, ACTION_TOGGLE, ACTION_NEXT, ACTION_REPEAT, ACTION_FAVORITE, ACTION_SEEK, ACTION_WEB_URL, ACTION_WEB_MODE, ACTION_OPEN_PLAYER
    if _ACTION_PREFIX:
        return
    try:
        _ACTION_PREFIX = os.environ.get("MEDIAKEY_ACTION_PREFIX")
    except Exception:
        _ACTION_PREFIX = None
    if not _ACTION_PREFIX:
        try:
            _ACTION_PREFIX = PythonActivity.mActivity.getPackageName()
        except Exception:
            _ACTION_PREFIX = "org.koteuka404.pymusic"
    ACTION_PREV = f"{_ACTION_PREFIX}.PREV"
    ACTION_PLAY = f"{_ACTION_PREFIX}.PLAY"
    ACTION_PAUSE = f"{_ACTION_PREFIX}.PAUSE"
    ACTION_TOGGLE = f"{_ACTION_PREFIX}.TOGGLE"
    ACTION_NEXT = f"{_ACTION_PREFIX}.NEXT"
    ACTION_REPEAT = f"{_ACTION_PREFIX}.REPEAT"
    ACTION_FAVORITE = f"{_ACTION_PREFIX}.FAVORITE"
    ACTION_SEEK = f"{_ACTION_PREFIX}.SEEK"
    ACTION_WEB_URL = f"{_ACTION_PREFIX}.WEB_URL"
    ACTION_WEB_MODE = f"{_ACTION_PREFIX}.WEB_MODE"
    ACTION_OPEN_PLAYER = f"{_ACTION_PREFIX}.OPEN_PLAYER"

NOTIF_CHANNEL_ID   = "pymusic_player"
NOTIF_CHANNEL_NAME = "PyMusic Player"
NOTIF_ID           = 4242

# Android 13 derives Quick Settings media controls from PlaybackState.
# Rebuilding a notification every ~1s despite no content changes thrashes
# MIUI's notification and UI threads. Cache only the published UI signature,
# never playback data or signed media URLs.
_LAST_NOTIFICATION_SIGNATURE = None
_LAST_MEDIA_STATE_DETAILS = None


_ART_BITMAP_CACHE = {}


def _load_bitmap(path: str):
    """Decode cached artwork at a safe size for Android Binder/MediaSession."""
    if not path or not BitmapFactory or not os.path.isfile(path):
        return None
    try:
        key = (path, os.path.getmtime(path))
        cached = _ART_BITMAP_CACHE.get(key)
        if cached is not None:
            return cached
        bmp = BitmapFactory.decodeFile(path)
        if bmp is None:
            return None
        try:
            width = int(bmp.getWidth())
            height = int(bmp.getHeight())
            max_side = max(width, height)
            if Bitmap is not None and max_side > 512:
                scale = 512.0 / max_side
                bmp = Bitmap.createScaledBitmap(
                    bmp, max(1, int(width * scale)),
                    max(1, int(height * scale)), True
                )
        except Exception:
            pass
        if len(_ART_BITMAP_CACHE) >= 5:
            _ART_BITMAP_CACHE.pop(next(iter(_ART_BITMAP_CACHE)))
        _ART_BITMAP_CACHE[key] = bmp
        return bmp
    except Exception as exc:
        log(f"[ART] decode failed: {exc}")
        return None


_ACTION_DRAWABLE_NAMES = frozenset((
    "pymusic_repeat", "pymusic_repeat_active",
    "pymusic_favorite", "pymusic_favorite_active",
))


def _media_action_icon(resource_name: str, fallback: int) -> int:
    """Resolve our compiled Android drawable, never an untrusted name/ID.

    SystemUI requires a package resource ID for PlaybackState custom actions.
    The corresponding Kivy PNG path cannot be passed as a Java drawable ID.
    """
    if resource_name not in _ACTION_DRAWABLE_NAMES:
        return int(fallback)
    try:
        act = PythonActivity.mActivity
        resource_id = int(act.getResources().getIdentifier(
            resource_name, "drawable", act.getPackageName()
        ))
        if resource_id > 0:
            return resource_id
    except Exception as exc:
        log(f"[NOTIF] action icon lookup failed: {type(exc).__name__}")
    return int(fallback)


def _media_custom_action_icons(repeat_enabled: bool, favorite_enabled: bool):
    repeat_name = "pymusic_repeat_active" if repeat_enabled else "pymusic_repeat"
    favorite_name = (
        "pymusic_favorite_active" if favorite_enabled else "pymusic_favorite"
    )
    repeat_fallback = int(R_draw.ic_menu_revert)
    try:
        favorite_fallback = int(
            R_draw.btn_star_big_on if favorite_enabled else R_draw.btn_star_big_off
        )
    except Exception:
        favorite_fallback = int(R_draw.ic_menu_add)
    return (
        _media_action_icon(repeat_name, repeat_fallback),
        _media_action_icon(favorite_name, favorite_fallback),
    )


def _safe_small_icon():
    # Android requires a valid nonzero notification small icon; it cannot be
    # removed. Prefer a neutral built-in media glyph rather than rendering
    # PyMusic's colourful launcher logo as an additional overlay badge.
    # MIUI may still draw the app's identity independently of this icon.
    try:
        return int(R_draw.ic_media_play)
    except Exception:
        pass
    try:
        icon = PythonActivity.mActivity.getApplicationInfo().icon
        if icon:
            return int(icon)
    except Exception:
        pass
    return 17301540  # last-resort platform drawable


def _charseq(text: str):
    try:
        return cast('java.lang.CharSequence', String(str(text)))
    except Exception:
        return str(text)


def _env_bool(name: str):
    try:
        v = os.environ.get(name)
    except Exception:
        v = None
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def _should_bind_notification_session() -> bool:
    forced = _env_bool("MEDIA_NOTIF_BIND_SESSION")
    if forced is not None:
        return bool(forced)
    return True


@run_on_ui_thread
def create_notification_channel():
    try:
        if NotificationChannel is None:
            return
        nm = cast('android.app.NotificationManager',
                  activity.getSystemService(Context.NOTIFICATION_SERVICE))
        if nm.getNotificationChannel(NOTIF_CHANNEL_ID) is None:
            ch = NotificationChannel(
                NOTIF_CHANNEL_ID, NOTIF_CHANNEL_NAME,
                NotificationManager.IMPORTANCE_LOW
            )
            ch.enableLights(False)
            ch.enableVibration(False)
            nm.createNotificationChannel(ch)
        log("[NOTIF] channel ready")
    except Exception as e:
        log(f"[NOTIF] channel err: {e}")


@run_on_ui_thread
def create_or_update_media_notification(*,
    title: str = "Playing",
    subtitle: str = "",
    is_playing: bool = True,
    session_token=None,
    large_icon_path: str | None = None,
    artwork_path: str | None = None,
    repeat_enabled: bool = False,
    favorite_enabled: bool = False,
):
    """Publish a system MediaStyle card only when its visible content changes.

    The OS, not an app-supplied RemoteViews layout, owns Android 13's Quick
    Settings media panel. ACTION_PLAY/PAUSE/NEXT/PREV and the optional
    PlaybackState custom repeat action determine the real buttons.
    """
    global _LAST_NOTIFICATION_SIGNATURE
    try:
        _ensure_action_constants()
        try:
            artwork_version = (
                os.path.getmtime(large_icon_path)
                if large_icon_path and os.path.isfile(large_icon_path)
                else None
            )
        except OSError:
            artwork_version = None
        try:
            cover_version = (
                os.path.getmtime(artwork_path)
                if artwork_path and os.path.isfile(artwork_path)
                else None
            )
        except OSError:
            cover_version = None
        signature = (
            str(title or ""), str(subtitle or ""), bool(is_playing),
            str(large_icon_path or ""), artwork_version,
            str(artwork_path or ""), cover_version,
            id(_get_session()), bool(session_token is not None),
            bool(repeat_enabled), bool(favorite_enabled),
        )
        if signature == _LAST_NOTIFICATION_SIGNATURE:
            return
        act = PythonActivity.mActivity

        # Builder
        if NotificationChannel is not None:
            b = NotificationBuilder(act, NOTIF_CHANNEL_ID)
        else:
            b = NotificationBuilder(act)

        # Content
        b.setContentTitle(title or "Playing")
        b.setContentText(subtitle or "")
        b.setSmallIcon(_safe_small_icon())
        b.setOnlyAlertOnce(True)
        b.setVisibility(Notification.VISIBILITY_PUBLIC)
        # Permit SystemUI/MIUI to use the media session's cover-derived
        # colors. Android, not the app, chooses the actual shade layout.
        try:
            b.setColorized(True)
        except Exception:
            pass
        b.setShowWhen(False)
        try:
            b.setCategory(Notification.CATEGORY_TRANSPORT)
        except Exception:
            pass
        if hasattr(b, "setOngoing"):
            b.setOngoing(is_playing)

        # Best-effort channel avatar for notification layouts that honor
        # Notification.largeIcon. Android 13/MIUI may instead choose album art
        # for the tile and use album-art-derived colors for the background.
        # These positions cannot be independently forced with MediaStyle.
        try:
            icon = _load_bitmap(large_icon_path)
            if icon is not None:
                b.setLargeIcon(icon)
        except Exception as exc:
            log(f"[NOTIF] channel avatar large icon failed: {exc}")

        # Tap -> open the real launcher Activity directly on the player screen.
        # Important: targeting PythonActivity.class can be ignored on builds where the
        # manifest actually launches a subclass (MediaKeyActivity). Use the package
        # launch intent / current activity class instead.
        intent_open = None
        try:
            pm = act.getPackageManager()
            intent_open = pm.getLaunchIntentForPackage(act.getPackageName())
        except Exception as e:
            log(f"[NOTIF] launch intent err: {e}")
            intent_open = None
        if intent_open is None:
            try:
                intent_open = Intent(act, act.getClass())
            except Exception:
                intent_open = Intent(act, PythonActivity)
        try:
            intent_open.setAction(ACTION_OPEN_PLAYER)
        except Exception:
            pass
        try:
            intent_open.putExtra("open_player", True)
            intent_open.putExtra("from_notification", True)
            intent_open.putExtra("notification_id", int(NOTIF_ID))
        except Exception:
            pass
        try:
            intent_open.addFlags(
                Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP
                | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT
                | Intent.FLAG_ACTIVITY_NEW_TASK
            )
        except Exception:
            try:
                intent_open.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP)
            except Exception:
                pass
        flags = PendingIntent.FLAG_UPDATE_CURRENT
        try:
            if Build_VERSION.SDK_INT >= 23:
                flags |= PendingIntent.FLAG_IMMUTABLE
        except Exception:
            pass
        pi_open = PendingIntent.getActivity(act, 0, intent_open, flags)
        b.setContentIntent(pi_open)

        # Actions PendingIntent helper via ACTION_MEDIA_BUTTON broadcast.
        # Це працює стабільніше у background, ніж on_new_intent через Activity.
        def _pi_media(keycode: int, req: int):
            it = Intent(Intent.ACTION_MEDIA_BUTTON)
            try:
                it.setPackage(act.getPackageName())
            except Exception:
                pass
            try:
                ev = KeyEvent(KeyEvent.ACTION_DOWN, int(keycode))
                it.putExtra(Intent.EXTRA_KEY_EVENT, ev)
            except Exception:
                pass
            return PendingIntent.getBroadcast(act, req, it, flags)

        def _pi_action(action: str, req: int):
            it = Intent(action)
            try:
                it.setPackage(act.getPackageName())
            except Exception:
                pass
            return PendingIntent.getBroadcast(act, req, it, flags)

        # Actions (use Notification.Action to avoid addAction signature mismatch)
        actions_added = 0
        def _add_action(icon, title, pi):
            nonlocal actions_added
            try:
                ab = NotificationActionBuilder(int(icon), _charseq(title), pi)
                action = ab.build()
                b.addAction(action)
                actions_added += 1
            except Exception as e:
                log(f"[NOTIF] addAction err: {e}")
                try:
                    icon_obj = Icon.createWithResource(act, int(icon))
                    ab = NotificationActionBuilder(icon_obj, _charseq(title), pi)
                    action = ab.build()
                    b.addAction(action)
                    actions_added += 1
                except Exception as e2:
                    log(f"[NOTIF] addAction icon err: {e2}")
                    try:
                        b.addAction(int(icon), _charseq(title), pi)
                        actions_added += 1
                    except Exception as e3:
                        log(f"[NOTIF] addAction fallback err: {e3}")
        _add_action(R_draw.ic_media_previous, "Prev", _pi_media(KeyEvent.KEYCODE_MEDIA_PREVIOUS, 203))
        if is_playing:
            _add_action(R_draw.ic_media_pause, "Pause", _pi_media(KeyEvent.KEYCODE_MEDIA_PAUSE, 201))
        else:
            _add_action(R_draw.ic_media_play, "Play", _pi_media(KeyEvent.KEYCODE_MEDIA_PLAY, 202))
        _add_action(R_draw.ic_media_next, "Next", _pi_media(KeyEvent.KEYCODE_MEDIA_NEXT, 204))
        repeat_icon, favorite_icon = _media_custom_action_icons(
            bool(repeat_enabled), bool(favorite_enabled)
        )
        _add_action(repeat_icon, "Repeat", _pi_action(ACTION_REPEAT, 206))
        _add_action(favorite_icon, "Favorite", _pi_action(ACTION_FAVORITE, 207))

        # MediaStyle з compact-кнопками і токеном сесії
        try:
            if MediaStyle is not None:
                style = MediaStyle()
                if session_token is not None and _should_bind_notification_session():
                    try:
                        style.setMediaSession(session_token)
                    except Exception as e:
                        log(f"[NOTIF] platform setMediaSession err: {e}")
                elif session_token is not None:
                    log("[NOTIF] skip setMediaSession (API>=33 default)")
                if actions_added > 0:
                    idx = list(range(min(3, actions_added)))
                    try:
                        style.setShowActionsInCompactView(*idx)
                    except Exception as e:
                        log(f"[NOTIF] platform compact idx err: {e}")
                b.setStyle(style)
        except Exception as e:
            log(f"[NOTIF] style err: {e}")

        nm = cast('android.app.NotificationManager',
                  act.getSystemService(Context.NOTIFICATION_SERVICE))
        notification = b.build()
        try:
            autoclass("org.koteuka404.pymusic.PlaybackForegroundService").rememberNotification(notification)
        except Exception:
            pass
        nm.notify(NOTIF_ID, notification)
        _LAST_NOTIFICATION_SIGNATURE = signature
        log(f"[NOTIF] updated (actions={actions_added})")
    except Exception as e:
        log(f"[NOTIF] update err: {e}")


@run_on_ui_thread
def cancel_media_notification():
    global _LAST_NOTIFICATION_SIGNATURE
    _LAST_NOTIFICATION_SIGNATURE = None
    _set_playback_foreground(False)
    try:
        autoclass("org.koteuka404.pymusic.PlaybackForegroundService").rememberNotification(None)
    except Exception:
        pass
    try:
        nm = cast('android.app.NotificationManager',
                  activity.getSystemService(Context.NOTIFICATION_SERVICE))
        nm.cancel(NOTIF_ID)
        log("[MEDIA] Notification canceled")
    except Exception as e:
        log(f"[NOTIF] cancel err: {e}")

# ===================== MediaSession metadata/state =====================

_media_session_ref = None


def register_media_session(ms):
    global _media_session_ref
    _media_session_ref = ms
    log("[media_android] MediaSession registered")


def _get_session():
    return _media_session_ref


@run_on_ui_thread
def set_media_metadata(title: str = "", artist: str = "", album: str = "",
                       duration_ms: int | None = None, art_path: str | None = None,
                       art_uri: str | None = None, avatar_path: str | None = None,
                       avatar_uri: str | None = None):
    try:
        ms = _get_session()
        if ms is None:
            return
        b = MediaMetadataBuilder()
        if title:
            b.putString(MediaMetadata.METADATA_KEY_TITLE, title)
        if artist:
            b.putString(MediaMetadata.METADATA_KEY_ARTIST, artist)
        if album:
            b.putString(MediaMetadata.METADATA_KEY_ALBUM, album)
        if duration_ms is not None:
            b.putLong(MediaMetadata.METADATA_KEY_DURATION, int(duration_ms))

        # Video cover drives the OS media artwork/background color. The
        # separate avatar drives the media-card small display illustration.
        bmp = _load_bitmap(art_path) if art_path else None
        avatar = _load_bitmap(avatar_path) if avatar_path else None
        if bmp is not None:
            b.putBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART, bmp)
            b.putBitmap(MediaMetadata.METADATA_KEY_ART, bmp)
        if avatar is not None:
            b.putBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON, avatar)
        # MediaDescription supports a distinct channel icon URI even before
        # the avatar bitmap is cached. SystemUI/MIUI may ignore this field for
        # the album-art tile, but we publish accurate metadata regardless.
        if avatar_uri:
            try:
                from urllib.parse import urlsplit
                candidate = str(avatar_uri)
                parsed = urlsplit(candidate)
                if (
                    len(candidate) <= 3072
                    and parsed.scheme == "https"
                    and (parsed.hostname or "").lower() in (
                        "yt3.ggpht.com", "yt3.googleusercontent.com"
                    )
                    and parsed.port in (None, 443)
                    and parsed.username is None
                    and parsed.password is None
                    and bool(parsed.path)
                    and not any(ord(ch) < 32 for ch in candidate)
                ):
                    b.putString(MediaMetadata.METADATA_KEY_DISPLAY_ICON_URI, candidate)
            except (TypeError, ValueError, AttributeError):
                pass
        # Never use video artwork as a fallback for channel icon metadata.

        if art_uri:
            try:
                b.putString(MediaMetadata.METADATA_KEY_ALBUM_ART_URI, art_uri)
                b.putString(MediaMetadata.METADATA_KEY_ART_URI, art_uri)
            except Exception:
                pass

        ms.setMetadata(b.build())
        vlog(f"[MS] metadata set cover={bmp is not None} avatar={avatar is not None}")
    except Exception as e:
        log(f"[MS] set metadata err: {e}")

# --- MediaSession callback (системні медіакнопки / QS) ---

_ms_cb_owner = None
_ms_cb_instance = None


def _handle_media_button_intent(intent) -> bool:
    try:
        if intent is None:
            return False
        action = intent.getAction()
        if action is None or action != Intent.ACTION_MEDIA_BUTTON:
            return False

        event = intent.getParcelableExtra(Intent.EXTRA_KEY_EVENT)
        if event is None:
            return False

        # підтримуємо і DOWN, і UP (деякі гарнітури шлють лише ACTION_UP)
        if event.getAction() not in (KeyEvent.ACTION_DOWN, KeyEvent.ACTION_UP):
            return False

        key_code = event.getKeyCode()
        try:
            log(f"[MS-CB] media button intent action={action} key={key_code} ev_action={event.getAction()}")
        except Exception:
            pass
        owner = _ms_cb_owner
        if owner is None:
            return False

        handled = False

        if key_code in (KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE,
                        KeyEvent.KEYCODE_HEADSETHOOK):
            cb = getattr(owner, "_ms_toggle", None)
            if callable(cb):
                cb()
                handled = True
            else:
                global is_playing
                if is_playing and callable(getattr(owner, "_ms_pause", None)):
                    owner._ms_pause()
                    handled = True
                elif (not is_playing) and callable(getattr(owner, "_ms_play", None)):
                    owner._ms_play()
                    handled = True

        elif key_code == KeyEvent.KEYCODE_MEDIA_PLAY:
            cb = getattr(owner, "_ms_play", None)
            if callable(cb):
                cb()
                handled = True
        elif key_code == KeyEvent.KEYCODE_MEDIA_PAUSE:
            cb = getattr(owner, "_ms_pause", None)
            if callable(cb):
                cb()
                handled = True
        elif key_code == KeyEvent.KEYCODE_MEDIA_NEXT:
            cb = getattr(owner, "_ms_next", None)
            if callable(cb):
                cb()
                handled = True
        elif key_code == KeyEvent.KEYCODE_MEDIA_PREVIOUS:
            cb = getattr(owner, "_ms_prev", None)
            if callable(cb):
                cb()
                handled = True

        if handled:
            log(f"[MS-CB] media button key={key_code}")
        return handled
    except Exception as e:
        log(f"[MS-CB] media button err: {e}")
        return False


class _MediaSessionCallback(PythonJavaClass):
    __javabase__ = 'android/media/session/MediaSession$Callback'
    __javacontext__ = 'app'
    __javainterfaces__ = []

    def __init__(self):
        super().__init__()

    @java_method('()V')
    def onPlay(self):
        try:
            log("[MS-CB] onPlay")
            if _ms_cb_owner:
                cb = getattr(_ms_cb_owner, "_ms_play", None)
                if callable(cb):
                    cb()
        except Exception as e:
            log(f"[MS-CB] onPlay err: {e}")

    @java_method('()V')
    def onPause(self):
        try:
            log("[MS-CB] onPause")
            if _ms_cb_owner:
                cb = getattr(_ms_cb_owner, "_ms_pause", None)
                if callable(cb):
                    cb()
        except Exception as e:
            log(f"[MS-CB] onPause err: {e}")

    @java_method('()V')
    def onSkipToNext(self):
        try:
            log("[MS-CB] onSkipToNext")
            if _ms_cb_owner:
                cb = getattr(_ms_cb_owner, "_ms_next", None)
                if callable(cb):
                    cb()
        except Exception as e:
            log(f"[MS-CB] onNext err: {e}")

    @java_method('()V')
    def onSkipToPrevious(self):
        try:
            log("[MS-CB] onSkipToPrevious")
            if _ms_cb_owner:
                cb = getattr(_ms_cb_owner, "_ms_prev", None)
                if callable(cb):
                    cb()
        except Exception as e:
            log(f"[MS-CB] onPrev err: {e}")

    @java_method('(J)V')
    def onSeekTo(self, posMs):
        try:
            log(f"[MS-CB] onSeekTo {posMs}")
            if _ms_cb_owner:
                cb = getattr(_ms_cb_owner, "seek", None)
                if callable(cb):
                    cb(float(posMs) / 1000.0)
        except Exception as e:
            log(f"[MS-CB] onSeek err: {e}")

    # головне додавання - апаратні/гарнітурні медіа-кнопки
    @java_method('(Landroid/content/Intent;)Z')
    def onMediaButtonEvent(self, intent):
        return _handle_media_button_intent(intent)


@run_on_ui_thread
def set_media_session_callback(owner):
    """Прив'язуємо MediaSession.Callback до поточного екрана-плеєра."""
    try:
        global _ms_cb_owner, _ms_cb_instance
        _ensure_action_constants()
        ms = _get_session()
        if ms is None:
            return
        _ms_cb_owner = owner
        java_pkg = os.environ.get("MEDIAKEY_JAVA_PACKAGE") or _ACTION_PREFIX
        JavaMsCb = autoclass(f"{java_pkg}.MediaSessionCallback")
        _ms_cb_instance = JavaMsCb(PythonActivity.mActivity)
        try:
            handler = Handler(Looper.getMainLooper())
            ms.setCallback(_ms_cb_instance, handler)
        except Exception:
            ms.setCallback(_ms_cb_instance)
        log("[MS] java callback set")
        try:
            act = PythonActivity.mActivity
            flags = PendingIntent.FLAG_UPDATE_CURRENT
            if Build_VERSION.SDK_INT >= 23:
                flags |= PendingIntent.FLAG_IMMUTABLE
            it = Intent(Intent.ACTION_MEDIA_BUTTON)
            it.setPackage(act.getPackageName())
            pi = PendingIntent.getBroadcast(act, 205, it, flags)
            ms.setMediaButtonReceiver(pi)
            log("[MS] media button receiver set")
        except Exception as e:
            log(f"[MS] set media button receiver err: {e}")
        try:
            JavaMb = autoclass(f"{java_pkg}.MediaButtonReceiver")
            JavaMb.register(PythonActivity.mActivity)
            log("[MS] media button receiver registered")
        except Exception as e:
            log(f"[MS] media button register err: {e}")
        log("[MS] callback set")
    except Exception as e:
        log(f"[MS] set callback err: {e}")


@run_on_ui_thread
def update_media_session_state(is_playing: bool, position_ms: int = 0,
                               duration_ms: int | None = None, can_seek: bool = True,
                               repeat_enabled: bool = False,
                               favorite_enabled: bool = False,
                               advancing: bool | None = None, force: bool = False,
                               expected_player=None):
    global _LAST_MEDIA_STATE_DETAILS
    try:
        if expected_player is not None and expected_player is not android_player:
            return
        ms = _get_session()
        if ms is None:
            return
        _ensure_action_constants()
        now = time.monotonic()
        position = int(max(0, position_ms or 0))
        if duration_ms and duration_ms > 0:
            position = min(position, int(duration_ms))
            # SystemUI obtains its seekbar maximum from MediaMetadata, not
            # PlaybackState. Preserve the cover and title while repairing it.
            try:
                metadata = ms.getMetadata()
                key = MediaMetadata.METADATA_KEY_DURATION
                if metadata is not None and metadata.getLong(key) != int(duration_ms):
                    builder = MediaMetadataBuilder(metadata)
                    builder.putLong(key, int(duration_ms))
                    ms.setMetadata(builder.build())
            except Exception:
                pass
        speed = 1.0 if is_playing and advancing is not False else 0.0
        state_code = PlaybackState.STATE_PLAYING if is_playing else PlaybackState.STATE_PAUSED

        # MediaSession interpolates a playing position at speed=1. It need
        # not be rebuilt every 0.3-0.5s. Paused position is stable until
        # seek/track changes; update immediately if that or state changes.
        last = _LAST_MEDIA_STATE_DETAILS
        if last is not None and not force:
            same_state = (
                last["session_id"] == id(ms)
                and last["playing"] == bool(is_playing)
                and last.get("speed") == speed
                and last["can_seek"] == bool(can_seek)
                and last["duration"] == duration_ms
                and last.get("repeat_enabled") == bool(repeat_enabled)
                and last.get("favorite_enabled") == bool(favorite_enabled)
            )
            if same_state:
                elapsed = max(0.0, now - last["at"])
                predicted = last["position"] + elapsed * 1000 * speed
                if duration_ms and duration_ms > 0:
                    predicted = min(predicted, duration_ms)
                # Keep signed displacement: a seek backwards cannot be
                # mistaken for normal forward playback.
                if ((speed == 0.0 and abs(position - predicted) < 100)
                        or (speed > 0.0 and elapsed < 12.0
                            and abs(position - predicted) < 750)):
                    return

        actions = (PlaybackState.ACTION_PLAY | PlaybackState.ACTION_PAUSE |
                   PlaybackState.ACTION_PLAY_PAUSE | PlaybackState.ACTION_SKIP_TO_NEXT |
                   PlaybackState.ACTION_SKIP_TO_PREVIOUS)
        if can_seek:
            actions |= PlaybackState.ACTION_SEEK_TO
        pb = PlaybackStateBuilder()
        pb.setActions(actions)
        pb.setState(state_code, position, float(speed))
        # Android 13's SystemUI builds the fourth/fifth media-card slots
        # from PlaybackState CustomActions. The user's own drawable files
        # provide both normal and selected states.
        repeat_icon, favorite_icon = _media_custom_action_icons(
            bool(repeat_enabled), bool(favorite_enabled)
        )
        try:
            pb.addCustomAction(str(ACTION_REPEAT), "Repeat", int(repeat_icon))
        except Exception as exc:
            log(f"[MS] Repeat action unavailable: {type(exc).__name__}")
        try:
            pb.addCustomAction(str(ACTION_FAVORITE), "Favorite", int(favorite_icon))
        except Exception as exc:
            log(f"[MS] Favorite action unavailable: {type(exc).__name__}")
        ms.setPlaybackState(pb.build())
        _LAST_MEDIA_STATE_DETAILS = {
            "session_id": id(ms), "playing": bool(is_playing),
            "can_seek": bool(can_seek), "duration": duration_ms,
            "repeat_enabled": bool(repeat_enabled),
            "favorite_enabled": bool(favorite_enabled),
            "position": position, "at": now, "speed": speed,
        }
        vlog("[MS] playback state set")
    except Exception as e:
        log(f"[MS] update state err: {e}")


@run_on_ui_thread
def configure_session_audio():
    """Прив'язуємо MediaSession до локального аудіо (USAGE_MEDIA/CONTENT_TYPE_MUSIC)."""
    try:
        ms = _get_session()
        if ms is None:
            return
        attrs = _ensure_audio_attrs()
        ms.setPlaybackToLocal(attrs)
        log("[MS] setPlaybackToLocal(USAGE_MEDIA, CONTENT_TYPE_MUSIC)")
    except Exception as e:
        log(f"[MS] configure_session_audio err: {e}")

# ===================== Notification action router =====================

from android import activity as _py_activity

_action_owner = None
_action_receiver = None
_action_receiver_registered = False
_intent_router_bound = False
_intent_router_lock = threading.RLock()


def _route_action_intent(intent):
    try:
        _ensure_action_constants()
        if intent is None:
            return
        act = str(intent.getAction() or "")
        log(f"[NOTIF] action {act}")
        if act == ACTION_OPEN_PLAYER:
            handled = False
            try:
                owner = _action_owner
                cb = getattr(owner, "_open_player_from_notification", None) if owner is not None else None
                if callable(cb):
                    cb()
                    handled = True
            except Exception as e:
                log(f"[NOTIF] open player cb err: {e}")
            if not handled:
                try:
                    _dispatch_mode("audio")
                except Exception as e:
                    log(f"[NOTIF] open player fallback err: {e}")
            return
        if act == ACTION_WEB_URL:
            try:
                url = intent.getStringExtra("url")
            except Exception:
                url = None
            if url:
                try:
                    print(f"[WEB] action url {url}")
                except Exception:
                    pass
                try:
                    webview_hide()
                except Exception:
                    pass
                _dispatch_webview_video(str(url))
            return
        if act == ACTION_WEB_MODE:
            try:
                mode = intent.getStringExtra("mode")
            except Exception:
                mode = None
            if mode:
                _dispatch_mode(str(mode))
            return
        if _action_owner is None:
            return
        if act == ACTION_NEXT:
            cb = getattr(_action_owner, "_ms_next", None)
            if callable(cb):
                cb()
        elif act == ACTION_PREV:
            cb = getattr(_action_owner, "_ms_prev", None)
            if callable(cb):
                cb()
        elif act == ACTION_TOGGLE:
            cb = getattr(_action_owner, "_ms_toggle", None)
            if callable(cb):
                cb()
        elif act == ACTION_PLAY:
            cb = getattr(_action_owner, "_ms_play", None)
            if callable(cb):
                cb()
        elif act == ACTION_PAUSE:
            cb = getattr(_action_owner, "_ms_pause", None)
            if callable(cb):
                cb()
        elif act == ACTION_REPEAT:
            cb = getattr(_action_owner, "_ms_repeat", None)
            if callable(cb):
                cb()
        elif act == ACTION_FAVORITE:
            cb = getattr(_action_owner, "_ms_favorite", None)
            if callable(cb):
                cb()
        elif act == ACTION_SEEK:
            try:
                pos_ms = intent.getLongExtra("seek_to_ms", -1)
            except Exception:
                pos_ms = -1
            if pos_ms is not None and int(pos_ms) >= 0:
                cb = getattr(_action_owner, "seek", None)
                if callable(cb):
                    cb(float(pos_ms) / 1000.0)
        elif act == Intent.ACTION_MEDIA_BUTTON:
            _handle_media_button_intent(intent)
    except Exception as e:
        log(f"[NOTIF] action route err: {e}")


_last_consumed_intent_sig = None


def _intent_signature(intent):
    try:
        act = str(intent.getAction() or "")
    except Exception:
        act = ""
    try:
        data = str(intent.getDataString() or "")
    except Exception:
        data = ""
    try:
        open_flag = bool(intent.getBooleanExtra("open_player", False))
    except Exception:
        open_flag = False
    try:
        notif_id = int(intent.getIntExtra("notification_id", -1))
    except Exception:
        notif_id = -1
    return (act, data, open_flag, notif_id)


def consume_current_activity_intent():
    """Handle notification tap even when Android resumes the existing Activity
    without delivering a Python on_new_intent callback.
    Safe to call from on_start/on_resume.
    """
    global _last_consumed_intent_sig
    try:
        _ensure_action_constants()
        act_obj = PythonActivity.mActivity
        intent = act_obj.getIntent()
        if intent is None:
            return False
        action = str(intent.getAction() or "")
        try:
            open_flag = bool(intent.getBooleanExtra("open_player", False))
        except Exception:
            open_flag = False
        if action != ACTION_OPEN_PLAYER and not open_flag:
            return False
        sig = _intent_signature(intent)
        if sig == _last_consumed_intent_sig:
            return False
        _last_consumed_intent_sig = sig
        log(f"[NOTIF] consume current intent {sig}")
        _route_action_intent(intent)
        # Clear the stored launch intent so a normal resume later does not
        # repeatedly force the user back to the audio screen.
        try:
            clean = Intent()
            act_obj.setIntent(clean)
        except Exception:
            pass
        return True
    except Exception as e:
        log(f"[NOTIF] consume current intent err: {e}")
        return False

def bind_notification_action_router(owner):
    """Bind the Activity callback only once, regardless of track switches."""
    global _action_owner
    _action_owner = owner
    bind_intent_router()


def bind_intent_router():
    global _intent_router_bound
    with _intent_router_lock:
        if _intent_router_bound:
            return
        try:
            _py_activity.bind(on_new_intent=_on_new_intent)
            _intent_router_bound = True
            log("[NOTIF] intent router bound once")
        except Exception as exc:
            log(f"[NOTIF] bind intent router err: {exc}")


def unbind_notification_action_router():
    global _intent_router_bound
    with _intent_router_lock:
        if not _intent_router_bound:
            return
        try:
            _py_activity.unbind(on_new_intent=_on_new_intent)
            _intent_router_bound = False
            log("[NOTIF] action router unbound")
        except Exception as exc:
            log(f"[NOTIF] unbind router err: {exc}")


def _on_new_intent(intent):
    try:
        # Keep Activity.getIntent() in sync for on_resume fallback.
        PythonActivity.mActivity.setIntent(intent)
    except Exception:
        pass
    _route_action_intent(intent)

# ===================== Video overlay (SurfaceView + окремий MediaPlayer) =====================

@run_on_ui_thread
def video_overlay_create():
    """Створює повноекранний SurfaceView поверх Kivy (один раз за сесію)."""
    global _video_container, _video_surface, _video_shown
    try:
        if _video_container is not None and _video_surface is not None:
            return
        act = PythonActivity.mActivity
        ctx = cast('android.content.Context', act)

        _video_container = FrameLayout(ctx)
        lp = ViewGroupLayoutParams(ViewGroupLayoutParams.MATCH_PARENT,
                                   ViewGroupLayoutParams.MATCH_PARENT)
        _video_container.setLayoutParams(lp)
        _video_container.setClickable(False)

        _video_surface = VideoSurfaceView(ctx)
        _video_surface.setLayoutParams(lp)
        _video_surface.setZOrderOnTop(True)
        _video_surface.setVisibility(View.GONE)

        _video_container.addView(_video_surface)
        act.addContentView(_video_container, lp)
        _video_shown = False
        log("[VIDEO] overlay created")
    except Exception as e:
        log(f"[VIDEO] overlay create err: {e}")


@run_on_ui_thread
def video_overlay_show(media_url, headers=None):
    """
    Показати SurfaceView і запустити ОКРЕМИЙ MediaPlayer для відео.
    Аудіо йде через android_player, тут звук глушимо (setVolume(0,0)).
    """
    global _video_surface, _video_shown, video_player, _video_prepared_video, _video_listeners
    try:
        if _video_surface is None:
            video_overlay_create()
        if _video_surface is None:
            log("[VIDEO] no surface, cannot show")
            return

        # Detach Java callbacks before releasing the previous video player.
        previous = video_player
        previous_listeners = _video_listeners
        video_player = None
        _video_listeners = None
        try:
            if previous is not None:
                _mp_detach_listeners(previous)
                previous.release()
                log("[VIDEO] old video_player released")
        except Exception as e:
            log(f"[VIDEO] old video_player release err: {e}")
        _mp_retire_listeners(previous_listeners)
        previous_listeners = None
        _video_prepared_video = False

        # готуємо новий MediaPlayer для відео
        vp = MediaPlayer()
        try:
            vp.setAudioAttributes(_ensure_audio_attrs())
        except Exception as e:
            log(f"[VIDEO] setAudioAttributes err: {e}")

        # показати SurfaceView
        _video_surface.setVisibility(View.VISIBLE)
        _video_shown = True

        holder = _video_surface.getHolder()
        try:
            vp.setDisplay(holder)
        except Exception as e:
            log(f"[VIDEO] setDisplay err: {e}")

        # звук вимикаємо - аудіо вже йде з android_player
        try:
            vp.setVolume(0.0, 0.0)
        except Exception:
            pass

        ctx = cast('android.content.Context', PythonActivity.mActivity)
        try:
            if headers is not None:
                vp.setDataSource(ctx, Uri.parse(media_url), headers)
            else:
                vp.setDataSource(ctx, Uri.parse(media_url))
        except Exception as e:
            log(f"[VIDEO] setDataSource err: {e}")
            try:
                vp.reset()
                vp.release()
            except Exception:
                pass
            _video_shown = False
            _video_surface.setVisibility(View.GONE)
            return

        def _on_prepared(mp):
            global _video_prepared_video
            if video_player is not vp:
                return
            _video_prepared_video = True
            # якщо основний плеєр грає - стартуємо відео й приблизно синхронимось по позиції
            try:
                playing = bool(android_player and android_player.isPlaying())
                pos_ms = android_player.getCurrentPosition() if android_player else 0
            except Exception:
                playing = False
                pos_ms = 0
            try:
                if pos_ms and pos_ms > 0:
                    mp.seekTo(int(pos_ms))
                if playing:
                    mp.start()
                log(f"[VIDEO] prepared, seek={pos_ms}ms, playing={playing}")
            except Exception as e:
                log(f"[VIDEO] on_prepared err: {e}")

        def _on_completed(mp):
            log("[VIDEO] completed")

        def _on_error(what, extra):
            log(f"[VIDEO] error what={what} extra={extra}")

        def _on_info(what, extra):
            vlog(f"[VIDEO] info what={what} extra={extra}")

        _video_listeners = (
            OnPreparedListener(_on_prepared, vp),
            OnCompletionListener(_on_completed),
            OnErrorListener(_on_error),
            OnInfoListener(_on_info),
        )
        vp.setOnPreparedListener(_video_listeners[0])
        vp.setOnCompletionListener(_video_listeners[1])
        vp.setOnErrorListener(_video_listeners[2])
        vp.setOnInfoListener(_video_listeners[3])

        video_player = vp
        vp.prepareAsync()
        log("[VIDEO] player prepareAsync started")
    except Exception as e:
        log(f"[VIDEO] overlay show err: {e}")


@run_on_ui_thread
def video_overlay_hide():
    """Сховати overlay і звільнити відео-плеєр."""
    global _video_surface, _video_shown, video_player, _video_prepared_video, _video_listeners
    try:
        if _video_surface is not None:
            _video_surface.setVisibility(View.GONE)
        _video_shown = False
    except Exception as e:
        log(f"[VIDEO] hide err: {e}")

    previous = video_player
    previous_listeners = _video_listeners
    video_player = None
    _video_listeners = None
    try:
        if previous is not None:
            _mp_detach_listeners(previous)
            previous.release()
            log("[VIDEO] video_player released")
    except Exception as e:
        log(f"[VIDEO] video_player release err: {e}")
    _mp_retire_listeners(previous_listeners)
    previous_listeners = None
    _video_prepared_video = False


def video_overlay_is_shown():
    return bool(_video_shown)


@run_on_ui_thread
def video_overlay_set_playing(playing: bool):
    """Синхронізуємо play/pause відео з основним аудіо-плеєром."""
    global video_player, _video_prepared_video
    try:
        if not (video_player and _video_prepared_video):
            return
        if playing and not video_player.isPlaying():
            video_player.start()
            vlog("[VIDEO] start() by set_playing True")
        elif not playing and video_player.isPlaying():
            video_player.pause()
            vlog("[VIDEO] pause() by set_playing False")
    except Exception as e:
        log(f"[VIDEO] set_playing err: {e}")


@run_on_ui_thread
def video_overlay_seek(seconds: float):
    """Підтягнути відео до потрібної позиції (секунди). Викликається з AudioPlayerScreen.seek()."""
    global video_player, _video_prepared_video
    try:
        if not (video_player and _video_prepared_video):
            return
        ms = int(max(0, seconds) * 1000)
        video_player.seekTo(ms)
        vlog(f"[VIDEO] seekTo {ms}ms")
    except Exception as e:
        log(f"[VIDEO] seek err: {e}")
