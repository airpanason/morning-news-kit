#!/usr/bin/env python3
"""
render_local_avatar.py
ローカルPC（AivisSpeech Engine）向け
2話者掛け合い音声合成（tts-check）＆ 透過PNGアバター口パクMP4合成（render）スクリプト

個人設定（話者ID・禁止地名・禁止文字列など）はコードに埋め込まず、
リポジトリ直下 config/ の設定ファイルから読みます（config/*.example.json 参照）。
- tts-check と render を分離実行（audio_manifest.json 経由）
- 音声結合は numpy による 44.1kHz stereo WAV 合成（ffmpeg amix+adelay 不使用）
- BGM は target_db (-14.0 dB) 自動音量揃え＋2.5秒クロスフェード自動ループ＋無音欠落検証
- 必須文字表記QAゲート（tts-check / render 冒頭で自動実行・不合格時は即停止）:
  フォント未対応グリフ（☒等）・禁止メタ表記・括弧未閉鎖・エスケープ漏れ・行頭禁則違反を検証
- 出力MP4に対して15秒刻み volumedetect チェック（mean >= -35 dB, max < -0.5 dB）
- 実測チャプター時刻を反映した <video_stem>.meta.json を自動生成

使い方:
  1) 話者ID確認:
     python src/render_local_avatar.py list-speakers --base-url http://127.0.0.1:10101
  2) 音声生成＆確認（tts-check）:
     python src/render_local_avatar.py tts-check --job <案件>/job.json --work-dir <案件>/work_out
  3) 動画合成＆音量QA（render）:
     python src/render_local_avatar.py render --job <案件>/job.json --work-dir <案件>/work_out --output <案件>/out.mp4
"""

import argparse
import base64
import difflib
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import motion_fx as mfx

# Ensure UTF-8 console output on Windows (avoid CP932 UnicodeEncodeError)
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SAMPLE_RATE = 44100
# Peak clip ceiling for mixed audio. -1.0 dBFS, safely below the volume QA
# gate limit (max < -0.5 dB) even after AAC overshoot.
CLIP_LIMIT = 0.89
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


# ---------------------------------------------------------------------------
# Path & config resolution helpers
# ---------------------------------------------------------------------------
def _read_kit_config(path: Path) -> Dict[str, Any]:
    """Parse a kit config file; raise ValueError on any failure (fail closed)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Failed to parse kit config {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Kit config {path} must contain a JSON object")
    return data


def _warn_if_forbidden_inactive(cfg: Dict[str, Any], source: str) -> Dict[str, Any]:
    if not any(cfg.get(k) for k in ("forbidden_places", "forbidden_strings",
                                     "forbidden_headings", "forbidden_patterns")):
        print(f"[QA-NOTE] {source}: forbidden places/strings/headings/"
              "patterns lists are all empty; those checks are INACTIVE. "
              "Set forbidden_places / forbidden_strings in config/kit.json "
              "to enable them.", file=sys.stderr)
    return cfg


def load_kit_config(kit_config_path: Optional[str] = None) -> Dict[str, Any]:
    """Load kit config (forbidden strings/places etc.), failing closed.

    Priority: --kit-config / $MORNING_NEWS_KIT_CONFIG (explicit: missing
    raises FileNotFoundError, unparseable raises ValueError), then
    config/kit.json (unparseable raises ValueError), then
    config/kit.example.json with a stderr warning that the forbidden
    places/strings/headings/patterns checks are inactive (empty).
    Same contract as check_heading_gate.load_kit_config.
    """
    explicit = kit_config_path or os.environ.get("MORNING_NEWS_KIT_CONFIG")
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(
                f"Kit config not found (explicitly specified): {path}")
        return _warn_if_forbidden_inactive(_read_kit_config(path), str(path))
    kit_json = CONFIG_DIR / "kit.json"
    if kit_json.is_file():
        return _warn_if_forbidden_inactive(_read_kit_config(kit_json), "config/kit.json")
    print("[QA-NOTE] config/kit.json not found; falling back to "
          "config/kit.example.json.", file=sys.stderr)
    example = CONFIG_DIR / "kit.example.json"
    if example.is_file():
        return _warn_if_forbidden_inactive(
            _read_kit_config(example), "config/kit.example.json")
    return _warn_if_forbidden_inactive({}, "built-in defaults")


def resolve_asset_path(raw_path: str, job_dir: Path, extra_roots: Optional[List[Path]] = None) -> Path:
    """Resolve a path relative to CWD, job_dir, repo root, script_dir, or extra fallback roots."""
    p = Path(raw_path)
    if p.is_absolute() and p.exists():
        return p
    candidates: List[Path] = [
        p,
        job_dir / p,
        REPO_ROOT / p,
        SCRIPT_DIR / p,
    ]
    if extra_roots:
        for root in extra_roots:
            candidates.append(root / p)
            candidates.append(root / p.name)
    for c in candidates:
        if c.exists():
            return c.resolve()
    return (job_dir / p).resolve()


def parse_speaker_style_overrides(items: Optional[List[str]]) -> Dict[str, int]:
    """Parse CLI overrides like ['char1=888753760', 'char2=888753761']."""
    overrides: Dict[str, int] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Invalid --speaker-style format (expected key=id): {item}")
        k, v = item.split("=", 1)
        overrides[k.strip()] = int(v.strip())
    return overrides


def load_effective_speakers(
    job: Dict[str, Any],
    speakers_config_path: Optional[str] = None,
    cli_style_overrides: Optional[List[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Merge speaker settings in priority order:
      1. job.json tts.speakers (base)
      2. config/speakers.json (auto-loaded if present, or --speakers-config)
         - overrides style_id when job has style_id <= 0 or local config explicitly sets force/style_id
      3. --speaker-style key=style_id (highest priority)
    """
    base_speakers = (job.get("tts") or {}).get("speakers") or job.get("speakers") or {}
    speakers = json.loads(json.dumps(base_speakers))
    for idx, (skey, scfg) in enumerate(speakers.items()):
        if isinstance(scfg, dict):
            scfg.setdefault("name", "進行役" if idx == 0 else "問い返し役")
            scfg.setdefault("avatar_dir", f"assets/{skey}")
            scfg.setdefault("style_id", 0)

    cfg_path: Optional[Path] = None
    if speakers_config_path:
        cfg_path = Path(speakers_config_path).resolve()
        if not cfg_path.exists():
            raise FileNotFoundError(f"Speakers config not found: {cfg_path}")
    else:
        default_local = CONFIG_DIR / "speakers.json"
        if default_local.exists():
            cfg_path = default_local

    if cfg_path is not None:
        try:
            local_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as e:
            raise ValueError(f"Failed to parse speakers config {cfg_path}: {e}") from e
        if not isinstance(local_cfg, dict):
            raise ValueError(
                f"Speakers config {cfg_path} must contain a JSON object, "
                f"got {type(local_cfg).__name__}")
        local_spks = local_cfg.get("speakers", local_cfg)
        if not isinstance(local_spks, dict):
            raise ValueError(
                f"Speakers config {cfg_path} 'speakers' must be a JSON "
                f"object, got {type(local_spks).__name__}")
        for skey, scfg in local_spks.items():
            if skey not in speakers or not isinstance(scfg, dict):
                continue
            for field in ("style_id", "speed_scale", "intonation_scale", "pitch_scale", "volume_scale", "name", "avatar_dir", "accent_color", "flip_x", "bust_crop_ratio"):
                if field not in scfg or scfg[field] is None:
                    continue
                if field == "style_id":
                    # Apply local style_id whenever job.json uses placeholder 0 or local overrides
                    if int(speakers[skey].get("style_id", 0)) <= 0 or local_cfg.get("override_job_style_id", True):
                        speakers[skey]["style_id"] = int(scfg["style_id"])
                else:
                    speakers[skey][field] = scfg[field]
        print(f"[CONFIG] Applied local speaker config: {cfg_path}")

    for skey, sid in parse_speaker_style_overrides(cli_style_overrides).items():
        if skey not in speakers:
            raise KeyError(f"Unknown speaker key in --speaker-style: {skey} (available: {list(speakers.keys())})")
        speakers[skey]["style_id"] = sid
        print(f"[CONFIG] CLI override: {skey}.style_id = {sid}")

    return speakers


# ---------------------------------------------------------------------------
# HTTP helpers for AivisSpeech / VOICEVOX compatible API
# ---------------------------------------------------------------------------
def http_json(url: str, method: str = "GET", body: Optional[bytes] = None) -> Any:
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_bytes(url: str, method: str = "POST", body: Optional[bytes] = None) -> bytes:
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return resp.read()


def synthesize_line_wav(
    base_url: str,
    text: str,
    style_id: int,
    speed_scale: float = 1.0,
    intonation_scale: float = 1.0,
    pitch_scale: float = 0.0,
    volume_scale: float = 1.0,
) -> bytes:
    base = base_url.rstrip("/")
    qs = urllib.parse.urlencode({"text": text, "speaker": style_id})
    try:
        query = http_json(f"{base}/audio_query?{qs}", method="POST", body=b"")
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"AivisSpeech Engine ({base}) への接続または audio_query (style_id={style_id}) に失敗しました: {e}\n"
            f"  1. AivisSpeech を起動しているか確認してください。\n"
            f"  2. `python src/render_local_avatar.py list-speakers --base-url {base}` で有効な style_id を確認し、\n"
            f"     config/speakers.json または job.json に設定してください。"
        ) from e

    query["speedScale"] = speed_scale
    query["intonationScale"] = intonation_scale
    query["pitchScale"] = pitch_scale
    query["volumeScale"] = volume_scale
    query["outputSamplingRate"] = SAMPLE_RATE
    query["outputStereo"] = True
    payload = json.dumps(query, ensure_ascii=False).encode("utf-8")
    qs_syn = urllib.parse.urlencode({"speaker": style_id})
    return http_bytes(f"{base}/synthesis?{qs_syn}", method="POST", body=payload)


