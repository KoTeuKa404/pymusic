"""Offline-cache regression tests: no Android/Kivy installation required."""
from __future__ import annotations

import ast
import hashlib
import html
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

from android_src import recent_utils

ROOT = Path(__file__).resolve().parents[1] / "android_src"


def isolated_function(name, variables):
    tree = ast.parse((ROOT / "offline_image_cache.py").read_text(encoding="utf-8"))
    found = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(found) != 1:
        raise AssertionError(f"expected function {name}")
    isolated = ast.Module(body=found, type_ignores=[])
    exec(compile(ast.fix_missing_locations(isolated), "offline_image_cache.py", "exec"),
         variables)
    return variables[name]


class RecentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_recent = recent_utils.RECENT_PATH
        self.original_favorites = recent_utils.FAVORITES_PATH
        recent_utils.RECENT_PATH = os.path.join(self.tmp.name, "recent.json")
        recent_utils.FAVORITES_PATH = os.path.join(self.tmp.name, "favorites.json")

    def tearDown(self):
        recent_utils.RECENT_PATH = self.original_recent
        recent_utils.FAVORITES_PATH = self.original_favorites
        self.tmp.cleanup()

    def test_preserves_audio_cover_and_avatar_after_replay(self):
        url = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
        recent_utils.upsert_recent(url, "Initial", "Channel", "https://i.ytimg.com/a.jpg")
        recent_utils.update_recent_cache(url, "/private/offline/track.m4a")
        recent_utils.update_recent_art(url, "/private/offline/cover.jpg")
        recent_utils.update_recent_avatar(url, "https://yt3.ggpht.com/avatar", "/private/avatar.jpg")
        recent_utils.upsert_recent(url, "Corrected", "Channel", "")
        items = recent_utils.load_recent()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Corrected")
        self.assertEqual(items[0]["cache_path"], "/private/offline/track.m4a")
        self.assertEqual(items[0]["art_path"], "/private/offline/cover.jpg")
        self.assertEqual(items[0]["avatar_path"], "/private/avatar.jpg")
        self.assertEqual(items[0]["avatar_url"], "https://yt3.ggpht.com/avatar")
        self.assertFalse(os.path.exists(recent_utils.RECENT_PATH + ".tmp"))

    def test_history_playlist_snapshot_deduplicates_and_validates_video_ids(self):
        entries = [
            {"url": "https://m.youtube.com/watch?v=AAAAAAAAAAA&list=RDfoo", "title": "Newest"},
            {"url": "https://youtu.be/AAAAAAAAAAA", "title": "Duplicate"},
            {"url": "https://youtube.com/shorts/BBBBBBBBBBB", "title": "Second"},
            {"url": "https://youtube.com.evil.example/watch?v=CCCCCCCCCCC"},
            {"url": "https://user@youtube.com/watch?v=DDDDDDDDDDD"},
            {"url": "https://youtube.com/playlist?list=PLfake"},
            {},
        ]
        queue = recent_utils.history_playlist_tracks(entries)
        self.assertEqual([item["video_id"] for item in queue], ["AAAAAAAAAAA", "BBBBBBBBBBB"])
        self.assertEqual(queue[0]["title"], "Newest")
        self.assertEqual(queue[1]["url"], "https://www.youtube.com/watch?v=BBBBBBBBBBB")
        entries[0]["title"] = "Changed"
        self.assertEqual(queue[0]["title"], "Newest")

    def test_history_playlist_offline_skips_uncached_without_removing_rows(self):
        queue = [{"url": str(i)} for i in range(4)]
        select = recent_utils.history_playable_index
        calls = []
        def cached(url):
            calls.append(url)
            return url in ("1", "3")
        self.assertEqual(select(queue, 0, 1, True, cached), 0)
        self.assertEqual(calls, [])
        self.assertEqual(select(queue, 0, 1, False, cached), 1)
        self.assertEqual(select(queue, 2, 1, False, cached), 3)
        self.assertEqual(select(queue, 0, -1, False, cached), 3)
        self.assertEqual(select(queue, 4, 1, False, cached), 1)
        self.assertIsNone(select(queue, 0, 1, False, lambda url: None))
        self.assertEqual(len(queue), 4)

    def test_recent_items_remain_bounded_and_favorites_remain_pinned(self):
        for index in range(recent_utils.MAX_RECENT + 5):
            recent_utils.upsert_recent(f"https://youtube.com/watch?v={index:011d}",
                                       f"Title {index}", "Artist", "")
        self.assertEqual(len(recent_utils.load_recent()), recent_utils.MAX_RECENT)
        self.assertIn("Title 84", recent_utils.load_recent()[0]["title"])
        recent_utils.upsert_favorite({"url": "https://youtube.com/watch?v=00000000000",
                                      "cache_path": "/private/saved.m4a"})
        self.assertEqual(len(recent_utils.load_favorites()), 1)
        recent_utils.remove_favorite("https://youtube.com/watch?v=00000000000")
        self.assertEqual(recent_utils.load_favorites(), [])


