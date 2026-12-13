"""1.124.0: the running dub shows the time so far and the time left; each try of a second take shows in the progress."""
import os, re, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_acting
import longdub_service as ld

ROOT = Path(__file__).resolve().parents[1]


class PublicTime(unittest.TestCase):
    def test_dub_time_while_dubbing(self):
        job = {"id": "x", "status": "dubbing", "dub": {"started": time.time() - 600},
               "dub_plan": {"time_min": 15, "time_max": 34}}
        v = ld.public_view(job)
        self.assertAlmostEqual(v["dub_time"]["elapsed"], 600, delta=5)
        self.assertEqual((v["dub_time"]["min"], v["dub_time"]["max"]), (15, 34))

    def test_no_dub_time_when_done(self):
        self.assertNotIn("dub_time", ld.public_view({"id": "x", "status": "done", "dub": {"started": time.time()}}))


class TryProgress(unittest.TestCase):
    def test_on_try_called_each_try(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=200:duration=1",
                            str(d / "a.wav")], check=True)
            snd = (d / "a.wav").read_bytes()
            seen = []
            verdicts = iter([(False, "[vowel] a"), (False, "[vowel] b"), (True, "")])
            seed_acting.take("j", "نص", d / "v", d / "p", d / "t.wav", "k", "g", call=lambda *a: (snd, None),
                             check=lambda *a: next(verdicts), on_try=lambda k, of: seen.append((k, of)))
            self.assertEqual(seen, [(1, seed_acting.TRIES), (2, seed_acting.TRIES), (3, seed_acting.TRIES)])


class PageText(unittest.TestCase):
    def test_both_languages(self):
        html = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        self.assertEqual(html.count("dubTime: function (el, left, a, b)"), 2)
        self.assertIn("الوقت المنقضي", html)
        self.assertIn("function dubTimeText(j)", html)


if __name__ == "__main__":
    unittest.main()