# ---------------------------------------------------------------------------
# Audio utilities (44.1kHz stereo numpy WAV + loudness normalization)
# ---------------------------------------------------------------------------
def normalize_wav_file(src_wav: Path, dst_wav: Path, target_i: float = -16.0) -> None:
    cmd = [
        "ffmpeg", "-y", "-i", str(src_wav),
        "-ar", str(SAMPLE_RATE), "-ac", "2",
        "-af", f"loudnorm=I={target_i}:TP=-1.5:LRA=11",
        str(dst_wav),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_stereo_float32(wav_path: Path) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sr != SAMPLE_RATE or sw != 2:
        raise ValueError(f"Expected 44.1kHz 16-bit WAV, got {sr}Hz {sw*8}-bit: {wav_path}")
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch == 1:
        arr = np.stack([arr, arr], axis=-1)
    else:
        arr = arr.reshape(-1, ch)[:, :2]
    return arr


def write_stereo_wav(wav_path: Path, samples: np.ndarray) -> None:
    clipped = np.clip(samples, -CLIP_LIMIT, CLIP_LIMIT)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def measure_mean_volume(path: Path) -> float:
    res = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", res.stderr)
    return float(m.group(1)) if m else -14.0


def load_bgm_loop(
    bgm_paths: List[str],
    total_samples: int,
    job_dir: Path,
    volume: float = 0.11,
    crossfade_sec: float = 2.5,
    target_db: float = -14.0,
) -> np.ndarray:
    """
    BGM coverage rules:
    - Auto-resolve BGM paths across job_dir and the repo bgm/ directory
    - Normalize each track to target_db (-14.0 dB) before mixing
    - Crossfade loop cleanly to cover full duration (no trailing BGM silence)
    - Verify BGM coverage across 15s windows
    """
    if not bgm_paths:
        return np.zeros((total_samples, 2), dtype=np.float32)

    tracks = []
    extra_bgm_roots = [REPO_ROOT / "bgm", job_dir / "bgm", SCRIPT_DIR / "bgm"]
    for idx, raw_p in enumerate(bgm_paths):
        resolved = resolve_asset_path(raw_p, job_dir=job_dir, extra_roots=extra_bgm_roots)
        if not resolved.exists():
            print(f"[BGM] Warning: BGM file not found, skipping: {raw_p} (checked {resolved})")
            continue
        cur_db = measure_mean_volume(resolved)
        gain = 10.0 ** ((target_db - cur_db) / 20.0)
        cmd = [
            "ffmpeg", "-v", "error", "-i", str(resolved),
            "-f", "f32le", "-acodec", "pcm_f32le",
            "-ar", str(SAMPLE_RATE), "-ac", "2", "-",
        ]
        res = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        arr = np.frombuffer(res.stdout, dtype=np.float32).reshape(-1, 2) * gain
        print(
            f"[BGM] Track {idx+1}: {resolved.name} "
            f"(dur={len(arr)/SAMPLE_RATE:.1f}s, mean={cur_db:.1f}dB -> gain={target_db - cur_db:+.1f}dB)"
        )
        tracks.append(arr)

    if not tracks:
        print("[BGM] No BGM files loaded; continuing without BGM.")
        return np.zeros((total_samples, 2), dtype=np.float32)

    xfade_n = int(round(crossfade_sec * SAMPLE_RATE))
    combined = tracks[0].copy()
    t_idx = 1
    while len(combined) < total_samples:
        nxt = tracks[t_idx % len(tracks)]
        ov = min(xfade_n, len(combined), len(nxt))
        if ov > 0:
            fade_out = np.linspace(1.0, 0.0, ov, dtype=np.float32)[:, None]
            fade_in = np.linspace(0.0, 1.0, ov, dtype=np.float32)[:, None]
            blended = combined[-ov:] * fade_out + nxt[:ov] * fade_in
            combined = np.vstack([combined[:-ov], blended, nxt[ov:]])
        else:
            combined = np.vstack([combined, nxt])
        t_idx += 1

    bgm = combined[:total_samples].copy()

    # BGM coverage gate: verify BGM itself never drops to silence
    if total_samples > int(8 * SAMPLE_RATE):
        slice_n = int(15 * SAMPLE_RATE)
        margin_start = int(2 * SAMPLE_RATE)
        margin_end = max(margin_start, total_samples - int(3 * SAMPLE_RATE))
        for pos in range(margin_start, margin_end, slice_n):
            seg = bgm[pos:min(pos + slice_n, margin_end)]
            if len(seg) < SAMPLE_RATE:
                continue
            rms = float(np.sqrt(np.mean(seg ** 2)))
            if rms < 1e-4:
                raise RuntimeError(
                    f"[QA-GATE FAILED] BGM silence dropout detected at "
                    f"{pos/SAMPLE_RATE:.1f}s-{min(pos+slice_n, margin_end)/SAMPLE_RATE:.1f}s (rms={rms:.6f})"
                )

    fi = min(int(1.5 * SAMPLE_RATE), total_samples)
    fo = min(int(2.5 * SAMPLE_RATE), total_samples)
    if fi > 0:
        bgm[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 0:
        bgm[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
    return bgm * volume


# ---------------------------------------------------------------------------
# Visual helpers (avatars, fonts, subtitles)
# ---------------------------------------------------------------------------
from jp_font import JP_FONT_CANDIDATES, resolve_jp_font  # noqa: F401  (shared; see jp_font.py)


def hex_to_rgb(color: str) -> Tuple[int, int, int]:
    c = color.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


NO_LINE_START = set("。、．，・！？!?」』）〕】》〉…ー〜")

# 禁止文字列・禁止地名・禁止見出し・禁止パターンは config/kit.json の
# forbidden_strings / forbidden_places / forbidden_headings /
# forbidden_patterns（正規表現リスト）で指定する（既定はすべて空）。
# 話者名の括弧表記（例: 【進行役】）は話者設定の name から自動で禁止対象に加える。
FORBIDDEN_META_PATTERNS: Tuple[re.Pattern, ...] = ()
REPLACEMENT_OR_TOFU_CHARS = {"\u2612", "\ufffd", "\u25a1"}  # ☒, , □
BRACKET_PAIRS = (("「", "」"), ("『", "』"), ("（", "）"), ("(", ")"))


def _tokenize_for_wrap(para: str) -> List[str]:
    """Keep ASCII alphanumeric/symbol runs intact so words like 'Web' or '2026' never split mid-token."""
    return [m.group(0) for m in re.finditer(r"[A-Za-z0-9]+(?:[._/%+-][A-Za-z0-9]+)*|.", para)]


def wrap_subtitle_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: float) -> str:
    """Wrap subtitle text with Japanese kinsoku, intact ASCII tokens, and orphan-tail guard."""
    out_lines: List[str] = []
    for para in str(text).split("\n"):
        if not para:
            out_lines.append("")
            continue
        tokens = _tokenize_for_wrap(para)
        para_lines: List[str] = []
        cur = ""
        for tok in tokens:
            if not cur and para_lines and tok.isspace():
                continue
            if not cur and para_lines and len(tok) == 1 and tok in NO_LINE_START:
                prev = para_lines[-1]
                cut = len(prev)
                while cut > 0 and prev[cut - 1] in NO_LINE_START:
                    cut -= 1
                if cut > 1:
                    cut -= 1
                    para_lines[-1] = prev[:cut]
                    cur = prev[cut:] + tok
                else:
                    para_lines[-1] = prev + tok
                continue
            cand = cur + tok
            if cur and draw.textlength(cand, font=font) > max_w:
                if len(tok) == 1 and tok in NO_LINE_START:
                    # Keep punctuation on the current line (kinsoku hanging)
                    para_lines.append(cand)
                    cur = ""
                else:
                    para_lines.append(cur)
                    # Fallback if a single long ASCII token itself exceeds max_w
                    if len(tok) > 1 and draw.textlength(tok, font=font) > max_w:
                        sub_cur = ""
                        for ch in tok:
                            if sub_cur and draw.textlength(sub_cur + ch, font=font) > max_w:
                                para_lines.append(sub_cur)
                                sub_cur = ch
                            else:
                                sub_cur += ch
                        cur = sub_cur
                    else:
                        cur = tok
            else:
                cur = cand
        if cur:
            para_lines.append(cur)

        # Prevent 1-2 char orphan tail lines (e.g. 'た。') by pulling 1 char from previous line if safe
        if len(para_lines) >= 2 and len(para_lines[-1]) <= 2 and len(para_lines[-2]) >= 4:
            prev_last = para_lines[-2][-1]
            if prev_last not in NO_LINE_START and para_lines[-2][-2] not in NO_LINE_START:
                cand_tail = prev_last + para_lines[-1]
                if draw.textlength(cand_tail, font=font) <= max_w:
                    para_lines[-2] = para_lines[-2][:-1]
                    para_lines[-1] = cand_tail

        out_lines.extend(para_lines)
    return "\n".join(out_lines)


def _find_missing_glyphs(text: str, font: ImageFont.FreeTypeFont) -> List[str]:
    notdef_bytes = bytes(font.getmask("\uffff"))
    missing: List[str] = []
    for ch in text:
        if ch.isspace():
            continue
        if ch in REPLACEMENT_OR_TOFU_CHARS or bytes(font.getmask(ch)) == notdef_bytes:
            if ch not in missing:
                missing.append(ch)
    return missing


def _find_unbalanced_brackets(text: str) -> List[str]:
    issues: List[str] = []
    for left, right in BRACKET_PAIRS:
        if text.count(left) != text.count(right):
            issues.append(f"{left}{right}")
    return issues




def _is_morning_avatar_job(job: Dict[str, Any]) -> bool:
    vid = str(job.get("video_name") or "").lower()
    meta = str(job.get("meta_name") or "").lower()
    title = str(job.get("youtube_title") or "")
    tags = [str(t) for t in (job.get("youtube_tags") or [])]
    return (
        "morning-avatar" in vid
        or "morning_avatar" in vid
        or "morning-avatar" in meta
        or "morning_avatar" in meta
        or "朝刊" in title
        or "朝刊" in tags
    )


def _credit_lines(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)] if str(value or "").strip() else []


def extract_text_fields(job: Dict[str, Any],
                        speakers: Optional[Dict[str, Any]] = None) -> List[Tuple[str, str, str]]:
    """Every string that reaches the screen, the narration, or the upload
    metadata, as (field, text, kind). kind="screen" fields are drawn with
    the Japanese font (glyph-checked); kind="meta" fields (description,
    tags, TTS text, credits) are scanned for forbidden words / email /
    escapes but not glyph-checked. Field list mirrors
    check_heading_gate.extract_text_fields."""
    fields: List[Tuple[str, str, str]] = []

    def add(field: str, value: Any, kind: str = "screen"):
        if value is not None and str(value).strip():
            fields.append((field, str(value), kind))

    add("youtube_title", job.get("youtube_title"))
    add("youtube_description", job.get("youtube_description"), "meta")
    add("title", job.get("title"))
    add("date", job.get("date"))
    for i, t in enumerate(job.get("youtube_tags") or []):
        add(f"youtube_tags[{i}]", t, "meta")
    avan = job.get("avan") or {}
    for key in ("title", "subtitle", "tag", "date"):
        add(f"avan.{key}", avan.get(key))
    # opening_text is narration only (never drawn): scan words, no glyph check
    add("avan.opening_text", avan.get("opening_text"), "meta")
    for i, t in enumerate(avan.get("topics") or []):
        add(f"avan.topics[{i}]", t)
    if speakers is None:
        speakers = (job.get("tts") or {}).get("speakers") or job.get("speakers") or {}
    for skey, scfg in speakers.items():
        if isinstance(scfg, dict):
            add(f"speakers.{skey}.name", scfg.get("name"))
    for i, c in enumerate(_credit_lines((job.get("bgm") or {}).get("credits"))):
        add(f"bgm.credits[{i}]", c, "meta")
    for i, c in enumerate(_credit_lines((job.get("tts") or {}).get("credits"))):
        add(f"tts.credits[{i}]", c, "meta")
    for i, s in enumerate(job.get("slides") or []):
        if not isinstance(s, dict):
            continue
        for key in ("tag", "badge", "title", "source", "conclusion_band"):
            add(f"slides[{i}].{key}", s.get(key))
        callout = s.get("callout")
        if isinstance(callout, dict):
            add(f"slides[{i}].callout.text", callout.get("text"))
        else:
            add(f"slides[{i}].callout", callout)
        for j, b in enumerate(s.get("bullets") or []):
            add(f"slides[{i}].bullets[{j}]", b)
        for j, sec in enumerate(s.get("sections") or []):
            if not isinstance(sec, dict):
                continue
            add(f"slides[{i}].sections[{j}].title", sec.get("title"))
            for k, b in enumerate(sec.get("bullets") or []):
                add(f"slides[{i}].sections[{j}].bullets[{k}]", b)
        wt = s.get("weather_table")
        if isinstance(wt, dict):
            for key in ("columns", "sub_headers", "memo_bullets"):
                for j, v in enumerate(wt.get(key) or []):
                    add(f"slides[{i}].weather_table.{key}[{j}]", v)
            add(f"slides[{i}].weather_table.memo_title", wt.get("memo_title"))
            for j, item in enumerate(wt.get("legend") or []):
                if isinstance(item, dict):
                    add(f"slides[{i}].weather_table.legend[{j}].label",
                        item.get("label"))
            for j, row in enumerate(wt.get("rows") or []):
                if not isinstance(row, dict):
                    continue
                add(f"slides[{i}].weather_table.rows[{j}].region",
                    row.get("region"))
                for k, cell in enumerate(row.get("cells") or []):
                    if isinstance(cell, dict):
                        # weather is vector-drawn as an icon, not font text
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}].weather",
                            cell.get("weather"), "meta")
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}].temp",
                            cell.get("temp"))
                    else:
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}]", cell, "meta")
        for j, d in enumerate(s.get("dialogue") or []):
            if isinstance(d, dict):
                sub = d.get("subtitle") if d.get("subtitle") is not None else d.get("text")
                add(f"slides[{i}].dialogue[{j}].subtitle", sub)
                add(f"slides[{i}].dialogue[{j}].text", d.get("text"), "meta")
    return fields


