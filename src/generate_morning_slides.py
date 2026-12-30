#!/usr/bin/env python3
"""
generate_morning_slides.py
朝刊アバター（縦型 9:16 / 720x1280）標準スライド生成

- 背景・カードデザイン: ライトグリッド背景＋白カード（theme="light"）
- コンテンツ:
  1. 天気スライド: 4区分（午前／正午／午後／夜）× 地点の表形式。
     地点・天気・気温は job.json の weather_table.rows に書く（必須）。
     rows が無い weather_table はエラーになる（config/kit.json の
     weather_places は台本生成時の地点リスト用で、rows の代わりにはならない）。
     天気アイコン（ベクター描画）＋気温（℃）、凡例、メモ、出典（source）表示
  2. ニュース・話題スライド: セクション構成の白カード＋出典（source）表示
- テーマ色・レイアウト定数は config/kit.json の slide_theme で上書きできる
  （無ければ config/kit.example.json、それも無ければコード内既定値）

使い方:
  python src/generate_morning_slides.py --job examples/job.example.json
"""
import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from jp_font import JP_FONT_CANDIDATES, resolve_jp_font  # noqa: F401  (shared; see jp_font.py)


# ==============================================================================
# Light Grid Background
# ==============================================================================
LIGHT_ACCENT_MAP: Dict[Tuple[int, int, int], Tuple[int, int, int]] = {
    (56, 189, 248): (2, 132, 199),    # Sky -> Ocean Blue (#0284C7)
    (251, 191, 36): (217, 119, 6),    # Amber -> Warm Amber (#D97706)
    (52, 211, 153): (5, 150, 105),    # Emerald -> Deep Emerald (#059669)
    (167, 139, 250): (124, 58, 237),  # Violet -> Vivid Violet (#7C3AED)
    (244, 114, 182): (219, 39, 119),  # Pink -> Deep Pink (#DB2777)
}

DEFAULT_SLIDE_ACCENTS = [
    (2, 132, 199),   # Ocean Blue
    (5, 150, 105),   # Deep Emerald
    (217, 119, 6),   # Warm Amber
    (124, 58, 237),  # Vivid Violet
]

NO_LINE_START = set("。、．，・！？!?」』）〕】》〉…ー〜")

REPO_ROOT = SCRIPT_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"

# Theme defaults keep the current look. Override via config/kit.json
# "slide_theme" (see config/kit.example.json). Colors accept "#RRGGBB" or [r, g, b].
DEFAULT_THEME: Dict[str, Any] = {
    "accents": ["#0284C7", "#059669", "#D97706", "#7C3AED"],
    "background": "#F6FAFF",
    "grid_line": [203, 218, 236, 118],
    "grid_step": 64,
    "overlay_alpha": 218,
    "text": "#0F172A",
    "body_text": "#1E293B",
    "muted_text": "#475569",
    "card": [255, 255, 255, 248],
    "pad_x": 34,
    "safe_bottom_y": 785,
}


