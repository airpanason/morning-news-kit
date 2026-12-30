"""MP4 file integrity verification utility.

Provides a function to check that an MP4 file exists, has sufficient size,
contains both video and audio streams, and (optionally) matches an expected
duration derived from an audio manifest.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import List, Optional, Tuple


def verify_mp4_integrity(
    mp4_path: str,
    audio_manifest_path: Optional[str] = None,
    min_size_bytes: int = 1_000_000,
    allow_short: bool = False,
    min_duration_ratio: float = 0.95,
    expected_extra_sec: float = 0.0,
) -> Tuple[bool, List[str]]:
    """Verify the integrity of an MP4 file.

    Args:
        mp4_path: Path to the MP4 file to verify.
        audio_manifest_path: Optional path to a JSON manifest listing audio
            segments with ``duration_sec`` fields.
        min_size_bytes: Minimum acceptable file size in bytes.
        allow_short: If True, skip the size check and the duration check.
            Intended for short/sample videos, which are legitimately
            below the default 1,000,000-byte minimum.
        min_duration_ratio: Minimum ratio of actual duration to expected
            duration from the manifest.
        expected_extra_sec: Seconds added to the manifest total before
            the duration check, for OP avan / pauses / transitions,
            which the manifest (speech lines only) does not include.
            Job-dependent, so it defaults to 0; see --help.

    Returns:
        A tuple ``(ok, reasons)`` where *ok* is True when all checks pass and
        *reasons* is a list of human-readable failure descriptions (empty when
        *ok* is True).
    """
    reasons: List[str] = []

    # 1. File existence
    if not os.path.isfile(mp4_path):
        return (False, [f"file not found: {mp4_path}"])

    # 2. File size
    if not allow_short:
        try:
            file_size = os.path.getsize(mp4_path)
        except OSError as exc:
            reasons.append(f"cannot stat file: {exc}")
            return (False, reasons)
        if file_size < min_size_bytes:
            reasons.append(
                f"file size {file_size} bytes is below minimum {min_size_bytes} bytes; "
                "for a short/sample video re-run with --allow-short, or "
                "lower the threshold with --min-size <bytes>"
            )

    # 3. ffprobe stream checks
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        reasons.append("ffprobe not found on PATH")
    else:
        probe_ok = _check_streams(mp4_path, ffprobe, reasons)

    # 4. Duration check via manifest. An explicitly given manifest that
    # does not exist is a failure (likely a typo), never a silent skip.
    if audio_manifest_path is not None:
        if not os.path.isfile(audio_manifest_path):
            reasons.append(
                f"manifest file not found: {audio_manifest_path} "
                "(duration check cannot run; fix the --manifest path "
                "or omit --manifest)"
            )
        else:
            _check_duration(
                mp4_path,
                audio_manifest_path,
                ffprobe,
                allow_short,
                min_duration_ratio,
                reasons,
                expected_extra_sec=expected_extra_sec,
            )

    ok = len(reasons) == 0
    return (ok, reasons)


def _check_streams(
    mp4_path: str, ffprobe: str, reasons: List[str]
) -> bool:
    """Run ffprobe and verify at least one video and one audio stream exist."""
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-print_format", "json",
                "-show_streams",
                mp4_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        reasons.append(f"ffprobe execution failed: {exc}")
        return False

    if result.returncode != 0:
        reasons.append(
            f"ffprobe returned non-zero exit code {result.returncode}: "
            f"{result.stderr.strip()}"
        )
        return False

    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        reasons.append(f"ffprobe output is not valid JSON: {exc}")
        return False

    streams = data.get("streams", [])
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    if not has_video:
        reasons.append("no video stream found in file")
    if not has_audio:
        reasons.append("no audio stream found in file")

    return has_video and has_audio


def _check_duration(
    mp4_path: str,
    manifest_path: str,
    ffprobe: Optional[str],
    allow_short: bool,
    min_duration_ratio: float,
    reasons: List[str],
    expected_extra_sec: float = 0.0,
) -> None:
    """Check actual duration against expected duration from manifest."""
    # Load manifest
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (json.JSONDecodeError, ValueError) as exc:
        reasons.append(f"manifest JSON is malformed: {exc}")
        return
    except OSError as exc:
        reasons.append(f"cannot read manifest file: {exc}")
        return

    if not isinstance(manifest, list):
        reasons.append("manifest JSON is not a list")
        return

    expected_total = 0.0
    for item in manifest:
        if not isinstance(item, dict) or "duration_sec" not in item:
            reasons.append("manifest item missing 'duration_sec' field")
            return
        try:
            expected_total += float(item["duration_sec"])
        except (TypeError, ValueError):
            reasons.append("manifest item has non-numeric 'duration_sec'")
            return

    if expected_total <= 0:
        return

    # Get actual duration from ffprobe format
    if ffprobe is None:
        reasons.append("cannot check duration: ffprobe not available")
        return

    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-print_format", "json",
                "-show_format",
                mp4_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        reasons.append(f"ffprobe format query failed: {exc}")
        return

    if result.returncode != 0:
        reasons.append(
            f"ffprobe format query returned non-zero: {result.stderr.strip()}"
        )
        return

    try:
        fmt_data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        reasons.append(f"ffprobe format output is not valid JSON: {exc}")
        return

    duration_str = fmt_data.get("format", {}).get("duration")
    if duration_str is None:
        reasons.append("ffprobe did not report a duration")
        return

    try:
        actual_duration = float(duration_str)
    except (TypeError, ValueError):
        reasons.append(f"ffprobe reported non-numeric duration: {duration_str}")
        return

    if expected_extra_sec < 0:
        reasons.append(f"expected_extra_sec must be >= 0, got {expected_extra_sec}")
        return
    if not allow_short:
        expected_with_extra = expected_total + expected_extra_sec
        threshold = expected_with_extra * min_duration_ratio
        if actual_duration < threshold:
            reasons.append(
                f"actual duration {actual_duration:.2f}s is below expected "
                f"({expected_total:.2f}s speech + {expected_extra_sec:.2f}s "
                f"extra) * {min_duration_ratio} = {threshold:.2f}s; "
                "if this is a short/sample video, re-run with --allow-short"
            )


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser."""
    parser = argparse.ArgumentParser(
        description="Verify MP4 file integrity.",
        epilog=(
            "Defaults target a full-length episode: at least 1,000,000 "
            "bytes (~1 MB). A short/sample video (e.g. the bundled "
            "example, well under 1 MB) fails that size check by design; "
            "check it with --allow-short (skips size and duration) or a "
            "smaller --min-size. With --manifest, the expected duration "
            "is the sum of the manifest's duration_sec (speech lines "
            "only): OP avan, pauses and transitions are NOT included, "
            "so tail truncation within that margin can still pass. Add "
            "that margin with --expected-extra-sec (typical defaults: "
            "avan 2.6s + intro 0.5s + 0.15s lead + 0.3s per line gap + "
            "0.6s tail; exact values depend on the job). A --manifest "
            "path that does not exist is an error, not a skipped check."
        ),
    )
    parser.add_argument(
        "mp4_path",
        help="Path to the MP4 file to verify.",
    )
    parser.add_argument(
        "--allow-short",
        action="store_true",
        default=False,
        help="Skip size and duration checks (for short/sample videos "
             "below the default 1,000,000-byte minimum).",
    )
    parser.add_argument(
        "--manifest",
        type=str,
        default=None,
        help="Path to an audio manifest JSON file. Must exist if given; "
             "expected duration = sum of duration_sec (speech only, "
             "excluding OP avan/pauses; see --expected-extra-sec).",
    )
    parser.add_argument(
        "--min-size",
        type=int,
        default=1_000_000,
        help="Minimum file size in bytes (default: 1000000, ~1 MB; "
             "lower it or use --allow-short for short/sample videos).",
    )
    parser.add_argument(
        "--expected-extra-sec",
        type=float,
        default=0.0,
        help="Extra expected seconds beyond the manifest speech total "
             "(OP avan + pauses + transitions), added before the "
             "duration-ratio check (default: 0).",
    )
    return parser


def main() -> None:
    """Entry point for command-line usage."""
    parser = _build_parser()
    args = parser.parse_args()

    if args.expected_extra_sec < 0:
        parser.error("--expected-extra-sec must be >= 0")
    ok, reasons = verify_mp4_integrity(
        mp4_path=args.mp4_path,
        audio_manifest_path=args.manifest,
        min_size_bytes=args.min_size,
        allow_short=args.allow_short,
        expected_extra_sec=args.expected_extra_sec,
    )

    if ok:
        print(f"OK {args.mp4_path}")
        sys.exit(0)
    else:
        print(f"NG {args.mp4_path}")
        for reason in reasons:
            print(f" - {reason}")
        sys.exit(1)


if __name__ == "__main__":
    main()
