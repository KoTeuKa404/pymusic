"""MediaSession notification, native layer and resume regressions.

These tests run offline on CPython without installing Android/JNI dependencies.
The isolated methods exercise state de-duplication and WebView recovery.
"""
from __future__ import annotations

import ast
import os
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "android_src"


def isolate(filename: str, func_name: str, namespace: dict):
    tree = ast.parse((ANDROID / filename).read_text(encoding="utf-8"))
    matches = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == func_name
    ]
    if len(matches) != 1:
        raise AssertionError(f"{filename}:{func_name} found {len(matches)} times")
    fn = matches[0]
    fn.decorator_list = []  # remove Android's UI thread decorator in CPython
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    exec(compile(module, filename, "exec"), namespace)
    return namespace[func_name]


def _png_rgba_alpha_bounds(path: Path):
    """Return the actual painted extent of a small, noninterlaced RGBA PNG."""
    png = path.read_bytes()
    assert png[:8] == bytes((137, 80, 78, 71, 13, 10, 26, 10))
    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    assert (width, height, png[24], png[25], png[28]) == (24, 24, 8, 6, 0)
    pos, compressed = 8, []
    while pos < len(png):
        length = int.from_bytes(png[pos:pos + 4], "big")
        tag = png[pos + 4:pos + 8]
        if tag == b"IDAT":
            compressed.append(png[pos + 8:pos + 8 + length])
        pos += 12 + length
        if tag == b"IEND":
            break
    stride = width * 4
    data = zlib.decompress(b"".join(compressed))
    assert len(data) == height * (stride + 1)
    offset, previous, painted = 0, bytearray(stride), []
    for y in range(height):
        filter_type = data[offset]
        offset += 1
        scanline = data[offset:offset + stride]
        offset += stride
        row = bytearray(stride)
        for i, v in enumerate(scanline):
            a = row[i - 4] if i >= 4 else 0
            b = previous[i]
            c = previous[i - 4] if i >= 4 else 0
            if filter_type == 0:
                predictor = 0
            elif filter_type == 1:
                predictor = a
            elif filter_type == 2:
                predictor = b
            elif filter_type == 3:
                predictor = (a + b) // 2
            elif filter_type == 4:
                guess = a + b - c
                diffs = (abs(guess - a), abs(guess - b), abs(guess - c))
                predictor = (a, b, c)[diffs.index(min(diffs))]
            else:
                raise AssertionError("unsupported PNG scanline filter")
            row[i] = (v + predictor) & 255
        for x in range(width):
            if row[4 * x + 3] > 8:
                painted.append((x, y))
        previous = row
    assert painted, "empty notification icon"
    return (min(x for x, _ in painted), max(x for x, _ in painted),
            min(y for _, y in painted), max(y for _, y in painted))


