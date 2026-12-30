"""Unit tests for render_local_avatar text QA gate and helpers."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import render_local_avatar as render

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")


def clean_job():
    return {
        "video_name": "sample.mp4",
        "youtube_title": "サンプル動画",
        "avan": {"title": "サンプル", "opening_text": "こんにちは。",
                 "topics": ["天気", "橋"]},
        "tts": {"speakers": {"char1": {"name": "進行役"}}},
        "slides": [
            {"tag": "01 / 天気", "title": "今日の天気",
             "source": "出典: サンプル",
             "dialogue": [{"speaker": "char1", "text": "天気です。",
                           "subtitle": "天気です"}]},
            {"tag": "02 / ニュース", "title": "新しい橋が開通",
             "source": "出典: サンプル通信",
             "sections": [{"title": "概要", "bullets": ["橋が開通した"]}],
             "dialogue": [{"speaker": "char1", "text": "橋です。",
                           "subtitle": "橋です"}]},
        ],
    }


def write_config(tmp, cfg):
    path = os.path.join(tmp, "kit.json")
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(cfg, str):
            fh.write(cfg)
        else:
            json.dump(cfg, fh, ensure_ascii=False)
    return path


class TestTextQaGate(unittest.TestCase):
    def run_gate(self, job, cfg=None):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = write_config(tmp, cfg or {})
            render.run_text_qa_gate(job, job_dir=Path(tmp),
                                    kit_config_path=cfg_path)

    def assert_gate_fails(self, job, cfg=None):
        with self.assertRaises(RuntimeError):
            self.run_gate(job, cfg)

    def test_clean_job_passes(self):
        self.run_gate(clean_job())

    def test_old_format_words_pass_by_default(self):
        job = clean_job()
        job["slides"][1]["tag"] = "02 / マーケット・経済"
        job["slides"][1]["sections"][0]["bullets"] = ["比較表（2026年版）"]
        self.run_gate(job)

    def test_forbidden_patterns_from_config(self):
        job = clean_job()
        job["slides"][1]["sections"][0]["bullets"] = ["比較表（2026年版）"]
        self.assert_gate_fails(job, {"forbidden_patterns": [r"比較表\s*[（(]"]})

    def test_forbidden_headings_from_config(self):
        job = clean_job()
        job["slides"][1]["tag"] = "02 / マーケット・経済"
        self.assert_gate_fails(job, {"forbidden_headings": ["マーケット・経済"]})

    def test_scan_covers_all_text_fields(self):
        cfg = {"forbidden_places": ["秘密市"],
               "forbidden_strings": ["社外秘PJ"]}
        cases = []

        def variant(mutate):
            job = clean_job()
            mutate(job)
            cases.append(job)

        variant(lambda j: j["slides"][0].update(badge="秘密市☒((("))
        variant(lambda j: j["slides"][1].update(bullets=["秘密市と社外秘PJ"]))
        variant(lambda j: j["slides"][1].update(callout="秘密市と社外秘PJ"))
        variant(lambda j: j["slides"][1].update(
            callout={"text": "社外秘PJ"}))
        variant(lambda j: j["slides"][1]["dialogue"][0].update(
            text="社外秘PJです"))
        variant(lambda j: j.update(
            youtube_description="連絡先 leak@example.jp"))
        variant(lambda j: j["avan"].update(date="秘密市 2026.01.01"))
        variant(lambda j: j["tts"]["speakers"]["char1"].update(name="秘密市"))
        variant(lambda j: j.update(bgm={"credits": ["社外秘PJ"]}))
        variant(lambda j: j["tts"].update(credits=["社外秘PJ"]))
        variant(lambda j: j["slides"][0].update(weather_table={
            "memo_title": "秘密市メモ",
            "legend": [{"kind": "sunny", "label": "秘密市"}],
            "rows": [{"region": "秘密市", "cells": []}],
        }))
        for job in cases:
            self.assert_gate_fails(job, cfg)

    def test_source_required_on_every_slide(self):
        job = clean_job()
        del job["slides"][1]["source"]
        job["slides"][1]["tag"] = "02 / 国際・経済"
        self.assert_gate_fails(job)

    def test_source_opt_out_with_require_source_false(self):
        job = clean_job()
        del job["slides"][1]["source"]
        job["slides"][1]["require_source"] = False
        self.run_gate(job)


class TestLoadKitConfig(unittest.TestCase):
    def test_explicit_missing_raises(self):
        with self.assertRaises(FileNotFoundError):
            render.load_kit_config("/nonexistent/kit.json")

    def test_explicit_malformed_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(tmp, '{"forbidden_places": ["秘密市"],}')
            with self.assertRaises(ValueError):
                render.load_kit_config(path)

    def test_kit_json_malformed_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_config(tmp, '{"forbidden_places": ["秘密市"],}')
            with mock.patch.object(render, "CONFIG_DIR", Path(tmp)), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MORNING_NEWS_KIT_CONFIG", None)
                with self.assertRaises(ValueError):
                    render.load_kit_config()

    def test_example_fallback_warns_inactive(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "kit.example.json").write_text(
                '{"forbidden_places": []}', encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(render, "CONFIG_DIR", Path(tmp)), \
                    contextlib.redirect_stderr(err):
                os.environ.pop("MORNING_NEWS_KIT_CONFIG", None)
                cfg = render.load_kit_config()
            self.assertEqual(cfg, {"forbidden_places": []})
            self.assertIn("INACTIVE", err.getvalue())


class TestHelpers(unittest.TestCase):
    def test_clip_limit_below_volume_gate(self):
        import math
        self.assertLess(20 * math.log10(render.CLIP_LIMIT), -0.5)

    def test_write_stereo_wav_clips(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "loud.wav"
            render.write_stereo_wav(
                path, np.full((100, 2), 0.99, dtype=np.float32))
            peak = float(abs(render.read_stereo_float32(path)).max())
            self.assertLessEqual(peak, render.CLIP_LIMIT + 0.001)

    def test_font_candidates_include_macos(self):
        self.assertTrue(any(c.startswith("/System/Library/Fonts")
                            for c in render.JP_FONT_CANDIDATES))

    def test_font_env_missing_raises_clearly(self):
        with mock.patch.dict(os.environ,
                             {"MORNING_NEWS_FONT_PATH": "/nonexistent/font.ttf"}):
            with self.assertRaises(FileNotFoundError) as ctx:
                render.resolve_jp_font(20)
            self.assertIn("MORNING_NEWS_FONT_PATH", str(ctx.exception))

    def test_tts_credits_in_metadata(self):
        job = clean_job()
        job["tts"]["credits"] = ["音声: サンプルボイス"]
        job["bgm"] = {"credits": ["BGM: サンプル曲"]}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "video.mp4"
            sidecar = render.emit_updated_metadata(job, out, Path(tmp), {})
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertIn("使用音声", meta["description"])
            self.assertIn("音声: サンプルボイス", meta["description"])
            self.assertIn("BGM: サンプル曲", meta["description"])


class TestCliConfigFailClosed(unittest.TestCase):
    def _run(self, cfg_text):
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w", encoding="utf-8") as fh:
                json.dump(clean_job(), fh, ensure_ascii=False)
            cfg_path = os.path.join(tmp, "kit.json")
            if cfg_text is not None:
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    fh.write(cfg_text)
            env = {k: v for k, v in os.environ.items()
                   if k != "MORNING_NEWS_KIT_CONFIG"}
            return subprocess.run(
                [sys.executable,
                 os.path.join(REPO_ROOT, "src", "render_local_avatar.py"),
                 "text-qa", "--job", job_path, "--kit-config", cfg_path],
                capture_output=True, text=True, env=env)

    def test_missing_explicit_config_fails(self):
        result = self._run(None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_malformed_config_fails(self):
        result = self._run('{"forbidden_places": ["秘密市"],}')
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
