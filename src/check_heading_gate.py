#!/usr/bin/env python3
"""Heading gate: banned heading words + menu/body heading consistency.

Deterministic pre-generation check on job.json.
Usage: check_heading_gate.py [--kit-config PATH] job.json [job2.json ...]
Exit 0 = pass, 1 = findings, 2 = unreadable input.

Forbidden places/strings/headings/patterns come from config/kit.json
(forbidden_places / forbidden_strings / forbidden_headings /
forbidden_patterns, all default empty: nothing is banned unless configured).
--kit-config or $MORNING_NEWS_KIT_CONFIG overrides the config path.
An explicitly specified config that is missing or unparseable is a hard
error (never a silent fallback); config/kit.json parse failure is also a
hard error. Only when config/kit.json is absent does it fall back to
config/kit.example.json, with a stderr warning that the forbidden checks
are inactive.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"

# No banned headings by default. Set forbidden_headings in config/kit.json
# to ban specific heading words for your own format.
DEFAULT_BANNED_HEADINGS: List[str] = []
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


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
    """Load kit config, failing closed on explicit/malformed config.

    Priority: --kit-config / $MORNING_NEWS_KIT_CONFIG (explicit: missing or
    unparseable raises FileNotFoundError / ValueError), then
    config/kit.json (unparseable raises ValueError), then
    config/kit.example.json with a stderr warning that the forbidden
    places/strings/headings/patterns checks are inactive (empty).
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


def _str_list(value: Any) -> List[str]:
    return [str(x) for x in (value or []) if str(x)]


# Generic words that must not count as menu/body agreement on their own.
# A match on 「本日の」 alone once let 「本日の天気」 pass against
# 「本日のニュース」. Agreement requires a content token of the topic
# to appear in the slide heading.
GENERIC_TOKENS = {"本日", "今日", "本日の", "今日の", "ニュース", "まとめ"}


def topic_tokens(topic: str) -> List[str]:
    """Content tokens of a menu topic, generic prefixes stripped."""
    tokens = []
    for part in re.split(r"[：:・/／\s、,]+", topic):
        part = re.sub(r"^(本日|今日)の", "", part.strip())
        part = re.sub(r"^\d+\s*/\s*", "", part)
        if len(part) >= 2 and part not in GENERIC_TOKENS:
            tokens.append(part)
        # also split trailing のX compounds: 首都圏の天気 -> 天気
        if "の" in part:
            tail = part.rsplit("の", 1)[-1]
            if len(tail) >= 2 and tail not in GENERIC_TOKENS:
                tokens.append(tail)
    return tokens


def menu_body_agree(topic: str, slide: dict) -> bool:
    """Topic agrees with slide heading iff a content token appears in it.

    Head (before ：) tokens are checked first; if the head is purely
    generic, the full topic tokens are used. A match on generic words
    alone （本日の etc.) never counts.
    """
    body = (slide.get("tag", "") or "") + (slide.get("title", "") or "")
    body = re.sub(r"^(本日|今日)の", "", body)
    head = re.split(r"[：:]", topic)[0]
    head_tokens = topic_tokens(head)
    if head_tokens and any(tok in body for tok in head_tokens):
        return True
    # head is a category word （市場 etc.) that may not repeat in the
    # heading; then a content token from the rest of the topic must match
    return any(tok in body for tok in topic_tokens(topic))


def _credit_lines(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)] if str(value or "").strip() else []


def load_effective_speakers(job: dict,
                            speakers_config_path: Optional[str] = None) -> Dict[str, Any]:
    """job speakers merged with config/speakers.json (name overrides).

    Mirrors render_local_avatar.load_effective_speakers for the fields
    this gate scans. Explicit path missing/unparseable is a hard error.
    """
    base = (job.get("tts") or {}).get("speakers") or job.get("speakers") or {}
    speakers = json.loads(json.dumps(base))
    cfg_path: Optional[Path] = None
    if speakers_config_path:
        cfg_path = Path(speakers_config_path).expanduser().resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Speakers config not found: {cfg_path}")
    elif (CONFIG_DIR / "speakers.json").is_file():
        cfg_path = CONFIG_DIR / "speakers.json"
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
            if skey in speakers and isinstance(scfg, dict) and scfg.get("name"):
                speakers[skey]["name"] = scfg["name"]
    return speakers


def extract_text_fields(job: dict,
                        speakers: Optional[Dict[str, Any]] = None) -> List[Tuple[str, str]]:
    """Every string that reaches the screen, the narration, or the upload
    metadata. Keep in sync with render_local_avatar.extract_text_fields."""
    fields: List[Tuple[str, str]] = []

    def add(field: str, value: Any):
        if value is not None and str(value).strip():
            fields.append((field, str(value)))

    for key in ("youtube_title", "youtube_description", "title", "date"):
        add(key, job.get(key))
    for i, t in enumerate(job.get("youtube_tags") or []):
        add(f"youtube_tags[{i}]", t)
    avan = job.get("avan") or {}
    for key in ("title", "subtitle", "tag", "opening_text", "date"):
        add(f"avan.{key}", avan.get(key))
    for i, t in enumerate(avan.get("topics") or []):
        add(f"avan.topics[{i}]", t)
    if speakers is None:
        speakers = (job.get("tts") or {}).get("speakers") or job.get("speakers") or {}
    for skey, scfg in speakers.items():
        if isinstance(scfg, dict):
            add(f"speakers.{skey}.name", scfg.get("name"))
    for i, c in enumerate(_credit_lines((job.get("bgm") or {}).get("credits"))):
        add(f"bgm.credits[{i}]", c)
    for i, c in enumerate(_credit_lines((job.get("tts") or {}).get("credits"))):
        add(f"tts.credits[{i}]", c)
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
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}].weather",
                            cell.get("weather"))
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}].temp",
                            cell.get("temp"))
                    else:
                        add(f"slides[{i}].weather_table.rows[{j}].cells[{k}]", cell)
        for j, d in enumerate(s.get("dialogue") or []):
            if isinstance(d, dict):
                add(f"slides[{i}].dialogue[{j}].subtitle", d.get("subtitle"))
                add(f"slides[{i}].dialogue[{j}].text", d.get("text"))
    return fields


