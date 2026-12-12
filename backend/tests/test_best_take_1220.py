"""1.122.0: the mildest failed take is kept, a failed check is retried, acted lines are shortened to the original's length."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_acting
import longdub_service as ld


def tone(path, sec, hz):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={hz}:duration={sec}",
                    "-ac", "1", "-ar", "44100", str(path)], check=True)
    return Path(path).read_bytes()


class Severity(unittest.TestCase):
    def test_order(self):
        self.assertLess(seed_acting.severity("[vowel] x"), seed_acting.severity("[letter] x"))
        self.assertLess(seed_acting.severity("[letter] x"), seed_acting.severity("[missing_word] x"))
        self.assertEqual(seed_acting.severity("no label"), 2)
        self.assertEqual(seed_acting.severity("the word check failed (JSONDecodeError)"), 0)


class BestTake(unittest.TestCase):
    def test_mildest_take_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            sounds = iter([tone(d / f"t{i}.wav", 1.0, 200 + 100 * i) for i in range(4)])
            verdicts = iter([(False, "[missing_word] a"), (False, "[vowel] b"), (False, "[letter] c"), (False, "[missing_word] d")])
            res = seed_acting.take("j", "نص", d / "v", d / "p", d / "take.wav", "k", "g",
                                   call=lambda *a: (next(sounds), None), check=lambda *a: next(verdicts), keep_last=True)
            self.assertTrue(res["ok"]); self.assertTrue(res["kept"]); self.assertEqual(res["detail"], "[vowel] b")
            self.assertEqual((d / "take.wav").read_bytes(), (d / "t1.wav").read_bytes())       # the second take
            self.assertFalse(list(d.glob("*.best.wav")))

    def test_check_error_is_retried(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            snd = tone(d / "a.wav", 1.0, 200)
            verdicts = iter([(False, "the word check failed (JSONDecodeError)"), (True, "")])
            res = seed_acting.take("j", "نص", d / "v", d / "p", d / "take.wav", "k", "g",
                                   call=lambda *a: (snd, None), check=lambda *a: next(verdicts), keep_last=True)
            self.assertTrue(res["ok"]); self.assertFalse(res.get("kept")); self.assertEqual(res["detail"], "take 1")

    def test_success_leaves_no_best_file(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            snd = tone(d / "a.wav", 1.0, 200)
            verdicts = iter([(False, "[vowel] x"), (True, "")])
            res = seed_acting.take("j", "نص", d / "v", d / "p", d / "take.wav", "k", "g",
                                   call=lambda *a: (snd, None), check=lambda *a: next(verdicts), keep_last=True)
            self.assertTrue(res["ok"]); self.assertEqual(res["detail"], "take 2")
            self.assertFalse(list(d.glob("*.best.wav")))


class ShortenToOriginal(unittest.TestCase):
    def test_slack(self):
        self.assertEqual(ld.ACT_LENGTH_SLACK, 1.1)

    def test_target_aims_at_the_original_length(self):
        asked = {}
        def shorten(job_id, en, cur, max_letters, key, **kw):
            asked["max"] = max_letters
            return None
        job = {"id": "j", "source_language": "en", "dub": {}}
        r = {"segment_id": "s", "text": "Give me a handful of dust", "arabic_text": "أَعْطِنِي حَفْنَةً مِنَ التُّرَابِ", "start": 0.0}
        with patch("gemini_service.shorten_arabic_line", shorten), patch.object(ld, "_ev", lambda *a, **k: None), \
             patch.object(ld, "_rephrase_gender", lambda *a, **k: {"lines": {}, "reviewed_arabic_text": r["arabic_text"], "speakers": {}}), \
             patch.object(ld, "_shorten_context", lambda *a, **k: ""), patch.object(ld.time, "sleep", lambda s: None):
            ld._rephrase_to_fit(job, r, "", {"raw": 2.0, "dur": 2.0, "tempo": 1.0}, 1.1, 3.0, "v", None, Path("/tmp"),
                                cap=1.0, rows_all=[r], target=1.1)
        letters = ld._ar_letters(r["arabic_text"])
        self.assertEqual(asked["max"], int(letters * 1.1 * 0.97 / 2.0))       # aimed at the 1.1 s of the original, not the 3 s room


if __name__ == "__main__":
    unittest.main()
