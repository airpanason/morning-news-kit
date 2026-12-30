"""Regression tests for adversarial review round 2 (A1-A4, B1-B4)."""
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
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import check_heading_gate as gate
import generate_morning_slides as slides_mod
import jp_font
import motion_fx
import render_local_avatar as render

REPO = Path(__file__).resolve().parent.parent


def base_job(text="今日は晴れます。", subtitle="今日は晴れます"):
    return {
        "video_name": "sample.mp4", "youtube_title": "サンプル",
        "avan": {"title": "サンプル", "opening_text": "おはようございます。",
                 "opening_speaker": "char1", "topics": ["天気"]},
        "tts": {"speakers": {"char1": {"name": "進行役", "style_id": 1},
                             "char2": {"name": "問い返し役", "style_id": 2}}},
        "slides": [{"tag": "01 / 天気", "title": "今日の天気",
                    "source": "出典: サンプル",
                    "dialogue": [{"speaker": "char1", "text": text,
                                  "subtitle": subtitle}]}],
    }


class TestFontShared(unittest.TestCase):
    def test_all_modules_share_candidates(self):
        self.assertIs(slides_mod.JP_FONT_CANDIDATES, jp_font.JP_FONT_CANDIDATES)
        self.assertIs(motion_fx.JP_FONT_CANDIDATES, jp_font.JP_FONT_CANDIDATES)
        self.assertIs(render.JP_FONT_CANDIDATES, jp_font.JP_FONT_CANDIDATES)
        self.assertIs(slides_mod.resolve_jp_font, jp_font.resolve_jp_font)
        self.assertIs(motion_fx.resolve_jp_font, jp_font.resolve_jp_font)
        self.assertIs(render.resolve_jp_font, jp_font.resolve_jp_font)

    def test_windows_variable_font_is_last(self):
        win = [c for c in jp_font.JP_FONT_CANDIDATES if "Windows" in c]
        self.assertTrue(win[-1].endswith("NotoSansJP-VF.ttf"))
        self.assertLess(win.index(r"C:\Windows\Fonts\BIZ-UDGothicB.ttc"),
                        len(win) - 1)

    def test_resolved_font_not_thin(self):
        name, style = jp_font.resolve_jp_font(20).getname()
        self.assertNotIn("Thin", style)


class TestSpeakersMergedGate(unittest.TestCase):
    def _configs(self, tmp):
        kit = Path(tmp) / "kit.json"
        kit.write_text(json.dumps({"forbidden_places": ["秘密市"]},
                                  ensure_ascii=False), encoding="utf-8")
        spk = Path(tmp) / "speakers.json"
        spk.write_text(json.dumps({"speakers": {
            "char1": {"name": "秘密市☒"}, "char2": {"name": "実名太郎"}}},
            ensure_ascii=False), encoding="utf-8")
        return str(kit), str(spk)

    def test_text_qa_scans_merged_speaker_name(self):
        job = base_job(subtitle="【実名太郎】今日は晴れます")
        with tempfile.TemporaryDirectory() as tmp:
            kit, spk = self._configs(tmp)
            with self.assertRaises(RuntimeError):
                render.run_text_qa_gate(job, job_dir=Path(tmp),
                                        kit_config_path=kit,
                                        speakers_config_path=spk)

    def test_heading_gate_scans_merged_speaker_name(self):
        job = base_job(subtitle="【実名太郎】今日は晴れます")
        with tempfile.TemporaryDirectory() as tmp:
            _, spk = self._configs(tmp)
            effective = gate.load_effective_speakers(
                job, speakers_config_path=spk)
            findings = gate.check_job(job, banned_places=["秘密市"],
                                      speakers=effective)
            kinds = {(f["field"], f["kind"]) for f in findings}
            self.assertIn(("speakers.char1.name", "banned_place"), kinds)
            self.assertTrue(any(k == "forbidden_string" for _, k in kinds))


