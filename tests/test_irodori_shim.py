"""irodori_shim のテスト。モックirodori (WAVを書く偽コマンド) で通す。"""
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import irodori_shim as shim


def wav_bytes(frames=4800, rate=48000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x10" * frames)
    return buf.getvalue()


MOCK_OK = """#!/usr/bin/env python3
import io, sys, wave
out = sys.argv[sys.argv.index("-o") + 1]
buf = io.BytesIO()
with wave.open(buf, "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(48000)
    wf.writeframes(b"\\x00\\x10" * 4800)
open(out, "wb").write(buf.getvalue())
"""

MOCK_SILENT = """#!/usr/bin/env python3
import io, sys, wave
out = sys.argv[sys.argv.index("-o") + 1]
buf = io.BytesIO()
with wave.open(buf, "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(48000)
    wf.writeframes(b"\\x00\\x00" * 4800)
open(out, "wb").write(buf.getvalue())
"""

MOCK_FAIL = "#!/usr/bin/env python3\nimport sys; print('boom', file=sys.stderr); sys.exit(3)\n"
MOCK_EMPTY = """#!/usr/bin/env python3
import sys
open(sys.argv[sys.argv.index("-o") + 1], "wb").write(b"")
"""


class ShimServer:
    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.cfg))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def __init__(self, cfg):
        self.cfg = cfg

    def post(self, path, body=b""):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()


class TestIrodoriShim(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def mock(self, script):
        p = Path(self.td.name) / "mock-irodori"
        p.write_text(script)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def cfg(self, script=MOCK_OK):
        return {"command": self.mock(script),
                "voices": {"1": {"name": "進行役", "voice": "/tmp/char1.voice.gguf"}}}

    def test_audio_query_to_synthesis_roundtrip(self):
        with ShimServer(self.cfg()) as s:
            qs = urllib.parse.urlencode({"text": "おはようございます", "speaker": 1})
            status, body = s.post(f"/audio_query?{qs}")
            self.assertEqual(status, 200)
            query = json.loads(body)
            query["speedScale"] = 1.03  # キット本体が上書きする形
            status, wav = s.post("/synthesis?speaker=1",
                                 json.dumps(query, ensure_ascii=False).encode())
            self.assertEqual(status, 200)
            with wave.open(io.BytesIO(wav), "rb") as wf:
                self.assertEqual(wf.getframerate(), 48000)
                self.assertGreater(wf.getnframes(), 0)

    def test_speakers_list(self):
        with ShimServer(self.cfg()) as s:
            status, body = s.get("/speakers")
            self.assertEqual(status, 200)
            speakers = json.loads(body)
            self.assertEqual(speakers[0]["styles"][0]["id"], 1)

    def test_unconfigured_style_id_errors(self):
        with ShimServer({"voices": {}}) as s:
            qs = urllib.parse.urlencode({"text": "テスト", "speaker": 99})
            status, body = s.post(f"/audio_query?{qs}")
            self.assertEqual(status, 400)
            self.assertIn("未設定", body.decode())
            status, _ = s.post("/synthesis?speaker=99",
                               json.dumps({"_irodori_text": "テスト"}).encode())
            self.assertEqual(status, 400)

    def test_synthesis_failure_is_error_not_silence(self):
        with ShimServer(self.cfg(MOCK_FAIL)) as s:
            status, body = s.post("/synthesis?speaker=1",
                                  json.dumps({"_irodori_text": "テスト"}).encode())
            self.assertEqual(status, 502)
            self.assertIn("失敗", body.decode())

    def test_empty_wav_is_error(self):
        with ShimServer(self.cfg(MOCK_EMPTY)) as s:
            status, _ = s.post("/synthesis?speaker=1",
                               json.dumps({"_irodori_text": "テスト"}).encode())
            self.assertEqual(status, 502)

    def test_silent_wav_is_error(self):
        with ShimServer(self.cfg(MOCK_SILENT)) as s:
            status, body = s.post("/synthesis?speaker=1",
                                  json.dumps({"_irodori_text": "テスト"}).encode())
            self.assertEqual(status, 502)
            self.assertIn("無音", body.decode())

    def test_array_body_is_400(self):
        with ShimServer(self.cfg()) as s:
            status, _ = s.post("/synthesis?speaker=1", b"[]")
            self.assertEqual(status, 400)

    def test_bad_config_rejected(self):
        import tempfile, pathlib
        for payload in ('{"voices": {"abc": "v.gguf"}}', '{"voices": {"1": 123}}'):
            with tempfile.TemporaryDirectory() as td:
                path = pathlib.Path(td) / "c.json"; path.write_text(payload)
                with self.assertRaises(shim.ShimError):
                    shim.load_config(path)

    def test_missing_explicit_config_exits(self):
        self.assertEqual(shim.main(["--config", "/tmp/definitely_missing_irodori_xyz.json"]), 2)

    def test_empty_text_errors(self):
        with ShimServer(self.cfg()) as s:
            qs = urllib.parse.urlencode({"text": "", "speaker": 1})
            status, _ = s.post(f"/audio_query?{qs}")
            self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