def run_text_qa_gate(
    job: Dict[str, Any],
    job_label: str = "job.json",
    job_dir: Optional[Path] = None,
    kit_config_path: Optional[str] = None,
    speakers_config_path: Optional[str] = None,
) -> None:
    """
    Mandatory text & typography QA gate.
    Runs before TTS synthesis and before video rendering; raises RuntimeError on any failure.
    Includes morning-edition checks (light theme, 4-period weather table + temps, sources)
    and config-driven forbidden string/place checks.
    """
    errors: List[str] = []
    font = resolve_jp_font(34)
    is_morning = _is_morning_avatar_job(job)
    kit_cfg = load_kit_config(kit_config_path)
    forbidden_places = [str(x) for x in (kit_cfg.get("forbidden_places") or []) if str(x)]
    forbidden_strings = [str(x) for x in (kit_cfg.get("forbidden_strings") or []) if str(x)]
    forbidden_strings += [str(x) for x in (kit_cfg.get("forbidden_headings") or []) if str(x)]
    forbidden_patterns: List[re.Pattern] = list(FORBIDDEN_META_PATTERNS)
    for _pat in kit_cfg.get("forbidden_patterns") or []:
        try:
            forbidden_patterns.append(re.compile(str(_pat)))
        except re.error as e:
            errors.append(f"config.forbidden_patterns: invalid regex {_pat!r}: {e}")
    # Effective speakers include config/speakers.json overrides: the name
    # drawn on screen (and banned in 【name】 form) is the merged one.
    effective_speakers = load_effective_speakers(
        job, speakers_config_path=speakers_config_path)
    for _scfg in effective_speakers.values():
        if isinstance(_scfg, dict) and _scfg.get("name"):
            forbidden_strings.append(f"【{_scfg['name']}】")

    viewer_fields = extract_text_fields(job, speakers=effective_speakers)
    avan = job.get("avan") or {}

    slides = job.get("slides") or []
    if not slides:
        errors.append("slides is empty")

    for s_idx, sl in enumerate(slides):
        s_num = s_idx + 1
        s_tag = str(sl.get("tag") or "").strip()
        s_title = str(sl.get("title") or "").strip()
        if not s_tag:
            errors.append(f"Slide {s_num}: tag is empty")
        else:
            if len(s_tag) > 32:
                errors.append(f"Slide {s_num}: tag too long ({len(s_tag)} chars > 32, risk of clipping): {s_tag}")
            unbal = _find_unbalanced_brackets(s_tag)
            if unbal:
                errors.append(f"Slide {s_num}: unbalanced brackets {unbal} in tag: {s_tag}")

        if not s_title:
            errors.append(f"Slide {s_num}: title is empty")
        else:
            unbal = _find_unbalanced_brackets(s_title)
            if unbal:
                errors.append(f"Slide {s_num}: unbalanced brackets {unbal} in title: {s_title}")

        # Source citation is required on every slide (morning or not).
        # Slides that legitimately need no source (title/closing/weather
        # summary etc.) opt out explicitly with "require_source": false.
        if sl.get("require_source", True) is not False and not str(sl.get("source") or "").strip():
            errors.append(
                f"Slide {s_num}: missing source citation ('source'); "
                "set \"require_source\": false if this slide needs no source"
            )

        for d_idx, d in enumerate(sl.get("dialogue") or []):
            sub = str(d.get("subtitle") if d.get("subtitle") is not None else d.get("text") or "").strip()
            txt = str(d.get("text") or "").strip()
            if not sub:
                errors.append(f"Slide {s_num} line {d_idx+1}: subtitle is empty")
                continue

            # Explicit newline followed by NO_LINE_START punctuation
            sub_lines = sub.split("\n")
            for l_idx in range(1, len(sub_lines)):
                ln = sub_lines[l_idx].lstrip()
                if ln and ln[0] in NO_LINE_START:
                    errors.append(
                        f"Slide {s_num} line {d_idx+1}: explicit newline starts with kinsoku char '{ln[0]}'"
                    )

            if txt:
                for bad_ch in REPLACEMENT_OR_TOFU_CHARS:
                    if bad_ch in txt:
                        errors.append(f"Slide {s_num} line {d_idx+1}: forbidden glyph {bad_ch!r} in text")

    if is_morning:
        # 1) Light-grid format enforcement (no navy/dark background)
        if str(job.get("theme") or "").strip().lower() != "light":
            errors.append("Morning-avatar: job.theme must be 'light' (light-grid format)")

        # 2) Weather slide (slides[0]) must use 4-period table with temperatures
        if slides:
            s0 = slides[0]
            wt0 = s0.get("weather_table")
            if not isinstance(wt0, dict):
                errors.append("Morning-avatar Slide 1: weather_table is required (4-period table with temps)")
            else:
                cols = [str(c) for c in (wt0.get("columns") or [])]
                for req_col in ("午前", "正午", "午後", "夜"):
                    if not any(req_col in c for c in cols):
                        errors.append(f"Morning-avatar Slide 1: weather_table.columns missing '{req_col}'")
                rows0 = wt0.get("rows") or []
                if not rows0:
                    errors.append("Morning-avatar Slide 1: weather_table.rows is empty")
                else:
                    for r_i, row in enumerate(rows0):
                        cells = (row or {}).get("cells") or []
                        if len(cells) < 4:
                            errors.append(f"Morning-avatar Slide 1 row {r_i+1}: expected 4 cells (午前/正午/午後/夜)")
                        for c_i, cell in enumerate(cells[:4]):
                            if not isinstance(cell, dict) or not str(cell.get("temp") or "").strip():
                                errors.append(f"Morning-avatar Slide 1 row {r_i+1} col {c_i+1}: missing temperature (temp)")

        # 4) Verify rendered slide PNG backgrounds, top safe margin, and bottom clear area
        if job_dir is None:
            print("[QA-NOTE] job_dir not given; slide PNG visual checks skipped.",
                  file=sys.stderr)
        else:
            for s_idx, sl in enumerate(slides):
                rel = sl.get("image_path") or f"slides/slide_{s_idx + 1:02d}.png"
                img_p = (job_dir / rel)
                if not img_p.exists():
                    print(f"[QA-NOTE] Slide {s_idx + 1} PNG not found ({rel}); "
                          "visual margin/background checks skipped for this slide. "
                          "Generate slides first, then re-run text-qa.",
                          file=sys.stderr)
                if img_p.exists():
                    try:
                        with Image.open(img_p) as im_chk:
                            rgb_chk = im_chk.convert("RGB")
                            cw, ch = rgb_chk.size
                            arr_full = np.asarray(rgb_chk, dtype=np.float32)
                            luma_full = 0.299 * arr_full[:, :, 0] + 0.587 * arr_full[:, :, 1] + 0.114 * arr_full[:, :, 2]

                            # (a) Bottom open area must be bright light-grid (not navy/dark)
                            bot_crop = luma_full[int(ch * 0.82):int(ch * 0.95), int(cw * 0.10):int(cw * 0.90)]
                            mean_luma = float(np.mean(bot_crop))
                            if mean_luma < 200.0:
                                errors.append(
                                    f"Morning-avatar Slide {s_idx+1} ({rel}): dark/navy background detected "
                                    f"(bottom luma={mean_luma:.1f} < 200); regenerate the slide image"
                                )

                            # (b) Top safe margin (y=16..88px): tag/title must not intrude into top status-bar area
                            if ch >= 1000:
                                top_band = luma_full[16:88, int(cw * 0.05):int(cw * 0.95)]
                                dark_ratio_top = float(np.mean(top_band < 190.0))
                                if dark_ratio_top > 0.02:
                                    errors.append(
                                        f"Morning-avatar Slide {s_idx+1} ({rel}): top safe margin (y=16..88) violated "
                                        f"(dark_ratio={dark_ratio_top:.3f} > 0.02); keep content below y=95"
                                    )

                            # (c) Subtitle zone (y=792..820px) must stay clear of slide cards
                            if ch >= 1000:
                                sub_band = luma_full[792:820, int(cw * 0.05):int(cw * 0.95)]
                                dark_ratio_sub = float(np.mean(sub_band < 200.0))
                                if dark_ratio_sub > 0.02:
                                    errors.append(
                                        f"Morning-avatar Slide {s_idx+1} ({rel}): slide content intrudes into subtitle zone "
                                        f"(y=792..820 dark_ratio={dark_ratio_sub:.3f} > 0.02)"
                                    )
                    except Exception as e:
                        errors.append(f"Morning-avatar Slide {s_idx+1} ({rel}): failed background check: {e}")

        # 5) Verify OP avan and main slide chibi position consistency + opening voice hook
        if abs(float(getattr(mfx, "MORNING_CHIBI_BOTTOM_RATIO", 0.0)) - 0.916) > 0.005:
            errors.append(
                f"Morning-avatar: mfx.MORNING_CHIBI_BOTTOM_RATIO mismatch "
                f"({getattr(mfx, 'MORNING_CHIBI_BOTTOM_RATIO', None)} != 0.916)"
            )
        if avan.get("enabled", True) and not str(avan.get("opening_text") or "").strip():
            errors.append(
                "Morning-avatar: avan.opening_text is required to prevent silent-start swipe-away "
                "(opening greeting on OP avan)"
            )

    for field_name, val, kind in viewer_fields:
        for place in forbidden_places:
            if place in val:
                errors.append(f"{field_name}: forbidden place {place!r} in text")
        if EMAIL_RE.search(val):
            errors.append(f"{field_name}: email address in text: {val[:60]}")
        if "\\" in val:
            errors.append(f"{field_name}: unescaped backslash in text: {val[:60]}")
        for ch in val:
            if ord(ch) < 32 and ch not in ("\n", "\r", "\t"):
                errors.append(f"{field_name}: control char 0x{ord(ch):02x} in text")
                break
        for forb in forbidden_strings:
            if forb in val:
                errors.append(f"{field_name}: forbidden string {forb!r}")
        for pat in forbidden_patterns:
            if pat.search(val):
                errors.append(f"{field_name}: forbidden pattern {pat.pattern!r}")
        if kind == "screen":
            missing = _find_missing_glyphs(val, font)
            if missing:
                errors.append(f"{field_name}: missing/tofu font glyphs {missing} in: {val[:50]}")

    if errors:
        detail = "\n  - ".join(errors[:25])
        more = f"\n  ... and {len(errors) - 25} more" if len(errors) > 25 else ""
        raise RuntimeError(f"[QA-GATE FAILED] Text/Typography QA failed on {job_label} ({len(errors)} error(s)):\n  - {detail}{more}")
    print(f"[QA-GATE PASSED] Text/Typography verified clean ({len(viewer_fields)} fields, {len(slides)} slides).")


def load_avatar_set(
    avatar_dir: Path,
    target_h: int,
    bust_crop_ratio: float = 1.0,
    flip_x: bool = False,
) -> Tuple[Dict[str, Image.Image], Dict[str, Image.Image]]:
    mapping = {
        "oc": "open_closed.png",
        "oo": "open_open.png",
        "cc": "closed_closed.png",
        "co": "closed_open.png",
    }
    bright: Dict[str, Image.Image] = {}
    dimmed: Dict[str, Image.Image] = {}
    for key, fname in mapping.items():
        p = avatar_dir / fname
        if not p.exists():
            raise FileNotFoundError(f"Missing avatar sprite: {p}")
        im = Image.open(p).convert("RGBA")
        if 0.2 <= bust_crop_ratio < 1.0:
            im = im.crop((0, 0, im.width, int(im.height * bust_crop_ratio)))
        if flip_x:
            im = im.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        scale = target_h / im.height
        im = im.resize((int(im.width * scale), target_h), Image.Resampling.LANCZOS)
        bright[key] = im

        rgb = ImageEnhance.Brightness(im.convert("RGB")).enhance(0.70).convert("RGBA")
        rgb.putalpha(im.getchannel("A"))
        dimmed[key] = rgb
    return bright, dimmed


