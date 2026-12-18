"""1.125.0: acted takes start with the final wording and are placed after the loop; a take that changes the meaning is not kept."""
import os, subprocess, sys, tempfile, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_acting
import longdub_service as ld


def tone(path, sec, hz=200):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={hz}:duration={sec}",
                    "-ac", "1", "-ar", "44100", str(path)], check=True)
    return Path(path)


class Meaning(unittest.TestCase):
    def test_meaning_every_try_not_kept(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            snd = tone(d / "a.wav", 1.0).read_bytes()
            res = seed_acting.take("j", "نص", d / "v", d / "p", d / "t.wav", "k", "g", call=lambda *a: (snd, None),
                                   check=lambda *a: (False, "[meaning] ألستَ"), keep_last=True)
            self.assertFalse(res["ok"]); self.assertIn("meaning changed", res["detail"])
            self.assertFalse((d / "t.wav").exists()); self.assertFalse(list(d.glob("*.best.wav")))

    def test_milder_try_wins_over_meaning(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            snd = tone(d / "a.wav", 1.0).read_bytes()
            v = iter([(False, "[meaning] a"), (False, "[vowel] b"), (False, "[meaning] c"), (False, "[meaning] d")])
            res = seed_acting.take("j", "نص", d / "v", d / "p", d / "t.wav", "k", "g", call=lambda *a: (snd, None),
                                   check=lambda *a: next(v), keep_last=True)
            self.assertTrue(res["ok"]); self.assertEqual(res["detail"], "[vowel] b")


@patch.object(seed_acting, "PERFORMANCE_REF", True)      # 1.131.0: the path with the acting example, kept behind a switch
class Submit(unittest.TestCase):
    def test_final_wording_and_stretch(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); (d / "acting").mkdir()
            s, p = tone(d / "s.wav", 3), tone(d / "p.wav", 2.0)
            dub = {"acting_inputs": {"x": [str(s), str(p)]}}
            seen = {}
            def take(job_id, text, vs, pf, out, *a, **kw):
                seen.update(text=text, perf=str(pf))
                return {"ok": False, "status": "error", "usd": 0}
            with patch.object(seed_acting, "take", take), ThreadPoolExecutor(2) as pool:
                f = ld._submit_acting({"id": "j"}, dub, {"segment_id": "x", "start": 0.0, "end": 2.0}, "أقصر", pool, d, stretch=1.5)
                f.result()
            self.assertEqual(seen["text"], "أقصر")
            self.assertTrue(seen["perf"].endswith("_slow_take.mp3"))
            self.assertEqual(dub["acting_stretched"]["x"], 1.5)


@patch.object(seed_acting, "PERFORMANCE_REF", True)      # 1.131.0: the path with the acting example, kept behind a switch
class Finish(unittest.TestCase):
    def test_places_in_order_and_retakes_long_ones(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); (d / "acting").mkdir(); (d / "fit").mkdir()
            rows = [{"segment_id": "a", "start": 0.0, "end": 1.0}, {"segment_id": "b", "start": 2.0, "end": 3.0}]
            dub = {"lines": {"a": {"seg": "a", "voice_text": "ta"}, "b": {"seg": "b", "voice_text": "tb"}}, "acting_inputs": {}}
            class F:
                def __init__(self, r): self.r = r
                def result(self, timeout=None): return self.r
            pend = {"a": {"slot": 1.0, "room": 1.5, "cap": 1.0, "text": "أ", "fut": F({"ok": True, "path": "pa"})},
                    "b": {"slot": 1.0, "room": 1.5, "cap": 1.0, "text": "ب", "fut": F({"ok": True, "path": "pb"})}}
            calls = []
            def place(dub_, sid, res, meta, slot, room, cap, ref, d_, start):
                calls.append((sid, res["path"], cap))
                if sid == "b" and res["path"] == "pb":
                    dub_.setdefault("acting", {})[sid] = "too long (2.0s for 1.5s)"
                    dub_.setdefault("acting_long", {})[sid] = {"raw": 2.0}
                    return meta
                dub_.setdefault("acting", {})[sid] = "seed"
                return {"engine": "seed"}
            with patch.object(ld, "_place_acting", place), patch.object(ld, "_save", lambda j: None), \
                 patch.object(ld, "_submit_acting", lambda job, dub_, r, text, pool, d_, stretch=None, tag="": F({"ok": True, "path": "pb2"})):
                ld._finish_acting({"id": "j"}, dub, rows, pend, None, None, d)
            self.assertEqual([c[:2] for c in calls], [("a", "pa"), ("b", "pb"), ("b", "pb2")])
            self.assertEqual(calls[2][2], ld.TEMPO_MAX)          # the second take may be sped back up
            self.assertEqual(dub["lines"]["b"]["engine"], "seed"); self.assertEqual(dub["lines"]["b"]["voice_text"], "tb")
            self.assertEqual(dub["acting_again"], ["b"])


if __name__ == "__main__":
    unittest.main()
