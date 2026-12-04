"""What went wrong with a corrected line, and the one-click fixes (1.114.0)."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import line_check

ROOT = Path(__file__).resolve().parent.parent
TEXT = "إِقْلِبِ الْمِفْتَاحَ لِمَحْوِ دَمَارِكُمَا الْمَالِيِّ."


def _take(path, parts):
    """A fake take: (tone seconds, silence seconds) pairs."""
    inputs, chain = [], []
    for i, (on, off) in enumerate(parts):
        inputs += ["-f", "lavfi", "-i", f"sine=frequency=300:duration={on}", "-f", "lavfi", "-i", f"aevalsrc=0:d={off}:s=44100"]
        chain += [f"[{2 * i}:a]", f"[{2 * i + 1}:a]"]
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", "".join(chain) + f"concat=n={2 * len(parts)}:v=0:a=1[o]",
                    "-map", "[o]", "-ar", "44100", "-ac", "1", str(path)], check=True)
    return path


class MeasureTests(unittest.TestCase):
    def test_pause_after_the_right_word(self):
        d = Path(tempfile.mkdtemp())
        p = _take(d / "t.wav", [(1.3, 0.6), (1.4, 0.05)])
        shape = line_check.speech_shape(p, TEXT)
        self.assertEqual(len(shape["pauses"]), 1)
        self.assertAlmostEqual(shape["pauses"][0]["sec"], 0.6, delta=0.1)
        self.assertEqual(shape["pauses"][0]["after"], "الْمِفْتَاحَ")

    def test_slow_reading_and_cut(self):
        d = Path(tempfile.mkdtemp())
        p = _take(d / "t.wav", [(4.0, 0.05)])                    # 24 letters in 4 s: 6 letters a second
        c = line_check.diagnose(p, {"arabic_text": TEXT, "emotion": "serious"}, {"raw": 4.0, "dur": 3.2}, 3.08, 1.25,
                                "[reading the card in a measured tone] ")
        self.assertTrue(c["cut"])
        self.assertEqual(c["need"], 3.2)
        self.assertGreater(c["slow_pct"], 30)
        self.assertEqual(c["note_words"], ["measured"])
        ok = line_check.diagnose(p, {"arabic_text": TEXT}, {"raw": 2.0, "dur": 2.0}, 3.0, 1.25)
        self.assertFalse(ok["cut"])

    def test_slow_words(self):
        self.assertEqual(line_check.slow_words("slowly, with long pauses", "angry"), ["slowly", "pauses"])
        self.assertEqual(line_check.slow_words("fast and angry"), [])

    def test_fingerprint(self):
        row = {"text": "a", "arabic_text": "ب", "start": 1.0, "end": 2.0, "emotion": "x"}
        self.assertEqual(line_check.fingerprint(row), line_check.fingerprint(dict(row)))
        self.assertNotEqual(line_check.fingerprint(row), line_check.fingerprint(dict(row, acting_user_note="normal pace")))


class ProjectTests(unittest.TestCase):
    def test_check_shown_only_while_the_line_is_unchanged(self):
        import longdub_edits
        row = {"segment_id": "s1", "text": "a", "arabic_text": "ب", "start": 1.0, "end": 2.0}
        parent = {"line_checks": {"s1": {"cut": True, "need": 3.0, "have": 2.0, "fp": line_check.fingerprint(row)}}}
        self.assertTrue(longdub_edits.check_view(parent, row)["cut"])
        self.assertIsNone(longdub_edits.check_view(parent, dict(row, end=2.5)))

    def test_settle_keeps_word_problems(self):
        import longdub_edits
        from concurrent.futures import Future
        f = Future(); f.set_result((False, "the last word was not said"))
        job, parent, checks = {"id": "c1"}, {"id": "p1"}, {"s1": {"cut": False}}
        with mock.patch.object(longdub_edits.ld, "_save"), mock.patch.object(longdub_edits.ld, "_ev"):
            longdub_edits._settle_checks(job, parent, checks, {"s1": f})
        self.assertEqual(parent["line_checks"]["s1"]["word_problem"], "the last word was not said")
        self.assertTrue(parent["line_checks"]["s1"]["words_checked"])


class WiringTests(unittest.TestCase):
    def test_run_retries_and_checks(self):
        src = (ROOT / "longdub_edits.py").read_text(encoding="utf-8")
        for key in ("if meta.get('engine') != 'seed' and meta['dur'] > room + 0.02:", "audio2, _err2 = ld._tts_with_retry(voice, voice_text",
                    "check = line_check.diagnose(", "_settle_checks(job, parent, line_checks, word_futs)", "check=check_view(parent, r)"):
            self.assertIn(key, src)
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('@app.post("/api/longdub/{job_id}/corrections/shorter")', main)

    def test_page(self):
        js = (ROOT / "dub_long_edit.js").read_text(encoding="utf-8")
        for key in ("function lineAdvice(row,next,arabicText)", "/corrections/shorter", "normal pace, no long pauses", "function usePause(",
                    "قُطع آخر هذا السطر", "اقرأ بسرعة عادية", "عربية أقصر", "استخدم الوقفة بعد السطر", "notes:[warning,typeof notice!=='undefined'?notice:null,advice]"):
            self.assertIn(key, js)
        self.assertIn(".ld-advice.bad", (ROOT / "longdub_editor.css").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