def _read_kit_config_file(path: Path) -> Dict[str, Any]:
    """Read one kit config file; any failure is an error, never a fallback."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Failed to parse kit config {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Kit config {path} must be a JSON object, got {type(data).__name__}")
    return data


def load_kit_config(kit_config_path: Optional[str] = None) -> Dict[str, Any]:
    """Load kit config, failing closed on any explicitly named file.

    Priority: --kit-config / $MORNING_NEWS_KIT_CONFIG (must exist and
    parse, else raise), then config/kit.json (must parse if present),
    then config/kit.example.json with an explicit stderr warning that
    slide_theme falls back to the example values.
    """
    explicit = kit_config_path or os.environ.get("MORNING_NEWS_KIT_CONFIG")
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(
                f"Kit config specified but not found: {path} "
                "(check --kit-config / MORNING_NEWS_KIT_CONFIG)"
            )
        return _read_kit_config_file(path)
    kit_json = CONFIG_DIR / "kit.json"
    if kit_json.is_file():
        return _read_kit_config_file(kit_json)
    example = CONFIG_DIR / "kit.example.json"
    if example.is_file():
        print(
            "[WARN] config/kit.json not found; falling back to "
            "config/kit.example.json for slide_theme. Copy "
            "config/kit.example.json to config/kit.json and configure it.",
            file=sys.stderr,
        )
        return _read_kit_config_file(example)
    print(
        "[WARN] Neither config/kit.json nor config/kit.example.json found; "
        "using built-in slide_theme defaults.",
        file=sys.stderr,
    )
    return {}


def load_slide_theme(kit_config_path: Optional[str] = None,
                     kit_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    theme = dict(DEFAULT_THEME)
    cfg = kit_cfg if kit_cfg is not None else load_kit_config(kit_config_path)
    override = cfg.get("slide_theme")
    if isinstance(override, dict):
        theme.update({k: v for k, v in override.items() if v is not None})
    return theme


def theme_color(theme: Dict[str, Any], key: str, alpha: Optional[int] = None) -> Tuple[int, ...]:
    raw = theme.get(key, DEFAULT_THEME.get(key))
    if isinstance(raw, (list, tuple)) and len(raw) >= 4 and alpha is None:
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    rgb = parse_color(raw, default=(2, 132, 199))
    return (*rgb, alpha) if alpha is not None else rgb


def theme_accents(theme: Dict[str, Any]) -> List[Tuple[int, int, int]]:
    raw = theme.get("accents") or DEFAULT_THEME["accents"]
    accents = [parse_color(c) for c in raw] if isinstance(raw, list) else []
    return accents or list(DEFAULT_SLIDE_ACCENTS)



def parse_color(val: Any, default: Tuple[int, int, int] = (2, 132, 199)) -> Tuple[int, int, int]:
    if val is None:
        return default
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        return (int(val[0]), int(val[1]), int(val[2]))
    if isinstance(val, str):
        c = val.strip().lstrip("#")
        if len(c) == 6:
            try:
                return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
            except ValueError:
                pass
    return default


def adapt_accent_for_light(rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    if rgb in LIGHT_ACCENT_MAP:
        return LIGHT_ACCENT_MAP[rgb]
    r, g, b = rgb
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    if lum > 175:
        return (max(0, int(r * 0.65)), max(0, int(g * 0.65)), max(0, int(b * 0.65)))
    return rgb


def make_light_grid_bg(
    W: int = 720,
    H: int = 1280,
    bg_image_path: Optional[str] = None,
    overlay_alpha: Optional[int] = None,
    grid_step: Optional[int] = None,
    theme: Optional[Dict[str, Any]] = None,
) -> Image.Image:
    theme = theme or dict(DEFAULT_THEME)
    if overlay_alpha is None:
        overlay_alpha = int(theme.get("overlay_alpha", 218))
    if grid_step is None:
        grid_step = int(theme.get("grid_step", 64))
    bg_rgb = theme_color(theme, "background")
    """Create a bright, clean soft-white & pale-sky grid background with gentle ambient glow."""
    if bg_image_path and os.path.exists(bg_image_path):
        bg = Image.open(bg_image_path).convert("RGBA").resize((W, H), Image.Resampling.LANCZOS)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=3.0))
        base = Image.alpha_composite(bg, Image.new("RGBA", (W, H), (*bg_rgb, overlay_alpha)))
    else:
        base = Image.new("RGBA", (W, H), (*bg_rgb, 255))

    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gld = ImageDraw.Draw(glow)
    gld.ellipse((int(W * 0.55), -int(H * 0.15), int(W * 1.25), int(H * 0.35)), fill=(56, 189, 248, 36))
    gld.ellipse((-int(W * 0.20), int(H * 0.52), int(W * 0.58), int(H * 1.05)), fill=(251, 191, 36, 30))
    gld.ellipse((int(W * 0.45), int(H * 0.56), int(W * 1.15), int(H * 1.10)), fill=(52, 211, 153, 24))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(radius=72)))

    grid_ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid_ov)
    line_col = theme_color(theme, "grid_line")  # type: ignore[assignment]
    for x in range(0, W, grid_step):
        gd.line((x, 0, x, H), fill=line_col, width=1)
    for y in range(0, H, grid_step):
        gd.line((0, y, W, y), fill=line_col, width=1)
    return Image.alpha_composite(base, grid_ov)


def _tokenize_for_wrap(para: str) -> List[str]:
    return [m.group(0) for m in re.finditer(r"[A-Za-z0-9]+(?:[._/%+-][A-Za-z0-9]+)*|.", para)]


def wrap_text_px(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> List[str]:
    lines: List[str] = []
    for para in str(text).split("\n"):
        if not para:
            lines.append("")
            continue
        cur = ""
        for tok in _tokenize_for_wrap(para):
            if not cur and lines and tok.isspace():
                continue
            if not cur and lines and len(tok) == 1 and tok in NO_LINE_START:
                prev = lines[-1]
                cut = len(prev)
                while cut > 0 and prev[cut - 1] in NO_LINE_START:
                    cut -= 1
                if cut > 1:
                    cut -= 1
                    lines[-1] = prev[:cut]
                    cur = prev[cut:] + tok
                else:
                    lines[-1] = prev + tok
                continue
            cand = cur + tok
            if draw.textlength(cand, font=font) <= max_width or not cur:
                cur = cand
            else:
                lines.append(cur)
                cur = tok.lstrip() if tok.isspace() else tok
        if cur:
            lines.append(cur)
    return lines


def draw_pill(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int, int],
    text_fill: Tuple[int, int, int, int] = (255, 255, 255, 255),
    pad_x: int = 18,
    pad_y: int = 8,
) -> Tuple[int, int, int, int]:
    x0, y0 = xy
    tb = draw.textbbox((0, 0), text, font=font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    pw = tw + pad_x * 2
    ph = th + pad_y * 2
    draw.rounded_rectangle((x0, y0, x0 + pw, y0 + ph), radius=ph // 2, fill=fill)
    draw.text((x0 + pad_x - tb[0], y0 + pad_y - tb[1]), text, font=font, fill=text_fill)
    return (x0, y0, x0 + pw, y0 + ph)


# ==============================================================================
# Weather Vector Icons (no emoji-tofu risk)
# ==============================================================================
WEATHER_KIND_LABELS = {
    "sunny": "晴れ",
    "night_clear": "夜晴れ",
    "partly_cloudy": "一部くもり",
    "cloudy": "くもり",
    "rain": "雨",
    "snow": "雪",
}
LEGEND_MAX_ITEMS = 3


def normalize_weather_kind(raw: str, is_night: bool = False) -> str:
    s = str(raw or "").strip()
    if s in WEATHER_KIND_LABELS:
        return s
    if any(k in s for k in ("雪", "❄", "snow")):
        return "snow"
    if any(k in s for k in ("雷", "⚡", "storm")):
        return "rain"
    if any(k in s for k in ("雨", "☔", "☂", "rain")):
        return "rain"
    if any(k in s for k in ("一部くもり", "晴時々曇", "曇時々晴", "⛅", "🌤", "partly")):
        return "partly_cloudy"
    if any(k in s for k in ("くもり", "曇", "☁", "cloudy")):
        return "cloudy"
    if any(k in s for k in ("夜晴", "月", "🌙", "moon")):
        return "night_clear"
    if any(k in s for k in ("晴", "☀", "clear", "sunny")):
        return "night_clear" if is_night else "sunny"
    return "partly_cloudy"


def draw_weather_icon(draw: ImageDraw.ImageDraw, kind: str, cx: int, cy: int, size: int = 24, bg_fill: Tuple[int, int, int, int] = (255, 255, 255, 255)) -> None:
    r = size // 2
    sun_col = (245, 158, 11, 255)      # Warm Amber
    moon_col = (234, 179, 8, 255)      # Golden Moon
    cloud_col = (148, 163, 184, 255)   # Slate Cloud
    cloud_hi = (226, 232, 240, 255)
    rain_col = (2, 132, 199, 255)      # Ocean Blue
    snow_col = (56, 189, 248, 255)

    if kind == "sunny":
        cr = max(4, int(r * 0.48))
        draw.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=sun_col)
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            x1 = cx + int(math.cos(rad) * (cr + 2))
            y1 = cy + int(math.sin(rad) * (cr + 2))
            x2 = cx + int(math.cos(rad) * (r - 1))
            y2 = cy + int(math.sin(rad) * (r - 1))
            draw.line((x1, y1, x2, y2), fill=sun_col, width=2)
    elif kind == "night_clear":
        mr = max(5, int(r * 0.72))
        draw.ellipse((cx - mr, cy - mr, cx + mr, cy + mr), fill=moon_col)
        # Carve crescent with row background fill
        off = max(3, int(mr * 0.55))
        draw.ellipse((cx - mr + off, cy - mr - int(mr * 0.25), cx + mr + off, cy + mr - int(mr * 0.25)), fill=bg_fill)
    elif kind == "partly_cloudy":
        # Small sun behind
        sx, sy, sr = cx - int(r * 0.28), cy - int(r * 0.26), max(4, int(r * 0.38))
        draw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=sun_col)
        # Cloud in front
        draw.ellipse((cx - int(r * 0.45), cy - int(r * 0.12), cx + int(r * 0.25), cy + int(r * 0.45)), fill=cloud_col)
        draw.ellipse((cx - int(r * 0.10), cy - int(r * 0.26), cx + int(r * 0.55), cy + int(r * 0.42)), fill=cloud_col)
        draw.rounded_rectangle((cx - int(r * 0.65), cy + int(r * 0.05), cx + int(r * 0.68), cy + int(r * 0.48)), radius=5, fill=cloud_hi, outline=cloud_col, width=1)
    elif kind == "cloudy":
        draw.ellipse((cx - int(r * 0.48), cy - int(r * 0.34), cx + int(r * 0.18), cy + int(r * 0.30)), fill=cloud_col)
        draw.ellipse((cx - int(r * 0.05), cy - int(r * 0.42), cx + int(r * 0.58), cy + int(r * 0.28)), fill=cloud_col)
        draw.rounded_rectangle((cx - int(r * 0.72), cy - int(r * 0.06), cx + int(r * 0.72), cy + int(r * 0.42)), radius=6, fill=cloud_hi, outline=cloud_col, width=1)
    elif kind == "rain":
        draw.ellipse((cx - int(r * 0.45), cy - int(r * 0.48), cx + int(r * 0.15), cy + int(r * 0.08)), fill=cloud_col)
        draw.ellipse((cx - int(r * 0.05), cy - int(r * 0.54), cx + int(r * 0.55), cy + int(r * 0.08)), fill=cloud_col)
        draw.rounded_rectangle((cx - int(r * 0.68), cy - int(r * 0.22), cx + int(r * 0.68), cy + int(r * 0.16)), radius=5, fill=cloud_hi, outline=cloud_col, width=1)
        for dx in (-int(r * 0.36), 0, int(r * 0.36)):
            draw.line((cx + dx, cy + int(r * 0.24), cx + dx - 3, cy + int(r * 0.68)), fill=rain_col, width=2)
    elif kind == "snow":
        for deg in (0, 60, 120):
            rad = math.radians(deg)
            dx = int(math.cos(rad) * (r * 0.68))
            dy = int(math.sin(rad) * (r * 0.68))
            draw.line((cx - dx, cy - dy, cx + dx, cy + dy), fill=snow_col, width=2)


# ==============================================================================
# Slide Renderer
# ==============================================================================
def render_morning_slide(
    sc: Dict[str, Any],
    idx: int,
    total: int,
    out_path: Path,
    W: int = 720,
    H: int = 1280,
    theme: Optional[Dict[str, Any]] = None,
) -> Path:
    """
    Render one 9:16 portrait morning slide in light-grid format.

    Supported fields on each slide dict `sc`:
      - tag: str (e.g. "01 / 本日の天気（2026-12-07 月）")
      - badge: str (optional right-top pill, e.g. "夜まで傘いらず")
      - title: str (main headline)
      - accent: str | [r, g, b]
      - weather_table: dict (for slide 01 weather table)
          {
            "columns": ["午前", "正午", "午後", "夜"],
            "sub_headers": ["朝〜昼前", "12時前後", "昼〜夕方", "帰宅時間"],
            "rows": [
              {"region": "東京", "cells": [{"weather": "☀", "temp": "12"}, ...]},
              ...
            ],
            "legend": [{"kind": "sunny", "label": "晴れ"}],  # optional; omitted = auto-built from rows, max 3 drawn (+ほかN件)
            "memo_title": "お出かけメモ",
            "memo_bullets": ["...", "..."]
          }
      - sections: list of {"title": str, "bullets": list[str], "accent": str}
      - bullets: list[str] (fallback if sections is omitted)
      - callout: str | {"text": str, "accent": str}
      - source: str (optional citation line, e.g. "出典: ...")
    """
    theme = theme or load_slide_theme()
    accents = theme_accents(theme)
    raw_acc = parse_color(sc.get("accent"), default=accents[idx % len(accents)])
    accent = adapt_accent_for_light(raw_acc)
    text_col = theme_color(theme, "text", alpha=255)
    body_col = theme_color(theme, "body_text", alpha=255)
    muted_col = theme_color(theme, "muted_text", alpha=255)
    card_col = theme_color(theme, "card")

    canvas = make_light_grid_bg(W, H, bg_image_path=sc.get("bg_image"), theme=theme)
    draw = ImageDraw.Draw(canvas)

    # Top accent bar
    draw.rectangle((0, 0, W, 8), fill=(*accent, 255))

    pad_x = int(theme.get("pad_x", 34))
    y = 100

    # Top row: Tag pill (left) + badge / Page number (right)
    tag_txt = str(sc.get("tag") or f"{idx + 1:02d} / TOPIC").strip()
    f_tag = resolve_jp_font(22)
    tag_box = draw_pill(draw, (pad_x, y), tag_txt, f_tag, fill=(*accent, 255))

    page_txt = f"{idx + 1:02d} / {total:02d}"
    f_page = resolve_jp_font(21)
    pb = draw.textbbox((0, 0), page_txt, font=f_page)
    page_x = W - pad_x - (pb[2] - pb[0])
    page_y = y + ((tag_box[3] - tag_box[1]) - (pb[3] - pb[1])) // 2 - pb[1]
    draw.text((page_x, page_y), page_txt, font=f_page, fill=muted_col)

    badge_txt = str(sc.get("badge") or "").strip()
    if badge_txt:
        f_badge = resolve_jp_font(17)
        bb = draw.textbbox((0, 0), badge_txt, font=f_badge)
        bw = (bb[2] - bb[0]) + 22
        bh = (bb[3] - bb[1]) + 10
        bx = page_x - bw - 10
        by = y + ((tag_box[3] - tag_box[1]) - bh) // 2
        if bx > tag_box[2] + 6:
            draw.rounded_rectangle(
                (bx, by, bx + bw, by + bh),
                radius=bh // 2,
                fill=(255, 255, 255, 235),
                outline=(*accent, 190),
                width=2,
            )
            draw.text((bx + 11 - bb[0], by + 5 - bb[1]), badge_txt, font=f_badge, fill=(*accent, 255))

    y = tag_box[3] + 14

    # Main Title (bold dark slate, auto-fit up to 2 lines)
    title_txt = str(sc.get("title") or "").strip()
    max_title_w = W - pad_x * 2
    f_title = resolve_jp_font(38)
    title_lines = wrap_text_px(draw, title_txt, f_title, max_title_w)
    if len(title_lines) > 2:
        f_title = resolve_jp_font(32)
        title_lines = wrap_text_px(draw, title_txt, f_title, max_title_w)[:2]

    for ln in title_lines:
        draw.text((pad_x, y), ln, font=f_title, fill=text_col)
        tb = draw.textbbox((0, 0), ln or "あ", font=f_title)
        y += (tb[3] - tb[1]) + 8

    y += 10

    # Safe vertical bounds: keep all slide content above y=785 (avatars y>=804, subtitles y>=984)
    safe_bottom_y = int(theme.get("safe_bottom_y", 785))
    source_txt = str(sc.get("source") or "").strip()
    source_reserve = 28 if source_txt else 0

    card_x0 = pad_x
    card_x1 = W - pad_x
    card_y0 = y

    wt = sc.get("weather_table")
    if isinstance(wt, dict) and not wt.get("rows"):
        raise ValueError(
            "weather_table.rows is required and must be a non-empty list "
            '(e.g. [{"region": "東京", "cells": [{"weather": "晴れ", '
            '"temp": "12"}, ...]}]). config/kit.json weather_places is a '
            "place list for script generation and does not substitute "
            "for rows; write that day's places/weather/temps in rows, "
            "or remove weather_table entirely."
        )
    if isinstance(wt, dict) and wt.get("rows"):
        # ------------------------------------------------------------------
        # Weather Table Layout (Morning 4-period table + memo + source)
        # ------------------------------------------------------------------
        # Compute exact required card height so memo box fits tightly without dead space
        cols = wt.get("columns") or ["午前", "正午", "午後", "夜"]
        sub_headers = wt.get("sub_headers") or ["朝〜昼前", "12時前後", "昼〜夕方", "帰宅時間"]
        rows = wt.get("rows") or []
        memo_bullets = [str(b).strip() for b in (wt.get("memo_bullets") or []) if str(b).strip()]
        memo_title = str(wt.get("memo_title") or "お出かけメモ").strip()

        inner_x0 = card_x0 + 16
        inner_x1 = card_x1 - 16
        inner_w = inner_x1 - inner_x0
        hdr_h = 54
        row_h = 52 if len(rows) <= 4 else 44
        leg_h = 34

        f_mb = resolve_jp_font(22)
        memo_wrapped: List[List[str]] = []
        memo_lines_cnt = 0
        for b_txt in memo_bullets:
            b_str = b_txt if b_txt.startswith("・") else f"・{b_txt}"
            wl = wrap_text_px(draw, b_str, f_mb, inner_w - 36)
            memo_wrapped.append(wl)
            memo_lines_cnt += len(wl)
        memo_box_h = (44 + memo_lines_cnt * 28 + max(0, len(memo_wrapped) - 1) * 3 + 10) if memo_wrapped else 0

        needed_card_h = 12 + hdr_h + 2 + len(rows[:5]) * row_h + 8 + leg_h + (10 + memo_box_h if memo_box_h else 0) + 12
        card_y1 = min(safe_bottom_y - source_reserve, card_y0 + needed_card_h)

        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        shd = ImageDraw.Draw(shadow)
        shd.rounded_rectangle((card_x0 + 3, card_y0 + 5, card_x1 + 3, card_y1 + 5), radius=20, fill=(148, 163, 184, 52))
        canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(radius=4)))
        draw = ImageDraw.Draw(canvas)

        draw.rounded_rectangle(
            (card_x0, card_y0, card_x1, card_y1),
            radius=20,
            fill=card_col,
            outline=(*accent, 220),
            width=3,
        )

        ty = card_y0 + 14

        reg_col_w = 112
        val_col_w = (inner_w - reg_col_w) // max(1, len(cols))

        hdr_h = 54
        draw.rounded_rectangle((inner_x0, ty, inner_x1, ty + hdr_h), radius=12, fill=(*accent, 255))
        f_hdr = resolve_jp_font(23)
        f_subh = resolve_jp_font(15)

        # Region header
        rb = draw.textbbox((0, 0), "地域", font=f_hdr)
        draw.text((inner_x0 + (reg_col_w - (rb[2] - rb[0])) // 2, ty + (hdr_h - (rb[3] - rb[1])) // 2 - rb[1]), "地域", font=f_hdr, fill=(255, 255, 255, 255))

        for c_i, col_lbl in enumerate(cols):
            cx_left = inner_x0 + reg_col_w + c_i * val_col_w
            cx_mid = cx_left + val_col_w // 2
            cb = draw.textbbox((0, 0), str(col_lbl), font=f_hdr)
            draw.text((cx_mid - (cb[2] - cb[0]) // 2, ty + 8 - cb[1]), str(col_lbl), font=f_hdr, fill=(255, 255, 255, 255))
            if c_i < len(sub_headers) and sub_headers[c_i]:
                sb = draw.textbbox((0, 0), str(sub_headers[c_i]), font=f_subh)
                draw.text((cx_mid - (sb[2] - sb[0]) // 2, ty + 37 - sb[1]), str(sub_headers[c_i]), font=f_subh, fill=(224, 242, 254, 255))

        ty += hdr_h + 2
        f_reg = resolve_jp_font(25)
        f_temp = resolve_jp_font(27)

        for r_i, row in enumerate(rows[:5]):
            r_y0 = ty + r_i * row_h
            r_y1 = r_y0 + row_h
            bg_row = (248, 250, 252, 255) if r_i % 2 == 1 else (255, 255, 255, 255)
            draw.rectangle((inner_x0 + 2, r_y0, inner_x1 - 2, r_y1), fill=bg_row)
            draw.line((inner_x0 + 4, r_y1, inner_x1 - 4, r_y1), fill=(226, 232, 240, 255), width=1)

            reg_name = str(row.get("region") or "")
            rgb_box = draw.textbbox((0, 0), reg_name, font=f_reg)
            draw.text(
                (inner_x0 + (reg_col_w - (rgb_box[2] - rgb_box[0])) // 2, r_y0 + (row_h - (rgb_box[3] - rgb_box[1])) // 2 - rgb_box[1]),
                reg_name,
                font=f_reg,
                fill=(15, 23, 42, 255),
            )

            cells = row.get("cells") or []
            for c_i in range(len(cols)):
                cx_left = inner_x0 + reg_col_w + c_i * val_col_w
                draw.line((cx_left, r_y0 + 6, cx_left, r_y1 - 6), fill=(226, 232, 240, 255), width=1)
                cell = cells[c_i] if c_i < len(cells) else {}
                w_raw = cell.get("weather", "") if isinstance(cell, dict) else str(cell)
                t_raw = str(cell.get("temp", "")).strip() if isinstance(cell, dict) else ""
                is_night = (c_i == len(cols) - 1) or ("夜" in str(cols[c_i]))
                kind = normalize_weather_kind(w_raw, is_night=is_night)

                cy_mid = r_y0 + row_h // 2
                if t_raw:
                    t_disp = t_raw.rstrip("℃")
                    tb = draw.textbbox((0, 0), t_disp, font=f_temp)
                    tw = tb[2] - tb[0]
                    icon_sz = 28
                    total_w = icon_sz + 8 + tw
                    sx = cx_left + (val_col_w - total_w) // 2
                    draw_weather_icon(draw, kind, sx + icon_sz // 2, cy_mid, size=icon_sz, bg_fill=bg_row)
                    draw.text((sx + icon_sz + 8, cy_mid - (tb[3] - tb[1]) // 2 - tb[1]), t_disp, font=f_temp, fill=text_col)
                else:
                    draw_weather_icon(draw, kind, cx_left + val_col_w // 2, cy_mid, size=30, bg_fill=bg_row)

        ty += len(rows[:5]) * row_h + 10

        # Legend bar
        draw.rounded_rectangle((inner_x0, ty, inner_x1, ty + leg_h), radius=10, fill=(241, 245, 249, 255), outline=(203, 213, 225, 255), width=1)
        legend_items = wt.get("legend")
        if not legend_items:
            # No legend specified: build one from the weather actually in
            # the displayed table (first-seen order), so it cannot drift
            # from the cells. Empty cells contribute nothing.
            seen_kinds: List[str] = []
            for row in rows[:5]:
                for c_i, cell in enumerate(row.get("cells") or []):
                    w_raw = cell.get("weather", "") if isinstance(cell, dict) else str(cell)
                    if not str(w_raw or "").strip():
                        continue
                    is_night = (c_i == len(cols) - 1) or ("夜" in str(cols[c_i])) if c_i < len(cols) else False
                    kind = normalize_weather_kind(w_raw, is_night=is_night)
                    if kind not in seen_kinds:
                        seen_kinds.append(kind)
            legend_items = [
                {"kind": k, "label": WEATHER_KIND_LABELS[k]} for k in seen_kinds
            ]
        legend_items = [it for it in legend_items if isinstance(it, dict)]
        omitted = legend_items[LEGEND_MAX_ITEMS:]
        if omitted:
            print(
                f"[WARN] Weather legend has {len(legend_items)} items; only "
                f"the first {LEGEND_MAX_ITEMS} are drawn, omitting: "
                + ", ".join(str(it.get("label") or it.get("kind")) for it in omitted),
                file=sys.stderr,
            )
        f_leg = resolve_jp_font(19)
        lx = inner_x0 + 16
        ly_mid = ty + leg_h // 2
        for l_item in legend_items[:LEGEND_MAX_ITEMS]:
            lk = normalize_weather_kind(l_item.get("kind", "sunny"))
            ll = str(l_item.get("label") or WEATHER_KIND_LABELS.get(lk, ""))
            draw_weather_icon(draw, lk, lx + 11, ly_mid, size=20)
            lx += 26
            lb = draw.textbbox((0, 0), ll, font=f_leg)
            draw.text((lx, ly_mid - (lb[3] - lb[1]) // 2 - lb[1]), ll, font=f_leg, fill=(51, 65, 85, 255))
            lx += (lb[2] - lb[0]) + 18
        if omitted:
            more_txt = f"ほか{len(omitted)}件"
            mb = draw.textbbox((0, 0), more_txt, font=f_leg)
            draw.text((lx, ly_mid - (mb[3] - mb[1]) // 2 - mb[1]), more_txt, font=f_leg, fill=(51, 65, 85, 255))

        unit_txt = "|  数字：気温（℃）"
        ub = draw.textbbox((0, 0), unit_txt, font=f_leg)
        draw.text((inner_x1 - 16 - (ub[2] - ub[0]), ly_mid - (ub[3] - ub[1]) // 2 - ub[1]), unit_txt, font=f_leg, fill=(2, 132, 199, 255))

        ty += leg_h + 12

        # Memo box inside card
        if memo_wrapped and ty + 60 < card_y1 - 10:
            memo_y0 = ty
            memo_y1 = card_y1 - 14
            draw.rounded_rectangle((inner_x0, memo_y0, inner_x1, memo_y1), radius=14, fill=(240, 249, 255, 255), outline=(186, 230, 253, 255), width=2)
            draw.rounded_rectangle((inner_x0, memo_y0 + 10, inner_x0 + 6, memo_y1 - 10), radius=3, fill=(*accent, 255))

            my = memo_y0 + 12
            f_mt = resolve_jp_font(24)
            draw.text((inner_x0 + 18, my), memo_title, font=f_mt, fill=(*accent, 255))
            my += 34

            for wl in memo_wrapped:
                for l_i, ln in enumerate(wl):
                    if my + 26 > memo_y1 - 2:  # 末行が数px不足でクリップされないようガードを緩和
                        break
                    draw.text((inner_x0 + 18 + (0 if l_i == 0 else 20), my), ln, font=f_mb, fill=body_col)
                    my += 28
                my += 3

    else:
        # ------------------------------------------------------------------
        # Standard News / Topic Sections Layout
        # ------------------------------------------------------------------
        sections = sc.get("sections")
        if not isinstance(sections, list) or not sections:
            raw_bullets = sc.get("bullets") or []
            sections = [{"title": "", "bullets": raw_bullets}] if raw_bullets else []

        callout = sc.get("callout")
        has_callout = bool(callout and (isinstance(callout, str) and callout.strip() or isinstance(callout, dict) and str(callout.get("text", "")).strip()))

        callout_h = 0
        callout_lines: List[str] = []
        f_call = resolve_jp_font(23)
        if has_callout:
            call_txt = callout.strip() if isinstance(callout, str) else str(callout.get("text", "")).strip()
            callout_lines = wrap_text_px(draw, call_txt, f_call, W - pad_x * 2 - 40)[:2]
            callout_h = 24 + len(callout_lines) * 31

        max_card_y1 = safe_bottom_y - source_reserve - (callout_h + 12 if has_callout else 0)

        sec_pad_x = 22
        sec_inner_w = (card_x1 - card_x0) - sec_pad_x * 2
        f_sec_title = resolve_jp_font(26)
        f_bullet = resolve_jp_font(25)
        bullet_lh = 35

        def _measure_sections(f_bul: ImageFont.FreeTypeFont, lh: int, sec_gap: int) -> Tuple[int, List[Dict[str, Any]]]:
            cur_h = 22
            measured: List[Dict[str, Any]] = []
            for s_i, sec in enumerate(sections):
                stitle = str(sec.get("title") or "").strip()
                sbullets = [str(b).strip() for b in (sec.get("bullets") or []) if str(b).strip()]
                s_acc = adapt_accent_for_light(parse_color(sec.get("accent"), default=accent))
                if stitle:
                    cur_h += 42
                wrapped_bullets: List[List[str]] = []
                for b_txt in sbullets:
                    b_str = b_txt if b_txt.startswith("・") else f"・{b_txt}"
                    w_lines = wrap_text_px(draw, b_str, f_bul, sec_inner_w - 14)
                    wrapped_bullets.append(w_lines)
                    cur_h += len(w_lines) * lh + 7
                measured.append({"title": stitle, "accent": s_acc, "wrapped_bullets": wrapped_bullets})
                if s_i < len(sections) - 1:
                    cur_h += sec_gap
            cur_h += 18
            return cur_h, measured

        needed_h, measured_secs = _measure_sections(f_bullet, bullet_lh, 20)
        avail_h = max(220, max_card_y1 - card_y0)
        if needed_h > avail_h:
            f_bullet = resolve_jp_font(22)
            bullet_lh = 30
            needed_h, measured_secs = _measure_sections(f_bullet, bullet_lh, 14)
        if needed_h > avail_h:
            f_bullet = resolve_jp_font(19)
            bullet_lh = 26
            needed_h, measured_secs = _measure_sections(f_bullet, bullet_lh, 10)

        card_y1 = min(max_card_y1, max(card_y0 + 180, card_y0 + needed_h))

        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        shd = ImageDraw.Draw(shadow)
        shd.rounded_rectangle((card_x0 + 3, card_y0 + 5, card_x1 + 3, card_y1 + 5), radius=20, fill=(148, 163, 184, 52))
        canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(radius=4)))
        draw = ImageDraw.Draw(canvas)

        draw.rounded_rectangle(
            (card_x0, card_y0, card_x1, card_y1),
            radius=20,
            fill=card_col,
            outline=(*accent, 220),
            width=3,
        )

        cy = card_y0 + 20
        for s_i, m_sec in enumerate(measured_secs):
            if cy >= card_y1 - 22:
                break
            s_acc = m_sec["accent"]
            if m_sec["title"]:
                draw.rounded_rectangle((card_x0 + sec_pad_x, cy + 4, card_x0 + sec_pad_x + 6, cy + 30), radius=3, fill=(*s_acc, 255))
                draw.text((card_x0 + sec_pad_x + 16, cy), m_sec["title"], font=f_sec_title, fill=(*s_acc, 255))
                cy += 42
            for w_lines in m_sec["wrapped_bullets"]:
                for l_i, ln in enumerate(w_lines):
                    if cy + bullet_lh > card_y1 - 10:
                        break
                    x_off = 0 if l_i == 0 else 22
                    draw.text((card_x0 + sec_pad_x + 8 + x_off, cy), ln, font=f_bullet, fill=body_col)
                    cy += bullet_lh
                cy += 7
            if s_i < len(measured_secs) - 1 and cy + 14 < card_y1 - 22:
                cy += 3
                draw.line((card_x0 + sec_pad_x, cy, card_x1 - sec_pad_x, cy), fill=(226, 232, 240, 255), width=2)
                cy += 12

        if has_callout and callout_lines:
            cy0 = card_y1 + 12
            cy1 = min(safe_bottom_y - source_reserve, cy0 + callout_h)
            call_acc = (217, 119, 6)
            if isinstance(callout, dict) and callout.get("accent"):
                call_acc = adapt_accent_for_light(parse_color(callout.get("accent"), default=call_acc))
            draw.rounded_rectangle(
                (card_x0, cy0, card_x1, cy1),
                radius=14,
                fill=(254, 243, 199, 245),
                outline=(*call_acc, 220),
                width=2,
            )
            ty = cy0 + 11
            for ln in callout_lines:
                draw.text((card_x0 + 20, ty), ln, font=f_call, fill=(146, 64, 14, 255))
                ty += 31
            card_y1 = cy1

    # Source / Citation line at bottom of content area (if provided)
    if source_txt:
        f_src = resolve_jp_font(16)
        src_y = min(safe_bottom_y - 22, card_y1 + 6)
        # Auto-fit onto 1 line if slightly wide
        max_src_w = W - pad_x * 2
        if draw.textlength(source_txt, font=f_src) > max_src_w:
            f_src = resolve_jp_font(14)
        draw.text((pad_x + 4, src_y), source_txt, font=f_src, fill=muted_col)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, format="PNG", optimize=True)
    return out_path


def generate_from_job(job_path: Path, W: int = 720, H: int = 1280,
                      kit_config_path: Optional[str] = None) -> List[Path]:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    slides = job.get("slides") or []
    job_dir = job_path.parent
    kit_cfg = load_kit_config(kit_config_path)
    theme = load_slide_theme(kit_cfg=kit_cfg)
    # rows is required (see render_morning_slide); validate all slides
    # before writing any, so a half-generated set is not left behind
    # looking usable.
    for idx, sc in enumerate(slides):
        wt = sc.get("weather_table") if isinstance(sc, dict) else None
        if isinstance(wt, dict) and not wt.get("rows"):
            raise ValueError(
                f"slides[{idx}].weather_table.rows is required and must "
                "be a non-empty list; config/kit.json weather_places "
                "does not substitute for rows."
            )
    outputs: List[Path] = []
    total = len(slides)
    for idx, sc in enumerate(slides):
        sc = dict(sc)
        bg_image = sc.get("bg_image")
        if bg_image and not Path(str(bg_image)).is_absolute():
            for cand in (job_dir / str(bg_image), REPO_ROOT / str(bg_image)):
                if cand.exists():
                    sc["bg_image"] = str(cand)
                    break
        rel = sc.get("image_path") or f"slides/slide_{idx + 1:02d}.png"
        out_p = job_dir / rel
        render_morning_slide(sc, idx, total, out_p, W=W, H=H, theme=theme)
        outputs.append(out_p)
        print(f"[MORNING-SLIDES] Generated {out_p} ({W}x{H}, theme=light)")
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate 9:16 light-grid morning avatar slides.")
    parser.add_argument("--job", required=True, help="Path to job.json")
    parser.add_argument("--width", type=int, default=720)
    parser.add_argument("--height", type=int, default=1280)
    parser.add_argument("--kit-config", default=None,
                        help="Path to kit config; if given it must exist and parse (default: config/kit.json, else kit.example.json with a warning)")
    args = parser.parse_args()
    job_path = Path(args.job).resolve()
    if not job_path.exists():
        print(f"Error: job.json not found: {job_path}", file=sys.stderr)
        return 1
    try:
        generate_from_job(job_path, W=args.width, H=args.height, kit_config_path=args.kit_config)
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
