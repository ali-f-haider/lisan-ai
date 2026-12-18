"""1.129.0: Eleven Lipsync as a lip-sync engine (short dub, long dub, lip-sync only), chosen in admin."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lipsync_service as ls
import longdub_service as ld
import lipsync_only

ROOT = Path(__file__).resolve().parent.parent


class Resp:
    def __init__(self, status, obj):
        self.status = status
        self.data = json.dumps(obj).encode()


class ElevenCall(unittest.TestCase):
    def test_create_poll_download(self):
        with tempfile.TemporaryDirectory() as d:
            v, a, out = Path(d) / "v.mp4", Path(d) / "a.mp3", Path(d) / "out.mp4"
            v.write_bytes(b"video"); a.write_bytes(b"audio")
            calls = []

            def req(method, url, headers=None, fields=None, encode_multipart=None):
                calls.append((method, url, sorted((fields or {}).keys())))
                if method == "POST":
                    return Resp(202, {"lipsync_id": "lipsync_1", "status": "processing"})
                return Resp(200, {"status": "completed", "duration_s": 20.0, "outputs": {"synced_video": "https://x/out.mp4"}})

            class U:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return b"synced"
            prog = {}
            with mock.patch.object(ls.http, "request", side_effect=req), mock.patch.object(ls.time, "sleep", lambda s: None), \
                 mock.patch.object(ls.urllib.request, "urlopen", lambda url, timeout=0: U()), \
                 mock.patch.object(ls, "_record_lipsync_run") as rec, mock.patch.object(ls, "_update_lipsync_run") as upd:
                ls._elevenlabs_lipsync(v, a, "key", out, prog, "job1", "720P")
            self.assertEqual(out.read_bytes(), b"synced")
            self.assertEqual(calls[0], ("POST", "https://api.elevenlabs.io/v1/lipsync", ["audio_file", "model_id", "video_file"]))
            self.assertEqual(calls[1][1], "https://api.elevenlabs.io/v1/lipsync/lipsync_1")
            self.assertEqual(rec.call_args.kwargs["provider"], "eleven")
            self.assertAlmostEqual(upd.call_args.kwargs["charged_usd"], 20 * ls.ELEVEN_LIPSYNC_USD_PER_SEC)

    def test_create_error_is_reported_for_the_retry_rule(self):
        with tempfile.TemporaryDirectory() as d:
            v, a = Path(d) / "v.mp4", Path(d) / "a.mp3"
            v.write_bytes(b"v"); a.write_bytes(b"a")
            with mock.patch.object(ls.http, "request", return_value=Resp(429, {"detail": "busy"})):
                with self.assertRaises(Exception) as cm:
                    ls._elevenlabs_lipsync(v, a, "key", Path(d) / "o.mp4", {})
            self.assertTrue(str(cm.exception).startswith("Lip-sync create HTTP 429"))


class Choice(unittest.TestCase):
    def test_long_dub_and_lipsync_only_follow_the_admin_choice(self):
        import config
        with mock.patch.object(ld.Hooks, "pricing", staticmethod(lambda: {"lipsync_provider": "eleven"})), \
             mock.patch.object(config, "ELEVENLABS_API_KEY", "k"):
            self.assertEqual(ld.lip_provider(), "eleven")
            self.assertEqual(lipsync_only._provider(), "eleven")
        with mock.patch.object(ld.Hooks, "pricing", staticmethod(lambda: {"lipsync_provider": "eleven"})), \
             mock.patch.object(config, "ELEVENLABS_API_KEY", ""):
            self.assertEqual(ld.lip_provider(), "wan3")

    def test_wiring(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertEqual(main.count('in ("topview", "wan3", "eleven")'), 3)
        self.assertIn('<option value="eleven">', (ROOT / "admin.html").read_text(encoding="utf-8"))
        src = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn('provider=lip_provider())', src)
        self.assertIn('lipsync_service._elevenlabs_lipsync(inp, aud, ELEVENLABS_API_KEY, raw, prog, job["id"], res)', src)


if __name__ == "__main__":
    unittest.main()


class AlphaBadge(unittest.TestCase):
    """1.129.1: the Alpha marks follow the engine: hidden with Eleven Lipsync, back with Wan 3.0."""
    def test_flag_and_wiring(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('"lipsync_alpha": _lipsync_alpha(),', src)
        self.assertIn('return (_get_pricing_config() or {}).get("lipsyncProvider") != "eleven"', src)
        ms = (ROOT / "mode_switch.js").read_text(encoding="utf-8")
        self.assertIn('window.__lipAlpha = j.lipsync_alpha', ms)
        self.assertIn('.no-lip-alpha .alpha-badge', ms)
        self.assertIn('window.__lipAlpha === false && /Alpha/.test(id)', (ROOT / "app.js").read_text(encoding="utf-8"))
