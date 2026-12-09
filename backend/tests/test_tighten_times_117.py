"""1.117.0: line times follow the real sound of the voice.

Ali, 9 Dec 2026, a whole film part measured against its own subtitles: the recogniser stated 91 of 106 line starts before the
voice (median 0.36 s), so the Arabic was heard before the mouth moved. line_tidy.tighten_times moves a start to the first real
sound and an end to where the voice goes quiet -- later only, bounded, and only where there is clear silence to measure."""
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

import line_tidy

SR = 16000


def voices(spans, seconds=12.0, noise=0.0):
    """A mono file with a 'voice' (a 180 Hz tone with harmonics) in the given (start, end) spans and silence elsewhere."""
    t = np.arange(int(seconds * SR)) / SR
    x = np.zeros_like(t)
    tone = 0.25 * np.sin(2 * np.pi * 180 * t) + 0.12 * np.sin(2 * np.pi * 360 * t)
    for a, b in spans:
        x[int(a * SR):int(b * SR)] = tone[int(a * SR):int(b * SR)]
    if noise:
        x = x + noise * np.random.default_rng(1).standard_normal(len(x))
    path = Path(tempfile.mkdtemp()) / "vocals.wav"
    sf.write(str(path), x.astype("float32"), SR)
    return path


def row(sid, start, end, **more):
    return dict(segment_id=sid, start=start, end=end, text="x", **more)


class TightenTimes(unittest.TestCase):
    def test_an_early_start_and_an_early_end_move_to_the_voice(self):
        v = voices([(2.40, 4.25)])
        rows, rep = line_tidy.tighten_times([row("a", 2.04, 4.05)], v)
        self.assertAlmostEqual(rows[0]["start"], 2.37, delta=0.03)       # 0.03 s before the first sound
        self.assertAlmostEqual(rows[0]["end"], 4.25, delta=0.03)
        self.assertEqual((rep["starts"], rep["ends"]), (1, 1))

    def test_times_that_are_right_stay(self):
        v = voices([(2.00, 4.00)])
        rows, rep = line_tidy.tighten_times([row("a", 1.98, 4.01)], v)
        self.assertEqual((rows[0]["start"], rows[0]["end"]), (1.98, 4.01))
        self.assertEqual(rep["moved"], [])

    def test_a_line_whose_voice_already_sounds_at_its_start_is_left_alone(self):
        v = voices([(1.00, 5.00)])                                       # one unbroken voice: line b joins line a without a gap
        rows, _ = line_tidy.tighten_times([row("a", 1.0, 3.0), row("b", 3.0, 5.0)], v)
        self.assertEqual(rows[1]["start"], 3.0)

    def test_the_tail_of_the_line_before_does_not_hide_the_silence(self):
        v = voices([(1.00, 3.08), (3.45, 5.00)])                         # the line before trails 0.08 s past the stated start
        rows, _ = line_tidy.tighten_times([row("a", 1.0, 3.0), row("b", 3.0, 5.0)], v)
        self.assertAlmostEqual(rows[1]["start"], 3.42, delta=0.03)
        self.assertLessEqual(rows[0]["end"], rows[1]["start"])            # the earlier line never runs into the later one

    def test_a_line_stated_wholly_before_its_voice(self):
        v = voices([(3.30, 3.90)])
        rows, _ = line_tidy.tighten_times([row("a", 2.45, 3.33)], v)
        self.assertAlmostEqual(rows[0]["start"], 3.27, delta=0.03)
        self.assertAlmostEqual(rows[0]["end"], 3.90, delta=0.03)

    def test_bounded_and_later_only(self):
        v = voices([(4.00, 6.00)])
        rows, _ = line_tidy.tighten_times([row("far", 2.5, 5.2)], v)      # 1.5 s lead: not this rule's business (snap_starts)
        self.assertEqual(rows[0]["start"], 2.5)
        rows, _ = line_tidy.tighten_times([row("late", 4.3, 6.4)], v)     # stated later than the voice at both edges: never moved earlier
        self.assertEqual((rows[0]["start"], rows[0]["end"]), (4.3, 6.4))

    def test_locked_and_hand_timed_lines_are_not_touched(self):
        v = voices([(2.40, 4.25)])
        for flag in ("locked", "manual_time"):
            rows, rep = line_tidy.tighten_times([row("a", 2.04, 4.05, **{flag: True})], v)
            self.assertEqual((rows[0]["start"], rows[0]["end"]), (2.04, 4.05), flag)

    def test_words_follow_and_text_never_changes(self):
        v = voices([(2.40, 4.25)])
        r = row("a", 2.04, 4.05, words=[{"word": "Let", "start": 2.04, "end": 2.5}, {"word": "us", "start": 2.6, "end": 2.9}])
        rows, _ = line_tidy.tighten_times([r], v)
        self.assertEqual(rows[0]["text"], "x")
        self.assertGreaterEqual(rows[0]["words"][0]["start"], rows[0]["start"])
        self.assertEqual(rows[0]["words"][1]["start"], 2.6)

    def test_a_noisy_track_without_clear_silence_is_left_alone(self):
        v = voices([(2.40, 4.25)], noise=0.08)                           # the "silence" is almost as loud as the voice
        rows, rep = line_tidy.tighten_times([row("a", 2.04, 4.05)], v)
        self.assertEqual(rep["moved"], [])

    def test_switch_and_missing_file(self):
        v = voices([(2.40, 4.25)])
        self.assertEqual(line_tidy.tighten_times([row("a", 2.04, 4.05)], None)[1]["moved"], [])
        self.assertEqual(line_tidy.tighten_times([row("a", 2.04, 4.05)], Path("/nonexistent.wav"))[1]["moved"], [])
        old = line_tidy.TIGHTEN_TIMES
        try:
            line_tidy.TIGHTEN_TIMES = False
            self.assertEqual(line_tidy.tighten_times([row("a", 2.04, 4.05)], v)[1]["moved"], [])
        finally:
            line_tidy.TIGHTEN_TIMES = old

    def test_the_long_dub_runs_it_after_the_other_time_rules(self):
        src = (Path(__file__).resolve().parent.parent / "longdub_service.py").read_text(encoding="utf-8")
        self.assertLess(src.index("line_tidy.snap_starts(rows, vocals_all)"), src.index("line_tidy.tighten_times(rows, vocals_all)"))
        self.assertLess(src.index("line_tidy.tighten_times(rows, vocals_all)"), src.index("rows = _kept_restore(job, _kept, rows)"))


if __name__ == "__main__":
    unittest.main()
