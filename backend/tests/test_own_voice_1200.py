"""1.120.0: film-like acting uses the speaker's own voice from the film as Seed's voice sample."""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_acting
import longdub_service as ld


def tone(path, sec, hz=120):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={hz}:duration={sec}",
                    "-ac", "1", "-ar", "44100", str(path)], check=True)
    return Path(path)


class OwnVoiceSample(unittest.TestCase):
    def test_padded_and_cut(self):
        with tempfile.TemporaryDirectory() as d:
            short = seed_acting.own_voice_sample(tone(Path(d) / "a.wav", 1.5), Path(d) / "a.mp3")
            self.assertIsNotNone(short)
            self.assertGreaterEqual(seed_acting._dur(short), seed_acting.MIN_SAMPLE_SEC)
            long_ = seed_acting.own_voice_sample(tone(Path(d) / "b.wav", 40), Path(d) / "b.mp3")
            self.assertLessEqual(seed_acting._dur(long_), seed_acting.MAX_SAMPLE_SEC + 1)

    def test_too_little_speech(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(seed_acting.own_voice_sample(tone(Path(d) / "a.wav", 0.8), Path(d) / "a.mp3"))
            self.assertIsNone(seed_acting.own_voice_sample(Path(d) / "missing.wav", Path(d) / "m.mp3"))

    def test_short_dub_lines(self):
        with tempfile.TemporaryDirectory() as d:
            src = tone(Path(d) / "voc.wav", 30)
            out = seed_acting.own_voice_from_lines(src, [(1, 4), (10, 12.5), (20, 20.2)], Path(d) / "own.mp3")
            self.assertIsNotNone(out)
            self.assertAlmostEqual(seed_acting._dur(out), 5.5, delta=0.4)
            self.assertIsNone(seed_acting.own_voice_from_lines(src, [(1, 1.5)], Path(d) / "none.mp3"))

    def test_film_voices_record(self):
        with tempfile.TemporaryDirectory() as d:
            seed_acting.remember_film_voices(d, "job1", {"Speaker 1": "v1"})
            seed_acting.remember_film_voices(d, "job1", {"Speaker 2": "v2"})
            self.assertEqual(seed_acting.film_voice_speaker(d, "job1", "v1"), "Speaker 1")
            self.assertEqual(seed_acting.film_voice_speaker(d, "job1", "v2"), "Speaker 2")
            self.assertIsNone(seed_acting.film_voice_speaker(d, "job1", "uploaded"))
            self.assertIsNone(seed_acting.film_voice_speaker(d, "other", "v1"))


class RaisedLinesLast(unittest.TestCase):
    def test_raised_ids(self):
        rows = [{"segment_id": f"s{i}", "speaker_id": "A", "start": i, "end": i + 1} for i in range(6)]
        hz = {"s0": 200, "s1": 95, "s2": 100, "s3": 105, "s4": 210, "s5": 98}
        with patch.object(ld, "_line_pitches", lambda job, rows: hz):
            self.assertEqual(ld._raised_ids({}, rows, "A", rows), {"s0", "s4"})
        with patch.object(ld, "_line_pitches", lambda job, rows: {"s0": 200}):
            self.assertEqual(ld._raised_ids({}, rows, "A", rows), set())      # too few measured lines: nothing is moved

    def test_never_raises(self):
        with patch.object(ld, "_line_pitches", side_effect=RuntimeError("x")):
            self.assertEqual(ld._raised_ids({}, [], "A", []), set())


class ShortenedLineActedAgain(unittest.TestCase):
    def test_acting_again_uses_saved_samples(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "acting").mkdir()
            sample, perf = tone(d / "s.wav", 3), tone(d / "p.wav", 3)
            dub = {"acting_inputs": {"x": [str(sample), str(perf)]}}
            seen = {}

            def take(job_id, text, vs, pf, out, *a, **kw):
                seen["text"], seen["sample"] = text, vs
                return {"ok": True, "path": str(tone(out, 1.0)), "usd": 0.001}

            def place(dub_, sid, res, meta, *a):
                dub_.setdefault("acting", {})[sid] = "seed"
                return {"engine": "seed"}
            with patch.object(seed_acting, "take", take), patch.object(ld, "_place_acting", place):
                m = ld._acting_again({"id": "j"}, dub, {"segment_id": "x", "start": 0.0}, "نص أقصر", {"engine": "inworld"},
                                     1.0, 1.2, 1.3, None, d)
            self.assertEqual(m, {"engine": "seed"})
            self.assertEqual(seen["text"], "نص أقصر")
            self.assertEqual(Path(seen["sample"]), sample)

    def test_without_samples_keeps_standard_take(self):
        dub = {}
        m = ld._acting_again({"id": "j"}, dub, {"segment_id": "x", "start": 0.0}, "نص", {"engine": "inworld"}, 1, 1, 1, None, Path("/tmp"))
        self.assertEqual(m, {"engine": "inworld"})
        self.assertEqual(dub["acting"]["x"], "line shortened")


class RefundCountsActedShortLines(unittest.TestCase):
    def test_shortened_and_acted_is_not_refunded(self):
        job = {"id": "j", "dub_plan": {"acting": 4, "acting_per_line": 2}}
        dub = {"acting": {"a": "seed", "b": "seed"}, "lines": {"a": {}, "b": {}},
               "rephrased": {"a": {"seed": True}, "b": {"after": "x"}}}
        got = {}
        with patch.object(ld, "_remaining", lambda job, kind: 99), \
             patch.object(ld, "_refund", lambda job, uid, n, kind, why: got.setdefault("n", n) or True), \
             patch.object(ld, "_ev", lambda *a, **k: None):
            ld._acting_refund(job, "u", dub)
        self.assertEqual(got.get("n"), 2)       # only line b (shortened, standard voice) is given back


if __name__ == "__main__":
    unittest.main()
