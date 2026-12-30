#!/usr/bin/env python3
"""Shared bold Japanese font resolution for slides, motion FX and renderer.

Single source of truth so the font text-qa glyph-checks against is the
same font every drawing path renders with. Fixed-weight bold fonts are
preferred; variable fonts (``*-VF``) are last-resort candidates and are
pinned to their Bold instance, because Pillow otherwise opens them at
the minimum weight (Thin).
"""
import os
from pathlib import Path
from typing import Optional

from PIL import ImageFont

# Bold Japanese font candidates per OS. Override with
# $MORNING_NEWS_FONT_PATH (path to a .ttf/.otf/.ttc) or the font_path
# argument. Variable fonts stay at the end of each OS group.
JP_FONT_CANDIDATES = [
    # Linux (Debian/Ubuntu, Fedora, Arch, ...)
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKjp-Bold.otf",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf",
    "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
    "/usr/share/fonts/google-noto-vf/NotoSansCJK-VF.ttc",
    # macOS (Hiragino ships with the OS; Noto via manual/Homebrew install)
    "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
    "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
    "/System/Library/Fonts/Supplemental/ヒラギノ丸ゴ ProN W4.ttc",
    "/System/Library/Fonts/ヒラギノ丸ゴ ProN W4.ttc",
    "/Library/Fonts/NotoSansCJKjp-Bold.otf",
    "/Library/Fonts/NotoSansCJK-Bold.ttc",
    "~/Library/Fonts/NotoSansCJKjp-Bold.otf",
    "~/Library/Fonts/NotoSansCJK-Bold.ttc",
    "/Library/Fonts/NotoSansJP-Bold.otf",
    "~/Library/Fonts/NotoSansJP-Bold.otf",
    "/opt/homebrew/share/fonts/NotoSansCJKjp-Bold.otf",
    # Windows (fixed bold first; the variable font is last resort)
    r"C:\Windows\Fonts\NotoSansCJKjp-Bold.otf",
    r"C:\Windows\Fonts\BIZ-UDGothicB.ttc",
    r"C:\Windows\Fonts\YuGothB.ttc",
    r"C:\Windows\Fonts\meiryob.ttc",
    r"C:\Windows\Fonts\msgothic.ttc",
    r"C:\Windows\Fonts\NotoSansJP-VF.ttf",
]


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    try:
        font = ImageFont.truetype(str(path), size=size, index=0)
    except Exception:
        font = ImageFont.truetype(str(path), size=size)
    # Pin variable fonts to Bold; Pillow defaults to the minimum weight
    # (Thin). Fixed-weight fonts raise here and are left as-is.
    try:
        font.set_variation_by_name("Bold")
    except Exception:
        pass
    return font


def resolve_jp_font(size: int, font_path: Optional[str] = None) -> ImageFont.FreeTypeFont:
    """Resolve a bold Japanese font, failing loudly instead of tofu fallback.

    An explicit path (argument or $MORNING_NEWS_FONT_PATH) must exist and
    load; otherwise the shared candidate list is searched. If nothing is
    found, raise FileNotFoundError with install/override guidance rather
    than silently returning Pillow's default (non-Japanese) font.
    """
    explicit = font_path or os.environ.get("MORNING_NEWS_FONT_PATH")
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(
                f"Japanese font not found (explicitly specified): {path}. "
                "Check $MORNING_NEWS_FONT_PATH or unset it to auto-detect.")
        try:
            return _load_font(path, size)
        except Exception as e:
            raise FileNotFoundError(
                f"Japanese font could not be loaded: {path} ({e}). "
                "Check $MORNING_NEWS_FONT_PATH or unset it to auto-detect.") from e
    for cand in JP_FONT_CANDIDATES:
        path = Path(cand).expanduser()
        if path.is_file():
            try:
                return _load_font(path, size)
            except Exception:
                continue
    raise FileNotFoundError(
        "Japanese bold font not found. Install Noto Sans CJK JP "
        "(Linux: fonts-noto-cjk, macOS: Hiragino is preinstalled, "
        "Windows: Yu Gothic / BIZ UDGothic), or point "
        "$MORNING_NEWS_FONT_PATH at a Japanese .ttf/.otf/.ttc file, "
        "e.g. MORNING_NEWS_FONT_PATH=/path/to/NotoSansCJKjp-Bold.otf")


