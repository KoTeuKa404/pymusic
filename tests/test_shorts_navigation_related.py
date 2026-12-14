"""Offline checks for native Shorts, swipe navigation and recommendation origin."""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "android_src"
JAVA = ROOT / "java_src/org/koteuka404/pymusic/WebViewClientBridge.java"


def isolate(file: str, name: str, context: dict):
    tree = ast.parse((ANDROID / file).read_text(encoding="utf-8"))
    found = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    assert len(found) == 1, (file, name, len(found))
    exec(
        compile(ast.fix_missing_locations(ast.Module(body=found, type_ignores=[])),
                file, "exec"),
        context,
    )
    return context[name]


class ShortsAndNavigationTests(unittest.TestCase):
    def test_short_video_search_result_no_longer_discarded(self):
        scope = {"re": re}
        for name in ("_extract_text", "_extract_thumbnail", "_is_shorts_video",
                     "_shorts_shelf_items", "_find_continuation", "_parse_items"):
            isolate("youtube_search.py", name, scope)
        entries = [
            {"videoRenderer": {
                "videoId": "abc123def45",
                "title": {"simpleText": "A real Short"},
                "ownerText": {"simpleText": "Creator"},
                "thumbnailOverlays": [
                    {"thumbnailOverlayTimeStatusRenderer": {"style": "SHORTS"}}
                ],
            }},
            {"reelShelfRenderer": {
                "items": [
                    {"reelItemRenderer": {
                        "videoId": "sss111aaa22",
                        "headline": {"simpleText": "Short from reel shelf"}
                    }},
                ]
            }},
            {"videoRenderer": {
                "videoId": "vvv111bbb22",
                "title": {"simpleText": "Full length video"},
            }},
        ]
        videos, playlists, token = scope["_parse_items"](entries)
        self.assertEqual(len(videos), 3)
        self.assertEqual(playlists, [])
        self.assertIsNone(token)
        self.assertEqual(videos[0][0], "https://www.youtube.com/shorts/abc123def45")
        self.assertEqual(videos[1][0], "https://www.youtube.com/shorts/sss111aaa22")
        self.assertEqual(videos[2][0], "https://www.youtube.com/watch?v=vvv111bbb22")
        self.assertEqual(videos[0][4], "Shorts")

    def test_malformed_shorts_do_not_create_arbitrary_urls(self):
        scope = {"re": re}
        for name in ("_extract_text", "_extract_thumbnail", "_shorts_shelf_items"):
            isolate("youtube_search.py", name, scope)
        cards = scope["_shorts_shelf_items"]({
            "items": [
                {"reelItemRenderer": {"videoId": "../not-video"}},
                {"reelItemRenderer": {"videoId": "abc123def45"}},
                {"reelItemRenderer": {"videoId": "abc123def45"}},
            ]
        })
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0][0], "https://www.youtube.com/shorts/abc123def45")

    def test_mix_opens_playlist_from_web_and_pasted_link(self):
        from urllib.parse import urlparse, parse_qs
        url = "https://m.youtube.com/watch?v=abc123def45&list=RDabc123def45&start_radio=1"
        calls = []
        canonical = "https://www.youtube.com/watch?v=abc123def45"
        player = SimpleNamespace(open_playlist=lambda *a, **kw: calls.append((a, kw)))
        scope = {"urlparse": urlparse, "parse_qs": parse_qs, "re": re,
                 "_pymusic_mix_video_url": lambda value: (canonical, "abc123def45"),
                 "Clock": SimpleNamespace(schedule_once=lambda f, dt=0: f(dt))}
        web = isolate("main.py", "_webview_play", dict(scope))
        web(SimpleNamespace(manager=SimpleNamespace(get_screen=lambda name: player)), url)
        fetch = isolate("main.py", "_fetch_results_thread", dict(scope))
        fetch(player, url)
        self.assertEqual(len(calls), 2)
        for args, kwargs in calls:
            self.assertEqual(args[0], canonical + "&list=RDabc123def45")
            self.assertEqual(kwargs["start_video_id"], "abc123def45")
            self.assertEqual(kwargs["fallback_url"], canonical)

    def test_mix_queue_reads_only_matching_playlist_panel(self):
        scope = {"Any": object, "re": re,
                 "_text": lambda node: (node or {}).get("simpleText", "") if isinstance(node, dict) else str(node or ""),
                 "_channel": lambda node: "Artist", "_duration": lambda node: "3:30"}
        isolate("related_videos.py", "_path", scope)
        parse = isolate("related_videos.py", "_mix_panel_entries", scope)
        def row(vid):
            return {"playlistPanelVideoRenderer": {"videoId": vid, "title": {"simpleText": vid}}}
        def panel(list_id, rows):
            return {"playlistPanelRenderer": {"playlistId": list_id, "contents": rows}}
        data = {"wrong": panel("RDother", [row("zzz123def45")]),
                "real": panel("RDabc123def45", [row("abc123def45"), row("aaa123def45"), row("abc123def45")])}
        self.assertEqual([e["id"] for e in parse(data, "RDabc123def45")["entries"]],
                         ["abc123def45", "aaa123def45"])
        self.assertEqual(parse(data, "RDmissing"), {})
        desktop = {"contents": {"twoColumnWatchNextResults": {"playlist": {"playlist":
            {"playlistId": "RDabc123def45", "contents": [row("abc123def45"), row("aaa123def45")]}}}}}
        self.assertEqual(len(parse(desktop, "RDabc123def45")["entries"]), 2)

    def test_watch_next_continuation_uses_feed_token_not_comment_token(self):
        scope = {"Any": object}
        token = isolate("related_videos.py", "_continuation_token", scope)
        roots = isolate("related_videos.py", "_next_page_roots", scope)
        def item(value):
            return {"continuationItemRenderer": {"continuationEndpoint": {
                "continuationCommand": {"token": value}}}}
        data = {"onResponseReceivedEndpoints": [
            {"appendContinuationItemsAction": {"targetId": "comments-section",
                                               "continuationItems": [item("comments")]}},
            {"appendContinuationItemsAction": {"targetId": "watch-next-feed",
                                               "continuationItems": [item("next-page")]}}
        ]}
        self.assertEqual(token(roots(data)), "next-page")
        self.assertEqual(token([{"menu": item("unrelated")}]), "")
        self.assertEqual(token([]), "")

    def test_watch_next_is_not_a_search_feed(self):
        scope = {"Any": object}
        isolate("related_videos.py", "_path", scope)
        isolate("related_videos.py", "_related_roots", scope)
        fake = {
            "contents": {
                "twoColumnWatchNextResults": {
                    "secondaryResults": {
                        "secondaryResults": {
                            "results": [{"compactVideoRenderer": {"videoId": "abc123def45"}}]
                        }
                    }
                }
            },
            "searchResults": {"items": [{"videoRenderer": {"videoId": "other"}}]},
        }
        self.assertEqual(
            scope["_related_roots"](fake)[0],
            fake["contents"]["twoColumnWatchNextResults"]["secondaryResults"]
                ["secondaryResults"]["results"],
        )
        self.assertEqual(
            scope["_related_roots"]({"searchResults": fake["searchResults"]}), []
        )
        runtime = (ANDROID / "pymusic_runtime_patch.py").read_text(encoding="utf-8")
        self.assertIn('source = "playlist"', runtime)
        self.assertIn('"Наступні з плейлиста"', runtime)
        self.assertIn('"source": self._related_source', runtime)

    def test_offline_web_destination_uses_local_search(self):
        calls = []
        manager = SimpleNamespace(current="audio",
                                  screen_names=("search", "web", "shorts", "audio"))
        root = SimpleNamespace(sm=manager, _active_tab="web")
        go = isolate("main.py", "set_screen", {
            "ma": SimpleNamespace(is_network_available=lambda: False,
                                  apply_light_system_bars=lambda: calls.append("bars"))
        })
        go(root, "web")
        self.assertEqual(manager.current, "search")
        self.assertEqual(root._active_tab, "search")
        self.assertEqual(calls, ["bars"])

    def test_explicit_youtube_swipe_does_not_depend_on_video_ready_or_network_probe(self):
        player = SimpleNamespace(_video_active=False, _video_enabled=True)
        manager = SimpleNamespace(current="audio",
                                  screen_names=("search", "web", "shorts", "audio"),
                                  get_screen=lambda name: player)
        root = SimpleNamespace(sm=manager, _active_tab="web", _swipe_order=("web", "audio"))
        checks = []
        def offline():
            checks.append("network")
            return False
        go = isolate("main.py", "set_screen", {
            "ma": SimpleNamespace(is_network_available=offline,
                                  apply_light_system_bars=lambda: None)
        })
        switch = isolate("main.py", "_switch_relative", {})
        root.set_screen = lambda name, **kwargs: go(root, name, **kwargs)
        root._switch_relative = lambda delta: switch(root, delta)
        # Full route, not a mocked destination: explicit swipe is preserved
        # even with the decoder unprepared and a false connectivity result.
        go(root, "swipe_left")
        self.assertEqual(manager.current, "web")
        self.assertEqual(checks, [])
        manager.current = "audio"
        go(root, "swipe_right")
        self.assertEqual(manager.current, "search")
        go(root, "swipe_left")
        self.assertEqual(manager.current, "web")
        manager.current = "audio"
        go(root, "web")
        self.assertEqual(manager.current, "search")
        self.assertEqual(checks, ["network"])

    def test_swipe_navigation_is_bounded_and_directional(self):
        switch = isolate("main.py", "_switch_relative", {})
        module = ast.parse((ANDROID / "main.py").read_text(encoding="utf-8"))
        root = next(node for node in module.body
                    if isinstance(node, ast.ClassDef) and node.name == "RootLayout")
        order = next(node for node in ast.walk(root)
                     if isinstance(node, ast.Assign) and any(
                         isinstance(target, ast.Attribute)
                         and target.attr == "_swipe_order" for target in node.targets))
        swipe_order = ast.literal_eval(order.value)
        self.assertEqual(swipe_order, ("web", "audio"))
        player = SimpleNamespace(_video_active=True)
        holder = SimpleNamespace(
            sm=SimpleNamespace(current="web", get_screen=lambda name: player),
            _swipe_order=swipe_order,
        )
        transitions = []
        def set_screen(name, **kwargs):
            transitions.append(name)
            holder.sm.current = name
        holder.set_screen = set_screen

        self.assertFalse(switch(holder, -1))
        self.assertEqual(holder.sm.current, "web")
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "audio")
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "web")
        self.assertTrue(switch(holder, 1))
        self.assertTrue(switch(holder, -1))
        self.assertEqual(holder.sm.current, "web")
        self.assertFalse(switch(holder, -1))
        self.assertEqual(transitions, ["audio", "web", "audio", "web"])

        for screen in ("shorts",):
            with self.subTest(screen=screen):
                holder.sm.current = screen
                self.assertFalse(switch(holder, -1))
                self.assertEqual(holder.sm.current, screen)
                self.assertTrue(switch(holder, 1))
                self.assertEqual(holder.sm.current, "audio")
                self.assertTrue(switch(holder, -1))
                self.assertEqual(holder.sm.current, "web")

        holder.sm.current = "unknown"
        self.assertFalse(switch(holder, 1))
        self.assertEqual(holder.sm.current, "unknown")

        # An audio-only/thumbnail screen always opens local Web Search.
        player._video_active = False
        holder.sm.current = "audio"
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "web")
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "audio")
        self.assertTrue(switch(holder, -1))
        self.assertEqual(holder.sm.current, "search")
        self.assertFalse(switch(holder, -1))
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "web")
        self.assertTrue(switch(holder, 1))
        self.assertEqual(holder.sm.current, "audio")
        self.assertTrue(switch(holder, -1))
        self.assertEqual(holder.sm.current, "search")
        holder.set_screen = lambda name, **kwargs: None
        self.assertFalse(switch(holder, 1))
        self.assertEqual(holder.sm.current, "search")

    def test_video_surface_swipe_is_not_a_transport_tap(self):
        classify = isolate("video_player.py", "_classify_surface_gesture", {})
        self.assertEqual(classify(-160, 10, .3, 1), "swipe_left")
        self.assertEqual(classify(160, 10, .3, 1), "swipe_right")
        self.assertEqual(classify(2, 3, .15, 1), "tap")
        self.assertIsNone(classify(20, 180, .3, 1))
        self.assertIsNone(classify(-160, 10, 1.1, 1))
        self.assertIsNone(classify(30, 0, .3, 1))
        calls = []
        root = SimpleNamespace(sm=SimpleNamespace(current="audio"),
                               set_screen=lambda name, **kwargs: calls.append((name, kwargs)))
        tap = isolate("audio_screen.py", "_native_video_tap", {
            "App": SimpleNamespace(get_running_app=lambda: SimpleNamespace(root=root)),
            "Clock": SimpleNamespace(schedule_once=lambda fn, dt: fn(dt)),
        })
        owner = SimpleNamespace(_video_controls_visible=False)
        tap(owner, "swipe_left")
        self.assertEqual(calls, [("web", {"explicit": True})])
        root.sm.current = "search"
        tap(owner, "swipe_right")
        self.assertEqual(calls, [("web", {"explicit": True})])

    def test_android_back_from_player_routes_to_search(self):
        calls = []
        holder = SimpleNamespace(sm=SimpleNamespace(current="audio"))
        def set_screen(name):
            calls.append(name)
            holder.sm.current = name
        holder.set_screen = set_screen
        back = isolate("main.py", "_on_player_back_key", {})
        self.assertTrue(back(holder, None, 27))
        self.assertEqual(calls, ["search"])
        self.assertFalse(back(holder, None, 27))
        holder.sm.current = "audio"
        self.assertFalse(back(holder, None, 85))
        self.assertEqual(holder.sm.current, "audio")
        self.assertTrue(back(holder, None, 1073742094))
        self.assertEqual(calls, ["search", "search"])
        java = (JAVA.parent / "MediaKeyActivity.java").read_text(encoding="utf-8")
        self.assertIn('i.putExtra("mode", "search")', java)
        self.assertIn("keyCode == KeyEvent.KEYCODE_BACK", java)
        self.assertIn("public void onBackPressed()", java)

    def test_history_button_opens_local_queue_without_playlist_fetch(self):
        from android_src.recent_utils import history_playlist_tracks, history_playable_index
        entries = [{"url": "https://youtu.be/AAAAAAAAAAA", "title": "One"},
                   {"url": "https://youtu.be/BBBBBBBBBBB", "title": "Two"}]
        calls = []
        player = SimpleNamespace(_find_cached_audio=lambda url: url.endswith("BBBBBBBBBBB"))
        owner = SimpleNamespace(
            manager=SimpleNamespace(get_screen=lambda name: player),
            _search_generation=4,
            _open_playlist_on_ui=lambda *args, **kwargs: calls.append((args, kwargs)),
        )
        open_history = isolate("main.py", "open_history_playlist", {
            "load_recent": lambda: entries,
            "history_playlist_tracks": history_playlist_tracks,
            "history_playable_index": history_playable_index,
            "ma": SimpleNamespace(is_network_available=lambda: False),
        })
        open_history(owner)
        self.assertEqual(owner._search_generation, 5)
        self.assertEqual(len(calls[0][0][0]), 2)
        self.assertEqual(calls[0][1], {"start_index": 1, "history_playlist": True})
        calls.clear()
        entries.clear()
        open_history(owner)
        self.assertEqual(calls, [])

    def test_history_next_stays_in_snapshot_and_skips_unavailable_audio(self):
        from android_src.recent_utils import history_playable_index
        calls = []
        playlist = SimpleNamespace(tracks=[{"url": "a"}, {"url": "b"}, {"url": "c"}], index=0)
        player = SimpleNamespace(
            playlist=playlist, _history_playlist=True,
            _find_cached_audio=lambda url: url in ("a", "c"),
            _play_from_playlist_index=lambda index: calls.append(index),
        )
        step = isolate("audio_screen.py", "_history_step", {
            "history_playable_index": history_playable_index,
            "ma": SimpleNamespace(is_network_available=lambda: False),
        })
        player._history_step = lambda direction: step(player, direction)
        advance = isolate("audio_screen.py", "_advance_to_next_track_base", {})
        self.assertTrue(advance(player))
        self.assertEqual(calls, [2])
        playlist.index = 2
        self.assertTrue(advance(player))
        self.assertEqual(calls, [2, 0])

    def test_web_search_entry_resets_recent_list_and_rejects_late_search(self):
        calls = []
        owner = SimpleNamespace(
            _search_generation=4, _search_query="old query",
            _continuation="old-token", _ytcfg={"old": True}, _loading_more=True,
            ids=SimpleNamespace(
                search_input=SimpleNamespace(text="old query", focus=True),
                search_history_box=SimpleNamespace(clear_widgets=lambda: None),
                results_scroll=SimpleNamespace(scroll_y=0.0)),
            show_recent_videos=lambda: calls.append("recent"),
            _append_results_on_ui=lambda *args: calls.append("stale"),
            _show_results_on_ui=lambda *args: calls.append("stale"),
        )
        module = ast.parse((ANDROID / "main.py").read_text(encoding="utf-8"))
        cls = next(n for n in module.body if isinstance(n, ast.ClassDef)
                   and n.name == "YoutubeSearchScreen")
        enter = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                     and n.name == "on_pre_enter")
        scope = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[enter], type_ignores=[])),
                     "main.py", "exec"), scope)
        scope["on_pre_enter"](owner)
        self.assertEqual(owner._search_generation, 5)
        self.assertEqual(owner._search_query, "")
        self.assertIsNone(owner._continuation)
        self.assertFalse(owner._loading_more)
        self.assertEqual(owner.ids.results_scroll.scroll_y, 1.0)
        self.assertEqual(owner.ids.search_input.text, "")
        pending = []
        more = isolate("main.py", "_fetch_more_thread", {
            "fetch_youtube_continuation": lambda *args: ([], [], None),
            "Clock": SimpleNamespace(schedule_once=lambda fn, dt: pending.append(fn)),
        })
        more(owner, 4, "old-token", {})
        pending[0](0)
        self.assertEqual(calls, ["recent"])
        from urllib.parse import urlparse
        fetch = isolate("main.py", "_fetch_results_thread", {
            "urlparse": urlparse, "re": re,
            "_pymusic_mix_video_url": lambda query: None,
            "fetch_youtube_results": lambda query: ([], [], None, {}),
            "Clock": SimpleNamespace(schedule_once=lambda fn, dt: pending.append(fn)),
        })
        fetch(owner, "old query", 4)
        pending[-1](0)
        self.assertEqual(calls, ["recent"])

    def test_pasted_shorts_link_is_routed_before_audio_extraction(self):
        import re
        from urllib.parse import urlparse
        scheduled = []
        player = SimpleNamespace(open_shorts=lambda url: scheduled.append(url))
        scope = {
            "re": re,
            "urlparse": urlparse,
            "Clock": SimpleNamespace(
                schedule_once=lambda fn, delay: fn(0)
            ),
            "_pymusic_mix_video_url": lambda value: (
                (_ for _ in ()).throw(
                    AssertionError("Shorts URL must not become watch audio")
                )
            ),
        }
        fetch = isolate("main.py", "_fetch_results_thread", scope)
        fetch(player, "https://www.youtube.com/shorts/abc123def45")
        self.assertEqual(
            scheduled, ["https://www.youtube.com/shorts/abc123def45"]
        )

    def test_native_swipe_does_not_hide_browser_before_screen_transition(self):
        calls = []
        namespace = {
            "_mode_handler": lambda mode: calls.append(("route", mode)),
            "webview_hide": lambda: calls.append(("hide", None)),
            "Clock": SimpleNamespace(
                schedule_once=lambda callback, dt: callback(dt)
            ),
            "log": lambda message: None,
        }
        dispatch = isolate("media_android.py", "_dispatch_mode", namespace)
        dispatch("swipe_left")
        dispatch("swipe_right")
        dispatch("search")
        self.assertEqual(calls, [
            ("route", "swipe_left"), ("route", "swipe_right"),
            ("route", "search"),
        ])
        # The destination screen's on_pre_leave is responsible for hiding
        # when switching to a Kivy screen, not this Android intent router.
        source = (ANDROID / "media_android.py").read_text(encoding="utf-8")
        mode = source.split("def _dispatch_mode(", 1)[1].split(
            "def _is_youtube_playback_browse_url(", 1
        )[0]
        self.assertNotIn("webview_hide()", mode)

    def test_webview_to_shorts_never_hides_shared_native_browser(self):
        events = []
        class Manager:
            current = "web"
            screen_names = ("search", "web", "shorts", "audio")
            def __init__(self):
                self.screens = {
                    name: SimpleNamespace(name=name, _keep_webview_on_leave=False)
                    for name in self.screen_names
                }
            def get_screen(self, name):
                return self.screens[name]
        manager = Manager()
        root = SimpleNamespace(
            sm=manager,
            _active_tab="web",
            _switch_relative=lambda delta: None,
        )
        go = isolate("main.py", "set_screen", {
            "ma": SimpleNamespace(
                apply_light_system_bars=lambda: None
            )
        })
        module = ast.parse((ANDROID / "main.py").read_text(encoding="utf-8"))
        web_class = next(
            cls for cls in module.body
            if isinstance(cls, ast.ClassDef) and cls.name == "YoutubeWebScreen"
        )
        web_method = next(
            node for node in web_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "on_pre_leave"
        )
        web_method.decorator_list = []
        scope = {
            "ma": SimpleNamespace(webview_hide=lambda: events.append("hide"))
        }
        exec(compile(ast.fix_missing_locations(
            ast.Module(body=[web_method], type_ignores=[])
        ), "main.py", "exec"), scope)
        web_leave = scope["on_pre_leave"]
        # Both screen classes have their own on_pre_leave override. Inspect
        # its body so a future refactor cannot accidentally reintroduce a
        # hide() between screens sharing the one Android WebView.
        source = (ANDROID / "main.py").read_text(encoding="utf-8")
        shorts = source.split("class YoutubeShortsScreen(", 1)[1].split(
            "class RootLayout(", 1
        )[0]
        self.assertIn('if getattr(self, "_keep_webview_on_leave", False):', shorts)

        go(root, "shorts")
        self.assertEqual(manager.current, "shorts")
        self.assertTrue(manager.get_screen("web")._keep_webview_on_leave)
        web_leave(manager.get_screen("web"))
        self.assertEqual(events, [])
        self.assertFalse(manager.get_screen("web")._keep_webview_on_leave)

        go(root, "audio")
        self.assertEqual(manager.current, "audio")
        self.assertFalse(manager.get_screen("shorts")._keep_webview_on_leave)

        go(root, "web")
        self.assertEqual(manager.current, "web")
        web_leave(manager.get_screen("web"))
        self.assertEqual(events, ["hide"])

    def test_no_black_nav_bar_in_kivy_or_native_youtube(self):
        main = (ANDROID / "main.py").read_text(encoding="utf-8")
        java = JAVA.read_text(encoding="utf-8")
        self.assertNotIn("def _build_bottom_bar(", main)
        self.assertNotIn("self._build_bottom_bar()", main)
        self.assertNotIn("class BottomNavButton(", main)
        self.assertNotIn("document.createElement('div');bar.id='pymusic-bottom'", java)
        self.assertIn("old.remove()", java)
        self.assertIn('dispatchMode(dx < 0 ? "swipe_left" : "swipe_right")', java)
        self.assertIn("return false;", java)
        self.assertIn("Math.abs(dx) > Math.abs(dy) * 1.8f", java)
        self.assertIn("on_touch_down(self, touch)", main)
        self.assertIn("on_touch_up(self, touch)", main)

    def test_shorts_not_redirected_to_audio_and_still_scroll_vertically(self):
        main = (ANDROID / "main.py").read_text(encoding="utf-8")
        java = JAVA.read_text(encoding="utf-8")
        self.assertIn("class YoutubeShortsScreen(YoutubeWebScreen):", main)
        self.assertIn('"https://m.youtube.com/shorts"', main)
        self.assertIn('root.open_shorts(url)', main)
        self.assertIn('"Shorts" if is_short else dur', (ANDROID / "youtube_search.py").read_text(encoding="utf-8"))
        is_watch = java.split("private static boolean isWatchUrl(", 1)[1].split(
            "private static String forceMobileYoutube", 1
        )[0]
        self.assertNotIn('u.contains("youtube.com/shorts/")', is_watch)
        self.assertIn("installEdgeSwipeRouter", java)
        self.assertIn("MotionEvent.ACTION_UP", java)
        self.assertIn("Math.abs(dx) > Math.abs(dy) * 1.8f", java)


if __name__ == "__main__":
    unittest.main()
