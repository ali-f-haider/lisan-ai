"""1.121.0: natural pace (no slowing down), film-like takes kept in the speaker's voice, even padding of short originals."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_acting
import longdub_service as ld


def tone(path, sec):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=150:duration={sec}",
                    "-ac", "1", "-ar", "44100", str(path)], check=True)
    return Path(path)


class Pace(unittest.TestCase):
    def test_never_slowed_down(self):
        self.assertEqual(ld._pick_tempo(0.9, 1.0, 1.5), (1.0, False))
        self.assertEqual(ld._pick_tempo(0.5, 1.0, 1.5), (1.0, False))

    def test_runs_into_silence_then_last_resort(self):
        self.assertEqual(ld._pick_tempo(1.4, 1.0, 1.5), (1.0, False))
        t, at_limit = ld._pick_tempo(3.0, 1.0, 1.5)
        self.assertEqual((t, at_limit), (ld.TEMPO_MAX, True))

    def test_fit_tempo_is_natural(self):
        self.assertEqual(ld.FIT_TEMPO, 1.0)


class Takes(unittest.TestCase):
    def _call(self, path_holder):
        def call(key, v, p, prompt):
            return open(tone(Path(path_holder) / "t.wav", 1.0), "rb").read(), None
        return call

    def test_keep_last_after_word_errors(self):
        with tempfile.TemporaryDirectory() as d:
            tries = []
            def check(job, path, text, key):
                tries.append(1)
                return False, "missing letter"
            out = Path(d) / "take.wav"
            res = seed_acting.take("j", "نص", Path(d) / "v", Path(d) / "p", out, "k", "g", call=self._call(d), check=check, keep_last=True)
            self.assertEqual(len(tries), seed_acting.TRIES)
            self.assertTrue(res["ok"]); self.assertTrue(res.get("kept")); self.assertEqual(res["status"], "words")
            self.assertTrue(out.exists())

    def test_without_keep_last_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "take.wav"
            res = seed_acting.take("j", "نص", Path(d) / "v", Path(d) / "p", out, "k", "g", call=self._call(d),
                                   check=lambda *a: (False, "x"))
            self.assertFalse(res["ok"]); self.assertFalse(out.exists())

    def test_slow_take_is_tried_again(self):
        with tempfile.TemporaryDirectory() as d:
            n = {"slow": 0}
            def too_slow(path):
                n["slow"] += 1
                return n["slow"] < 3
            res = seed_acting.take("j", "نص", Path(d) / "v", Path(d) / "p", Path(d) / "t2.wav", "k", "g", call=self._call(d),
                                   check=lambda *a: (True, ""), too_slow=too_slow)
            self.assertTrue(res["ok"]); self.assertFalse(res.get("kept")); self.assertEqual(n["slow"], 3)

    def test_refused_never_kept(self):
        with tempfile.TemporaryDirectory() as d:
            res = seed_acting.take("j", "نص", Path(d) / "v", Path(d) / "p", Path(d) / "t3.wav", "k", "g",
                                   call=lambda *a: (None, "refused"), check=lambda *a: (True, ""), keep_last=True)
            self.assertFalse(res["ok"])

    def test_seed_too_slow_rule(self):
        with tempfile.TemporaryDirectory() as d:
            p = tone(Path(d) / "a.wav", 3.0)
            self.assertTrue(ld._seed_too_slow("السلام عليكم ورحمة", 1.0)(p))       # 16 letters in 3 s, slot 1 s
            self.assertFalse(ld._seed_too_slow("السلام عليكم ورحمة", 3.5)(p))      # not longer than the original


class Padding(unittest.TestCase):
    def test_short_line_padded_on_both_sides(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src.wav"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=200:duration=0.5",
                            "-af", "volume=0.8,adelay=2000:all=1,apad=whole_dur=5", "-ac", "1", "-ar", "44100", str(src)], check=True)
            out = seed_acting.original_clip(src, 2.0, 2.5, Path(d) / "o.mp3")
            import numpy as np, soundfile as sf
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(out), str(Path(d) / "o.wav")], check=True)
            x, sr = sf.read(str(Path(d) / "o.wav"))
            x = x.mean(axis=1) if x.ndim > 1 else x
            loud = np.where(np.abs(x) > 0.05)[0]
            self.assertGreater(loud[0] / sr, 0.6)                   # silence before the words, not only after
            self.assertLess(loud[0] / sr, 1.2)


class LastResort(unittest.TestCase):
    def test_too_long_take_used_rather_than_standard(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); (d / "fit").mkdir()
            p = tone(d / "long.wav", 2.0)
            dub = {"acting": {"x": "too long"}, "acting_long": {"x": {"raw": 2.0, "path": str(p), "kept": False}}}
            def fit(raw, out, slot, room, ref, start):
                tone(out, 1.6)
                return {"dur": 1.6, "tempo": 1.25, "raw": 2.0}
            with patch.object(ld, "_fit_line", fit):
                m = ld._acting_last_resort(dub, "x", {"engine": "inworld"}, 1.0, 1.6, None, d, 0.0)
            self.assertEqual(m.get("engine"), "seed")
            self.assertEqual(dub["acting"]["x"], "seed")


if __name__ == "__main__":
    unittest.main()
