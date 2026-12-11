"""Bounded YouTube chapter metadata shared by both playback timelines."""
import math


def normalize_chapters(raw):
    starts = {}
    if not isinstance(raw, (list, tuple)):
        return []
    for row in raw[:512]:
        if not isinstance(row, dict):
            continue
        try:
            seconds = float(row.get("start_time"))
            if not math.isfinite(seconds) or not 0 <= seconds <= 2147483:
                continue
            start = int(seconds * 1000)
        except (TypeError, ValueError, OverflowError):
            continue
        title = " ".join(str(row.get("title") or "").split())[:160]
        starts.setdefault(start, title)
    return sorted(starts.items())[:256]


def chapter_title(chapters, position_ms):
    title = ""
    for start, name in chapters:
        if start > position_ms:
            break
        title = name
    return title


def segment_edges(chapters, duration_ms):
    duration = max(0, int(duration_ms))
    if not duration:
        return []
    return [0] + sorted({int(start) for start, _ in chapters if 0 < start < duration}) + [duration]