class ImageValidationTests(unittest.TestCase):
    def setUp(self):
        self.variables = {
            "html": html,
            "urllib": urllib,
            "_IMAGE_HOSTS": frozenset({
                "i.ytimg.com", "img.youtube.com", "i1.ytimg.com",
                "yt3.ggpht.com", "yt3.googleusercontent.com",
            }),
        }
        self.normalize = isolated_function("_url", self.variables)

    def test_accepts_only_verified_https_youtube_image_hosts(self):
        self.assertEqual(
            self.normalize("https://i.ytimg.com/vi/AAAAAAAAAAA/mqdefault.jpg?ts=1"),
            "https://i.ytimg.com/vi/AAAAAAAAAAA/mqdefault.jpg",
        )
        self.assertTrue(self.normalize("https://yt3.ggpht.com/a=s88"))
        for candidate in (
            "http://i.ytimg.com/image.jpg",
            "https://i.ytimg.com.attacker.example/image.jpg",
            "https://evil.example/cover.jpg",
            "https://i.ytimg.com:8443/image.jpg",
            "https://user:pass@i.ytimg.com/image.jpg",
        ):
            self.assertFalse(self.normalize(candidate), candidate)

    def test_cache_rejects_truncated_and_false_images(self):
        magic = isolated_function("_image_type", {})
        self.assertEqual(magic(bytes.fromhex("ffd8ff") + b"x"), "jpg")
        self.assertEqual(magic(bytes.fromhex("89504e470d0a1a0a") + b"x"), "png")
        self.assertEqual(magic(b"RIFF0000WEBP" + b"x"), "webp")
        self.assertEqual(magic(b"<html>not a thumbnail"), "")

    def test_local_image_exists_only_when_complete_and_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = "https://i.ytimg.com/vi/AAAAAAAAAAA/mqdefault.jpg"
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
            image_path = os.path.join(tmp, digest + ".jpg")
            variables = {
                "os": os, "time": time, "IMAGE_MAX_BYTES": 2 * 1024 * 1024,
                "_IMAGE_EXTENSIONS": ("jpg", "png", "webp"),
                "_directory": lambda: tmp, "_digest": lambda s: hashlib.sha256(s.encode()).hexdigest(),
                "_url": self.normalize,
                "_image_type": isolated_function("_image_type", {}),
            }
            lookup = isolated_function("get_cached_image_path", variables)
            Path(image_path).write_bytes(b"<html>" + b"x" * 150)
            self.assertIsNone(lookup(url))
            Path(image_path).write_bytes(bytes.fromhex("ffd8ff") + b"x" * 150)
            self.assertEqual(lookup(url), image_path)


