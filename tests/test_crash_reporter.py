"""Privacy and fallback regression tests for the opt-in crash reporter."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from android_src import crash_reporter as report


class ReportTests(unittest.TestCase):
    def test_scrub_strips_urls_tokens_email_paths_and_ip(self):
        raw = "\n".join([
            "error https://r1---sn.googlevideo.com/videoplayback?sig=secret",
            "contact person@example.net for help",
            "file /data/data/org.koteuka404.pymusic/files/keys.json",
            "Authorization: Bearer abcdefghijklmnopqrst",
            "api_key=abcdef-secret",
            "connected to 192.168.1.7",
            "JNI DETECTED ERROR IN APPLICATION",
        ])
        clean = report._scrub(raw)
        self.assertIn("JNI DETECTED ERROR", clean)
        for secret in ("googlevideo.com", "person@example.net", "/data/data/",
                       "abcdefghijklmnopqrst", "abcdef-secret", "192.168.1.7"):
            self.assertNotIn(secret, clean)

    def test_report_selects_valid_crash_file_and_never_uploads_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "session_test.log").write_text("private-key-session", encoding="utf-8")
            Path(tmp, "crash_python_20261120_123456_123.log").write_text(
                "=== PyMusic Kivy exception ===\n"
                "Traceback (most recent call last):\n"
                "ValueError: sample crash at https://private.example/secret\n",
                encoding="utf-8",
            )
            result = report.make_report(tmp)
        self.assertEqual(result["kind"], "crash")
        self.assertIn("ValueError: sample crash", result["details"])
        self.assertNotIn("private-key-session", result["details"])
        self.assertNotIn("private.example", result["details"])
        self.assertEqual(result["schema"], 1)

    def test_native_fault_startup_header_alone_does_not_count_as_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "native_fatal_20261120.log").write_text(
                "PyMusic native fault capture started\n", encoding="utf-8",
            )
            Path(tmp, "pymusic_diag.txt").write_text(
                "[AUDIO] playing\n[CRASH] Error on state\n", encoding="utf-8"
            )
            result = report.make_report(tmp)
        self.assertEqual(result["kind"], "diagnostic")
        self.assertIn("Error on state", result["details"])
        self.assertNotIn("[AUDIO] playing", result["details"])

    def test_native_exit_recovers_without_python_trace_and_matches_old_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = time.time()
            stamp = int((now - 3) * 1000)
            Path(tmp, f"android_exit_{stamp}_123.log").write_text(
                f"=== Android previous process exit ===\ntime_ms={stamp}\npid=123\n"
                "reason=5 (NATIVE_CRASH) status=11\npss_kb=500000\n"
                "description=private video title\n", encoding="utf-8")
            old = Path(tmp, "session_20261212_233000_123.log")
            old.write_text("[AUDIO] MediaPlayer error: what=1, extra=-1004\n"
                           "[AUDIO] advance next track title=private music title\n",
                           encoding="utf-8")
            os.utime(old, (now - 4, now - 4))
            Path(tmp, "session_20261212_233100_456.log").write_text(
                "[VIDEO] resumed\n", encoding="utf-8")
            Path(tmp, "native_fatal_20261212_233100_456.log").write_text(
                "PyMusic native fault capture started\n", encoding="utf-8")
            result = report.make_report(tmp)
        self.assertEqual(result["kind"], "crash")
        self.assertIn("NATIVE_CRASH", result["details"])
        self.assertIn("pss_kb=500000", result["details"])
        self.assertIn("what=1, extra=-1004", result["details"])
        self.assertNotIn("private", result["details"])
        self.assertNotIn("[VIDEO] resumed", result["details"])

    def test_java_crash_and_exit_reason_are_joined(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = time.time()
            Path(tmp, "java_crash_123_42.log").write_text(
                "=== PYMusic Java uncaught exception ===\npid=42 thread=main\n"
                "java.lang.IllegalStateException: failure\n", encoding="utf-8")
            Path(tmp, f"android_exit_{int(now*1000)}_42.log").write_text(
                "pid=42\nreason=4 (JAVA_CRASH) status=0\n", encoding="utf-8")
            result = report.make_report(tmp)
        self.assertEqual(result["kind"], "crash")
        self.assertIn("JAVA_CRASH", result["details"])
        self.assertIn("IllegalStateException", result["details"])

    def test_anr_only_exports_safe_stack_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            stamp = int((time.time()-1)*1000)
            Path(tmp, f"android_exit_{stamp}_42.log").write_text(
                "pid=42\nreason=6 (ANR_NOT_RESPONDING) status=0\n", encoding="utf-8")
            Path(tmp, f"android_trace_{stamp}_42.bin").write_bytes(
                b'"main" prio=5\n at android.os.Looper.loop(Looper.java:123)\n'
                b' at com.app.read(/private/path)\nprivate text\n')
            result = report.make_report(tmp)
        self.assertIn("ANR_NOT_RESPONDING", result["details"])
        self.assertIn("android.os.Looper.loop(Looper.java:123)", result["details"])
        self.assertNotIn("private", result["details"])

    def test_normal_exit_does_not_count_as_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            stamp = int((time.time()-1)*1000)
            Path(tmp, f"android_exit_{stamp}_42.log").write_text(
                "pid=42\nreason=10 (USER_REQUESTED) status=0\n", encoding="utf-8")
            self.assertEqual(report.make_report(tmp)["kind"], "diagnostic")

    def test_old_exit_is_not_relabelled_as_fresh_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            stamp = int((time.time()-15*86400)*1000)
            Path(tmp, f"android_exit_{stamp}_42.log").write_text(
                "pid=42\nreason=5 (NATIVE_CRASH) status=11\n", encoding="utf-8")
            self.assertEqual(report.make_report(tmp)["kind"], "diagnostic")

    def test_startup_exception_is_included(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "startup_crashes.log").write_text(
                "=== PyMusic Python startup failure ===\nImportError: sample\n",
                encoding="utf-8")
            self.assertIn("ImportError", report.make_report(tmp)["details"])

    def test_endpoint_disallows_http_credentials_and_untrusted_hosts(self):
        previous = report.CRASH_UPLOAD_ENDPOINT
        try:
            for value in (
                "http://x.workers.dev",
                "https://x.workers.dev.attacker.com",
                "https://user:password@x.workers.dev",
                "https://x.workers.dev:8080/report",
            ):
                report.CRASH_UPLOAD_ENDPOINT = value
                self.assertEqual(report._gateway_url(), "", value)
            report.CRASH_UPLOAD_ENDPOINT = "https://pymusic-crash-gateway.example.workers.dev"
            self.assertEqual(
                report._gateway_url(),
                "https://pymusic-crash-gateway.example.workers.dev",
            )
        finally:
            report.CRASH_UPLOAD_ENDPOINT = previous


if __name__ == "__main__":
    unittest.main()