# ---------------------------------------------------------------------------
# 15-second windowed volumedetect gate
# ---------------------------------------------------------------------------
def run_volume_qa_gate(mp4_path: Path, duration_sec: float, window_sec: int = 15) -> None:
    print(f"[QA-GATE] Running {window_sec}s windowed volumedetect on {mp4_path.name} ({duration_sec:.1f}s)...")
    t = 0.0
    failures = []
    while t < duration_sec:
        rem = duration_sec - t
        if t > 0.0 and rem < 2.0:
            break
        seg_dur = min(float(window_sec), rem)
        # If remaining tail after this window is < 2.0s, include it in this window
        if 0.0 < (rem - seg_dur) < 2.0:
            seg_dur = rem
        cmd = [
            "ffmpeg", "-ss", f"{t:.2f}", "-t", f"{seg_dur:.2f}",
            "-i", str(mp4_path), "-af", "volumedetect", "-f", "null", "-",
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        m_mean = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", res.stderr)
        m_max = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", res.stderr)
        mean_db = float(m_mean.group(1)) if m_mean else -99.0
        max_db = float(m_max.group(1)) if m_max else 0.0
        print(f"  [{t:5.1f}s - {t+seg_dur:5.1f}s] mean={mean_db:6.1f} dB, max={max_db:6.1f} dB")
        if mean_db < -35.0 or max_db >= -0.5:
            failures.append((round(t, 2), round(t + seg_dur, 2), mean_db, max_db))
        t += seg_dur
    if failures:
        raise RuntimeError(f"[QA-GATE FAILED] volume gate failed on windows: {failures}")
    print("[QA-GATE PASSED] All audio slices verified clean.")


# ---------------------------------------------------------------------------
# Metadata helpers (upload sidecar .meta.json)
# ---------------------------------------------------------------------------
def fmt_ts(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 60}:{s % 60:02d}"


def emit_updated_metadata(
    job: Dict[str, Any],
    out_mp4: Path,
    job_dir: Path,
    slide_starts: Dict[int, float],
) -> Path:
    slides = job.get("slides", [])
    chapters = "\n".join(
        f"{fmt_ts(slide_starts.get(i, 0.0))} {sc.get('title', f'Slide {i+1}')}"
        for i, sc in enumerate(slides)
    )
    yt_title = str(job.get("youtube_title", "")).strip()
    yt_desc_body = str(job.get("youtube_description", "")).strip()
    yt_tags = [str(t).strip() for t in job.get("youtube_tags", []) if str(t).strip()]
    yt_privacy = str(job.get("youtube_privacy_status", "unlisted")).strip() or "unlisted"
    yt_category = str(job.get("youtube_category_id", "28")).strip() or "28"
    yt_kids = bool(job.get("youtube_made_for_kids", False))
    credits = _credit_lines((job.get("bgm") or {}).get("credits"))
    tts_credits = _credit_lines((job.get("tts") or {}).get("credits"))

    desc_parts = []
    if yt_desc_body:
        desc_parts.append(yt_desc_body)
    elif yt_title:
        desc_parts.append(yt_title)
    if chapters:
        desc_parts.append(f"■ チャプター\n{chapters}")
    if tts_credits:
        desc_parts.append("■ 使用音声（クレジット表記）\n" + "\n".join(f"・{c}" for c in tts_credits))
    if credits:
        desc_parts.append("■ 使用BGM（クレジット表記）\n" + "\n".join(f"・{c}" for c in credits))

    sidecar_meta = {
        "title": yt_title or out_mp4.stem,
        "description": "\n\n".join(desc_parts),
        "tags": yt_tags,
        "privacy_status": yt_privacy,
        "category_id": yt_category,
        "made_for_kids": yt_kids,
    }
    thumb_path = _find_thumbnail_path(job, out_mp4.parent, out_mp4)
    if thumb_path is not None:
        sidecar_meta["thumbnail"] = thumb_path.name
    sidecar_out = out_mp4.with_suffix(".meta.json")
    sidecar_out.write_text(json.dumps(sidecar_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[META] Updated upload sidecar with exact chapters: {sidecar_out}")

    meta_name = job.get("meta_name")
    if meta_name:
        meta_md_out = out_mp4.parent / meta_name
        credits_md = ""
        if tts_credits:
            credits_md += "\n## 使用音声（クレジット表記）\n" + "\n".join(f"- {c}" for c in tts_credits) + "\n"
        if credits:
            credits_md += "\n## 使用BGM（クレジット表記）\n" + "\n".join(f"- {c}" for c in credits) + "\n"
        desc_md = f"\n## 概要欄\n```text\n{yt_desc_body}\n```\n" if yt_desc_body else ""
        tags_md = f"\n## タグ\n`{', '.join(yt_tags)}`\n" if yt_tags else ""
        meta_md_out.write_text(
            f"# YouTube 投稿用メタデータ\n\n## タイトル\n`{yt_title}`\n\n"
            f"## チャプター\n```text\n{chapters}\n```\n{credits_md}{desc_md}{tags_md}",
            encoding="utf-8",
        )
        print(f"[META] Updated markdown metadata: {meta_md_out}")

    return sidecar_out


def _find_thumbnail_path(
    job: Dict[str, Any],
    job_dir: Path,
    out_mp4: Path,
) -> Optional[Path]:
    """Locate a matching thumbnail image in job_dir via job.json or standard naming."""
    thumb_name = job.get("thumbnail", {}).get("output_name")
    if thumb_name:
        tp = job_dir / thumb_name
        if tp.exists():
            return tp

    stem = out_mp4.stem
    candidates = [job_dir / f"{stem}{ext}" for ext in (".jpg", ".jpeg", ".png", ".webp")]
    if stem.startswith("video_"):
        short_stem = stem[len("video_"):]
        candidates.extend(job_dir / f"thumb_{short_stem}{ext}" for ext in (".jpg", ".jpeg", ".png", ".webp"))
    for c in candidates:
        if c.exists():
            return c

    globbed = sorted(
        p for p in job_dir.glob("thumb_*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
    )
    return globbed[0] if len(globbed) == 1 else None


def stage_outputs_to_upload_dir(
    out_mp4: Path,
    sidecar_meta: Path,
    job: Dict[str, Any],
    job_dir: Path,
    stage_dir: Path,
) -> None:
    """Copy MP4, <video_stem>.meta.json, and thumbnail JPG into upload/<PJ>/ (preserving originals)."""
    stage_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(out_mp4, stage_dir / out_mp4.name)
    shutil.copy2(sidecar_meta, stage_dir / sidecar_meta.name)
    copied = [out_mp4.name, sidecar_meta.name]

    tp = _find_thumbnail_path(job, job_dir, out_mp4)
    if tp is not None and tp.exists():
        shutil.copy2(tp, stage_dir / tp.name)
        copied.append(tp.name)
    print(f"[STAGE] Copied to {stage_dir}: {', '.join(copied)}")


# ---------------------------------------------------------------------------
# Optional faster-whisper ASR verification
# ---------------------------------------------------------------------------
def normalize_jp(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[、。,.・\s「」『』()（）\-ー—!?！？:：]", "", s)
    return s.lower()


def load_audio_16k(path: Path) -> np.ndarray:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    return np.frombuffer(res.stdout, dtype=np.float32)


def run_optional_whisper_check(manifest_lines: List[Dict[str, Any]], work_dir: Path, model_size: str) -> None:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("[ASR] faster-whisper is not installed in this Python environment. Skipping ASR check.")
        print("      Install with `pip install faster-whisper` if you want automated transcript diffs.")
        return

    print(f"[ASR] Loading faster-whisper ({model_size}, cpu, int8)...")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    report = []
    has_diff = False
    for item in manifest_lines:
        segs, _ = model.transcribe(load_audio_16k(Path(item["wav_path"])), language="ja", beam_size=5)
        asr = "".join(s.text for s in segs).strip()
        n_orig = normalize_jp(item["text"])
        n_asr = normalize_jp(asr)
        sm = difflib.SequenceMatcher(None, n_orig, n_asr)
        diffs = [
            {"op": tag, "orig": n_orig[i1:i2], "asr": n_asr[j1:j2]}
            for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"
        ]
        if diffs:
            has_diff = True
        status = "MATCH" if not diffs else "DIFF"
        print(f"  [Line {item['index']:03d} ({item['speaker']}) {item['duration_sec']:.2f}s] {status}")
        print(f"    TTS : {item['text']}")
        print(f"    ASR : {asr}")
        if diffs:
            print(f"    DIFF: {diffs}")
        report.append({**item, "asr": asr, "similarity": round(sm.ratio(), 4), "diffs": diffs})

    rep_path = work_dir / "asr_check_report.json"
    rep_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ASR] Saved report: {rep_path} (diffs_found={has_diff})")


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------
def cmd_list_speakers(args: argparse.Namespace) -> None:
    base = args.base_url.rstrip("/")
    try:
        speakers = http_json(f"{base}/speakers")
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"AivisSpeech Engine ({base}) に接続できません: {e}\n"
            "AivisSpeech アプリを起動してから再実行してください。"
        ) from e
    for spk in speakers:
        print(f"\n[{spk['name']}]")
        for st in spk.get("styles", []):
            print(f"  style_id={st['id']:<12}  style={st['name']}")


def resolve_work_dir(args: argparse.Namespace, job_path: Path) -> Path:
    """--work-dir, or <job_dir>/work_out so dated job folders never share
    one WAV cache (yesterday's audio must not leak into today's video)."""
    if getattr(args, "work_dir", None):
        return Path(args.work_dir).resolve()
    return (job_path.parent / "work_out").resolve()


def tts_cache_key(text: str, spk: Dict[str, Any]) -> str:
    """Hash of everything that changes the synthesized audio for a line."""
    payload = {
        "text": text,
        "style_id": int(spk["style_id"]),
        "speed_scale": float(spk.get("speed_scale", 1.0)),
        "intonation_scale": float(spk.get("intonation_scale", 1.0)),
        "pitch_scale": float(spk.get("pitch_scale", 0.0)),
        "volume_scale": float(spk.get("volume_scale", 1.0)),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _cache_key_path(norm_wav: Path) -> Path:
    return norm_wav.with_suffix(".cachekey")


def _cached_wav_is_current(norm_wav: Path, cache_key: str) -> bool:
    key_path = _cache_key_path(norm_wav)
    return (norm_wav.exists() and key_path.is_file()
            and key_path.read_text(encoding="utf-8").strip() == cache_key)


def _synthesize_to(norm_wav: Path, raw_wav: Path, base_url: str,
                   text: str, spk: Dict[str, Any], cache_key: str) -> None:
    wav_bytes = synthesize_line_wav(
        base_url=base_url, text=text, style_id=int(spk["style_id"]),
        speed_scale=float(spk.get("speed_scale", 1.0)),
        intonation_scale=float(spk.get("intonation_scale", 1.0)),
        pitch_scale=float(spk.get("pitch_scale", 0.0)),
        volume_scale=float(spk.get("volume_scale", 1.0)),
    )
    raw_wav.write_bytes(wav_bytes)
    normalize_wav_file(raw_wav, norm_wav)
    _cache_key_path(norm_wav).write_text(cache_key + "\n", encoding="utf-8")


def cmd_tts_check(args: argparse.Namespace) -> None:
    job_path = Path(args.job).resolve()
    job = json.loads(job_path.read_text(encoding="utf-8"))
    run_text_qa_gate(job, job_label=str(job_path.name), job_dir=job_path.parent, kit_config_path=getattr(args, "kit_config", None), speakers_config_path=getattr(args, "speakers_config", None))
    work_dir = resolve_work_dir(args, job_path)
    audio_dir = work_dir / "audio_lines"
    audio_dir.mkdir(parents=True, exist_ok=True)

    tts_cfg = job.get("tts") or {}
    base_url = args.base_url or tts_cfg.get("base_url", "http://127.0.0.1:10101")
    speakers_cfg = load_effective_speakers(
        job,
        speakers_config_path=args.speakers_config,
        cli_style_overrides=args.speaker_style,
    )

    print("[TTS-CHECK] Effective speaker style_ids:")
    for skey, scfg in speakers_cfg.items():
        print(f"  - {skey} ({scfg.get('name', skey)}): style_id={scfg['style_id']}, speed={scfg.get('speed_scale', 1.0)}")

    manifest_lines = []
    idx = 0
    for s_idx, slide in enumerate(job["slides"]):
        for d in slide.get("dialogue", []):
            spk_key = d["speaker"]
            spk = speakers_cfg[spk_key]
            text = d["text"]
            subtitle = d.get("subtitle", text)

            raw_wav = audio_dir / f"line_{idx:03d}_raw.wav"
            norm_wav = audio_dir / f"line_{idx:03d}.wav"

            cache_key = tts_cache_key(text, spk)
            if args.force or not _cached_wav_is_current(norm_wav, cache_key):
                _synthesize_to(norm_wav, raw_wav, base_url, text, spk, cache_key)
                print(f"[TTS] Synthesized line {idx:03d} ({spk_key}, style={spk['style_id']}): {text[:36]}...")
            else:
                print(f"[TTS] Reusing cached line {idx:03d} ({spk_key}): {norm_wav.name}")

            samples = read_stereo_float32(norm_wav)
            dur = len(samples) / SAMPLE_RATE
            manifest_lines.append({
                "index": idx,
                "slide_index": s_idx,
                "speaker": spk_key,
                "style_id": int(spk["style_id"]),
                "text": text,
                "subtitle": subtitle,
                "focus_image_path": d.get("focus_image_path"),
                "wav_path": str(norm_wav),
                "cache_key": cache_key,
                "duration_sec": round(dur, 4),
            })
            idx += 1

    manifest_path = work_dir / "audio_manifest.json"
    manifest_path.write_text(json.dumps(manifest_lines, ensure_ascii=False, indent=2), encoding="utf-8")

    # Optional OP avan opening hook line (opening greeting to prevent silent swipe-away)
    avan_cfg = dict(job.get("avan", {}))
    op_text = str(avan_cfg.get("opening_text") or "").strip()
    op_dur = 0.0
    if op_text:
        op_spk_key = str(avan_cfg.get("opening_speaker") or "char2")
        if op_spk_key not in speakers_cfg:
            op_spk_key = next(iter(speakers_cfg.keys()))
        op_spk = speakers_cfg[op_spk_key]
        op_raw = audio_dir / "avan_opening_raw.wav"
        op_norm = audio_dir / "avan_opening.wav"
        op_cache_key = tts_cache_key(op_text, op_spk)
        if args.force or not _cached_wav_is_current(op_norm, op_cache_key):
            _synthesize_to(op_norm, op_raw, base_url, op_text, op_spk, op_cache_key)
            print(f"[TTS] Synthesized OP opening ({op_spk_key}, style={op_spk['style_id']}): {op_text[:36]}...")
        else:
            print(f"[TTS] Reusing cached OP opening ({op_spk_key}): {op_norm.name}")
        op_dur = len(read_stereo_float32(op_norm)) / SAMPLE_RATE

    total_speech = sum(x["duration_sec"] for x in manifest_lines) + op_dur
    print(f"\n[TTS-CHECK] Wrote {len(manifest_lines)} lines ({total_speech:.1f}s speech incl. opening) to {manifest_path}")
    print(f"[TTS-CHECK] Audio folder: {audio_dir}")

    if args.whisper:
        run_optional_whisper_check(manifest_lines, work_dir, model_size=args.whisper_model)

    print("[TTS-CHECK] Next: Review WAVs in audio_lines/ (no misreadings), then run `render`.")


def _check_render_freshness(job: Dict[str, Any], manifest: Any,
                            speakers_cfg: Dict[str, Dict[str, Any]],
                            work_dir: Path, avan_enabled: bool) -> None:
    """Refuse to render anything tts-check did not produce for the
    current job + speaker config (fail closed).

    Every manifest line must still match the current dialogue (slide,
    speaker, text, subtitle, focus image) and its cache_key must equal
    the key recomputed from the current effective speaker settings
    (style_id / speed / intonation / pitch / volume), with the WAV's
    .cachekey sidecar agreeing. The OP opening WAV is checked the
    same way against avan.opening_text. Any mismatch, missing key or
    missing WAV stops the render and asks for a tts-check re-run, so
    an edit made after tts-check can never silently bake stale audio
    or subtitles into the MP4.
    """
    def stale(what: str) -> RuntimeError:
        return RuntimeError(
            f"audio_manifest.json is stale: {what} changed since "
            "tts-check. Re-run `tts-check` before `render`.")

    if not isinstance(manifest, list) or not all(
            isinstance(m, dict) for m in manifest):
        raise stale("audio_manifest.json format")
    job_lines = [(s_idx, d) for s_idx, s in enumerate(job.get("slides") or [])
                 for d in s.get("dialogue") or []]
    if len(job_lines) != len(manifest):
        raise stale("dialogue line count")
    for (s_idx, d), m in zip(job_lines, manifest):
        if (m.get("slide_index") != s_idx
                or m.get("speaker") != d.get("speaker")
                or m.get("text") != d.get("text")):
            raise stale("dialogue text or speaker")
        if m.get("subtitle") != d.get("subtitle", d.get("text")):
            raise stale("dialogue subtitle")
        if m.get("focus_image_path") != d.get("focus_image_path"):
            raise stale("dialogue focus_image_path")
        spk = speakers_cfg.get(d.get("speaker"))
        if spk is None:
            raise stale(f"speaker {d.get('speaker')!r} (not in config)")
        expected = tts_cache_key(d["text"], spk)
        if m.get("cache_key") != expected:
            raise stale("speaker settings (style_id/speed/etc.)")
        wav_path = Path(str(m.get("wav_path") or ""))
        if not _cached_wav_is_current(wav_path, expected):
            raise stale(f"line WAV {wav_path.name or '(missing path)'}")

    avan_cfg = job.get("avan") or {}
    op_text = str(avan_cfg.get("opening_text") or "").strip()
    if avan_enabled and op_text:
        op_spk_key = str(avan_cfg.get("opening_speaker") or "char2")
        if op_spk_key not in speakers_cfg:
            op_spk_key = next(iter(speakers_cfg.keys()))
        op_wav_path = work_dir / "audio_lines" / "avan_opening.wav"
        if not _cached_wav_is_current(
                op_wav_path, tts_cache_key(op_text, speakers_cfg[op_spk_key])):
            raise stale("avan.opening_text or its speaker settings")


def cmd_render(args: argparse.Namespace) -> None:
    job_path = Path(args.job).resolve()
    job_dir = job_path.parent
    job = json.loads(job_path.read_text(encoding="utf-8"))
    run_text_qa_gate(job, job_label=str(job_path.name), job_dir=job_path.parent, kit_config_path=getattr(args, "kit_config", None), speakers_config_path=getattr(args, "speakers_config", None))
    work_dir = resolve_work_dir(args, job_path)
    manifest_path = work_dir / "audio_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError("audio_manifest.json not found. Run `tts-check` first.")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tts_cfg = job.get("tts") or {}
    speakers_cfg = load_effective_speakers(
        job,
        speakers_config_path=args.speakers_config,
        cli_style_overrides=args.speaker_style,
    )
    avan_cfg = dict(job.get("avan", {}))
    avan_enabled = bool(avan_cfg.get("enabled", True)) and not getattr(args, "no_avan", False)
    # Refuse stale audio/subtitles: everything tts-check baked into the
    # manifest and WAVs must still match the current job + speakers.
    _check_render_freshness(job, manifest, speakers_cfg, work_dir, avan_enabled)
    # Pause lengths are code defaults, overridable per job via tts config.
    pause_turn = float(tts_cfg.get("pause_turn_sec", 0.30))
    pause_slide = float(tts_cfg.get("pause_slide_sec", 0.30))
    fps = int(args.fps)

    avan_dur = float(avan_cfg.get("duration_sec", 2.6)) if avan_enabled else 0.0
    intro_tr_dur = 0.50 if avan_enabled else 0.0

    # Check optional OP avan opening voice (opening greeting at t=0.12s)
    op_wav_path = work_dir / "audio_lines" / "avan_opening.wav"
    op_wav: Optional[np.ndarray] = None
    op_offset = 0.12
    op_spk_key = str(avan_cfg.get("opening_speaker") or "char2")
    op_mouth_open: List[bool] = []
    if avan_enabled and str(avan_cfg.get("opening_text") or "").strip() and op_wav_path.exists():
        op_wav = read_stereo_float32(op_wav_path)
        op_dur = len(op_wav) / SAMPLE_RATE
        avan_dur = max(avan_dur, op_offset + op_dur + 0.25)
        op_mono = op_wav.mean(axis=1)
        op_n_frames = max(1, int(np.ceil(op_dur * fps)))
        op_rms = [
            float(np.sqrt(np.mean(op_mono[int(f * SAMPLE_RATE / fps):int((f + 1) * SAMPLE_RATE / fps)] ** 2)))
            if int((f + 1) * SAMPLE_RATE / fps) > int(f * SAMPLE_RATE / fps) else 0.0
            for f in range(op_n_frames)
        ]
        op_max = max(op_rms) if op_rms else 1.0
        op_mouth_open = [r > op_max * 0.14 for r in op_rms]

    tr_cfg = dict(job.get("transition", {}))
    tr_enabled = bool(tr_cfg.get("enabled", True)) and not getattr(args, "no_transitions", False)
    raw_styles = tr_cfg.get("styles") or ([tr_cfg["style"]] if tr_cfg.get("style") else ["diagonal_wipe"])
    tr_styles: List[str] = [str(s) for s in raw_styles]
    tr_dur = min(0.55, max(0.30, pause_slide))

    lead_silence = (avan_dur + intro_tr_dur + 0.15) if avan_enabled else 0.25

    # 1) Assemble full 44.1kHz stereo narration track in numpy
    lead_buf = np.zeros((int(round(lead_silence * SAMPLE_RATE)), 2), dtype=np.float32)
    if op_wav is not None:
        op_start_sample = int(round(op_offset * SAMPLE_RATE))
        op_end_sample = min(len(lead_buf), op_start_sample + len(op_wav))
        if op_end_sample > op_start_sample:
            lead_buf[op_start_sample:op_end_sample] += op_wav[:op_end_sample - op_start_sample]
    chunks: List[np.ndarray] = [lead_buf]
    t_cursor = lead_silence
    timeline = []
    slide_starts: Dict[int, float] = {}
    transitions_schedule: List[Dict[str, Any]] = []
    prev_slide_idx: Optional[int] = None

    for i, item in enumerate(manifest):
        s_idx = int(item["slide_index"])
        if s_idx not in slide_starts:
            slide_starts[s_idx] = 0.0 if i == 0 else t_cursor
            if prev_slide_idx is not None and s_idx != prev_slide_idx and tr_enabled:
                tr_end = t_cursor
                tr_start = max(lead_silence, tr_end - tr_dur)
                tr_style = tr_styles[(len(transitions_schedule)) % len(tr_styles)]
                transitions_schedule.append({
                    "from": prev_slide_idx,
                    "to": s_idx,
                    "start": tr_start,
                    "end": tr_end,
                    "style": tr_style,
                })
        prev_slide_idx = s_idx

        wav = read_stereo_float32(Path(item["wav_path"]))
        dur = len(wav) / SAMPLE_RATE

        # Per-frame lip-sync RMS envelope
        mono = wav.mean(axis=1)
        n_frames = max(1, int(np.ceil(dur * fps)))
        rms_vals = []
        for f in range(n_frames):
            s0 = int(f * SAMPLE_RATE / fps)
            s1 = int((f + 1) * SAMPLE_RATE / fps)
            c = mono[s0:s1]
            rms_vals.append(float(np.sqrt(np.mean(c ** 2))) if len(c) > 0 else 0.0)
        max_rms = max(rms_vals) if rms_vals else 1.0
        mouth_open = [r > max_rms * 0.14 for r in rms_vals]

        timeline.append({
            **item,
            "start": t_cursor,
            "end": t_cursor + dur,
            "mouth_open": mouth_open,
        })
        chunks.append(wav)
        t_cursor += dur

        if i + 1 < len(manifest):
            next_slide = manifest[i + 1]["slide_index"]
            gap = pause_slide if next_slide != item["slide_index"] else pause_turn
        else:
            gap = 0.60
        chunks.append(np.zeros((int(gap * SAMPLE_RATE), 2), dtype=np.float32))
        t_cursor += gap

    narration_stereo = np.concatenate(chunks, axis=0)
    bgm_cfg = dict(job.get("bgm", {}))
    bgm_paths = list(bgm_cfg.get("paths", []))
    if not bgm_paths and bgm_cfg.get("file"):
        bgm_paths = [str(bgm_cfg["file"])]
    if not bgm_paths and isinstance(bgm_cfg.get("tracks"), dict):
        def_tr = bgm_cfg.get("default_track", "main")
        tr_info = bgm_cfg["tracks"].get(def_tr) or next(iter(bgm_cfg["tracks"].values()), None)
        if isinstance(tr_info, dict) and tr_info.get("path"):
            bgm_paths = [str(tr_info["path"])]
    bgm_stereo = load_bgm_loop(
        bgm_paths,
        total_samples=len(narration_stereo),
        job_dir=job_dir,
        volume=float(bgm_cfg.get("volume", 0.11)),
        crossfade_sec=float(bgm_cfg.get("crossfade", 2.5)),
        target_db=float(bgm_cfg.get("target_db", -14.0)),
    )
    mixed_stereo = narration_stereo + bgm_stereo
    if avan_enabled:
        if avan_cfg.get("chime", False):
            se_chime = mfx.synth_chime(gain=0.14)
            mfx.mix_sfx_at(mixed_stereo, se_chime, 0.12)
        se_sasa_intro = mfx.synth_sasa(dur=0.32, gain=0.18)
        mfx.mix_sfx_at(mixed_stereo, se_sasa_intro, avan_dur + 0.02)
    if tr_enabled and transitions_schedule:
        se_sasa = mfx.synth_sasa(dur=0.32, gain=0.18)
        for tr_item in transitions_schedule:
            mfx.mix_sfx_at(mixed_stereo, se_sasa, float(tr_item["start"]) + 0.02)
    np.clip(mixed_stereo, -CLIP_LIMIT, CLIP_LIMIT, out=mixed_stereo)
    full_wav = work_dir / "mixed_44100_stereo.wav"
    write_stereo_wav(full_wav, mixed_stereo)

    total_dur = len(mixed_stereo) / SAMPLE_RATE
    total_frames = int(np.ceil(total_dur * fps))

    # 2) Load pre-rendered slide PNGs and transparent avatar PNGs
    slide_imgs: List[Image.Image] = []
    for s_idx, slide in enumerate(job["slides"]):
        raw_sp = slide.get("image_path", f"slides/slide_{s_idx+1:02d}.png")
        sp = resolve_asset_path(raw_sp, job_dir=job_dir)
        if not sp.exists():
            raise FileNotFoundError(f"Slide image not found: {sp}")
        slide_imgs.append(Image.open(sp).convert("RGB"))

    W, H = slide_imgs[0].size
    is_portrait = H > W
    avatar_h = int(H * (0.30 if is_portrait else 0.44))
    extra_asset_roots: List[Path] = [REPO_ROOT / "assets", job_dir / "assets", SCRIPT_DIR / "assets"]
    if args.assets_dir:
        extra_asset_roots.insert(0, Path(args.assets_dir).resolve())

    av_bright: Dict[str, Dict[str, Image.Image]] = {}
    av_dim: Dict[str, Dict[str, Image.Image]] = {}
    chibi_bright_closed: Dict[str, Image.Image] = {}
    chibi_bright_open: Dict[str, Image.Image] = {}
    chibi_dim: Dict[str, Image.Image] = {}
    chibi_size = int(min(W, H) * (0.24 if is_portrait else 0.305))
    avatar_mode = str(job.get("avatar_mode", "auto")).lower()
    assets_dir = Path(args.assets_dir).resolve() if args.assets_dir else None

    # Phase 1: resolve each speaker's asset dir and load chibi icons.
    # --assets-dir wins over the repo assets/ placeholder dirs.
    avatar_dirs: Dict[str, Path] = {}
    for idx_s, (skey, scfg) in enumerate(speakers_cfg.items()):
        folder_name = Path(scfg["avatar_dir"]).name
        adir = None
        if assets_dir is not None:
            for cand in (assets_dir / folder_name, assets_dir / skey):
                if cand.is_dir():
                    adir = cand
                    break
        if adir is None:
            adir = resolve_asset_path(scfg["avatar_dir"], job_dir=job_dir, extra_roots=extra_asset_roots)
        avatar_dirs[skey] = adir
        chibi_candidates = []
        if assets_dir is not None:
            chibi_candidates += [
                assets_dir / folder_name / "icon.jpg",
                assets_dir / folder_name / "icon.png",
                assets_dir / skey / "icon.jpg",
                assets_dir / skey / "icon.png",
            ]
        chibi_candidates += [
            adir / "icon.jpg",
            adir / "icon.png",
            REPO_ROOT / "assets" / skey / "icon.jpg",
            REPO_ROOT / "assets" / skey / "icon.png",
            REPO_ROOT / "assets" / folder_name / "icon.jpg",
            REPO_ROOT / "assets" / folder_name / "icon.png",
        ]
        chibi_src = next((cp for cp in chibi_candidates if cp.exists()), None)
        if chibi_src is None:
            print(f"[WARN] Chibi icon not found for {skey} (looked in {adir} "
                  "and assets/); falling back to standing avatar.",
                  file=sys.stderr)
            continue
        ring_col = hex_to_rgb(scfg.get("accent_color", "#38BDF8" if idx_s == 0 else "#FBBF24"))
        chibi_bright_closed[skey] = mfx.build_circle_icon(chibi_src, chibi_size, ring_col, active=True)
        chibi_dim[skey] = mfx.build_circle_icon(chibi_src, chibi_size, ring_col, active=False)
        open_candidates = [
            chibi_src.parent / "icon_open.jpg",
            chibi_src.parent / "icon_open.png",
        ]
        chibi_open_src = next((op for op in open_candidates if op.exists()), None)
        if chibi_open_src is not None:
            chibi_bright_open[skey] = mfx.build_circle_icon(chibi_open_src, chibi_size, ring_col, active=True)
        else:
            print(f"[WARN] icon_open.png not found for {skey} in {chibi_src.parent}; "
                  "chibi lip-sync will be static (mouth never opens). "
                  "Add icon_open.png (mouth-open variant) to enable it.",
                  file=sys.stderr)
            chibi_bright_open[skey] = chibi_bright_closed[skey]

    # Phase 2: standing sprites only when some scene actually uses them.
    # Portrait auto / chibi mode with all icons present is chibi throughout,
    # so the four standing sprites are not required there.
    all_chibi = len(chibi_bright_closed) >= len(speakers_cfg)
    standing_needed = not (
        all_chibi and (avatar_mode == "chibi"
                       or (avatar_mode == "auto" and is_portrait))
    )
    if standing_needed:
        for skey, scfg in speakers_cfg.items():
            bust_ratio = float(scfg.get("bust_crop_ratio", 1.0))
            flip_x = bool(scfg.get("flip_x", False))
            av_bright[skey], av_dim[skey] = load_avatar_set(
                avatar_dirs[skey], target_h=avatar_h,
                bust_crop_ratio=bust_ratio, flip_x=flip_x,
            )

    f_sub_size = int(job.get("subtitle_font_size") or (min(W, H) * (0.036 if is_portrait else 0.029)))
    f_sub = resolve_jp_font(f_sub_size)
    f_spk = resolve_jp_font(int(min(W, H) * (0.030 if is_portrait else 0.023)))

    out_mp4 = Path(args.output).resolve() if args.output else (job_dir / job.get("video_name", "output_two_avatar.mp4")).resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_mp4 = Path(tempfile.gettempdir()) / f"morning_news_render_{os.getpid()}_{out_mp4.name}"
    ffmpeg_log = work_dir / "ffmpeg_render.log"

    if args.encoder == "h264_nvenc":
        vcodec_args = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20", "-pix_fmt", "yuv420p"]
    else:
        vcodec_args = ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p"]

    ffmpeg_cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(fps), "-i", "-",
        "-i", str(full_wav),
        *vcodec_args,
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
        str(tmp_mp4),
    ]
    try:
        with open(ffmpeg_log, "w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log_fh)
            assert proc.stdin is not None

            spk_keys = list(speakers_cfg.keys())
            if is_portrait:
                # 字幕ボックスを上（スライド直下）、話者バッジを下端、ちびキャラをその下に配置
                bx0, by0, bx1, by1 = int(W * 0.05), int(H * 0.625), int(W * 0.95), int(H * 0.758)
            else:
                bx0, by0, bx1, by1 = int(W * 0.205), int(H * 0.775), int(W * 0.795), int(H * 0.962)
                bx0, by0, bx1, by1 = int(W * 0.205), int(H * 0.775), int(W * 0.795), int(H * 0.962)
            sub_max_w = (bx1 - bx0) - 44

            def _slide_uses_chibi(s_idx: int) -> bool:
                if len(chibi_bright_closed) < len(spk_keys):
                    return False
                if avatar_mode == "chibi":
                    return True
                if avatar_mode == "standing":
                    return False
                # auto rule:
                # - 朝刊 (portrait 9:16): 全編ちびキャラ丸アイコン
                # - 横動画 (landscape 16:9): 最初と最後は立ち絵、本題(中盤スライド)はちびキャラ丸アイコン
                if is_portrait:
                    return True
                return 0 < s_idx < (len(slide_imgs) - 1)

            def _avatar_xy(skey: str, i_s: int, im_w: int, im_h: int, is_active: bool, is_chibi: bool = False) -> Tuple[int, int]:
                pos = speakers_cfg[skey].get("position", "left" if i_s == 0 else "right")
                if is_chibi:
                    if is_portrait:
                        x = int(W * mfx.MORNING_CHIBI_SIDE_MARGIN_RATIO) if pos == "left" else W - im_w - int(W * mfx.MORNING_CHIBI_SIDE_MARGIN_RATIO)
                        y = int(H * mfx.MORNING_CHIBI_BOTTOM_RATIO) - im_h + (-int(H * 0.006) if is_active else 0)
                    else:
                        x = int(W * 0.022) if pos == "left" else W - im_w - int(W * 0.022)
                        y = H - im_h - int(H * 0.024) + (-int(H * 0.008) if is_active else 0)
                    return x, y
                if is_portrait:
                    x = int(W * 0.04) if pos == "left" else W - im_w - int(W * 0.04)
                    base_y = int(H * 0.780) - im_h
                    y = base_y + (-int(H * 0.006) if is_active else int(H * 0.002))
                else:
                    x = int(W * 0.018) if pos == "left" else W - im_w - int(W * 0.018)
                    y = H - im_h + (-int(H * 0.008) if is_active else int(H * 0.003))
                return x, y

            # Precompute idle scene frames (slide + idle avatars) for clean wipe transitions
            base_scene_imgs: List[Image.Image] = []
            for s_idx_pre, s_im in enumerate(slide_imgs):
                sc = s_im.copy()
                use_chibi = _slide_uses_chibi(s_idx_pre)
                for i_s, skey in enumerate(spk_keys):
                    idle_av = chibi_dim[skey] if use_chibi else av_dim[skey]["oc"]
                    ax, ay = _avatar_xy(skey, i_s, idle_av.width, idle_av.height, False, is_chibi=use_chibi)
                    sc.paste(idle_av, (ax, ay), idle_av)
                base_scene_imgs.append(sc)

            avan_uses_chibi = (len(chibi_bright_closed) >= len(spk_keys)) and (avatar_mode == "chibi" or (avatar_mode == "auto" and is_portrait))
            if avan_uses_chibi:
                avan_av_left = chibi_bright_closed[spk_keys[0]] if len(spk_keys) > 0 else None
                avan_av_right = chibi_bright_closed[spk_keys[1]] if len(spk_keys) > 1 else None
            else:
                avan_av_left = av_bright[spk_keys[0]]["oc"] if len(spk_keys) > 0 else None
                avan_av_right = av_bright[spk_keys[1]]["oc"] if len(spk_keys) > 1 else None
            avan_title = str(avan_cfg.get("title") or job.get("title") or job.get("youtube_title") or job_dir.name)
            avan_subtitle = str(avan_cfg.get("subtitle") or "")
            avan_tag = str(avan_cfg.get("tag") or "OPENING")
            avan_date = str(avan_cfg.get("date") or job.get("date") or datetime.now().strftime("%Y.%m.%d"))
            avan_topics = list(avan_cfg.get("topics") or [
                str(sc.get("title") or f"トピック {i+1}") for i, sc in enumerate(job.get("slides", [])[:3])
            ])
            avan_last_frame: Optional[Image.Image] = None

            # Preload optional per-line focus slide images
            focus_img_cache: Dict[str, Image.Image] = {}
            for seg in timeline:
                fp = seg.get("focus_image_path")
                if fp and fp not in focus_img_cache:
                    f_abs = job_dir / fp
                    if f_abs.exists():
                        focus_img_cache[fp] = Image.open(f_abs).convert("RGB").resize((W, H), Image.Resampling.LANCZOS)

            for fidx in range(total_frames):
                t = fidx / fps

                # Phase A: OP Avan
                if avan_enabled and t < avan_dur:
                    cur_avan_left = avan_av_left
                    cur_avan_right = avan_av_right
                    if op_wav is not None and op_mouth_open and avan_uses_chibi:
                        op_talking = False
                        if op_offset <= t < op_offset + (len(op_wav) / SAMPLE_RATE):
                            rf = min(int((t - op_offset) * fps), len(op_mouth_open) - 1)
                            op_talking = op_mouth_open[max(0, rf)]
                        if op_spk_key == spk_keys[0] and op_spk_key in chibi_bright_open:
                            cur_avan_left = chibi_bright_open[op_spk_key] if op_talking else chibi_bright_closed[op_spk_key]
                        elif len(spk_keys) > 1 and op_spk_key == spk_keys[1] and op_spk_key in chibi_bright_open:
                            cur_avan_right = chibi_bright_open[op_spk_key] if op_talking else chibi_bright_closed[op_spk_key]
                    if is_portrait:
                        fr = mfx.render_avan_morning_9x16(
                            t, avan_dur, W, H,
                            date_str=avan_date,
                            title=avan_title,
                            topics=avan_topics,
                            av_left=cur_avan_left,
                            av_right=cur_avan_right,
                        )
                    else:
                        fr = mfx.render_avan_tech_16x9(
                            t, avan_dur, W, H,
                            title=avan_title,
                            subtitle=avan_subtitle,
                            tag=avan_tag,
                            av_left=avan_av_left,
                            av_right=avan_av_right,
                        )
                    avan_last_frame = fr
                    proc.stdin.write(fr.tobytes())
                    continue

                # Phase B: OP Avan -> Slide 1 transition
                if avan_enabled and t < avan_dur + intro_tr_dur:
                    if avan_last_frame is None:
                        avan_last_frame = base_scene_imgs[0]
                    p = (t - avan_dur) / max(0.01, intro_tr_dur)
                    fr = mfx.render_transition(avan_last_frame, base_scene_imgs[0], p, style=tr_styles[0])
                    proc.stdin.write(fr.tobytes())
                    continue

                # Phase C: Slide-to-slide transition (diagonal_wipe / shutter_bars)
                active_tr = None
                if tr_enabled:
                    for tr_item in transitions_schedule:
                        if tr_item["start"] <= t < tr_item["end"]:
                            active_tr = tr_item
                            break
                if active_tr is not None:
                    p = (t - active_tr["start"]) / max(0.01, active_tr["end"] - active_tr["start"])
                    fr = mfx.render_transition(
                        base_scene_imgs[active_tr["from"]],
                        base_scene_imgs[active_tr["to"]],
                        p,
                        style=active_tr["style"],
                    )
                    proc.stdin.write(fr.tobytes())
                    continue

                active = None
                for seg in timeline:
                    if seg["start"] <= t < seg["end"]:
                        active = seg
                        break
                if active is not None:
                    s_idx = active["slide_index"]
                else:
                    s_idx = 0
                    for seg in timeline:
                        if t >= seg["start"]:
                            s_idx = seg["slide_index"]

                if active is not None and active.get("focus_image_path") and active["focus_image_path"] in focus_img_cache:
                    frame = focus_img_cache[active["focus_image_path"]].copy()
                else:
                    frame = slide_imgs[s_idx].copy()
                active_spk = active["speaker"] if active is not None else None

                use_chibi_now = _slide_uses_chibi(s_idx)
                for i_s, skey in enumerate(spk_keys):
                    talking = False
                    if active is not None and active_spk == skey:
                        rf = min(int((t - active["start"]) * fps), len(active["mouth_open"]) - 1)
                        talking = active["mouth_open"][max(0, rf)]
                    if use_chibi_now:
                        av_im = (chibi_bright_open[skey] if talking else chibi_bright_closed[skey]) if active_spk == skey else chibi_dim[skey]
                        x, y = _avatar_xy(skey, i_s, av_im.width, av_im.height, active_spk == skey, is_chibi=True)
                    else:
                        blink = ((fidx + i_s * 41) % (88 - i_s * 12)) in (0, 1, 2)
                        st_key = ("c" if blink else "o") + ("o" if talking else "c")
                        av_im = av_bright[skey][st_key] if active_spk == skey else av_dim[skey][st_key]
                        x, y = _avatar_xy(skey, i_s, av_im.width, av_im.height, active_spk == skey, is_chibi=False)
                    frame.paste(av_im, (x, y), av_im)

                # Chapter / Topic banner right after slide switch (s_idx > 0)
                if s_idx > 0 and s_idx in slide_starts:
                    ch_local_t = t - slide_starts[s_idx]
                    if 0.0 <= ch_local_t <= 2.0:
                        sc_title = str(job.get("slides", [])[s_idx].get("title") or "")
                        if sc_title:
                            prefix = f"TOPIC {s_idx+1:02d}" if is_portrait else f"CHAPTER {s_idx+1:02d}"
                            banner_col = (236, 72, 153) if is_portrait else (56, 189, 248)
                            mfx.draw_chapter_banner(frame, ch_local_t, 2.0, f"{prefix}  {sc_title}", accent=banner_col)

                if active is not None:
                    draw = ImageDraw.Draw(frame)
                    scfg = speakers_cfg[active_spk]
                    accent = hex_to_rgb(scfg.get("accent_color", "#38BDF8"))
                    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=18, fill=(10, 22, 42), outline=accent, width=3)

                    spk_label = scfg.get("name", active_spk)
                    lb = draw.textbbox((0, 0), spk_label, font=f_spk)
                    bw = max(int(W * (0.18 if is_portrait else 0.12)), (lb[2] - lb[0]) + 34)
                    if is_portrait:
                        # 縦型: 名前バッジは字幕ボックスの下端に配置
                        badge_y0, badge_y1 = by1 - 18, by1 + 20
                    else:
                        badge_y0, badge_y1 = by0 - 20, by0 + 18
                    draw.rounded_rectangle((bx0 + 20, badge_y0, bx0 + 20 + bw, badge_y1), radius=10, fill=accent)
                    txt_y = badge_y0 + ((badge_y1 - badge_y0) - (lb[3] - lb[1])) // 2 - lb[1]
                    draw.text((bx0 + 36, txt_y), spk_label, font=f_spk, fill=(10, 20, 38))

                    # Auto-fit subtitle font slightly if an explicit line barely overflows (prevents 2-6 char orphan tails)
                    cur_font = f_sub
                    para_lines = [p for p in str(active["subtitle"]).split("\n") if p]
                    if para_lines:
                        max_para_w = max(draw.textlength(p, font=cur_font) for p in para_lines)
                        if sub_max_w < max_para_w <= sub_max_w * 1.18:
                            for shrink in range(1, 6):
                                cand_font = resolve_jp_font(max(18, f_sub_size - shrink))
                                if max(draw.textlength(p, font=cand_font) for p in para_lines) <= sub_max_w:
                                    cur_font = cand_font
                                    break
                    wrapped_sub = wrap_subtitle_lines(draw, active["subtitle"], cur_font, sub_max_w)
                    sub_pad_top = 18 if is_portrait else 30
                    sub_spacing = 8 if is_portrait else 10
                    draw.multiline_text((bx0 + 22, by0 + sub_pad_top), wrapped_sub, font=cur_font, fill=(248, 250, 252), spacing=sub_spacing)

                proc.stdin.write(frame.tobytes())

            proc.stdin.close()
            ret = proc.wait()

        if ret != 0:
            err_txt = ffmpeg_log.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"ffmpeg video encoding failed (code={ret}):\n{err_txt}")

        run_volume_qa_gate(tmp_mp4, total_dur)
        shutil.move(str(tmp_mp4), str(out_mp4))
        print(f"[RENDER] Created {out_mp4} ({out_mp4.stat().st_size:,} bytes, {total_dur:.2f}s)")
    except BrokenPipeError as e:
        err_txt = ffmpeg_log.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"ffmpeg video encoding failed (broken pipe):\n{err_txt}") from e
    finally:
        # Never leave a partial render behind in the temp dir,
        # including when the volume QA gate fails after encoding.
        tmp_mp4.unlink(missing_ok=True)

    sidecar_meta = emit_updated_metadata(job, out_mp4=out_mp4, job_dir=job_dir, slide_starts=slide_starts)

    if args.stage_to:
        stage_outputs_to_upload_dir(
            out_mp4=out_mp4,
            sidecar_meta=sidecar_meta,
            job=job,
            job_dir=job_dir,
            stage_dir=Path(args.stage_to).resolve(),
        )


def _load_gemini_api_key_for_qa() -> str:
    """Resolve the self-QA API key from the environment only (never logs the key)."""
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def _build_self_qa_prompt(job: Dict[str, Any], job_dir: Path,
                          speakers_cfg: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    compact_slides = []
    for idx, sl in enumerate(job.get("slides") or [], 1):
        turns = []
        for d in sl.get("dialogue") or []:
            turns.append({
                "speaker": d.get("speaker"),
                "text": d.get("text"),
                "subtitle": d.get("subtitle"),
            })
        compact_slides.append({
            "slide": idx,
            "tag": sl.get("tag"),
            "title": sl.get("title"),
            "dialogue": turns,
        })
    payload = {
        "case_name": job_dir.name,
        "youtube_title": job.get("youtube_title"),
        "youtube_description": job.get("youtube_description"),
        "youtube_tags": job.get("youtube_tags"),
        "youtube_privacy_status": job.get("youtube_privacy_status"),
        "slides": compact_slides,
    }
    _spk = speakers_cfg or (job.get("tts") or {}).get("speakers") or job.get("speakers") or {}
    _names = [
        str(v.get("name") or k) if isinstance(v, dict) else str(k)
        for k, v in _spk.items()
    ] or ["進行役", "問い返し役"]
    _name1 = _names[0]
    _name2 = _names[1] if len(_names) > 1 else "問い返し役"
    return (
        f"あなたは動画制作（{_name1}×{_name2} 2人掛け合い）の自己検収担当です。\n"
        "60点基準で出すためのダブルチェック用として\n"
        "以下の台本・メタ情報および添付スライド画像を検証し、すべての指摘を必ず A / B の2分類に振り分けて JSON のみを返してください。\n\n"
        "【分類基準】\n"
        "- A（公開ゲート：今回直す。0件になるまで提示・公開へ進まない。品質は落とさない）:\n"
        "  1. 混入（実名・顧客名・メールアドレス・非公開の個人環境固有情報）が1件でもある\n"
        "  2. 事実の間違い、出典・数値の食い違い（例: スライド画像と台本・タイトルの数値矛盾）\n"
        "  3. 字幕・スライド・サムネイルの文字化け（☒等）、転記ミス、日本語の不自然な破綻\n"
        f"  4. 意味が変わる仕様違反（{_name1}=丁寧語/構造担当・{_name2}=タメ口/問い返し担当の口調取り違え、過度な萌え語尾・メタ発言等）\n"
        "  5. 公開状態・公開範囲の取り違え（指定された公開範囲と一致しない場合。不明な場合は指摘しない）\n"
        "- B（次回メモ：今回打ち返さず、直さずに出す。次回案件の生成前に参照する）:\n"
        "  1. 言い回しの好み（意味が変わらない範囲）\n"
        "  2. 間・テンポ・演出の好み\n"
        "  3. スライドやサムネイルのデザインの好み（仕様の範囲内・余白・色味等）\n"
        "  4. その他「直せば良くなるが、公開を止めるほどではない」もの\n\n"
        "【厳守ルール】\n"
        "- 仕様書（60点基準）に従い、好みの改善を無理に A へ入れないこと。\n"
        "- 問題がなければ items は空配列 [] でよい。\n"
        "- 出力 JSON スキーマ:\n"
        '{"summary": "全体の1行所見", "items": [{"rank": "A"|"B", "category": "混入|事実誤り|文字化け・転記|仕様違反|公開範囲|言い回し|間・テンポ|デザイン|その他", "location": "箇所", "issue": "指摘内容", "suggestion": "修正案または次回メモ"}]}\n\n'
        "【検査対象データ】\n" + json.dumps(payload, ensure_ascii=False)
    )


def _call_gemini_self_qa(api_key: str, model: str, prompt: str, slide_paths: List[Path]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for idx, sp in enumerate(slide_paths[:8], 1):
        if not sp.exists():
            continue
        with Image.open(sp) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((960, 960), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=75)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        parts.append({"text": f"[Slide {idx}: {sp.name}]"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})

    body = json.dumps({
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }, ensure_ascii=False).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("x-goog-api-key", api_key)
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    cands = raw.get("candidates") or []
    if not cands:
        raise RuntimeError("Gemini self-qa returned empty candidates")
    text = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts") or []).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text), (raw.get("usageMetadata") or {})


def _default_cost_ledger_path() -> Optional[Path]:
    """Cost ledger path from $SELF_QA_COST_LEDGER; None means do not record."""
    raw = (os.environ.get("SELF_QA_COST_LEDGER") or "").strip()
    return Path(raw).resolve() if raw else None


def _record_self_qa_cost(ledger_path: Optional[Path], run_id: str, model: str, usage: Dict[str, Any]) -> Dict[str, Any]:
    in_tok = int(usage.get("promptTokenCount", 0))
    out_tok = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
    price_in = float(os.environ.get("SELF_QA_PRICE_IN_PER_M", "0.30"))
    price_out = float(os.environ.get("SELF_QA_PRICE_OUT_PER_M", "2.50"))
    est_usd = round(in_tok * price_in / 1_000_000 + out_tok * price_out / 1_000_000, 6)
    ts = datetime.now().isoformat(timespec="seconds")
    if ledger_path is None:
        return {
            "prompt_tokens": in_tok,
            "output_tokens": out_tok,
            "est_cost_usd": est_usd,
            "monthly_spent_usd": est_usd,
            "monthly_budget_usd": float(os.environ.get("SELF_QA_MAX_COST_PER_MONTH", "3.00")),
            "ledger_path": None,
        }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": ts,
            "run_id": run_id,
            "model": model,
            "prompt_tokens": in_tok,
            "output_tokens": out_tok,
            "est_cost_usd": est_usd,
        }, ensure_ascii=False) + "\n")
    ym = datetime.now().strftime("%Y-%m")
    monthly_usd = 0.0
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if str(row.get("timestamp", "")).startswith(ym):
                monthly_usd += float(row.get("est_cost_usd", 0.0))
        except json.JSONDecodeError:
            continue
    return {
        "prompt_tokens": in_tok,
        "output_tokens": out_tok,
        "est_cost_usd": est_usd,
        "monthly_spent_usd": round(monthly_usd, 6),
        "monthly_budget_usd": float(os.environ.get("SELF_QA_MAX_COST_PER_MONTH", "3.00")),
        "ledger_path": str(ledger_path),
    }