class AudioCacheSchedulingTests(unittest.TestCase):
    def test_repeat_prefers_complete_local_audio_over_remote_url(self):
        tree = ast.parse((ROOT / "audio_screen.py").read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "_restart_same")
        calls = []
        scope = {"ma": SimpleNamespace(
            _mp_reset_release=lambda: calls.append("reset"),
            is_network_available=lambda: False)}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                     "audio_screen.py", "exec"), scope)
        owner = SimpleNamespace(
            _playback_desired=True, _user_paused=False, _last_video_url="track", _load_gen=7,
            _resume_pos_ms=5000, _bg_endguard_fired_gen=7,
            _url_cache={"track": {"audio_url": "https://remote"}},
            _try_start_cached_audio=lambda url, gen: calls.append((url, gen)) or True,
        )
        scope["_restart_same"](owner)
        self.assertEqual(calls, ["reset", ("track", 8)])
        self.assertEqual(owner._load_gen, 8)
        self.assertEqual(owner._completion_guard_gen, -1)
        self.assertEqual(owner._resume_pos_ms, 0)
        self.assertEqual(owner._bg_endguard_fired_gen, -1)

    def test_native_repeat_is_local_and_respects_latest_toggle_and_generation(self):
        tree = ast.parse((ROOT / "audio_screen.py").read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "_sync_native_repeat")
        calls = []
        player = object()
        scope = {"ma": SimpleNamespace(android_player=player,
                  _mp_set_looping=lambda p, provider: calls.append((p, provider)))}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                     "audio_screen.py", "exec"), scope)
        owner = SimpleNamespace(_load_gen=7, repeat=True, _stream_url="file:///track.webm",
                                _video_active=False)
        owner._is_current_gen = lambda gen: gen == owner._load_gen
        scope["_sync_native_repeat"](owner)
        self.assertIs(calls[0][0], player)
        provider = calls[0][1]
        self.assertTrue(provider())
        owner.repeat = False
        self.assertFalse(provider())
        owner.repeat = True
        owner._video_active = True
        self.assertFalse(provider())
        owner._video_active = False
        owner._stream_url = "https://remote"
        self.assertFalse(provider())
        owner._stream_url = "file:///track.webm"
        owner._load_gen = 8
        self.assertFalse(provider())

    def test_offline_recovery_switches_remote_stream_to_local_cache(self):
        tree = ast.parse((ROOT / "player_stability_v6.py").read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "recover_network_safe")
        calls = []
        scope = {
            "ensure_network_state": lambda self: None,
            "_network_available": lambda media: False,
            "media": object(),
            "current_position": lambda self, pos: pos,
            "start_network_wait": lambda self, pos: calls.append(("wait", pos)),
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                     "player_stability_v6.py", "exec"), scope)
        owner = SimpleNamespace(
            _playback_desired=True, _user_paused=False, _last_video_url="track",
            _stream_url="https://remote", _load_gen=7, _network_waiting_v6=True,
            _try_start_cached_audio=lambda url, gen: calls.append((url, gen)) or True,
        )
        scope["recover_network_safe"](owner, "stall", 12000, force_fresh=True)
        self.assertEqual(calls, [("track", 7)])
        self.assertEqual(owner._resume_pos_ms, 12000)
        self.assertFalse(owner._network_waiting_v6)
        owner._try_start_cached_audio = lambda url, gen: False
        scope["recover_network_safe"](owner, "stall", 13000)
        self.assertEqual(calls[-1], ("wait", 13000))
        owner._user_paused = True
        scope["recover_network_safe"](owner, "stall", 14000)
        self.assertEqual(calls[-1], ("wait", 13000))

    def test_runtime_patch_preserves_generation_aware_scheduler(self):
        tree = ast.parse((ROOT / "pymusic_runtime_patch.py").read_text(encoding="utf-8"))
        assignments = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)]
        self.assertFalse(any(isinstance(target, ast.Attribute) and
                             target.attr == "_cache_audio_async"
                             for node in assignments for target in node.targets))
        screen = ast.parse((ROOT / "audio_screen.py").read_text(encoding="utf-8"))
        scheduler = next(node for node in ast.walk(screen)
                         if isinstance(node, ast.FunctionDef) and node.name == "_cache_audio_async")
        self.assertIn("gen", [arg.arg for arg in scheduler.args.kwonlyargs])

    def test_favorite_retries_with_fresh_source_after_failure(self):
        tree = ast.parse((ROOT / "audio_screen.py").read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and
                      node.name == "_cache_current_favorite_async")
        calls = []
        url = "https://www.youtube.com/watch?v=AAAAAAAAAAA"

        class ImmediateThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        helper = SimpleNamespace(
            extract_audio_info=lambda value, prefer_compat: (
                calls.append(("extract", value, prefer_compat)) or
                {"audio_url": "https://a.googlevideo.com/fresh" if prefer_compat
                 else "https://a.googlevideo.com/expired"}),
            invalidate_audio_info_cache=lambda value: calls.append(("invalidate", value)),
        )
        state = dict(
            threading=SimpleNamespace(Thread=ImmediateThread),
            time=SimpleNamespace(monotonic=lambda: 100.0, sleep=lambda _: None),
            ma=SimpleNamespace(is_network_available=lambda: True),
            is_favorite=lambda value: value == url, ydlh=helper,
            update_favorite_cache=lambda value, path: calls.append(("saved", value, path)),
        )
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                     "audio_screen.py", "exec"), state)
        owner = SimpleNamespace(
            _cache_key=lambda value: value,
            _offline_cache_state_lock=threading.RLock(),
            _fav_cache_inflight=set(), _favorite_cache_retry_at={},
            _find_cached_audio=lambda value: None,
            _download_audio_locally=lambda value, source, headers:
                "/private/track.m4a" if source.endswith("/fresh") else None,
        )
        run = state["_cache_current_favorite_async"]
        self.assertTrue(run(owner, url))
        self.assertEqual(calls, [
            ("extract", url, False), ("invalidate", url),
            ("extract", url, True), ("saved", url, "/private/track.m4a"),
        ])
        self.assertFalse(owner._fav_cache_inflight)
        self.assertFalse(run(owner, url, retry=True))


if __name__ == "__main__":
    unittest.main()
