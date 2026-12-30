"""Unit tests for mp4_integrity module."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import mp4_integrity


class TestVerifyMp4Integrity(unittest.TestCase):
    """Tests for verify_mp4_integrity."""

    def test_nonexistent_file(self):
        """(a) A nonexistent file must return not-ok with a clear reason."""
        ok, reasons = mp4_integrity.verify_mp4_integrity("/nonexistent/path/file.mp4")
        self.assertFalse(ok)
        self.assertTrue(any("file not found" in r for r in reasons))

    def test_tiny_file(self):
        """(b) A 48-byte file must fail size and/or probe checks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "tiny.mp4")
            with open(path, "wb") as fh:
                fh.write(b"\x00" * 48)
            ok, reasons = mp4_integrity.verify_mp4_integrity(path)
            self.assertFalse(ok)
            self.assertTrue(len(reasons) >= 1)

    def _generate_test_mp4(self, tmpdir: str) -> str:
        """Generate a short valid MP4 with ffmpeg; skip test if unavailable."""
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            self.skipTest("ffmpeg not available")
        path = os.path.join(tmpdir, "test.mp4")
        cmd = [
            ffmpeg, "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac",
            "-shortest",
            path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            self.skipTest(f"ffmpeg failed: {result.stderr}")
        return path

    def test_valid_mp4_allow_short(self):
        """(c) A valid 2s MP4 passes with allow_short=True and small min_size."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                min_size_bytes=100,
                allow_short=True,
            )
            self.assertTrue(ok, msg=f"reasons: {reasons}")

    def test_valid_mp4_default_min_size_fails(self):
        """(d) The same 2s MP4 fails with default min_size (1 MB)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            file_size = os.path.getsize(path)
            # Ensure the generated file is under 1 MB so the test is meaningful
            self.assertLess(file_size, 1_000_000)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                min_size_bytes=1_000_000,
                allow_short=False,
            )
            self.assertFalse(ok)
            self.assertTrue(any("below minimum" in r for r in reasons))

    def test_duration_manifest_too_long(self):
        """(e) Manifest expecting much longer duration -> not ok."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            manifest_path = os.path.join(tmpdir, "manifest.json")
            manifest = [{"duration_sec": 60.0}]
            with open(manifest_path, "w") as fh:
                json.dump(manifest, fh)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                audio_manifest_path=manifest_path,
                min_size_bytes=100,
                allow_short=False,
            )
            self.assertFalse(ok)
            self.assertTrue(any("below expected" in r for r in reasons))

    def test_duration_manifest_ok(self):
        """(e) Manifest expecting duration <= actual -> ok."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            manifest_path = os.path.join(tmpdir, "manifest.json")
            manifest = [{"duration_sec": 1.0}]
            with open(manifest_path, "w") as fh:
                json.dump(manifest, fh)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                audio_manifest_path=manifest_path,
                min_size_bytes=100,
                allow_short=False,
            )
            self.assertTrue(ok, msg=f"reasons: {reasons}")

    def test_missing_manifest_is_error(self):
        """(f) Nonexistent manifest path -> failure, never a silent skip."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            manifest_path = os.path.join(tmpdir, "does_not_exist.json")
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                audio_manifest_path=manifest_path,
                min_size_bytes=100,
                allow_short=True,
            )
            self.assertFalse(ok)
            self.assertTrue(any("manifest file not found" in r for r in reasons))

    def test_size_failure_hints_allow_short(self):
        """Size NG message tells the user about --allow-short/--min-size."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path, min_size_bytes=1_000_000, allow_short=False
            )
            self.assertFalse(ok)
            self.assertTrue(any("--allow-short" in r for r in reasons))
            self.assertTrue(any("--min-size" in r for r in reasons))

    def test_expected_extra_sec_counts_toward_duration(self):
        """OP avan/pause margin added via expected_extra_sec can fail a
        video that passes on speech duration alone."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)  # ~2s
            manifest_path = os.path.join(tmpdir, "manifest.json")
            with open(manifest_path, "w") as fh:
                json.dump([{"duration_sec": 1.0}], fh)
            ok, _ = mp4_integrity.verify_mp4_integrity(
                path, audio_manifest_path=manifest_path,
                min_size_bytes=100, allow_short=False,
            )
            self.assertTrue(ok)
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path, audio_manifest_path=manifest_path,
                min_size_bytes=100, allow_short=False,
                expected_extra_sec=10.0,
            )
            self.assertFalse(ok)
            self.assertTrue(any("below expected" in r for r in reasons))

    def test_help_mentions_allow_short_and_manifest_scope(self):
        """--help explains the 1MB default and manifest duration scope."""
        help_text = mp4_integrity._build_parser().format_help()
        self.assertIn("--allow-short", help_text)
        self.assertIn("--expected-extra-sec", help_text)
        self.assertIn("OP avan", help_text)

    def test_malformed_manifest(self):
        """Malformed manifest JSON produces a failure reason."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._generate_test_mp4(tmpdir)
            manifest_path = os.path.join(tmpdir, "bad.json")
            with open(manifest_path, "w") as fh:
                fh.write("{not valid json")
            ok, reasons = mp4_integrity.verify_mp4_integrity(
                path,
                audio_manifest_path=manifest_path,
                min_size_bytes=100,
                allow_short=True,
            )
            self.assertFalse(ok)
            self.assertTrue(any("malformed" in r for r in reasons))


if __name__ == "__main__":
    unittest.main()