def cmd_self_qa(args: argparse.Namespace) -> None:
    """Run mandatory mechanical text QA + Gemini API A/B classification gate."""
    job_path = Path(args.job).resolve()
    job_dir = job_path.parent
    out_dir = Path(args.out_dir).resolve() if args.out_dir else job_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    job = json.loads(job_path.read_text(encoding="utf-8"))

    items: List[Dict[str, str]] = []
    # 1) Mechanical text/typography QA gate (errors automatically become Rank A)
    try:
        run_text_qa_gate(job, job_label=str(job_path.name), job_dir=job_path.parent, kit_config_path=getattr(args, "kit_config", None), speakers_config_path=getattr(args, "speakers_config", None))
    except RuntimeError as e:
        items.append({
            "rank": "A",
            "category": "文字化け・転記",
            "location": "機械文字表記QAゲート",
            "issue": str(e),
            "suggestion": "指摘箇所の禁止文字・括弧・改行・禁則違反を修正する",
        })

    # 2) Gemini API A/B classification
    api_key = _load_gemini_api_key_for_qa()
    if not api_key:
        raise RuntimeError("[SELF-QA FAILED] GEMINI_API_KEY is not set in the environment")

    slide_paths: List[Path] = []
    for idx, sl in enumerate(job.get("slides") or []):
        raw_sp = sl.get("image_path", f"slides/slide_{idx+1:02d}.png")
        slide_paths.append(resolve_asset_path(raw_sp, job_dir=job_dir))

    speakers_cfg = load_effective_speakers(
        job, speakers_config_path=getattr(args, "speakers_config", None))
    prompt = _build_self_qa_prompt(job, job_dir, speakers_cfg=speakers_cfg)
    ai_res, usage = _call_gemini_self_qa(api_key, args.model, prompt, slide_paths)
    ledger_path = Path(args.cost_ledger).resolve() if getattr(args, "cost_ledger", None) else _default_cost_ledger_path()
    cost_info = _record_self_qa_cost(ledger_path, f"self-qa-{job_dir.name}", args.model, usage)

    for it in ai_res.get("items") or []:
        rank = str(it.get("rank", "B")).strip().upper()
        if rank not in ("A", "B"):
            rank = "B"
        items.append({
            "rank": rank,
            "category": str(it.get("category") or "その他"),
            "location": str(it.get("location") or "-"),
            "issue": str(it.get("issue") or ""),
            "suggestion": str(it.get("suggestion") or ""),
        })

    a_items = [x for x in items if x["rank"] == "A"]
    b_items = [x for x in items if x["rank"] == "B"]
    summary = str(ai_res.get("summary") or "")
    report = {
        "case": job_dir.name,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "model": args.model,
        "summary": summary,
        "count_a": len(a_items),
        "count_b": len(b_items),
        "passed": len(a_items) == 0,
        "cost": cost_info,
        "items": items,
    }
    json_out = out_dir / "self_qa_report.json"
    json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# 自己検収レポート（60点基準 A/B 分類）: {job_dir.name}",
        f"- 判定: **{'PASS（A=0件・提示可）' if not a_items else f'BLOCKED（A={len(a_items)}件）'}**",
        f"- 所見: {summary}",
        f"- 件数: A（公開ゲート）={len(a_items)} 件 / B（次回メモ）={len(b_items)} 件",
        (
            f"- 利用料フィードバック: 今回 `${cost_info['est_cost_usd']:.6f}` "
            f"(in={cost_info['prompt_tokens']} / out={cost_info['output_tokens']} tok, model={args.model}) "
            f"/ 今月累計 `${cost_info['monthly_spent_usd']:.4f}` / `${cost_info['monthly_budget_usd']:.2f}`"
        ),
        "",
        "| 分類 | カテゴリ | 箇所 | 指摘内容 | 対応 / 次回メモ |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    if items:
        for x in items:
            loc = x["location"].replace("|", "｜").replace("\n", " ")
            iss = x["issue"].replace("|", "｜").replace("\n", " ")
            sug = x["suggestion"].replace("|", "｜").replace("\n", " ")
            md_lines.append(f"| **{x['rank']}** | {x['category']} | {loc} | {iss} | {sug} |")
    else:
        md_lines.append("| - | - | 全体 | 指摘なし | 提示へ進む |")
    md_out = out_dir / "self_qa_report.md"
    md_out.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Append B items to next_memo_log.jsonl for future reference
    if b_items and args.next_memo_log:
        memo_path = Path(args.next_memo_log)
        memo_path.parent.mkdir(parents=True, exist_ok=True)
        with open(memo_path, "a", encoding="utf-8") as mf:
            for b in b_items:
                mf.write(json.dumps({
                    "timestamp": report["checked_at"],
                    "case": job_dir.name,
                    **b,
                }, ensure_ascii=False) + "\n")

    print(
        f"[SELF-QA] Report saved: {md_out} (A={len(a_items)}, B={len(b_items)}, "
        f"cost=${cost_info['est_cost_usd']:.6f}, month=${cost_info['monthly_spent_usd']:.4f}/${cost_info['monthly_budget_usd']:.2f})"
    )
    if a_items:
        raise RuntimeError(f"[SELF-QA BLOCKED] A={len(a_items)} gate issue(s) must be fixed before presentation.")
    print("[SELF-QA PASSED] A=0 -> Ready for presentation (B items logged as next-time memo).")


