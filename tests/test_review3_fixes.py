"""Regression tests for adversarial review round 3 (A1, B1-B4)."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import check_heading_gate as gate
import generate_morning_slides as slides_mod
import render_local_avatar as render


def base_job():
    return {
        "video_name": "sample.mp4", "youtube_title": "サンプル",
        "avan": {"title": "サンプル", "opening_text": "おはようございます。",
                 "opening_speaker": "char1", "topics": ["天気"]},
        "tts": {"speakers": {"char1": {"name": "進行役", "style_id": 1},
                             "char2": {"name": "問い返し役", "style_id": 2}}},
        "slides": [{"tag": "01 / 天気", "title": "今日の天気",
                    "source": "出典: サンプル",
                    "dialogue": [{"speaker": "char1",
                                  "text": "今日は晴れます。",
                                  "subtitle": "今日は晴れます"}]}],
    }


def _wav_bytes(seconds=1.0):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x10\x00\x10" * int(44100 * seconds))
    return buf.getvalue()


class _MockEngine(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if parsed.path == "/audio_query":
            parse_qs(parsed.query)
            body = b"{}"
        elif parsed.path == "/synthesis":
            body = _wav_bytes()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestRenderFreshness(unittest.TestCase):
    """A-1: edits after tts-check must stop render, not bake stale."""

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _MockEngine)
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.kit = tmp / "kit.json"
        self.kit.write_text("{}", encoding="utf-8")
        self.job_dir = tmp / "work" / "2026-01-01"
        self.job_dir.mkdir(parents=True)
        self.job_path = self.job_dir / "job.json"
        self.write_job(base_job())
        args = argparse.Namespace(
            job=str(self.job_path), kit_config=str(self.kit), work_dir=None,
            base_url=self.base, speakers_config=None, speaker_style=None,
            whisper=False, whisper_model="small", force=False)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            render.cmd_tts_check(args)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def write_job(self, job):
        self.job_path.write_text(json.dumps(job, ensure_ascii=False),
                                 encoding="utf-8")

    def render_args(self, speakers_config=None):
        return argparse.Namespace(
            job=str(self.job_path), kit_config=str(self.kit), work_dir=None,
            speakers_config=speakers_config, speaker_style=None, fps=30,
            no_avan=False, no_transitions=False)

    def assert_render_stops(self, speakers_config=None):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                render.cmd_render(self.render_args(speakers_config))
        self.assertIn("tts-check", str(cm.exception))

    def test_unchanged_passes_freshness(self):
        job = json.loads(self.job_path.read_text(encoding="utf-8"))
        manifest = json.loads(
            (self.job_dir / "work_out" / "audio_manifest.json")
            .read_text(encoding="utf-8"))
        speakers = render.load_effective_speakers(job)
        render._check_render_freshness(
            job, manifest, speakers, self.job_dir / "work_out", True)

    def test_opening_text_change_stops_render(self):
        job = base_job()
        job["avan"]["opening_text"] = "修正後の全く別のオープニング挨拶です。"
        self.write_job(job)
        self.assert_render_stops()

    def test_subtitle_change_stops_render(self):
        job = base_job()
        job["slides"][0]["dialogue"][0]["subtitle"] = "新しい修正後字幕テキスト"
        self.write_job(job)
        self.assert_render_stops()

    def test_speakers_config_change_stops_render(self):
        spk = Path(self.tmp.name) / "speakers.json"
        spk.write_text(json.dumps({"speakers": {"char1": {
            "style_id": 999999999, "speed_scale": 1.3}}}), encoding="utf-8")
        self.assert_render_stops(speakers_config=str(spk))


class TestSpeakersConfigTypeCheck(unittest.TestCase):
    """B-1: non-object speakers.json fails closed (rc=2) in both."""

    def test_both_loaders_raise_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            spk = Path(tmp) / "speakers.json"
            spk.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                render.load_effective_speakers(
                    base_job(), speakers_config_path=str(spk))
            with self.assertRaises(ValueError):
                gate.load_effective_speakers(
                    base_job(), speakers_config_path=str(spk))

    def test_both_clis_return_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            spk = Path(tmp) / "speakers.json"
            spk.write_text("[]", encoding="utf-8")
            kit = Path(tmp) / "kit.json"
            kit.write_text("{}", encoding="utf-8")
            job_path = Path(tmp) / "job.json"
            job_path.write_text(json.dumps(base_job(), ensure_ascii=False),
                                encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gate.main(
                    ["--kit-config", str(kit), "--speakers-config",
                     str(spk), str(job_path)]), 2)
                argv = ["render_local_avatar.py", "text-qa",
                        "--job", str(job_path), "--kit-config", str(kit),
                        "--speakers-config", str(spk)]
                with mock.patch.object(sys, "argv", argv):
                    self.assertEqual(render.main(), 2)


class TestSelfQaMergedNames(unittest.TestCase):
    """B-2: self-qa prompt uses merged speaker names."""

    def test_prompt_uses_speakers_config_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            spk = Path(tmp) / "speakers.json"
            spk.write_text(json.dumps({"speakers": {
                "char1": {"name": "あかり"}, "char2": {"name": "そら"}}},
                ensure_ascii=False), encoding="utf-8")
            job = base_job()
            speakers = render.load_effective_speakers(
                job, speakers_config_path=str(spk))
            prompt = render._build_self_qa_prompt(
                job, Path(tmp), speakers_cfg=speakers)
            self.assertIn("あかり×そら", prompt)


class TestSlidesDocstring(unittest.TestCase):
    """B-4: no stale forbidden-check wording in load_kit_config."""

    def test_docstring_describes_slide_theme_fallback(self):
        doc = slides_mod.load_kit_config.__doc__
        self.assertIn("slide_theme", doc)
        self.assertNotIn("forbidden_places/forbidden_strings checks", doc)


if __name__ == "__main__":
    unittest.main()
