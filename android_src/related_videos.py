from __future__ import annotations

"""Fetch the same related-video feed YouTube returns for an open watch page.

Primary source: ``youtubei/v1/next`` for the current ``videoId``.  This is the
watch-next/secondary-results feed used by YouTube itself, not a title search.
The watch page's ``ytInitialData`` is retained only as a same-page fallback.
"""

import copy
import html
import json
import re
import threading
import time
import urllib.parse
from typing import Any

import httpx

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)

# Fallbacks are only used if the bundled yt-dlp client table cannot be imported.
# At runtime we prefer yt-dlp's current client versions so this does not become
# stale whenever YouTube rolls the web client forward.
_FALLBACK_CLIENTS = {
    "web": {
        "host": "www.youtube.com",
        "number": "1",
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20260708.00.00",
                "hl": "uk",
                "gl": "UA",
            }
        },
    },
    "mweb": {
        "host": "www.youtube.com",
        "number": "2",
        "context": {
            "client": {
                "clientName": "MWEB",
                "clientVersion": "2.20260708.05.00",
                "hl": "uk",
                "gl": "UA",
                "userAgent": (
                    "Mozilla/5.0 (iPad; CPU OS 16_7_10 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
                    "Mobile/15E148 Safari/604.1"
                ),
            }
        },
    },
}


def _video_id(value: str) -> str:
    value = html.unescape(str(value or "")).replace("\\/", "/").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    try:
        parsed = urllib.parse.urlparse(value)
        query = urllib.parse.parse_qs(parsed.query or "")
        candidate = str((query.get("v") or [""])[0] or "")
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate):
            return candidate
        if "youtu.be" in (parsed.netloc or "").lower():
            candidate = (parsed.path or "").strip("/").split("/")[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate):
                return candidate
    except Exception:
        pass
    match = re.search(
        r"(?:v=|youtu\.be/|/(?:shorts|live|embed|vi|vi_webp)/)"
        r"([A-Za-z0-9_-]{11})",
        value,
    )
    return match.group(1) if match else ""


def _json_after(text: str, marker: str) -> Any | None:
    """Read one balanced JSON object immediately following *marker*."""
    try:
        position = text.find(marker)
        if position < 0:
            return None
        start = text.find("{", position + len(marker))
        if start < 0:
            return None
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : index + 1])
    except Exception:
        pass
    return None


def _text(node: Any) -> str:
    if isinstance(node, str):
        return html.unescape(node)
    if not isinstance(node, dict):
        return ""
    for key in ("simpleText", "content", "text"):
        value = node.get(key)
        if isinstance(value, str) and value:
            return html.unescape(value)
    runs = node.get("runs") or []
    if isinstance(runs, list):
        return html.unescape(
            "".join(
                str(run.get("text") or "")
                for run in runs
                if isinstance(run, dict)
            )
        )
    return ""


def _first_text(node: Any) -> str:
    if isinstance(node, dict):
        direct = _text(node)
        if direct:
            return direct
        for key in (
            "title",
            "headline",
            "primaryText",
            "secondaryText",
            "metadata",
            "contentMetadataViewModel",
        ):
            value = node.get(key)
            text = _first_text(value)
            if text:
                return text
        for value in node.values():
            text = _first_text(value)
            if text:
                return text
    elif isinstance(node, list):
        for value in node:
            text = _first_text(value)
            if text:
                return text
    return ""


def _thumb_from_node(node: Any) -> str:
    if isinstance(node, dict):
        value = node.get("url")
        if isinstance(value, str) and (
            "ytimg.com" in value or "ggpht.com" in value
        ):
            value = (
                html.unescape(value)
                .replace("\\u0026", "&")
                .replace("\\/", "/")
            )
            return "https:" + value if value.startswith("//") else value
        for key in (
            "thumbnail",
            "thumbnails",
            "image",
            "sources",
            "contentImage",
        ):
            result = _thumb_from_node(node.get(key))
            if result:
                return result
        for value in node.values():
            result = _thumb_from_node(value)
            if result:
                return result
    elif isinstance(node, list):
        # YouTube generally orders thumbnail arrays from small to large.
        for value in reversed(node):
            result = _thumb_from_node(value)
            if result:
                return result
    return ""


