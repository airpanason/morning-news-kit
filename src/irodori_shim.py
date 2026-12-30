#!/usr/bin/env python3
"""
irodori_shim.py
irodori-tts (irodori-cpu) を AivisSpeech/VOICEVOX 互換APIに見せる変換層。

キット本体 (render_local_avatar.py) は HTTP の
  POST /audio_query?text=&speaker=<style_id>  -> JSON
  POST /synthesis?speaker=<style_id>          -> WAV bytes
  GET  /speakers                              -> 話者一覧
を前提にしています。irodori-cpu はこのAPIを持たず、参照音声ファイル
(.voice.gguf) と CLI (`say`) でWAVを生成します。このシムはその間を
変換し、キット側を無変更で irodori 経路に切り替えられるようにします。

既定の音声経路は AivisSpeech です。これは選択肢の追加であり、
本番経路の置き換えではありません。

使い方:
  1. config/irodori.example.json を config/irodori.json にコピーし、
     irodori-cpu の実行ファイルと style_id -> voice ファイルの対応を書く
     (config/irodori.json は .gitignore 対象。実パスを公開しない)
  2. python src/irodori_shim.py --port 10102
  3. キット側は --base-url http://127.0.0.1:10102 で向ける

失敗時はフェイルクローズです。未設定の style_id、合成失敗、
空・不正なWAVでは HTTP エラーを返し、無音や空WAVは返しません。
speedScale 等は audio_query のJSONに保持しますが、irodori 側に
対応する制御がないため合成には反映されません (docs/voice-irodori.md)。
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "irodori.json"


class ShimError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def load_config(path: Path) -> Dict[str, Any]:
    """設定を読む。無ければ空設定 (合成時に明示エラーになる)。"""
    if not path.exists():
        return {"voices": {}}
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ShimError(500, f"irodori config を読めません: {path}: {e}") from e
    if not isinstance(cfg, dict):
        raise ShimError(500, f"irodori config はJSONオブジェクトである必要があります: {path}")
    voices = cfg.get("voices") or {}
    if not isinstance(voices, dict):
        raise ShimError(500, "irodori config の voices はオブジェクトである必要があります")
    for key, entry in voices.items():
        try:
            int(key)
        except (TypeError, ValueError):
            raise ShimError(500, f"irodori config の voices キーは整数である必要があります: {key!r}")
        if not isinstance(entry, (str, dict)):
            raise ShimError(500, f"style_id={key} の設定は文字列かオブジェクトである必要があります")
    cfg["voices"] = voices
    return cfg


def resolve_voice(cfg: Dict[str, Any], style_id: str) -> Dict[str, Any]:
    entry = (cfg.get("voices") or {}).get(str(style_id))
    if not entry:
        raise ShimError(
            400,
            f"style_id={style_id} は irodori config に未設定です。"
            "config/irodori.json の voices に対応を書いてください",
        )
    if isinstance(entry, str):
        entry = {"voice": entry}
    if not entry.get("voice"):
        raise ShimError(500, f"style_id={style_id} の voice ファイルが未設定です")
    return entry


def synthesize(cfg: Dict[str, Any], style_id: str, text: str) -> bytes:
    if not text.strip():
        raise ShimError(400, "text が空です")
    entry = resolve_voice(cfg, style_id)
    command = cfg.get("command") or "irodori-cpu"
    model = entry.get("model") or cfg.get("model") or "irodori-tts-v5-mf"
    threads = str(entry.get("threads") or cfg.get("threads") or 2)
    with tempfile.TemporaryDirectory(prefix="irodori-shim-") as td:
        out = Path(td) / "out.wav"
        cmd = [
            command, "say", model,
            "--voice", str(entry["voice"]),
            "--threads", threads,
            f"--text={text}",
            "-o", str(out),
        ]
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=float(cfg.get("timeout_sec") or 170), env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ShimError(502, f"irodori の実行に失敗しました: {e}") from e
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise ShimError(502, f"irodori 合成が失敗しました (rc={proc.returncode}): {tail}")
        if not out.exists() or out.stat().st_size == 0:
            raise ShimError(502, "irodori がWAVを生成しませんでした")
        data = out.read_bytes()
    # 不正・空・無音のWAVを黙って渡さない
    try:
        with wave.open(__import__("io").BytesIO(data), "rb") as wf:
            if wf.getnframes() == 0:
                raise ShimError(502, "irodori が空のWAVを返しました")
            frames = wf.readframes(wf.getnframes())
            width = wf.getsampwidth()
            if width == 1:
                peak = max((abs(b - 128) for b in frames), default=0)
            elif width in (2, 4):
                import struct
                fmt = "<%d%s" % (len(frames) // width, "h" if width == 2 else "i")
                peak = max((abs(v) for v in struct.unpack(fmt, frames)), default=0)
            else:
                peak = 1  # 未知の幅はここでは弾かない
            if peak == 0:
                raise ShimError(502, "irodori が無音WAVを返しました")
    except ShimError:
        raise
    except Exception as e:
        raise ShimError(502, f"irodori の出力がWAVとして読めません: {e}") from e
    return data


def audio_query(text: str) -> Dict[str, Any]:
    """VOICEVOX互換の形。読み (kana/accent_phrases) は irodori から
    取れないため原文を入れ、空の accent_phrases を返す。
    読み確認の運用手順はこの経路では使えない (docs参照)。"""
    return {
        "accent_phrases": [],
        "speedScale": 1.0,
        "pitchScale": 0.0,
        "intonationScale": 1.0,
        "volumeScale": 1.0,
        "prePhonemeLength": 0.1,
        "postPhonemeLength": 0.1,
        "outputSamplingRate": 48000,
        "outputStereo": False,
        "kana": text,
        "_irodori_text": text,
    }


def speakers_list(cfg: Dict[str, Any]) -> list:
    out = []
    for style_id, entry in sorted((cfg.get("voices") or {}).items()):
        if isinstance(entry, str):
            entry = {"voice": entry}
        out.append({
            "name": entry.get("name") or f"irodori-{style_id}",
            "styles": [{"id": int(style_id), "name": entry.get("style") or "normal"}],
        })
    return out


def make_handler(cfg: Dict[str, Any]):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静かに
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: Any) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json")

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if parsed.path == "/speakers" and method == "GET":
                    self._json(200, speakers_list(cfg))
                elif parsed.path == "/audio_query" and method == "POST":
                    text = (qs.get("text") or [""])[0]
                    style_id = (qs.get("speaker") or [""])[0]
                    if not text.strip():
                        raise ShimError(400, "text が空です")
                    resolve_voice(cfg, style_id)  # 未設定はここで止める
                    self._json(200, audio_query(text))
                elif parsed.path == "/synthesis" and method == "POST":
                    style_id = (qs.get("speaker") or [""])[0]
                    length = int(self.headers.get("Content-Length") or 0)
                    body = self.rfile.read(length) if length else b"{}"
                    try:
                        query = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as e:
                        raise ShimError(400, f"synthesis のbodyがJSONではありません: {e}") from e
                    if not isinstance(query, dict):
                        raise ShimError(400, "synthesis のbodyはJSONオブジェクトである必要があります")
                    text = query.get("_irodori_text") or query.get("kana") or ""
                    self._send(200, synthesize(cfg, style_id, text), "audio/wav")
                else:
                    raise ShimError(404, f"未対応の経路です: {method} {parsed.path}")
            except ShimError as e:
                self._json(e.status, {"error": e.message})
            except Exception as e:  # 想定外もフェイルクローズ
                self._json(500, {"error": f"irodori shim 内部エラー: {e}"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="irodori-tts VOICEVOX互換シム")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=10102)
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)
    config_path = Path(args.config) if args.config else DEFAULT_CONFIG
    if args.config and not config_path.exists():
        print(f"[ERROR] 指定された config が存在しません: {config_path}", file=sys.stderr)
        return 2
    cfg = load_config(config_path)
    if not cfg.get("voices"):
        print("[WARN] voices が空です。合成は明示エラーになります "
              f"({config_path} を設定してください)", file=sys.stderr)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(cfg))
    print(f"irodori shim listening on http://{args.host}:{args.port} "
          f"(voices={len(cfg.get('voices') or {})})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