def main() -> None:
    p = argparse.ArgumentParser(description="Local AivisSpeech 2-speaker avatar MP4 renderer (morning-news-kit)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list-speakers", help="List speaker style_ids from AivisSpeech/VOICEVOX Engine")
    p_ls.add_argument("--base-url", default="http://127.0.0.1:10101")

    p_qa = sub.add_parser("text-qa", help="Run mandatory text/typography QA gate on job.json")
    p_qa.add_argument("--job", required=True, help="Path to job.json")
    p_qa.add_argument("--kit-config", default=None, help="Path to kit config (default: config/kit.json)")
    p_qa.add_argument("--speakers-config", default=None, help="Path to speakers config (default: config/speakers.json if present)")

    p_sqa = sub.add_parser("self-qa", help="Run mandatory mechanical text QA + Gemini API A/B classification gate")
    p_sqa.add_argument("--job", required=True, help="Path to job.json")
    p_sqa.add_argument("--kit-config", default=None, help="Path to kit config (default: config/kit.json)")
    p_sqa.add_argument("--speakers-config", default=None, help="Path to speakers config (default: config/speakers.json if present)")
    p_sqa.add_argument("--model", default=os.environ.get("SELF_QA_GEMINI_MODEL", "gemini-3.8-flash"), help="Gemini model")
    p_sqa.add_argument("--out-dir", default=None, help="Output directory for self_qa_report.{json,md} (default: job dir)")
    p_sqa.add_argument("--next-memo-log", default=os.environ.get("SELF_QA_NEXT_MEMO_LOG"), help="JSONL log for B items (default: $SELF_QA_NEXT_MEMO_LOG; unset = do not log)")
    p_sqa.add_argument("--cost-ledger", default=None, help="Optional cost ledger JSONL path (default: $SELF_QA_COST_LEDGER; unset = do not record)")

    p_tts = sub.add_parser("tts-check", help="Generate per-line normalized WAVs from job.json")
    p_tts.add_argument("--job", required=True, help="Path to job.json")
    p_tts.add_argument("--kit-config", default=None, help="Path to kit config (default: config/kit.json)")
    p_tts.add_argument("--work-dir", default=None, help="Working directory for WAVs and manifest (default: <job_dir>/work_out)")
    p_tts.add_argument("--base-url", default=None, help="Override AivisSpeech Engine base URL")
    p_tts.add_argument("--speakers-config", default=None, help="Path to speakers config (default: config/speakers.json if present)")
    p_tts.add_argument("--speaker-style", nargs="*", default=None, help="Override style_id(s), e.g. char1=888753760 char2=888753761")
    p_tts.add_argument("--whisper", action="store_true", help="Run optional faster-whisper ASR diff check")
    p_tts.add_argument("--whisper-model", default="small", help="Whisper model size when --whisper is enabled")
    p_tts.add_argument("--force", action="store_true", help="Re-synthesize all lines even if cached WAV exists")

    p_ren = sub.add_parser("render", help="Render 2-avatar lip-sync MP4 and run the volume QA gate")
    p_ren.add_argument("--job", required=True, help="Path to job.json")
    p_ren.add_argument("--kit-config", default=None, help="Path to kit config (default: config/kit.json)")
    p_ren.add_argument("--work-dir", default=None, help="Working directory containing audio_manifest.json (default: <job_dir>/work_out)")
    p_ren.add_argument("--output", default=None, help="Output MP4 path (default: <job_dir>/<video_name>)")
    p_ren.add_argument("--assets-dir", default=None, help="Override directory containing char1/ and char2/ avatar assets")
    p_ren.add_argument("--speakers-config", default=None, help="Path to speakers config (default: config/speakers.json if present)")
    p_ren.add_argument("--speaker-style", nargs="*", default=None, help="Override style_id(s)")
    p_ren.add_argument("--fps", type=int, default=30, help="Output video FPS (default: 30)")
    p_ren.add_argument("--encoder", choices=["libx264", "h264_nvenc"], default="libx264", help="Video encoder")
    p_ren.add_argument("--no-avan", action="store_true", help="Disable opening avan intro")
    p_ren.add_argument("--no-transitions", action="store_true", help="Disable slide wipe transitions")
    p_ren.add_argument("--stage-to", default=None, help="Optional upload/<PJ>/ directory to copy MP4, .meta.json, and thumbnail after QA pass")

    args = p.parse_args()
    try:
        if args.cmd == "list-speakers":
            cmd_list_speakers(args)
        elif args.cmd == "text-qa":
            jp = Path(args.job).resolve()
            run_text_qa_gate(json.loads(jp.read_text(encoding="utf-8")), job_label=str(jp.name), job_dir=jp.parent, kit_config_path=args.kit_config, speakers_config_path=args.speakers_config)
        elif args.cmd == "self-qa":
            cmd_self_qa(args)
        elif args.cmd == "tts-check":
            cmd_tts_check(args)
        elif args.cmd == "render":
            cmd_render(args)
    except (FileNotFoundError, ValueError) as e:
        # Missing/malformed kit config and other unreadable inputs fail
        # closed with a clear message instead of a traceback.
        print(f"[QA-GATE FAILED] {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