def check_job(job: dict,
              banned_headings: Optional[List[str]] = None,
              banned_places: Optional[List[str]] = None,
              forbidden_strings: Optional[List[str]] = None,
              forbidden_patterns: Optional[List[str]] = None,
              speakers: Optional[Dict[str, Any]] = None) -> List[dict]:
    if banned_headings is None:
        banned_headings = DEFAULT_BANNED_HEADINGS
    banned_places = banned_places or []
    forbidden_strings = forbidden_strings or []
    findings = []
    compiled_patterns = []
    for pat in forbidden_patterns or []:
        try:
            compiled_patterns.append(re.compile(pat))
        except re.error as e:
            findings.append({"field": "config.forbidden_patterns",
                             "kind": "invalid_pattern", "word": pat,
                             "text": str(e)[:80]})

    def scan(field: str, text: str):
        if not text:
            return
        for w in banned_headings:
            if w in text:
                findings.append({"field": field, "kind": "banned_heading",
                                 "word": w, "text": text[:80]})
        for w in banned_places:
            if w in text:
                findings.append({"field": field, "kind": "banned_place",
                                 "word": w, "text": text[:80]})
        for w in forbidden_strings:
            if w in text:
                findings.append({"field": field, "kind": "forbidden_string",
                                 "word": w, "text": text[:80]})
        for pat in compiled_patterns:
            if pat.search(text):
                findings.append({"field": field, "kind": "forbidden_pattern",
                                 "word": pat.pattern, "text": text[:80]})
        if EMAIL_RE.search(text):
            findings.append({"field": field, "kind": "email", "text": text[:80]})

    slides = job.get("slides", []) or []
    avan = job.get("avan", {}) or {}
    topics = avan.get("topics", []) or []

    effective = speakers if speakers is not None else load_effective_speakers(job)
    # 【name】 bracket form of the effective (merged) speaker name is banned,
    # same as the renderer's text-qa gate.
    forbidden_strings = list(forbidden_strings) + [
        f"【{c['name']}】" for c in effective.values()
        if isinstance(c, dict) and c.get("name")]
    for field, text in extract_text_fields(job, speakers=effective):
        scan(field, text)

    # Menu/body heading consistency: counts match, and a content token of
    # each topic appears in the corresponding slide heading (generic words
    # alone never count as agreement).
    if topics and len(topics) != len(slides):
        findings.append({"field": "avan.topics", "kind": "menu_count_mismatch",
                         "topics": len(topics), "slides": len(slides)})
    for i, (t, s) in enumerate(zip(topics, slides)):
        if not menu_body_agree(t, s):
            findings.append({"field": f"avan.topics[{i}]",
                             "kind": "menu_body_mismatch",
                             "topic": t, "slide_tag": s.get("tag", "")})
    return findings


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Heading gate: banned words + menu/body consistency on job.json")
    parser.add_argument("--speakers-config", default=None,
                        help="path to speakers config JSON (default: "
                             "config/speakers.json if present)")
    parser.add_argument("--kit-config", default=None,
                        help="path to kit config JSON (default: $MORNING_NEWS_KIT_CONFIG, "
                             "then config/kit.json, then config/kit.example.json)")
    parser.add_argument("jobs", nargs="+", help="job.json file(s) to check")
    args = parser.parse_args(argv)

    try:
        cfg = load_kit_config(args.kit_config)
    except (FileNotFoundError, ValueError) as e:
        print(f"[QA-GATE FAILED] {e}", file=sys.stderr)
        return 2
    banned_headings = _str_list(cfg.get("forbidden_headings"))
    banned_places = _str_list(cfg.get("forbidden_places"))
    forbidden_strings = _str_list(cfg.get("forbidden_strings"))
    forbidden_patterns = _str_list(cfg.get("forbidden_patterns"))

    overall = 0
    for path in args.jobs:
        try:
            job = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"file": path, "error": str(e)}, ensure_ascii=False))
            overall = 2
            continue
        try:
            effective = load_effective_speakers(
                job, speakers_config_path=args.speakers_config)
        except (FileNotFoundError, ValueError) as e:
            print(f"[QA-GATE FAILED] {e}", file=sys.stderr)
            return 2
        findings = check_job(job, banned_headings=banned_headings,
                             banned_places=banned_places,
                             forbidden_strings=forbidden_strings,
                             forbidden_patterns=forbidden_patterns,
                             speakers=effective)
        print(json.dumps({"file": path, "pass": not findings,
                          "findings": findings}, ensure_ascii=False, indent=1))
        if findings and overall == 0:
            overall = 1
    return overall


if __name__ == "__main__":
    sys.exit(main())
