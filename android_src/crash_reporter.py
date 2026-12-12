"""Opt-in PyMusic crash reports with strict privacy scrubbing.

The diagnostic files are already created by media_android. This module never
sends reports on startup, and never embeds GitHub credentials in Android.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request

# Filled only after the secure Worker is deployed. Do NOT put secrets here.
CRASH_UPLOAD_ENDPOINT = ""
REPORTS_PAGE = "https://koteuka404.github.io/pymusic/crashes/"
CONFIG_URL = REPORTS_PAGE + "config.json"
ISSUE_NEW_PAGE = "https://github.com/KoTeuKa404/pymusic/issues/new?template=crash_report.yml"

_SEND_LOCK = threading.Lock()
_CONFIG_CACHE = {"when": 0.0, "gateway": ""}
_MAX_DIAGNOSTIC_CHARS = 11000
_MAX_UPLOAD_BYTES = 16000

# Explicit opt-in: the user sees "Send crash report (public)" in PyMusic.
# Even after filtering, public GitHub Issues are not appropriate for private logs.
_PATTERNS = [
    (re.compile(r"https?://[^\s<>\]\"']+", re.I), "[URL]"),
    (re.compile(r"(?i)\b(?:authorization|cookie|set-cookie|password|passwd|secret|access_token|refresh_token|client_secret|api_key)\s*[:=]\s*[^\s,;]+"), "[REDACTED]"),
    (re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9+/_.=-]{8,}"), "[AUTH]"),
    (re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[IP]"),
    (re.compile(r"(?i)(?:/storage/emulated/\d+|/sdcard|/data/(?:user|data)/\d*|/home/[\w.-]+|/Users/[\w.-]+|C:\\Users\\[^\\\s]+)[^\s\"']*"), "[PRIVATE_PATH]"),
    (re.compile(r"\b[a-fA-F0-9]{32,}\b"), "[HEX_ID]"),
]


def _scrub(text: str) -> str:
    value = str(text or "").replace("\x00", "")
    # Entire credential-bearing lines must disappear BEFORE value redaction.
    # Otherwise "Authorization: Bearer SECRET" could leave "SECRET" behind.
    value = re.sub(
        r"(?im)^[ \t]*(?:authorization|cookie|set-cookie|password|passwd|"
        r"secret|access_token|refresh_token|client_secret|api_key)[ \t]*"
        r"[:=][^\r\n]*",
        "[SENSITIVE_LINE_REMOVED]", value,
    )
    for pattern, replacement in _PATTERNS:
        value = pattern.sub(replacement, value)
    # Never include a line containing raw secrets or client-supplied cookies.
    safe_lines = []
    for line in value.splitlines():
        if re.search(r"(?i)\b(?:cookie|password|bearer|authorization|oauth|secret|token|signature)\b", line):
            safe_lines.append("[SENSITIVE_LINE_REMOVED]")
        else:
            safe_lines.append(line[:320])
    return "\n".join(safe_lines)[-_MAX_DIAGNOSTIC_CHARS:]


def _read_tail(path: str, limit: int) -> str:
    if not os.path.isfile(path) or os.path.islink(path):
        return ""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - limit))
        return handle.read(limit).decode("utf-8", "replace")


# Only these fixed event shapes may be taken from a session log. In
# particular, never copy video titles, queries, URLs or arbitrary print output.
_EVENT_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"\[LIFECYCLE\] PyMusic (?:on_start|on_pause|on_resume|clean on_stop)",
    r"\[PLAYER-NAV\] (?:audio|web|search|shorts) -> (?:audio|web|search|shorts) explicit=(?:True|False)",
    r"\[AUDIO\] MediaPlayer error: what=-?\d{1,10}, extra=-?\d{1,10}",
    r"\[VIDEO\] MediaPlayer error what=-?\d{1,10} extra=-?\d{1,10}",
    r"\[LATENCY\] (?:native prepared|audio start queued|audio URL ready) after \d{1,6}\.\d{1,3}s",
    r"\[AUDIO\] native buffering (?:started|completed)",
    r"\[AUDIO\] stalled \d{1,6}s; recover at \d{1,12} ms",
    r"\[AUDIO\] (?:Unknown error, recovering audio source|too many stream errors, skip/stop track|network unavailable during extract|too many extract failures, stopping playlist)",
    r"\[VIDEO\] native surface attached gen=\d{1,10} retries=\d{1,6}",
    r"\[VIDEO\] (?:paused|resumed|AndroidVideoPlayer created)",
    r"\[BG-NEXT\] (?:prefetch failed|advance failed):",
))
_EXIT_REASONS = {2, 3, 4, 5, 6, 7, 9}
_NATIVE_FAULT = re.compile(
    r"Fatal Python error|Current thread|Traceback|SIGABRT|SIGSEGV|JNI DETECTED", re.I
)
_EXIT_NAME = re.compile(r"android_exit_(\d{10,14})_(\d+)\.log$")
_SESSION_NAME = re.compile(r"session_\d{8}_\d{6}_(\d+)\.log(?:\.1)?$")


def _report_pid(name, body):
    match = re.search(r"\bpid=(\d{1,10})\b", body[:1200])
    if match:
        return int(match.group(1))
    match = re.search(r"_(\d+)\.log$", name)
    return int(match.group(1)) if match else None


def _diagnostic_events(body):
    events = []
    for line in body.splitlines():
        # Keep only a known, bounded match, not the rest of the source line.
        for pattern in _EVENT_PATTERNS:
            match = pattern.search(line)
            if match:
                stamp = re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d{1,3})?", line)
                event = (stamp.group(0) + " " if stamp else "") + match.group(0)
                if not events or events[-1] != event:
                    events.append(event)
                break
    return "\n".join(events[-30:])


def _anr_frames(directory, name):
    # Android native tombstones are binary protobuf, NOT text. Only parse
    # ANR text and only Java stack frame identifiers, never the raw trace.
    match = _EXIT_NAME.fullmatch(name)
    if not match:
        return ""
    path = os.path.join(directory, "android_trace_" + match.group(1)
                        + "_" + match.group(2) + ".bin")
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return ""
        with open(path, "rb") as handle:
            body = handle.read(256 * 1024).decode("utf-8", "replace")
        lines = []
        for line in body.splitlines():
            frame = re.fullmatch(
                r"\s*at ([A-Za-z0-9_.$<>]+\([^()\r\n]{1,120}\))\s*", line)
            if frame:
                # Java method names and ordinary source locations only.
                value = frame.group(1)
                if re.fullmatch(r"[A-Za-z0-9_.$<>]+\((?:[A-Za-z0-9_.$-]+:\d+|Native method|Native Method|Unknown Source)\)", value):
                    lines.append("at " + value)
                    if len(lines) >= 20:
                        break
        return "\n".join(lines)
    except OSError:
        return ""


def make_report(log_directory: str) -> dict:
    """Recover the latest failure, including OS exits missed by Python.

    The current startup is never substituted for the crashed process.
    Session context is a fixed-shape allowlist, not a raw session upload.
    """
    now = time.time()
    candidates, sessions = [], []
    try:
        for entry in os.scandir(log_directory):
            if not entry.is_file(follow_symlinks=False):
                continue
            name = entry.name
            mtime = entry.stat(follow_symlinks=False).st_mtime
            if not 0 <= now - mtime <= 14 * 86400:
                continue
            if _SESSION_NAME.fullmatch(name):
                sessions.append((mtime, name, entry.path))
                continue
            if not (name == "startup_crashes.log" or
                    (name.startswith(("crash_python_", "native_fatal_", "java_crash_", "android_exit_"))
                     and name.endswith(".log"))):
                continue
            try:
                body = _read_tail(entry.path, 8000)
            except OSError:
                continue
            if not body.strip():
                continue
            when = mtime
            reason = None
            if name.startswith("android_exit_"):
                match = _EXIT_NAME.fullmatch(name)
                code = re.search(r"(?m)^reason=(\d+)\s+\(", body)
                if not match or not code:
                    continue
                when = int(match.group(1)) / 1000.0
                if not 0 <= now - when <= 14 * 86400:
                    continue
                reason = int(code.group(1))
                if reason not in _EXIT_REASONS:
                    continue
                # Exclude free-form Android descriptions from public reports.
                body = "\n".join(line for line in body.splitlines()
                    if re.fullmatch(r"(?:time_ms|pid|reason|importance|pss_kb|rss_kb|status|trace_file)=[A-Za-z0-9_ .()=+-]{1,200}", line)
                    or line == "=== Android previous process exit ===")
            elif name.startswith("native_fatal_") and not _NATIVE_FAULT.search(body):
                continue
            candidates.append((when, name, _report_pid(name, body), reason, body))
    except OSError:
        pass
    candidates.sort(key=lambda row: row[0], reverse=True)
    selected = []
    if candidates:
        latest = candidates[0]
        when, name, pid, reason, body = latest
        # Match evidence for the same process and failure, not the new PID.
        matching = [row for row in candidates if row is latest or
                    (pid is not None and row[2] == pid and abs(row[0]-when) <= 180)]
        # A long native stack must not displace Android's exit reason.
        matching.sort(key=lambda row: (row[3] is None, -row[0]))
        for row in matching[:3]:
            _, filename, _, code, content = row
            clean = _scrub(content)
            if code is not None:
                if code == 6:
                    frames = _anr_frames(log_directory, filename)
                    if frames:
                        clean += "\nANR Java stack frames:\n" + frames
                selected.append(clean[:3000])
            else:
                # Retain both the exception header and the final stack frames.
                selected.append(clean if len(clean) <= 4500 else
                                clean[:1800] + "\n[stack shortened]\n" + clean[-2600:])
        if pid is not None:
            previous = [row for row in sessions
                        if int(_SESSION_NAME.fullmatch(row[1]).group(1)) == pid
                        and when - 86400 <= row[0] <= when + 10]
            previous.sort(reverse=True)
            if previous:
                try:
                    context = _diagnostic_events(_read_tail(previous[0][2], 65536))
                    if context:
                        selected.append("Events before process exit (filtered):\n" + context[-1800:])
                except OSError:
                    pass
        kind = "crash"
        summary = "Recovered failure from PyMusic Android diagnostics"
    else:
        kind = "diagnostic"
        summary = "Manual diagnostics; crash stack may not be captured"
        # Preserve existing error-only fallback. Exclude routine boot messages.
        try:
            latest = _read_tail(os.path.join(log_directory, "pymusic_diag.txt"), 10000)
            selected.append("\n".join(
                line for line in latest.splitlines()
                if re.search(r"Exception|Traceback|Error|Fatal|JNI|SIGABRT|SIGSEGV", line, re.I)
            )[-3000:])
        except OSError:
            pass
        # The prior run can have useful breadcrumbs even if Android retained
        # no exit record. Never label it as a confirmed crash.
        sessions.sort(reverse=True)
        prior = next((row for row in sessions
                      if int(_SESSION_NAME.fullmatch(row[1]).group(1)) != os.getpid()), None)
        if prior:
            try:
                context = _diagnostic_events(_read_tail(prior[2], 65536))
                if context:
                    selected.append("Previous session (exit reason unknown):\n" + context[-1800:])
            except OSError:
                pass
    # Keep the highest-priority evidence at the beginning, not the new
    # session tail. UTF-8 byte cap also leaves room for the JSON envelope.
    details = _scrub("\n\n".join(selected)[:_MAX_DIAGNOSTIC_CHARS])
    details = details.encode("utf-8")[:10000].decode("utf-8", "ignore")
    details = details or "No crash traceback captured by Android."
    return {
        "kind": kind,
        "title": "PyMusic crash" if kind == "crash" else "PyMusic diagnostic",
        "summary": summary,
        "details": details,
        "created_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(when if candidates else now)),
        "schema": 1,
    }


def _gateway_url() -> str:
    """Read deployment URL from the GitHub Pages config, not from an APK secret.

    The page can be enabled later without rebuilding PyMusic. No log is sent
    to GitHub Pages; config.json contains only the public Worker endpoint.
    """
    value = str(CRASH_UPLOAD_ENDPOINT or "").strip()
    if not value:
        if time.monotonic() - float(_CONFIG_CACHE["when"]) < 1800:
            value = str(_CONFIG_CACHE["gateway"])
        else:
            _CONFIG_CACHE["when"] = time.monotonic()
            try:
                import certifi
                context = ssl.create_default_context(cafile=certifi.where())
                req = urllib.request.Request(CONFIG_URL, headers={
                    "Accept": "application/json",
                    "User-Agent": "PyMusic-Android-Crash-Reporter/1",
                })
                with urllib.request.urlopen(req, timeout=5, context=context) as result:
                    if result.geturl() != CONFIG_URL or result.status != 200:
                        return ""
                    data = json.loads(result.read(2048).decode("utf-8"))
                if isinstance(data, dict):
                    value = str(data.get("gateway") or "").strip()
                    _CONFIG_CACHE["gateway"] = value
            except Exception:
                return ""
    try:
        parsed = urllib.parse.urlsplit(value)
        host = str(parsed.hostname or "").lower()
        if (parsed.scheme == "https" and host.endswith(".workers.dev")
                and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and not parsed.query and not parsed.fragment):
            return value.rstrip("/")
    except (ValueError, TypeError):
        pass
    return ""


def _send_to_gateway(report: dict) -> str:
    endpoint = _gateway_url()
    if not endpoint:
        raise RuntimeError("report gateway not configured")
    url = endpoint if endpoint.endswith("/report") else endpoint + "/report"
    data = json.dumps(report, ensure_ascii=False).encode("utf-8")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise ValueError("report is too large")
    import certifi
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "PyMusic-Android-Crash-Reporter/1",
    })
    with urllib.request.urlopen(req, timeout=15, context=ssl_context) as response:
        if response.status != 201:
            raise RuntimeError("report server rejected submission")
        result = json.loads(response.read(2048).decode("utf-8"))
    public_issue = str(result.get("issue_url") or "")
    if not re.fullmatch(r"https://github\.com/KoTeuKa404/pymusic/issues/\d+", public_issue):
        raise ValueError("unexpected report link")
    return public_issue


def _open_url(url: str) -> None:
    # Only fixed GitHub destinations or the server's validated issue URL.
    if not (url.startswith("https://github.com/KoTeuKa404/pymusic/")
            or url == REPORTS_PAGE):
        return
    try:
        from jnius import autoclass
        intent_class = autoclass("android.content.Intent")
        uri = autoclass("android.net.Uri")
        activity = autoclass("org.kivy.android.PythonActivity").mActivity
        intent = intent_class(intent_class.ACTION_VIEW, uri.parse(url))
        activity.startActivity(intent)
    except Exception:
        import webbrowser
        webbrowser.open(url)


def _clipboard_report(report):
    return ("## " + report["summary"] + "\n\n"
            + "Time: " + report["created_at"] + "\n\n"
            + chr(96) * 3 + "text\n"
            + report["details"].replace(chr(96) * 3, "[FENCE]")
            + "\n" + chr(96) * 3)


def send_crash_report() -> None:
    """Tap to submit an anonymized, public GitHub Issue through the gateway.

    Without a deployed endpoint, the fallback copies only scrubbed diagnostics
    and opens the Issue form. No automatic telemetry runs at application start.
    """
    try:
        from kivy.clock import Clock
        from kivy.core.clipboard import Clipboard
        from kivymd.toast import toast
        import media_android as media
    except Exception:
        return

    if not _SEND_LOCK.acquire(blocking=False):
        return

    def on_ui(action: str, message: str = "", clipboard_text: str | None = None):
        def run(_dt):
            if clipboard_text is not None:
                try:
                    Clipboard.copy(clipboard_text)
                except Exception:
                    pass
            if message:
                try:
                    toast(message)
                except Exception:
                    print("[CRASH-REPORT] " + message)
            if action:
                _open_url(action)
        Clock.schedule_once(run, 0)

    def worker():
        try:
            report = make_report(media.LOG_DIR)
            if _gateway_url():
                try:
                    public_issue = _send_to_gateway(report)
                except Exception as exc:
                    print("[CRASH-REPORT] upload failed:", type(exc).__name__)
                    # The evidence is already saved on disk. Also copy the
                    # sanitized report for offline sharing instead of losing it.
                    on_ui("", "Не вдалося надіслати. Звіт скопійовано.",
                          _clipboard_report(report))
                    return
                on_ui(public_issue, "Звіт надіслано на GitHub")
            else:
                sanitized_body = _clipboard_report(report)
                on_ui(
                    ISSUE_NEW_PAGE,
                    "Лог скопійовано. Встав його у GitHub Issue.",
                    sanitized_body,
                )
        except Exception as exc:
            print("[CRASH-REPORT] preparation failed:", type(exc).__name__)
            on_ui("", "Не вдалося підготувати звіт.")
        finally:
            _SEND_LOCK.release()

    threading.Thread(
        target=worker, name="pymusic-manual-crash-report", daemon=True
    ).start()
