"""Unit tests for check_heading_gate module."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import check_heading_gate as gate

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")


def clean_job():
    return {
        "youtube_title": "【サンプル】朝刊ニュース",
        "avan": {"title": "朝刊ニュース",
                 "topics": ["今日の天気", "架空の港町の新しい橋"]},
        "slides": [
            {"tag": "01 / 本日の天気", "title": "今日の天気",
             "dialogue": [{"speaker": "char1", "text": "今日の天気です。",
                           "subtitle": "今日の天気です"}]},
            {"tag": "02 / 大きなニュース", "title": "架空の港町で新しい橋が開通",
             "dialogue": [{"speaker": "char1", "text": "新しい橋が開通しました。",
                           "subtitle": "新しい橋が開通しました"}]},
        ],
    }


class TestCheckJob(unittest.TestCase):
    def test_clean_job_passes(self):
        self.assertEqual(gate.check_job(clean_job()), [])

    def test_banned_place_fails_when_configured(self):
        job = clean_job()
        job["slides"][0]["dialogue"][0]["text"] = "架空市の天気です。"
        findings = gate.check_job(job, banned_places=["架空市"])
        self.assertTrue(any(f["kind"] == "banned_place" for f in findings))

    def test_place_check_inactive_without_config(self):
        # Empty default: no place list configured -> place names pass.
        job = clean_job()
        job["slides"][0]["dialogue"][0]["text"] = "架空市の天気です。"
        self.assertEqual(gate.check_job(job), [])
        self.assertEqual(gate.check_job(job, banned_places=[]), [])

    def test_banned_heading_default_is_empty(self):
        # No format-specific headings are banned unless configured.
        job = clean_job()
        job["slides"][1]["tag"] = "02 / マーケット・経済"
        job["avan"]["topics"][1] = "マーケット・経済"
        self.assertEqual(gate.check_job(job), [])

    def test_banned_heading_when_configured(self):
        job = clean_job()
        job["slides"][1]["tag"] = "02 / マーケット・経済"
        findings = gate.check_job(job, banned_headings=["マーケット・経済"])
        self.assertTrue(any(f["kind"] == "banned_heading" for f in findings))

    def test_scan_covers_all_text_fields(self):
        # Fields that used to slip through: opening_text, weather region,
        # section bullets, source, badge, callout, dialogue text, email.
        cases = []

        def variant(mutate):
            job = clean_job()
            mutate(job)
            cases.append(job)

        variant(lambda j: j["avan"].update(opening_text="秘密市のお知らせ"))
        variant(lambda j: j["slides"][0].update(
            weather_table={"rows": [{"region": "秘密市", "cells": []}]}))
        variant(lambda j: j["slides"][1].update(
            sections=[{"title": "概要", "bullets": ["社外秘PJの進捗"]}]))
        variant(lambda j: j["slides"][1].update(source="出典: 秘密市"))
        variant(lambda j: j["slides"][0].update(badge="秘密市"))
        variant(lambda j: j["slides"][1].update(callout="社外秘PJ"))
        variant(lambda j: j["slides"][1].update(bullets=["秘密市"]))
        variant(lambda j: j["slides"][1]["dialogue"][0].update(text="社外秘PJです"))
        variant(lambda j: j.update(youtube_description="連絡先 leak@example.jp"))
        for job in cases:
            findings = gate.check_job(
                job, banned_places=["秘密市"], forbidden_strings=["社外秘PJ"])
            self.assertTrue(findings, job)

    def test_menu_body_mismatch(self):
        job = clean_job()
        job["avan"]["topics"][1] = "明日の株価"
        findings = gate.check_job(job)
        self.assertTrue(any(f["kind"] == "menu_body_mismatch" for f in findings))

    def test_generic_word_alone_does_not_agree(self):
        job = clean_job()
        job["slides"][0]["tag"] = "01 / 本日のニュース"
        job["slides"][0]["title"] = "本日のニュース"
        findings = gate.check_job(job)
        self.assertTrue(any(f["kind"] == "menu_body_mismatch" for f in findings))

    def test_email_detected(self):
        job = clean_job()
        job["youtube_title"] = "連絡先 someone@example.com"
        findings = gate.check_job(job)
        self.assertTrue(any(f["kind"] == "email" for f in findings))


class TestCli(unittest.TestCase):
    def _run(self, job, config=None):
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w", encoding="utf-8") as fh:
                json.dump(job, fh, ensure_ascii=False)
            cmd = [sys.executable,
                   os.path.join(REPO_ROOT, "src", "check_heading_gate.py")]
            if config is not None:
                cfg_path = os.path.join(tmp, "kit.json")
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    json.dump(config, fh, ensure_ascii=False)
                cmd += ["--kit-config", cfg_path]
            cmd.append(job_path)
            env = {k: v for k, v in os.environ.items()
                   if k != "MORNING_NEWS_KIT_CONFIG"}
            return subprocess.run(cmd, capture_output=True, text=True, env=env)

    def test_cli_pass(self):
        result = self._run(clean_job(), config={"forbidden_places": []})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["pass"])

    def test_cli_banned_place_from_config(self):
        job = clean_job()
        job["slides"][0]["title"] = "架空市の天気"
        result = self._run(job, config={"forbidden_places": ["架空市"]})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["pass"])

    def _run_raw(self, config_text):
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w", encoding="utf-8") as fh:
                json.dump(clean_job(), fh, ensure_ascii=False)
            cfg_path = os.path.join(tmp, "kit.json")
            if config_text is not None:
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    fh.write(config_text)
            env = {k: v for k, v in os.environ.items()
                   if k != "MORNING_NEWS_KIT_CONFIG"}
            return subprocess.run(
                [sys.executable,
                 os.path.join(REPO_ROOT, "src", "check_heading_gate.py"),
                 "--kit-config", cfg_path, job_path],
                capture_output=True, text=True, env=env)

    def test_cli_missing_explicit_config_fails(self):
        result = self._run_raw(None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cli_malformed_config_fails(self):
        result = self._run_raw('{"forbidden_places": ["秘密市"],}')
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_example_job_passes(self):
        env = {k: v for k, v in os.environ.items()
               if k != "MORNING_NEWS_KIT_CONFIG"}
        result = subprocess.run(
            [sys.executable,
             os.path.join(REPO_ROOT, "src", "check_heading_gate.py"),
             os.path.join(REPO_ROOT, "examples", "job.example.json")],
            capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