class TestWeatherEmojiMeta(unittest.TestCase):
    def test_weather_emoji_and_opening_text_pass_glyph_check(self):
        job = base_job()
        job["avan"]["opening_text"] = "おはようございます🌤"
        job["slides"][0]["weather_table"] = {
            "columns": ["午前"], "rows": [{"region": "東京", "cells": [
                {"weather": "🌤", "temp": "12"}, {"weather": "🌙", "temp": "9"},
                "🌤"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            kit = Path(tmp) / "kit.json"
            kit.write_text("{}", encoding="utf-8")
            render.run_text_qa_gate(job, job_dir=Path(tmp),
                                    kit_config_path=str(kit))


class TestInactiveWarning(unittest.TestCase):
    def test_empty_forbidden_lists_warn_even_when_kit_json_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit = Path(tmp) / "kit.json"
            kit.write_text(json.dumps({"forbidden_places": [],
                                       "forbidden_strings": []}),
                           encoding="utf-8")
            for loader in (render.load_kit_config, gate.load_kit_config):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    loader(str(kit))
                self.assertIn("INACTIVE", err.getvalue())


class TestCacheKeyAndWorkDir(unittest.TestCase):
    def test_cache_key_changes_with_text_and_voice(self):
        spk = {"style_id": 1, "speed_scale": 1.0}
        k1 = render.tts_cache_key("あ", spk)
        self.assertNotEqual(k1, render.tts_cache_key("い", spk))
        self.assertNotEqual(k1, render.tts_cache_key(
            "あ", {"style_id": 2, "speed_scale": 1.0}))
        self.assertNotEqual(k1, render.tts_cache_key(
            "あ", {"style_id": 1, "speed_scale": 1.1}))
        self.assertEqual(k1, render.tts_cache_key("あ", dict(spk)))

    def test_default_work_dir_is_job_local(self):
        args = argparse.Namespace(work_dir=None)
        self.assertEqual(
            render.resolve_work_dir(args, Path("/x/work/2026-01-01/job.json")),
            Path("/x/work/2026-01-01/work_out"))


def _wav_bytes(seconds):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x10\x00\x10" * int(44100 * seconds))
    return buf.getvalue()


class _MockEngine(BaseHTTPRequestHandler):
    calls = 0
    last_text = ""

    def log_message(self, *a):
        pass

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if parsed.path == "/audio_query":
            type(self).calls += 1
            type(self).last_text = parse_qs(parsed.query)["text"][0]
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/synthesis":
            body = _wav_bytes(2.0 if "二日目" in type(self).last_text else 1.0)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class TestTtsCacheIntegration(unittest.TestCase):
    def test_no_stale_audio_across_days_or_text_change(self):
        server = HTTPServer(("127.0.0.1", 0), _MockEngine)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                kit = Path(tmp) / "kit.json"
                kit.write_text("{}", encoding="utf-8")

                def run(day, text):
                    job_dir = Path(tmp) / "work" / day
                    job_dir.mkdir(parents=True, exist_ok=True)
                    job_path = job_dir / "job.json"
                    job_path.write_text(json.dumps(
                        base_job(text=text), ensure_ascii=False),
                        encoding="utf-8")
                    args = argparse.Namespace(
                        job=str(job_path), kit_config=str(kit), work_dir=None,
                        base_url=base, speakers_config=None,
                        speaker_style=None, whisper=False,
                        whisper_model="small", force=False)
                    with contextlib.redirect_stdout(io.StringIO()), \
                            contextlib.redirect_stderr(io.StringIO()):
                        render.cmd_tts_check(args)
                    manifest = json.loads(
                        (job_dir / "work_out" / "audio_manifest.json")
                        .read_text(encoding="utf-8"))
                    return manifest[0]["duration_sec"]

                _MockEngine.calls = 0
                dur1 = run("2026-01-01", "一日目の原稿です。")
                calls1 = _MockEngine.calls
                self.assertGreater(calls1, 0)
                # Same job again: cache hit, no new synthesis.
                run("2026-01-01", "一日目の原稿です。")
                self.assertEqual(_MockEngine.calls, calls1)
                # Next day, different text: must synthesize, longer audio.
                dur2 = run("2026-01-02", "二日目の原稿です。")
                self.assertGreater(_MockEngine.calls, calls1)
                self.assertGreater(dur2, dur1 + 0.5)
                # Same day, corrected text: must re-synthesize.
                calls2 = _MockEngine.calls
                run("2026-01-02", "二日目の修正原稿です。")
                self.assertGreater(_MockEngine.calls, calls2)
        finally:
            server.shutdown()
            server.server_close()


class TestSampleLegend(unittest.TestCase):
    def test_legend_kinds_match_table_weather(self):
        job = json.loads((REPO / "examples" / "job.example.json")
                         .read_text(encoding="utf-8"))
        wt = job["slides"][0]["weather_table"]
        labels = {item["label"] for item in wt["legend"]}
        weathers = {c["weather"] for r in wt["rows"] for c in r["cells"]}
        self.assertEqual(labels, weathers)


if __name__ == "__main__":
    unittest.main()
