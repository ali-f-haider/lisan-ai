"""1.118.0: a take read unnaturally slowly never becomes a line without a fight.

Ali's film, 10 Dec 2026 (job 9aaa212c): the Arabic was 1.39x the original's length before any speed-up; reworded lines show
takes of 4 to 6 letters a second next to normal ones of 8 to 10. Three layers: the AI's acting note loses its slow-pace words,
a slow take is spoken again with a plainer instruction, and a line that stays slow is reported."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import inworld_service
import longdub_service as ld

AR = "وَنُغْلِقُ عَلَيْهِ الْبَابَ"          # 18 letters


def row(**more):
    r = dict(segment_id="seg_1", start=10.0, end=12.0, text="Lock the door behind him", arabic_text=AR, emotion="serious", speaker_id="s1")
    r.update(more)
    return r


class Notes(unittest.TestCase):
    def test_the_ai_note_loses_only_its_slow_parts(self):
        self.assertEqual(inworld_service.without_pace("cold, measured, each word deliberate"), "cold")
        self.assertEqual(inworld_service.without_pace("hushed, urgent and furious"), "hushed, urgent and furious")
        self.assertEqual(inworld_service.without_pace("slowly"), "")
        r = row(acting="cold and menacing, measured")
        r["acting_for"] = inworld_service.acting_key(r)
        self.assertEqual(inworld_service.ai_note(r), "cold and menacing")
        self.assertEqual(inworld_service.row_tag(r), "[cold and menacing] ")

    def test_a_note_that_was_only_about_pace_falls_back_to_the_feeling(self):
        r = row(acting="slow and deliberate")
        r["acting_for"] = inworld_service.acting_key(r)
        self.assertEqual(inworld_service.row_tag(r), inworld_service.instruction_tag("serious"))

    def test_the_customers_own_direction_is_never_changed(self):
        r = row(acting_user_note="slowly, savoring every word")
        self.assertIn("slowly", inworld_service.row_tag(r))
        self.assertTrue(inworld_service.wants_slow(r))
        self.assertTrue(inworld_service.wants_slow(row(emotion="sad, slowly", emotion_set=True)))
        self.assertFalse(inworld_service.wants_slow(row(emotion="sad, slowly")))          # the AI's choice is not the customer's wish
        self.assertFalse(inworld_service.wants_slow(row(acting_user_note="cold and angry")))

    def test_the_plain_tag_has_no_note_and_no_slow_pace(self):
        self.assertEqual(inworld_service.plain_tag("sad, slowly"), inworld_service.instruction_tag("sad"))
        self.assertEqual(inworld_service.plain_tag("neutral"), "")


class Detection(unittest.TestCase):
    def test_slow_means_under_the_rate_and_longer_than_the_original_line(self):
        self.assertTrue(ld._slow_take(AR, {"raw": 3.6}, 2.0))            # 5 letters a second, 3.6 s for a 2 s line
        self.assertFalse(ld._slow_take(AR, {"raw": 2.0}, 2.0))           # 9 a second
        self.assertFalse(ld._slow_take(AR, {"raw": 3.6}, 3.6))           # slow, but so was the original: it fits its own time
        self.assertFalse(ld._slow_take("يَا قُرَيْش", {"raw": 2.0}, 0.8))  # too short to judge by its rate
        self.assertFalse(ld._slow_take(AR, {}, 2.0))


class Retake(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.raw, self.fit = self.dir / "seg_1.mp3", self.dir / "seg_1.wav"
        self.raw.write_bytes(b"first"); self.fit.write_bytes(b"first-fit")
        self.events = []

    def run_ladder(self, lengths, ladder):
        """lengths: the natural length of each new take, in the order they are spoken (None = the voice gave nothing)."""
        said, it = [], iter(lengths)

        def tts(voice, text, waqf=None, gap=None, delivery=None):
            said.append(text)
            n = next(it)
            return (None, "no audio") if n is None else (("take%.2f" % n).encode(), "")

        def fit_line(raw, out, slot, room, loud_ref, start):
            n = float(Path(raw).read_bytes().decode()[4:])
            Path(out).write_bytes(Path(raw).read_bytes() + b"-fit")
            return {"raw": n, "dur": min(n, room), "tempo": 1.0}

        with patch.object(ld, "_tts_with_retry", tts), patch.object(ld, "_fit_line", fit_line), \
                patch.object(ld, "_ev", lambda job, step, status="ok", detail="", credits=None: self.events.append((step, status, detail))):
            meta, tag = ld._retake_slow({"id": "j"}, row(), "voice", "[note] ", ladder, {"raw": 3.6, "dur": 2.5, "tempo": 1.25},
                                        self.raw, self.fit, 2.0, 2.5, None, 10.0, 1.0)
        return meta, tag, said

    def test_the_first_plainer_take_that_is_not_slow_is_used_and_the_ladder_stops(self):
        meta, tag, said = self.run_ladder([2.0, 1.0], [("feeling only", "[sound serious] "), ("nothing", "")])
        self.assertEqual(said, ["[sound serious] " + AR])                 # the second step was not needed (and not paid)
        self.assertEqual((meta["raw"], tag), (2.0, "[sound serious] "))
        self.assertNotIn("slow", meta)
        self.assertEqual(self.raw.read_bytes(), b"take2.00"); self.assertEqual(self.fit.read_bytes(), b"take2.00-fit")
        self.assertEqual(self.events[0][:2], ("slow_take", "ok"))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["seg_1.mp3", "seg_1.wav"])       # nothing left lying around

    def test_the_fastest_take_wins_and_a_line_that_stays_slow_is_marked(self):
        meta, tag, said = self.run_ladder([3.9, 3.0], [("feeling only", "[sound serious] "), ("nothing", "")])
        self.assertEqual(len(said), 2)
        self.assertEqual((meta["raw"], tag), (3.0, ""))                   # the slower retake was thrown away, the fastest kept
        self.assertTrue(meta["slow"])
        self.assertEqual(self.events[0][1], "failed"); self.assertIn("STILL SLOW", self.events[0][2])
        self.assertEqual(self.raw.read_bytes(), b"take3.00")

    def test_a_retake_that_is_worse_or_missing_keeps_the_first_take(self):
        meta, tag, _ = self.run_ladder([None, 4.2], [("feeling only", "[sound serious] "), ("nothing", "")])
        self.assertEqual((meta["raw"], tag), (3.6, "[note] "))
        self.assertEqual(self.raw.read_bytes(), b"first")
        self.assertTrue(meta["slow"])


class Wiring(unittest.TestCase):
    def test_the_dub_and_the_correction_run_both_use_the_guard(self):
        root = Path(__file__).resolve().parent.parent
        service = (root / "longdub_service.py").read_text(encoding="utf-8")
        edits = (root / "longdub_edits.py").read_text(encoding="utf-8")
        loop = service.index('meta = _fit_line(raw, d / "fit" / f"{sid}.wav", slot, room, loud_ref, float(r["start"]))')
        self.assertIn("_slow_take(r[\"arabic_text\"], meta, slot) and not inworld_service.wants_slow(r)", service[loop:loop + 400])
        self.assertLess(service.index("meta, tag = _retake_slow("), service.index("meta, new_text = _rephrase_to_fit(job, r, tag, meta, slot, room"))   # before any rewording
        self.assertIn('(dub.get("tags") or {}).get(sid, inworld_service.row_tag(r))', service)
        self.assertIn("ld._slow_take(row['arabic_text'], meta, slot) and not inworld_service.wants_slow(row)", edits)


if __name__ == "__main__":
    unittest.main()