class NativeLayerAndNotificationTests(unittest.TestCase):
    def test_webview_show_recovers_blank_page_and_z_order(self):
        events = []
        class FakeView:
            VISIBLE = 0
            def getVisibility(self):
                return 0
            def setVisibility(self, value):
                events.append(("visible", value))
            def bringToFront(self):
                events.append("front")
        browser = SimpleNamespace(
            getLayoutParams=lambda: SimpleNamespace(bottomMargin=12),
            setLayoutParams=lambda lp: None,
            bringToFront=lambda: events.append("browser-front"),
            getUrl=lambda: "about:blank",
            loadUrl=lambda url: events.append(url),
        )
        ns = {"_webview_container": FakeView(), "_webview": browser,
              "_webview_shown": True, "View": FakeView,
              "webview_create": lambda: None, "cast": lambda cls, obj: obj,
              "log": lambda message: None}
        show = isolate("media_android.py", "webview_show", ns)
        show()
        self.assertIn("front", events)
        self.assertIn("browser-front", events)
        self.assertIn("https://m.youtube.com/", events)
        events.clear()
        browser.getUrl = lambda: "https://m.youtube.com/results?search_query=music"
        show()
        self.assertIn("browser-front", events)
        self.assertNotIn("https://m.youtube.com/", events)

    def test_native_webview_hide_repairs_stale_python_flag(self):
        events = []
        visible = SimpleNamespace(value=0)
        class FakeView:
            VISIBLE = 0
            GONE = 8
            def getVisibility(self):
                return visible.value
            def setVisibility(self, value):
                visible.value = value
                events.append(("visibility", value))
        ns = {
            "_webview_container": FakeView(),
            "_webview_shown": False,  # stale, despite visible Java window
            "_webview_stop_media": lambda: events.append("stop"),
            "View": FakeView,
            "log": lambda s: events.append(s),
        }
        hide = isolate("media_android.py", "webview_hide", ns)
        hide()
        self.assertEqual(visible.value, FakeView.GONE)
        self.assertFalse(ns["_webview_shown"])
        self.assertIn("stop", events)

    def test_media_foreground_service_is_private_nonsticky_and_reuses_notification(self):
        service = (ROOT / "java_src/org/koteuka404/pymusic/PlaybackForegroundService.java").read_text(encoding="utf-8")
        spec = (ROOT / "buildozer.spec").read_text(encoding="utf-8")
        manifest = (ROOT / "android_media_service.xml").read_text(encoding="utf-8")
        self.assertIn("p4a.hook = android_manifest_hook.py", spec)
        self.assertNotIn("android.extra_manifest_application_arguments = android_media_service.xml", spec)
        self.assertIn('android:exported="false"', manifest)
        self.assertIn('android:foregroundServiceType="mediaPlayback"', manifest)
        self.assertIn("FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK", service)
        self.assertIn("START_NOT_STICKY", service)
        self.assertIn("STOP_FOREGROUND_DETACH", service)
        self.assertIn("NOTIFICATION_ID = 4242", service)
        source = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        self.assertIn("_set_playback_foreground(True)", source)
        self.assertIn("_set_playback_foreground(False)", source)
        self.assertIn("rememberNotification(notification)", source)

    def test_manifest_hook_registers_service_as_child_and_is_idempotent(self):
        import importlib.util
        import tempfile
        import xml.etree.ElementTree as ET
        spec = importlib.util.spec_from_file_location("pymusic_manifest_hook", ROOT / "android_manifest_hook.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        android = "{http://schemas.android.com/apk/res/android}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "AndroidManifest.xml"
            path.write_text('<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application android:label="PyMusic"><activity android:name=".MediaKeyActivity"/></application></manifest>', encoding="utf-8")
            for _ in range(2):
                hook.register_playback_service(path, ROOT / "android_media_service.xml")
            app = ET.parse(path).getroot().find("application")
            self.assertEqual(app.get(android + "label"), "PyMusic")
            self.assertIsNotNone(app.find("activity"))
            services = app.findall("service")
            self.assertEqual(len(services), 1)
            self.assertEqual(services[0].get(android + "name"), hook.SERVICE)
            self.assertEqual(services[0].get(android + "exported"), "false")
            self.assertEqual(services[0].get(android + "foregroundServiceType"), "mediaPlayback")

    def test_hidden_webview_timers_suspend_and_visible_webview_resumes(self):
        calls = []
        browser = SimpleNamespace(
            onPause=lambda: calls.append("pause"),
            pauseTimers=lambda: calls.append("timers-off"),
            resumeTimers=lambda: calls.append("timers-on"),
            onResume=lambda: calls.append("resume"),
        )
        ns = {"_webview": browser, "_webview_shown": True}
        lifecycle = isolate("media_android.py", "webview_set_background", ns)
        lifecycle(True)
        lifecycle(False)
        ns["_webview_shown"] = False
        lifecycle(False)
        self.assertEqual(calls, ["pause", "timers-off", "timers-on", "resume",
                                 "pause", "timers-off"])

    def test_decoder_cleanup_keeps_wake_lock_until_stop(self):
        calls = []
        owner = SimpleNamespace(_update_ev=None, _refresh_ev=None,
                                _stop_buffer_watchdog=lambda: None)
        cleanup = isolate("audio_screen.py", "_pre_start_cleanup", {
            "ma": SimpleNamespace(_mp_reset_release=lambda: calls.append("reset"),
                                  release_wake_lock=lambda: calls.append("release"))
        })
        cleanup(owner)
        self.assertEqual(calls, ["reset"])

    def test_background_prefetch_is_independent_of_kivy_clock(self):
        calls = []
        owner = SimpleNamespace(_is_current_gen=lambda gen: gen == 7, _auto_skip=True,
                                repeat=False, _playback_desired=True, _user_paused=False,
                                _app_in_background=True, _related_items=[{"url": "next"}],
                                _next_prefetch_requested_gen=-1, playlist=[],
                                _prefetch_next_track_audio=lambda: calls.append("prefetch"))
        method = isolate("audio_screen.py", "_maybe_prefetch_next_audio", {
            "ma": SimpleNamespace(is_metered_connection=lambda: False,
                                  is_network_available=lambda: True)
        })
        method(owner, 10000, 30000, 7)
        method(owner, 11000, 30000, 7)
        self.assertEqual(calls, ["prefetch"])
        owner._next_prefetch_requested_gen = -1
        owner._user_paused = True
        method(owner, 11000, 30000, 7)
        self.assertEqual(calls, ["prefetch"])

    def test_chapters_are_bounded_sorted_and_follow_seek_position(self):
        import math
        scope = {"math": math}
        normalize = isolate("chapter_timeline.py", "normalize_chapters", scope)
        title = isolate("chapter_timeline.py", "chapter_title", scope)
        edges = isolate("chapter_timeline.py", "segment_edges", scope)
        chapters = normalize([
            {"start_time": 60, "title": "Second"},
            {"start_time": 0, "title": " Intro "},
            {"start_time": 60, "title": "duplicate"},
            {"start_time": float("nan"), "title": "bad"},
            {"start_time": -1, "title": "bad"},
        ])
        self.assertEqual(chapters, [(0, "Intro"), (60000, "Second")])
        self.assertEqual(title(chapters, 59999), "Intro")
        self.assertEqual(title(chapters, 60000), "Second")
        self.assertEqual(edges(chapters, 100000), [0, 60000, 100000])
        self.assertEqual(edges([], 100000), [0, 100000])
        self.assertEqual(edges(chapters, 30000), [0, 30000])
        self.assertEqual(normalize(None), [])

    def test_cover_timeline_does_not_depend_on_video_surface(self):
        layer = SimpleNamespace(opacity=0, disabled=True)
        owner = SimpleNamespace(ids={"cover_controls_layer": layer}, _last_video_url="track",
                                _video_active=False, _video_controls_visible=True)
        sync = isolate("audio_screen.py", "_sync_cover_timeline", {})
        sync(owner)
        self.assertEqual((layer.opacity, layer.disabled), (1, False))
        owner._video_active = True
        sync(owner)
        self.assertEqual((layer.opacity, layer.disabled), (0, True))
        owner._video_active = False
        sync(owner)
        self.assertFalse(layer.disabled)
        owner._video_controls_visible = False
        sync(owner)
        self.assertEqual((layer.opacity, layer.disabled), (0, True))
        owner._video_controls_visible = True
        sync(owner)
        self.assertFalse(layer.disabled)
        owner._last_video_url = None
        sync(owner)
        self.assertTrue(layer.disabled)

    def test_cover_overlay_passes_hidden_touches_and_groups_controls(self):
        calls = []
        class Base:
            def on_touch_down(self, touch):
                calls.append("down")
                return True
            def on_touch_move(self, touch):
                calls.append("move")
                return True
            def on_touch_up(self, touch):
                calls.append("up")
                return True
        tree = ast.parse((ANDROID / "audio_screen.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "CoverControlsLayer")
        scope = {"FloatLayout": Base}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                     "audio_screen.py", "exec"), scope)
        overlay = scope["CoverControlsLayer"]()
        overlay.disabled = True
        for event in ("on_touch_down", "on_touch_move", "on_touch_up"):
            self.assertFalse(getattr(overlay, event)(object()))
        self.assertEqual(calls, [])
        overlay.disabled = False
        for event in ("on_touch_down", "on_touch_move", "on_touch_up"):
            self.assertTrue(getattr(overlay, event)(object()))
        self.assertEqual(calls, ["down", "move", "up"])
        kv = (ANDROID / "youtube_gui.kv").read_text(encoding="utf-8")
        block = kv.split("                        CoverControlsLayer:", 1)[1].split(
            "\n                MDBoxLayout:", 1)[0]
        self.assertIn("id: cover_controls_layer", block)
        self.assertIn("id: progress_bar", block)
        self.assertIn("id: video_controls", block)
        self.assertIn("root.video_toggle_play()", block)
        self.assertIn("root.video_seek(-10)", block)
        self.assertIn("root.video_seek(10)", block)
        self.assertEqual(block.count("disabled: True"), 1)
        self.assertEqual(block.count("opacity: 0"), 1)

    def test_cover_control_buttons_refresh_hide_timer_and_share_seek(self):
        calls = []
        owner = SimpleNamespace(
            toggle_play_pause=lambda: calls.append("toggle"),
            _set_video_controls_visible=lambda value: calls.append(("visible", value)),
            seek=lambda value: calls.append(("seek", value)),
        )
        play = isolate("audio_screen.py", "video_toggle_play", {})
        seek = isolate("audio_screen.py", "video_seek", {
            "ma": SimpleNamespace(android_player=SimpleNamespace(
                getCurrentPosition=lambda: 35000), _is_prepared=lambda: True),
        })
        play(owner)
        seek(owner, -10)
        seek(owner, 10)
        self.assertEqual(calls, ["toggle", ("visible", True),
                                ("seek", 25.0), ("visible", True),
                                ("seek", 45.0), ("visible", True)])

    def test_video_launch_allows_local_audio_with_network_and_cancels_stale_work(self):
        jobs, launches = [], []
        class DeferredThread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                jobs.append(self.target)
        media = SimpleNamespace(_is_prepared=lambda: True,
                                is_network_available=lambda: True,
                                is_metered_connection=lambda: False)
        launch = isolate("audio_screen.py", "_launch_video_after_audio_start", {
            "ma": media, "time": SimpleNamespace(sleep=lambda _: None),
            "threading": SimpleNamespace(Thread=DeferredThread),
        })
        owner = SimpleNamespace(_last_video_url="track", _stream_url="file:///audio.webm",
                                _video_enabled=True, _app_in_background=False,
                                _is_screen_active=lambda: True, _playback_desired=True,
                                _user_paused=False, _video_active=False,
                                _is_current_gen=lambda gen: gen == 7,
                                _auto_video_for_current=lambda gen, **kw: launches.append(gen))
        launch(owner, 7)
        launch(owner, 7)
        self.assertEqual(len(jobs), 1)
        jobs[0]()
        self.assertEqual(launches, [7])
        owner._video_launch_requested_gen = -1
        media.is_network_available = lambda: False
        launch(owner, 7)
        self.assertEqual(len(jobs), 1)
        media.is_network_available = lambda: True
        launch(owner, 7)
        owner._video_launch_ticket += 1
        jobs[-1]()
        self.assertEqual(launches, [7])

    def test_paused_media_state_is_not_republished_every_half_second(self):
        class FakePlaybackState:
            ACTION_PLAY = 1
            ACTION_PAUSE = 2
            ACTION_PLAY_PAUSE = 4
            ACTION_SKIP_TO_NEXT = 8
            ACTION_SKIP_TO_PREVIOUS = 16
            ACTION_SEEK_TO = 32
            STATE_PLAYING = 3
            STATE_PAUSED = 2
        class FakeBuilder:
            def __init__(self):
                self.actions = []
            def setActions(self, actions):
                self.actions.append(("actions", actions))
            def setState(self, state, position, speed):
                self.actions.append(("state", state, position, speed))
            def addCustomAction(self, action, text, icon):
                self.actions.append(("custom", action, text, icon))
            def build(self):
                return self.actions
        updates = []
        session = SimpleNamespace(setPlaybackState=lambda value: updates.append(value))
        ns = {
            "_LAST_MEDIA_STATE_DETAILS": None,
            "_get_session": lambda: session,
            "_ensure_action_constants": lambda: None,
            "ACTION_REPEAT": "org.koteuka404.pymusic.REPEAT",
            "ACTION_FAVORITE": "org.koteuka404.pymusic.FAVORITE",
            "_media_custom_action_icons": lambda repeat, fav: (
                42 if not repeat else 44,
                43 if not fav else 45,
            ),
            "PlaybackState": FakePlaybackState,
            "PlaybackStateBuilder": FakeBuilder,
            "R_draw": SimpleNamespace(ic_menu_revert=42),
            "time": time,
            "log": lambda *_: None,
            "vlog": lambda *_: None,
        }
        update = isolate("media_android.py", "update_media_session_state", ns)
        # Verify normal interpolation, a backward seek, and stationary
        # buffering with a controllable monotonic clock.
        tick = SimpleNamespace(value=10.0)
        ns["time"] = SimpleNamespace(monotonic=lambda: tick.value)
        update(True, 10000, 180000, True)
        tick.value += 1.0
        update(True, 11000, 180000, True)
        self.assertEqual(len(updates), 1)
        update(True, 9000, 180000, True)
        self.assertEqual(len(updates), 2)
        update(True, 9000, 180000, True, advancing=False)
        self.assertIn(("state", 3, 9000, 0.0), updates[-1])
        update(True, 5000, 180000, True, force=True)
        self.assertIn(("state", 3, 5000, 1.0), updates[-1])
        updates.clear()
        ns["_LAST_MEDIA_STATE_DETAILS"] = None
        update(False, 93900, 180000, True)
        for _ in range(50):
            update(False, 93900, 180000, True)
        self.assertEqual(len(updates), 1)
        self.assertIn(
            ("custom", "org.koteuka404.pymusic.REPEAT", "Repeat", 42),
            updates[0],
        )
        update(False, 103900, 180000, True)
        self.assertEqual(len(updates), 2)
        update(True, 103900, 180000, True)
        self.assertEqual(len(updates), 3)
        self.assertIn(
            ("custom", "org.koteuka404.pymusic.FAVORITE", "Favorite", 43),
            updates[-1],
        )
        # Pressing Favorite or Repeat while paused must rebuild the custom
        # buttons despite an unchanged MediaPlayer position.
        update(False, 103900, 180000, True)
        self.assertEqual(len(updates), 4)
        update(False, 103900, 180000, True, favorite_enabled=True)
        self.assertEqual(len(updates), 5)
        self.assertIn(
            ("custom", "org.koteuka404.pymusic.FAVORITE", "Favorite", 45),
            updates[-1],
        )
        update(False, 103900, 180000, True,
               repeat_enabled=True, favorite_enabled=True)
        self.assertEqual(len(updates), 6)
        self.assertIn(
            ("custom", "org.koteuka404.pymusic.REPEAT", "Repeat", 44),
            updates[-1],
        )

    def test_notification_has_validated_signature_and_cover(self):
        source = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        updater = source.split("def create_or_update_media_notification(", 1)[1].split(
            "def cancel_media_notification(", 1
        )[0]
        self.assertIn("signature == _LAST_NOTIFICATION_SIGNATURE", updater)
        self.assertIn("notification = b.build()", updater)
        self.assertIn("rememberNotification(notification)", updater)
        self.assertIn("nm.notify(NOTIF_ID, notification)", updater)
        self.assertIn("_LAST_NOTIFICATION_SIGNATURE = signature", updater)
        self.assertIn("style.setMediaSession(session_token)", updater)
        self.assertIn('style.setShowActionsInCompactView(*idx)', updater)
        audio = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        self.assertIn("large_icon_path=self._channel_thumb_local", audio)
        self.assertNotIn(
            "large_icon_path=self._art_path or self._channel_thumb_local", audio
        )
        self.assertNotIn(
            "large_icon_path=self._channel_thumb_local or self._art_path", audio
        )
        java = (
            ROOT / "java_src/org/koteuka404/pymusic/MediaSessionCallback.java"
        ).read_text(encoding="utf-8")
        self.assertIn("void onCustomAction(String action, Bundle extras)", java)
        self.assertIn('"org.koteuka404.pymusic.REPEAT".equals(action)', java)

    def test_resume_rebinds_native_touch_controls(self):
        video = (ANDROID / "video_player.py").read_text(encoding="utf-8")
        self.assertIn("self.controls_overlay.getParent() is not None", video)
        self.assertIn("self._controls_touch_views = []", video)
        self.assertIn("self._ensure_controls_overlay()", video)
        self.assertNotIn("self.surface_view.bringToFront()", video.split(
            "def _bring_controls_or_surface_front(self)", 1
        )[1].split("def _ensure_controls_overlay(", 1)[0])
        audio = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        resume = audio.split("def handle_app_resume(self):", 1)[1].split(
            "def _configure_video_block(", 1
        )[0]
        self.assertIn("self._set_video_controls_visible(", resume)
        self.assertIn("self._align_video_to_thumb", resume)
        self.assertIn("self._launch_video_after_audio_start(self._load_gen)", resume)
        self.assertIn('name="pymusic-video-after-audio"', audio)
        self.assertIn(
            'or bool(getattr(self, "_last_video_url", None))', audio
        )
        self.assertIn(
            'self._media_session.setActive(True)', resume
        )

    def test_media_metadata_keeps_video_art_separate_from_channel_avatar(self):
        recorded = []
        class Keys:
            METADATA_KEY_TITLE = "title"
            METADATA_KEY_ARTIST = "artist"
            METADATA_KEY_ALBUM = "album"
            METADATA_KEY_DURATION = "duration"
            METADATA_KEY_ALBUM_ART = "album_art"
            METADATA_KEY_ART = "art"
            METADATA_KEY_DISPLAY_ICON = "display_icon"
            METADATA_KEY_DISPLAY_ICON_URI = "display_icon_uri"
            METADATA_KEY_ART_URI = "art_uri"
            METADATA_KEY_ALBUM_ART_URI = "album_art_uri"
        class Builder:
            def __init__(self):
                self.data = {}
            def putString(self, key, val):
                self.data[key] = val
            def putLong(self, key, val):
                self.data[key] = val
            def putBitmap(self, key, value):
                self.data[key] = value
            def build(self):
                return dict(self.data)
        session = SimpleNamespace(setMetadata=lambda val: recorded.append(val))
        ns = {
            "_get_session": lambda: session,
            "_load_bitmap": lambda path: {
                "/cache/video.jpg": "VIDEO_BITMAP",
                "/cache/channel.jpg": "CHANNEL_BITMAP",
            }.get(path),
            "MediaMetadataBuilder": Builder,
            "MediaMetadata": Keys,
            "log": lambda *_: None,
            "vlog": lambda *_: None,
        }
        publish = isolate("media_android.py", "set_media_metadata", ns)
        publish(
            title="video", artist="channel",
            art_path="/cache/video.jpg",
            avatar_path="/cache/channel.jpg",
            avatar_uri="https://yt3.ggpht.com/channel-image=s88",
        )
        self.assertEqual(
            recorded[-1]["display_icon_uri"],
            "https://yt3.ggpht.com/channel-image=s88",
        )
        self.assertEqual(recorded[-1]["album_art"], "VIDEO_BITMAP")
        self.assertEqual(recorded[-1]["art"], "VIDEO_BITMAP")
        self.assertEqual(recorded[-1]["display_icon"], "CHANNEL_BITMAP")

        publish(
            title="next", artist="no avatar yet",
            art_path="/cache/video.jpg",
        )
        self.assertEqual(recorded[-1]["album_art"], "VIDEO_BITMAP")
        self.assertNotIn("display_icon", recorded[-1])
        self.assertNotIn("display_icon_uri", recorded[-1])
        for disallowed in (
            "http://yt3.ggpht.com/avatar",
            "https://yt3.ggpht.com.evil.example/avatar",
            "https://user:pass@yt3.ggpht.com/avatar",
            "https://example.com/avatar",
        ):
            publish(title="safety", art_path="/cache/video.jpg",
                    avatar_uri=disallowed)
            self.assertNotIn("display_icon_uri", recorded[-1])
        self.assertIn("album_art", recorded[-1])

    def test_notification_uses_channel_icon_not_video_artwork(self):
        source = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        notification = source.split(
            "def create_or_update_media_notification(", 1
        )[1].split("def cancel_media_notification(", 1)[0]
        self.assertIn("icon = _load_bitmap(large_icon_path)", notification)
        self.assertIn("b.setLargeIcon(icon)", notification)
        small_icon = isolate("media_android.py", "_safe_small_icon", {
            "R_draw": SimpleNamespace(ic_media_play=12345),
            "PythonActivity": SimpleNamespace(mActivity=SimpleNamespace(
                getApplicationInfo=lambda: SimpleNamespace(icon=98765)
            )),
        })
        self.assertEqual(small_icon(), 12345)

    def test_previous_video_cover_cannot_reappear_after_track_switch(self):
        audio = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        play = audio.split("def _play_audio_base(", 1)[1].split(
            "def _download_art_async(", 1
        )[0] if "def _play_audio_base(" in audio else audio
        self.assertIn("self._art_path = None", play)
        method = audio.split("def _download_art_async(", 1)[1].split(
            "def _channel_avatar_cache_path(", 1
        )[0]
        self.assertIn('video_url = str(self._last_video_url or "")', method)
        self.assertIn('if _playlist_same_video_core(', method)
        self.assertIn('str(self._last_video_url or ""), video_url', method)
        # A late result may be saved as that video's cover, but must never
        # overwrite the current player's artwork.
        self.assertLess(
            method.index("if _playlist_same_video_core("),
            method.index("self._art_path = path", method.index("if _playlist_same_video_core(")),
        )

    def test_media_icons_are_compiled_android_drawables(self):
        build = (ROOT / "buildozer.spec").read_text(encoding="utf-8")
        resources = (
            ("notification_repeat.png", "pymusic_repeat.png"),
            ("notification_repeat_active.png", "pymusic_repeat_active.png"),
            ("notification_favorite.png", "pymusic_favorite.png"),
            ("notification_favorite_active.png", "pymusic_favorite_active.png"),
        )
        for original, drawable in resources:
            self.assertTrue(
                (ANDROID / "ico" / original).exists(),
                original + " is missing",
            )
            self.assertIn(
                f"android_src/ico/{original}:drawable/{drawable}", build
            )
            icon_data = (ANDROID / "ico" / original).read_bytes()
            self.assertEqual(icon_data[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(
                (int.from_bytes(icon_data[16:20], "big"),
                 int.from_bytes(icon_data[20:24], "big")), (24, 24)
            )
            self.assertEqual(icon_data[25], 6)  # RGBA
            # Keep original 512px Kivy icons intact, but constrain SystemUI's
            # custom actions to a centered 12px glyph with 6px transparent
            # padding per side (MIUI scales the resource up in its 5 slots).
            left, right, top, bottom = _png_rgba_alpha_bounds(
                ANDROID / "ico" / original
            )
            self.assertGreaterEqual(left, 6)
            self.assertLessEqual(right, 17)
            self.assertGreaterEqual(top, 6)
            self.assertLessEqual(bottom, 17)
        ns = {
            "_ACTION_DRAWABLE_NAMES": frozenset(
                Path(name).stem for _, name in resources
            ),
            "PythonActivity": SimpleNamespace(mActivity=SimpleNamespace(
                getPackageName=lambda: "org.koteuka404.pymusic",
                getResources=lambda: SimpleNamespace(
                    getIdentifier=lambda name, kind, package: (
                        123 if name == "pymusic_repeat_active"
                        and kind == "drawable" and package == "org.koteuka404.pymusic"
                        else 456 if name == "pymusic_favorite" else 0
                    )
                )
            )),
            "log": lambda _: None,
        }
        resolved = isolate("media_android.py", "_media_action_icon", ns)
        self.assertEqual(resolved("pymusic_repeat_active", 33), 123)
        self.assertEqual(resolved("pymusic_favorite", 33), 456)
        self.assertEqual(resolved("not_allowlisted", 33), 33)
        self.assertEqual(resolved("pymusic_favorite_active", 33), 33)

    def test_album_art_republishes_when_downloaded_or_cached(self):
        audio = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        extract = audio.split("def _extract_and_start(", 1)[1]
        self.assertIn("art_path=self._art_path, art_uri=self._thumb", extract)
        download = audio.split("def _download_art_async(", 1)[1].split(
            "def _channel_avatar_cache_path(", 1
        )[0]
        self.assertIn("request_cached_image(url, applied)", download)
        self.assertIn("self._publish_media_metadata_now()", download)
        # The new centralized image-cache layer marshals the callback to
        # Kivy's UI thread rather than scheduling in the cover method.
        images = (ANDROID / "offline_image_cache.py").read_text(encoding="utf-8")
        self.assertIn("Clock.schedule_once(lambda _dt, path=result: callback(path), 0)", images)
        self.assertIn("artwork_path=self._art_path", audio)
        media = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        self.assertIn("b.setColorized(True)", media)
        self.assertIn('str(artwork_path or ""), cover_version', media)

    def test_favorite_and_repeat_use_same_player_state_as_kivy_buttons(self):
        player = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        self.assertIn("self._ms_favorite = self._act_favorite", player)
        self.assertIn("self._ms_repeat = self._act_repeat", player)
        self.assertIn("self.toggle_favorite()", player)
        self.assertIn("self.toggle_repeat()", player)
        self.assertIn(
            "favorite_enabled=bool(self._favorite)", player
        )
        self.assertIn(
            "repeat_enabled=bool(self.repeat)", player
        )
        code = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        self.assertIn("elif act == ACTION_FAVORITE:", code)
        self.assertIn('_pi_action(ACTION_FAVORITE, 207)', code)
        self.assertIn("pb.addCustomAction(str(ACTION_FAVORITE)", code)
        callback = (
            ROOT / "java_src/org/koteuka404/pymusic/MediaSessionCallback.java"
        ).read_text(encoding="utf-8")
        self.assertIn('"org.koteuka404.pymusic.FAVORITE".equals(action)', callback)

    def test_cover_download_does_not_disable_tls_or_allow_unbounded_files(self):
        audio = (ANDROID / "audio_screen.py").read_text(encoding="utf-8")
        method = audio.split("def _download_art_async(", 1)[1].split(
            "def _channel_avatar_cache_path(", 1
        )[0]
        self.assertIn("request_cached_image(url, applied)", method)
        images = (ANDROID / "offline_image_cache.py").read_text(encoding="utf-8")
        self.assertNotIn("ssl._create_unverified_context()", images)
        self.assertIn("ssl.create_default_context(cafile=certifi.where())", images)
        self.assertIn("class SafeRedirect(urllib.request.HTTPRedirectHandler)", images)
        self.assertIn("data = response.read(IMAGE_MAX_BYTES + 1)", images)
        self.assertIn("IMAGE_MAX_BYTES = 2 * 1024 * 1024", images)
        self.assertIn("image redirect left trusted YouTube HTTPS CDN", images)
        self.assertIn("os.replace(tmp, path)", images)


if __name__ == "__main__":
    unittest.main()