def _lockup_metadata_rows(renderer: dict[str, Any]) -> list[dict[str, Any]]:
    """Current YouTube lockup: channel in row 0, views/date in row 1.

    Do not flatten the entire lockup metadata: the menu and navigation tree
    contain unrelated labels that can be mistaken for the channel name.
    """
    metadata = renderer.get("metadata") or {}
    lockup = (metadata.get("lockupMetadataViewModel") or {}) if isinstance(metadata, dict) else {}
    body = (lockup.get("metadata") or {}) if isinstance(lockup, dict) else {}
    content = (body.get("contentMetadataViewModel") or {}) if isinstance(body, dict) else {}
    rows = content.get("metadataRows") or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _channel(renderer: dict[str, Any]) -> str:
    for key in (
        "shortBylineText", "longBylineText", "ownerText", "byline", "subtitle",
    ):
        value = _text(renderer.get(key))
        if value:
            return value

    rows = _lockup_metadata_rows(renderer)
    if rows:
        parts = rows[0].get("metadataParts") or []
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict):
                    value = _text(part.get("text")).strip()
                    if value:
                        return value
    return ""


def _views_and_published(renderer: dict[str, Any]) -> tuple[str, str]:
    """Use YouTube's actual displayed stats, not estimated view counts."""
    views = (
        _text(renderer.get("shortViewCountText"))
        or _text(renderer.get("viewCountText"))
    )
    published = _text(renderer.get("publishedTimeText"))
    rows = _lockup_metadata_rows(renderer)
    if len(rows) > 1:
        parts = rows[1].get("metadataParts") or []
        if isinstance(parts, list):
            fields = [
                _text(part.get("text")).strip()
                for part in parts if isinstance(part, dict)
            ]
            fields = [value for value in fields if value]
            if not views and fields:
                views = fields[0]
            if not published and len(fields) > 1:
                published = fields[1]
    return views.strip(), published.strip()


def _duration(renderer: dict[str, Any]) -> str:
    """Extract thumbnail length for legacy and current lockup renderers."""
    def valid(value: Any) -> str:
        value = _text(value).strip() if isinstance(value, dict) else str(value or "").strip()
        return value if re.fullmatch(r"(?:\d{1,3}:)?\d{1,2}:\d{2}", value) else ""

    value = valid(renderer.get("lengthText"))
    if value:
        return value
    seconds = renderer.get("lengthSeconds")
    try:
        if seconds is not None and 0 < int(seconds) < 100 * 3600:
            n = int(seconds)
            h, rem = divmod(n, 3600)
            m, sec = divmod(rem, 60)
            return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"
    except (ValueError, TypeError, OverflowError):
        pass

    for overlay in renderer.get("thumbnailOverlays") or []:
        if not isinstance(overlay, dict):
            continue
        value = valid(
            (overlay.get("thumbnailOverlayTimeStatusRenderer") or {}).get("text")
        )
        if value:
            return value

    # New lockupViewModel has thumbnailOverlayBadgeViewModel under contentImage,
    # rather than the legacy thumbnailOverlays/lengthText fields. Search only
    # the bounded thumbnail tree (never the giant menu command subtree).
    stack = [renderer.get("contentImage") or {}]
    seen = 0
    while stack and seen < 200:
        node = stack.pop()
        seen += 1
        if isinstance(node, list):
            stack.extend(node[:30])
            continue
        if not isinstance(node, dict):
            continue
        if "thumbnailBadgeViewModel" in node:
            badge = node.get("thumbnailBadgeViewModel") or {}
            if isinstance(badge, dict):
                value = valid(badge.get("text") or badge.get("badgeText"))
                if value:
                    return value
        for key, child in node.items():
            if key in (
                "contentImage", "thumbnailViewModel", "thumbnailOverlayBadgeViewModel",
                "thumbnailBadgeViewModel", "thumbnailBottomOverlayViewModel",
                "thumbnail", "overlays", "badges",
                "badge", "image", "sources",
            ) and isinstance(child, (dict, list)):
                stack.append(child)
    return ""


