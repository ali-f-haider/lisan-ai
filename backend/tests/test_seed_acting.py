"""Film-like acting with Seed Audio 1.5 (1.111.0): switch, price, checked takes, refunds and wiring."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import seed_acting

ROOT = Path(__file__).resolve().parent.parent


def _wav(path, secs):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=300:duration={secs}",
                    "-ar", "44100", "-ac", "1", str(path)], check=True)
    return Path(path)


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.p1 = mock.patch.object(seed_acting, "_FOLDER", self.dir)
        self.p2 = mock.patch.object(seed_acting, "_FILE", self.dir / "settings.json")
        self.p1.start(); self.p2.start()

    def tearDown(self):
        self.p1.stop(); self.p2.stop()


class SettingsTests(_Tmp):
    def test_off_by_default_and_saved(self):
        self.assertEqual(seed_acting.settings(), {"on": False, "shout": True, "per_line": 2, "workers": 4})      # "shout": 1.119.0; 2 credits since 1.120.0, the shouted lines only
        self.assertFalse(seed_acting.enabled("fal", "gem"))
        seed_acting.set_settings(on=True, per_line=3)
        self.assertTrue(seed_acting.enabled("fal", "gem"))
        self.assertFalse(seed_acting.enabled("", "gem"))          # both keys are needed
        self.assertEqual(seed_acting.line_price(5), 15)
        seed_acting.set_settings(per_line=99)
        self.assertEqual(seed_acting.settings()["per_line"], 20)


class TextTests(unittest.TestCase):
    def test_standard_order(self):
        shadda_first = "ثَّ"                 # tha + shadda + fatha (as the translation writes it)
        self.assertEqual(seed_acting.clean_text(shadda_first), "ثَّ")      # what Seed accepts

    def test_prompt(self):
        p = seed_acting.prompt_for("مَالُ دَمٍ", "angry, [shout]")
        for key in ("@Audio1", "@Audio2", "«مَالُ دَمٍ»", "(angry, shout)"):
            self.assertIn(key, p)


class TakeTests(_Tmp):
    def _take(self, answers, checks):
        calls = iter(answers)
        verdicts = iter(checks)
        tmp = self.dir

        def call(_k, _v, _p, _prompt):
            a = next(calls)
            return (_wav(tmp / "x.wav", 1.0).read_bytes(), None) if a == "audio" else (None, a)
        return seed_acting.take("j", "نَصٌّ", tmp / "v.mp3", tmp / "o.mp3", tmp / "take.wav", "fal", "gem",
                                call=call, check=lambda *a: next(verdicts))

    def test_first_take_good(self):
        r = self._take(["audio"], [(True, "")])
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "ok"); self.assertGreater(r["usd"], 0)

    def test_word_check_fails_then_passes(self):
        r = self._take(["audio", "audio"], [(False, "missing word"), (True, "")])
        self.assertTrue(r["ok"]); self.assertEqual(r["detail"], "take 2")

    def test_words_wrong_every_try_keeps_inworld(self):       # without keep_last (1.121.0: 4 tries)
        r = self._take(["audio"] * 4, [(False, "a"), (False, "b"), (False, "c"), (False, "d")])
        self.assertFalse(r["ok"]); self.assertEqual(r["status"], "words")
        self.assertFalse((self.dir / "take.wav").exists())

    def test_refused_is_not_retried(self):
        r = self._take(["refused"], [])
        self.assertEqual(r["status"], "refused")

    def test_no_keys(self):
        r = seed_acting.take("j", "نص", "v", "o", self.dir / "t.wav", "", "gem")
        self.assertEqual(r["status"], "skipped")


class SampleTests(unittest.TestCase):
    def test_short_original_is_padded(self):
        d = Path(tempfile.mkdtemp())
        src = _wav(d / "src.wav", 5.0)
        out = seed_acting.original_clip(src, 1.0, 1.6, d / "o.mp3")
        self.assertIsNotNone(out)
        self.assertGreaterEqual(seed_acting._dur(out), 2.0)


class LongDubTests(unittest.TestCase):
    def test_estimate_and_refund(self):
        import longdub_service as ld
        lip = mock.patch.object(ld, "_lip_rate", return_value=0)
        lip.start(); self.addCleanup(lip.stop)
        with mock.patch.object(seed_acting, "enabled", return_value=True), mock.patch.object(seed_acting, "line_price", side_effect=lambda n: n):
            e = ld.compute_estimate(150, {"chars_per_credit": 60})
            self.assertEqual(e["acting"], 39)                       # 2.5 min x 12 lines = 30, plus 30% room for second takes (1.123.0)
        with mock.patch.object(seed_acting, "enabled", return_value=False):
            self.assertNotIn("acting", ld.compute_estimate(150, {"chars_per_credit": 60}))
        job = {"id": "j", "dub_plan": {"acting": 10, "acting_per_line": 1}}
        dub = {"lines": {f"s{i}": {} for i in range(10)},
               "acting": {**{f"s{i}": "seed" for i in range(6)}, "s6": "refused: x", "s7": "words: y", "s8": "too long (3s)", "s9": "seed"},
               "rephrased": {"s9": {}}}
        refunds = []
        with mock.patch.object(ld, "_remaining", return_value=100), \
                mock.patch.object(ld, "_refund", side_effect=lambda job, uid, n, slot, key: refunds.append(n) or True), \
                mock.patch.object(ld, "_ev"):
            ld._acting_refund(job, "u", dub)
            ld._acting_refund(job, "u", dub)                        # once only
        self.assertEqual(refunds, [4])                             # 6 acted, 4 kept their voice (s9 was shortened later)


class ShortDubTests(unittest.TestCase):
    def test_use_take(self):
        import sys, types
        if "elevenlabs" not in sys.modules:
            pkg = types.ModuleType("elevenlabs"); client = types.ModuleType("elevenlabs.client"); client.ElevenLabs = object
            sys.modules["elevenlabs"] = pkg; sys.modules["elevenlabs.client"] = client
        import eleven_service
        d = Path(tempfile.mkdtemp())
        raw = _wav(d / "raw.mp3", 2.0)
        good = {"ok": True, "path": str(_wav(d / "take.wav", 2.2))}
        self.assertEqual(eleven_service._acting_use(good, raw, 2.0, 1.25), "seed")
        long_ = {"ok": True, "path": str(_wav(d / "take2.wav", 4.0))}
        self.assertEqual(eleven_service._acting_use(long_, raw, 2.0, 1.25), "too long")
        self.assertTrue(eleven_service._acting_use({"ok": False, "status": "words", "detail": "x"}, raw, 2.0, 1.25).startswith("words"))


class WiringTests(unittest.TestCase):
    def test_wiring(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        for key in ('@app.get("/api/admin/seed_acting")', '@app.post("/api/admin/seed_acting")', 'quote["credits"] += quote["acting"]',
                    "req.acting = bool(quote and quote.get(\"acting\"))", "req.acting = bool(quote.get(\"acting\"))", "req.acting = False"):
            self.assertIn(key, main)
        ld = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        for key in ("acting_futs, acting_pool = _start_acting(", "_acting_refund(job, uid, dub)", '"acting": acting_kept,'):
            self.assertIn(key, ld)
        ed = (ROOT / "longdub_edits.py").read_text(encoding="utf-8")
        self.assertIn("row['acting_seed'] = change['acting_seed']", ed)
        self.assertIn("_acting_settle(job, plan)", ed)
        js = (ROOT / "dub_long_edit.js").read_text(encoding="utf-8")
        self.assertIn("change(row,'acting_seed',on)", js)
        app = (ROOT / "app.js").read_text(encoding="utf-8")
        self.assertIn("regenerateLine(i, ab, true)", app)
        self.assertIn("better_acting: !!betterActing", app)
        page = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        self.assertIn("صوت المتحدث نفسه", page)      # 1.131.0: the row is named after what it gives
        admin = (ROOT / "admin.html").read_text(encoding="utf-8")
        self.assertIn('id="saOn" onchange="saSave()"', admin)
        for f in ("dub_long.html", "app.js", "dub_long_edit.js", "help.html"):
            text = (ROOT / f).read_text(encoding="utf-8")
            self.assertNotIn("Seed", text.replace("seed_acting", ""), f)       # never named to customers


if __name__ == "__main__":
    unittest.main()