def _collect_renderers(
    root: Any,
    current_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Collect video cards in their server-provided order from one related root."""
    output: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(video_id: str, renderer: dict[str, Any]) -> None:
        video_id = str(video_id or "").strip()
        if (
            len(output) >= limit
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)
            or video_id == current_id
            or video_id in seen
        ):
            return

        title = (
            _text(renderer.get("title"))
            or _first_text(renderer.get("metadata"))
            or _first_text(renderer)
        ).strip()
        if not title:
            return

        seen.add(video_id)
        views_text, published_text = _views_and_published(renderer)
        output.append(
            {
                "id": video_id,
                "video_id": video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "title": title,
                "channel": _channel(renderer),
                "thumbnail": (
                    _thumb_from_node(renderer)
                    or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"
                ),
                "duration": _duration(renderer),
                "views_text": views_text,
                "published_text": published_text,
            }
        )

    def walk(node: Any) -> None:
        if len(output) >= limit:
            return
        if isinstance(node, list):
            for value in node:
                walk(value)
                if len(output) >= limit:
                    return
            return
        if not isinstance(node, dict):
            return

        # These are the card renderers currently used by WEB/MWEB watch-next.
        for key in (
            "compactVideoRenderer",
            "videoWithContextRenderer",
            "videoRenderer",
            "gridVideoRenderer",
        ):
            renderer = node.get(key)
            if isinstance(renderer, dict):
                add(str(renderer.get("videoId") or ""), renderer)
                return

        lockup = node.get("lockupViewModel")
        if isinstance(lockup, dict):
            content_type = str(lockup.get("contentType") or "").upper()
            # Empty contentType occurs on some MWEB responses; contentId is still
            # a video id there. Explicit playlist lockups are ignored.
            if "PLAYLIST" not in content_type:
                add(
                    str(lockup.get("contentId") or lockup.get("videoId") or ""),
                    lockup,
                )
            return

        # Keep walking because shelves/continuation wrappers contain the cards.
        for value in node.values():
            walk(value)
            if len(output) >= limit:
                return

    walk(root)
    return output[:limit]


def _path(data: Any, *parts: str) -> Any | None:
    current = data
    for part in parts:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
        if current is None:
            return None
    return current


def _related_roots(data: Any) -> list[Any]:
    """Return watch-next/secondary-results containers, never search results."""
    roots: list[Any] = []

    direct_paths = (
        (
            "contents",
            "twoColumnWatchNextResults",
            "secondaryResults",
            "secondaryResults",
            "results",
        ),
        (
            "contents",
            "twoColumnWatchNextResults",
            "secondaryResults",
            "secondaryResults",
        ),
        (
            "contents",
            "singleColumnWatchNextResults",
            "results",
            "results",
            "contents",
        ),
    )
    for parts in direct_paths:
        value = _path(data, *parts)
        if value is not None:
            if parts[1] == "singleColumnWatchNextResults" and isinstance(value, list):
                for node in value:
                    if not isinstance(node, dict):
                        continue
                    section = node.get("itemSectionRenderer") or {}
                    label = (str(section.get("targetId") or "") + " " +
                             str(section.get("sectionIdentifier") or "")).lower()
                    contents = section.get("contents") or []
                    if "comment" in label or "playlist" in label:
                        continue
                    if ("related" in label or "watch-next" in label or any(
                            isinstance(item, dict) and any(k in item for k in (
                                "videoWithContextRenderer", "compactVideoRenderer", "lockupViewModel"
                            )) for item in contents)):
                        roots.append(contents)
                    elif any(k in node for k in (
                        "videoWithContextRenderer", "compactVideoRenderer", "lockupViewModel",
                        "continuationItemRenderer",
                    )):
                        roots.append(node)
            else:
                roots.append(value)

    if roots:
        return roots

    # YouTube occasionally wraps the same secondaryResults object in response
    # commands. Find only nodes explicitly named secondaryResults so we do not
    # accidentally turn comments/primary metadata into recommendations.
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("secondaryResults", "secondaryResultsRenderer"):
                    roots.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return roots


def _items_from_watch_data(
    data: Any,
    current_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    roots = _related_roots(data)
    if not roots:
        return []

    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in roots:
        for item in _collect_renderers(root, current_id, limit):
            video_id = str(item.get("video_id") or "")
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            output.append(item)
            if len(output) >= limit:
                return output
    return output


def _client_profiles() -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

        for name in ("web", "mweb"):
            source = INNERTUBE_CLIENTS.get(name) or {}
            context = copy.deepcopy(source.get("INNERTUBE_CONTEXT") or {})
            client = context.setdefault("client", {})
            client["hl"] = "uk"
            client["gl"] = "UA"
            client.setdefault("timeZone", "Europe/Kyiv")
            client.setdefault("utcOffsetMinutes", 180)
            profiles.append(
                {
                    "name": name,
                    "host": str(source.get("INNERTUBE_HOST") or "www.youtube.com"),
                    "number": str(source.get("INNERTUBE_CONTEXT_CLIENT_NAME") or (1 if name == "web" else 2)),
                    "context": context,
                }
            )
    except Exception as exc:
        print("[RELATED] yt-dlp client table unavailable:", exc)

    if profiles:
        return profiles

    for name in ("web", "mweb"):
        fallback = copy.deepcopy(_FALLBACK_CLIENTS[name])
        fallback["name"] = name
        profiles.append(fallback)
    return profiles


def _headers_for(profile: dict[str, Any]) -> dict[str, str]:
    client = (profile.get("context") or {}).get("client") or {}
    version = str(client.get("clientVersion") or "")
    user_agent = str(client.get("userAgent") or _DESKTOP_UA)
    return {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.7",
        "Content-Type": "application/json",
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com/",
        "X-YouTube-Client-Name": str(profile.get("number") or "1"),
        "X-YouTube-Client-Version": version,
        # This is YouTube's anonymous consent cookie, not a user credential.
        "Cookie": "SOCS=CAI; PREF=hl=uk&gl=UA",
    }


def _watch_bootstrap(
    client: httpx.Client,
    video_id: str,
    playlist_id: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """Return (ytcfg, ytInitialData, raw_text) from the same watch page."""
    query = {"v": video_id, "hl": "uk", "gl": "UA", "persist_hl": "1"}
    if playlist_id:
        query["list"] = playlist_id
    url = "https://www.youtube.com/watch?" + urllib.parse.urlencode(query)
    response = client.get(url)
    response.raise_for_status()
    text = response.text

    ytcfg = _json_after(text, "ytcfg.set(") or {}
    initial = None
    for marker in (
        "var ytInitialData =",
        "ytInitialData =",
        'window["ytInitialData"] =',
        "window['ytInitialData'] =",
    ):
        initial = _json_after(text, marker)
        if initial:
            break
    return ytcfg, initial, text


# Anonymous watch-next API key recovery is part of the related-video
# provider itself, not an installer that wraps _merge_page_config.
_RELATED_KEY_LOCK = threading.Lock()
_RELATED_CACHED_KEY = ""
_RELATED_CACHED_AT = 0.0

_RELATED_UA = (
    "Mozilla/5.0 (Linux; Android 12; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36"
)


def _related_extract_key(text: str) -> str:
    for pattern in (
        r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"',
        r'"innertubeApiKey"\s*:\s*"([^"]+)"',
    ):
        match = re.search(pattern, text or "")
        if match:
            value = str(match.group(1) or "").strip()
            if value:
                return value
    return ""


def _related_scrape_public_key(force: bool = False) -> str:
    global _RELATED_CACHED_KEY, _RELATED_CACHED_AT
    now = time.time()
    if _RELATED_CACHED_KEY and not force and (now - _RELATED_CACHED_AT) < 6 * 3600:
        return _RELATED_CACHED_KEY

    with _RELATED_KEY_LOCK:
        now = time.time()
        if _RELATED_CACHED_KEY and not force and (now - _RELATED_CACHED_AT) < 6 * 3600:
            return _RELATED_CACHED_KEY

        headers = {
            "User-Agent": _RELATED_UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.7",
            "Cookie": "SOCS=CAI; PREF=hl=uk&gl=UA",
        }
        timeout = httpx.Timeout(8.0, connect=6.0)

        for url in (
            "https://www.youtube.com/?hl=uk&gl=UA",
            "https://m.youtube.com/?hl=uk&gl=UA",
            "https://www.youtube.com/?hl=en&gl=US",
        ):
            try:
                response = httpx.get(
                    url,
                    headers=headers,
                    timeout=timeout,
                    follow_redirects=True,
                )
                response.raise_for_status()
                key = _related_extract_key(response.text)
                if key:
                    _RELATED_CACHED_KEY = key
                    _RELATED_CACHED_AT = time.time()
                    print("[WATCH-NEXT-V7] scraped current YouTube Innertube key")
                    return key
            except Exception as exc:
                print(f"[WATCH-NEXT-V7] key bootstrap failed for {url}: {exc}")

        return ""

def _merge_page_config(
    profile: dict[str, Any],
    ytcfg: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    context = copy.deepcopy(profile.get("context") or {})
    client = context.setdefault("client", {})

    page_context = ytcfg.get("INNERTUBE_CONTEXT") or {}
    page_client = page_context.get("client") if isinstance(page_context, dict) else None
    if isinstance(page_client, dict):
        for key in (
            "clientName",
            "clientVersion",
            "visitorData",
            "hl",
            "gl",
            "timeZone",
            "utcOffsetMinutes",
        ):
            if page_client.get(key) not in (None, ""):
                client[key] = page_client[key]

    visitor = str(
        ytcfg.get("VISITOR_DATA")
        or client.get("visitorData")
        or ""
    )
    if visitor:
        client["visitorData"] = visitor

    api_key = str(ytcfg.get("INNERTUBE_API_KEY") or "")
    if not api_key:
        api_key = _related_scrape_public_key(force=False)
    return context, visitor, api_key


def _continuation_token(roots: list[Any]) -> str:
    """Only read feed continuation items, not chips, comments or menu commands."""
    def scan(node):
        if isinstance(node, list):
            for child in reversed(node):
                token = scan(child)
                if token:
                    return token
        elif isinstance(node, dict):
            item = node.get("continuationItemRenderer")
            if isinstance(item, dict):
                endpoint = item.get("continuationEndpoint") or {}
                command = endpoint.get("continuationCommand") or {}
                token = command.get("token")
                if isinstance(token, str) and 0 < len(token) <= 32768:
                    return token
            for key in ("results", "contents", "items", "itemSectionRenderer",
                        "secondaryResults", "continuationItems"):
                if key in node:
                    token = scan(node[key])
                    if token:
                        return token
        return ""
    for root in roots:
        token = scan(root)
        if token:
            return token
    return ""


def _next_page_roots(data: Any) -> list[Any]:
    """Continuation responses contain append commands rather than watch roots."""
    if not isinstance(data, dict):
        return []
    roots = []
    for field in ("onResponseReceivedEndpoints", "onResponseReceivedActions",
                  "onResponseReceivedCommands"):
        for item in data.get(field) or []:
            if not isinstance(item, dict):
                continue
            for key in ("appendContinuationItemsAction", "reloadContinuationItemsCommand"):
                command = item.get(key) or {}
                target = str(command.get("targetId") or "").lower()
                if "comment" in target or "playlist" in target:
                    continue
                contents = command.get("continuationItems")
                if isinstance(contents, list):
                    roots.append(contents)
    for key in ("watchNextContinuation", "itemSectionContinuation",
                "secondaryResultsContinuation"):
        value = (data.get("continuationContents") or {}).get(key) or {}
        if isinstance(value.get("contents"), list):
            roots.append(value["contents"])
    return roots


def _make_page(items, roots, endpoint, headers, context):
    token = _continuation_token(roots)
    return items, ({"token": token, "endpoint": endpoint,
                    "headers": dict(headers), "context": context} if token else None)


def _fetch_next_for_profile(
    profile: dict[str, Any],
    video_id: str,
    limit: int,
):
    headers = _headers_for(profile)
    timeout = httpx.Timeout(9.0, connect=7.0)

    with httpx.Client(
        headers=headers,
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        ytcfg: dict[str, Any] = {}
        initial: dict[str, Any] | None = None
        try:
            ytcfg, initial, _text_raw = _watch_bootstrap(client, video_id)
        except Exception as exc:
            print(
                f"[RELATED] {profile.get('name')} watch bootstrap failed: {exc}"
            )

        context, visitor, api_key = _merge_page_config(profile, ytcfg)
        client_info = context.get("client") or {}
        version = str(client_info.get("clientVersion") or "")

        api_headers = dict(headers)
        api_headers["X-YouTube-Client-Version"] = version
        if visitor:
            api_headers["X-Goog-Visitor-Id"] = visitor

        payload = {
            "context": context,
            "videoId": video_id,
            "contentCheckOk": True,
            "racyCheckOk": True,
        }

        endpoint = (
            f"https://{profile.get('host') or 'www.youtube.com'}"
            "/youtubei/v1/next?prettyPrint=false"
        )
        if api_key:
            endpoint += "&" + urllib.parse.urlencode({"key": api_key})

        try:
            response = client.post(endpoint, headers=api_headers, json=payload)
            response.raise_for_status()
            data = response.json()
            items = _items_from_watch_data(data, video_id, limit)
            print(
                "[RELATED] YouTube watch-next "
                f"client={profile.get('name')} version={version} "
                f"returned={len(items)}"
            )
            if items:
                return _make_page(items, _related_roots(data), endpoint, api_headers, context)
        except Exception as exc:
            print(
                f"[RELATED] {profile.get('name')} youtubei/next failed: {exc}"
            )

        # Same YouTube watch page, not search. This keeps the semantics exact
        # even when the next endpoint changes temporarily.
        if initial:
            items = _items_from_watch_data(initial, video_id, limit)
            print(
                f"[RELATED] {profile.get('name')} ytInitialData returned={len(items)}"
            )
            if items:
                return _make_page(items, _related_roots(initial), endpoint, api_headers, context)

    return [], None


def _mix_panel_entries(data: Any, playlist_id: str) -> dict[str, Any]:
    """Read the actual watch-page queue, never its recommendations or search."""
    panel = None
    def find(node):
        if isinstance(node, dict):
            candidate = node.get("playlistPanelRenderer")
            if isinstance(candidate, dict):
                if str(candidate.get("playlistId") or "") == playlist_id:
                    return candidate
            for value in node.values():
                result = find(value)
                if result is not None:
                    return result
        elif isinstance(node, list):
            for value in node:
                result = find(value)
                if result is not None:
                    return result
        return None
    # Desktop places the panel directly in watch-next.playlist.playlist.
    direct = _path(data, "contents", "twoColumnWatchNextResults", "playlist", "playlist")
    if (isinstance(direct, dict)
            and str(direct.get("playlistId") or "") == playlist_id):
        panel = direct
    else:
        panel = find(data)
    if not panel:
        return {}
    entries, seen = [], set()
    for node in panel.get("contents") or []:
        if not isinstance(node, dict):
            continue
        row = node.get("playlistPanelVideoRenderer") or {}
        vid = str(row.get("videoId") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or vid in seen:
            continue
        seen.add(vid)
        entries.append({
            "id": vid, "url": f"https://www.youtube.com/watch?v={vid}",
            "title": _text(row.get("title")),
            "channel": _channel(row), "duration_string": _duration(row),
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
        if len(entries) >= 100:
            break
    return {"title": _text(panel.get("title")) or "Мікс", "entries": entries}


def fetch_mix_playlist(seed: str, playlist_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", seed or "") or not re.fullmatch(
            r"RD[A-Za-z0-9_-]{1,160}", playlist_id or ""):
        return {}
    for profile in _client_profiles():
        headers = _headers_for(profile)
        try:
            with httpx.Client(headers=headers, timeout=httpx.Timeout(9.0, connect=7.0),
                              follow_redirects=True) as client:
                config, initial, _raw = _watch_bootstrap(client, seed, playlist_id)
                result = _mix_panel_entries(initial, playlist_id)
                if len(result.get("entries") or []) >= 2:
                    return result
                context, visitor, api_key = _merge_page_config(profile, config)
                headers["X-YouTube-Client-Version"] = str(context["client"].get("clientVersion") or "")
                if visitor:
                    headers["X-Goog-Visitor-Id"] = visitor
                endpoint = "https://www.youtube.com/youtubei/v1/next?prettyPrint=false"
                if api_key:
                    endpoint += "&" + urllib.parse.urlencode({"key": api_key})
                response = client.post(endpoint, headers=headers, json={
                    "context": context, "videoId": seed, "playlistId": playlist_id,
                })
                response.raise_for_status()
                result = _mix_panel_entries(response.json(), playlist_id)
                if len(result.get("entries") or []) >= 2:
                    return result
        except Exception as exc:
            print("[MIX] watch-next panel unavailable:", type(exc).__name__)
    return {}


def fetch_related_page(video_url: str, continuation=None, limit: int = 64):
    """Fetch only YouTube watch-next pages; tokens retain the original client context."""
    limit = max(1, min(int(limit or 64), 100))
    current_id = _video_id(video_url)
    if not current_id:
        return [], None
    if continuation:
        token = str(continuation.get("token") or "")
        endpoint = str(continuation.get("endpoint") or "")
        parsed = urllib.parse.urlparse(endpoint)
        if (not token or len(token) > 32768 or parsed.scheme != "https"
                or parsed.hostname not in ("www.youtube.com", "youtube.com", "m.youtube.com")
                or parsed.path != "/youtubei/v1/next"):
            return [], None
        headers = continuation["headers"]
        context = continuation["context"]
        with httpx.Client(timeout=httpx.Timeout(9.0, connect=7.0), follow_redirects=False) as client:
            response = client.post(endpoint, headers=headers, json={
                "context": context, "continuation": token,
            })
            response.raise_for_status()
            data = response.json()
        roots = _next_page_roots(data)
        output, seen = [], set()
        for root in roots:
            for item in _collect_renderers(root, current_id, limit):
                vid = item["video_id"]
                if vid not in seen:
                    seen.add(vid)
                    output.append(item)
        items, next_state = _make_page(output[:limit], roots, endpoint, headers, context)
        if next_state and next_state["token"] == token:
            next_state = None
        return items, next_state
    for profile in _client_profiles():
        try:
            items, state = _fetch_next_for_profile(profile, current_id, limit)
            if items:
                return items, state
        except Exception as exc:
            print(f"[RELATED] watch-next profile failed: {type(exc).__name__}")
    return [], None


def fetch_related_videos(
    video_url: str,
    title: str = "",
    channel: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return YouTube's own watch-page related videos for ``video_url``.

    ``title`` and ``channel`` remain in the signature for compatibility with the
    existing player call sites, but they are intentionally not used for search.
    """
    del title, channel
    items, _state = fetch_related_page(video_url, limit=max(1, min(int(limit or 8), 100)))
    return items
