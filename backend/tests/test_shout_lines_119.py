"""1.119.0: shouted lines of a long dub are acted like the original and follow its full loudness.

Ali, 12 Dec 2026: shouting and yelling did not reach the original's level or force. The film-like take (seed_acting) copies the
real shout; it now runs by itself for the lines that are shouted, and only for those."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import seed_acting

ROOT = Path(__file__).resolve().parent.parent


def row(sid, emotion="neutral", **more):
    r = dict(segment_id=sid, start=1.0, end=2.0, text="x", arabic_text="يَا قُرَيْش", emotion=emotion, speaker_id="s1")
    r.update(more)
    return r


class WhichLines(unittest.TestCase):
    def test_the_style_or_the_acting_note_says_it_is_shouted(self):
        self.assertTrue(seed_acting.is_shout(row("a", "angry, shouting")))
        self.assertTrue(seed_acting.is_shout(row("a", "yelling")))
        self.assertTrue(seed_acting.is_shout(row("a", "commanding", acting="shouting across the camp, urgent")))
        self.assertTrue(seed_acting.is_shout(row("a", "commanding", acting_user_note="a battle cry, full force")))
        self.assertTrue(seed_acting.is_shout(row("a", "excited", acting="calls out to the crowd")))

    def test_a_firm_or_angry_line_is_not_a_shout(self):
        self.assertFalse(seed_acting.is_shout(row("a", "commanding", acting="firm and cold, clipped")))
        self.assertFalse(seed_acting.is_shout(row("a", "angry")))
        self.assertFalse(seed_acting.is_shout(row("a", "sad", acting="crying softly")))        # "crying" alone is not "crying out"
        self.assertFalse(seed_acting.is_shout({}))
        self.assertFalse(seed_acting.is_shout(None))


class HeardInTheVoice(unittest.TestCase):
    """1.119.1, numbers from Ali's film part (12 Dec 2026): the labels caught nothing, the pitch separates the shouts cleanly."""

    def rows(self):
        return ([dict(segment_id=f"j{i}", speaker_id="AbuJahl") for i in range(6)]            # five calm lines and one oath
                + [dict(segment_id=f"c{i}", speaker_id="Crier") for i in range(3)]            # a man who only ever shouts
                + [dict(segment_id="w0", speaker_id="Hind"), dict(segment_id="o0", speaker_id="Orator"), dict(segment_id="o1", speaker_id="Orator")])

    def test_a_line_far_above_its_speakers_usual_pitch_is_a_shout(self):
        pitch = {"j0": 85, "j1": 95, "j2": 86, "j3": 92, "j4": 96, "j5": 160, "c0": 432, "c1": 444, "c2": 308, "w0": 178, "o0": 167, "o1": 182}
        got = seed_acting.shout_by_pitch(self.rows(), pitch, {"AbuJahl": "male", "Crier": "male", "Hind": "female", "Orator": "male"})
        self.assertEqual(got, ["j5", "c0", "c1", "c2"])          # the oath (160 against his 94) and every line of the crier
        # a woman at her normal pitch and a man with a higher voice are not shouting

    def test_an_unknown_gender_is_judged_more_carefully_and_unmeasured_lines_are_skipped(self):
        rows = [dict(segment_id="a", speaker_id="X"), dict(segment_id="b", speaker_id="X"), dict(segment_id="c", speaker_id="X")]
        self.assertEqual(seed_acting.shout_by_pitch(rows, {"a": 240, "b": 250}, {}), [])            # under 1.6 x 160
        self.assertEqual(seed_acting.shout_by_pitch(rows, {"a": 240, "b": 250}, {"X": "male"}), ["a", "b"])
        self.assertEqual(seed_acting.shout_by_pitch(rows, {}, {}), [])
        self.assertEqual(seed_acting.shout_by_pitch(None, None, None), [])

    def test_heard_lines_get_a_take_like_labelled_ones(self):
        rows = [row("a", "commanding"), row("b", "calm"), row("c", "shouting")]
        with patch.object(seed_acting, "settings", lambda: {"on": False, "shout": True, "per_line": 1, "workers": 4}):
            self.assertEqual(seed_acting.auto_ids(rows, "fal", "gem", heard=["a"]), ["a", "c"])

    def test_the_standard_voice_is_told_to_shout_as_well(self):
        import inworld_service
        self.assertEqual(inworld_service.with_shout("[cold and commanding] "), "[cold and commanding, shout] ")
        self.assertEqual(inworld_service.with_shout(""), "[shout] ")
        self.assertEqual(inworld_service.with_shout("[yell] "), "[yell] ")

    def test_the_dub_uses_the_voice_for_price_plan_instruction_and_level(self):
        service = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn("seed_acting.auto_ids(rows, FAL_API_KEY, GEMINI_API_KEY, _shout_heard(job, rows))", service)
        self.assertIn('"shout_ids": sorted(set(_shout_heard(job, read_segments(job)))', service)
        self.assertIn("tag = inworld_service.with_shout(tag)", service)
        self.assertIn('it["key"] in set((job.get("dub_plan") or {}).get("shout_ids") or [])', service)


class Settings(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.p1 = patch.object(seed_acting, "_FOLDER", self.dir); self.p2 = patch.object(seed_acting, "_FILE", self.dir / "settings.json")
        self.p1.start(); self.p2.start()

    def tearDown(self):
        self.p1.stop(); self.p2.stop()

    def test_the_shout_switch_is_on_until_switched_off_and_keeps_the_main_switch_apart(self):
        self.assertEqual((seed_acting.settings()["on"], seed_acting.settings()["shout"]), (False, True))
        seed_acting.set_settings(shout=False)
        self.assertEqual((seed_acting.settings()["on"], seed_acting.settings()["shout"]), (False, False))
        seed_acting.set_settings(on=True)
        self.assertEqual((seed_acting.settings()["on"], seed_acting.settings()["shout"]), (True, False))

    def test_which_lines_get_a_take_by_themselves(self):
        rows = [row("a", "shouting"), row("b", "calm"), row("c", "yelling", arabic_text="  "), row("d", "neutral", acting="roaring with anger")]
        self.assertEqual(seed_acting.auto_ids(rows, "fal", "gem"), ["a", "d"])          # no Arabic text, no take
        self.assertEqual(seed_acting.auto_ids(rows, "", "gem"), [])                     # keys missing
        seed_acting.set_settings(shout=False)
        self.assertEqual(seed_acting.auto_ids(rows, "fal", "gem"), [])
        seed_acting.set_settings(on=True)
        self.assertIsNone(seed_acting.auto_ids(rows, "fal", "gem"))                     # the main switch: every line


class Wiring(unittest.TestCase):
    def test_price_plan_takes_and_levels_all_use_the_same_choice(self):
        service = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn("acting_ids = seed_acting.auto_ids(rows, FAL_API_KEY, GEMINI_API_KEY", service)
        self.assertIn("acting = seed_acting.line_price(acting_lines + int(math.ceil(acting_lines * ACT_RETAKE_SHARE)))", service)
        self.assertIn('"acting_ids": seed_acting.auto_ids(read_segments(job), FAL_API_KEY, GEMINI_API_KEY', service)
        self.assertIn("if only is not None and sid not in only:", service)
        self.assertIn("voice_level.voice_gain(it[\"orig\"], it[\"dub\"], it.get(\"peak\"), None, GAIN_MAX_DB, PEAK_CEIL_DB)", service)

    def test_the_admin_page_has_the_switch(self):
        admin = (ROOT / "admin.html").read_text(encoding="utf-8")
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('id="saShout"', admin); self.assertIn("shout: document.getElementById('saShout').checked", admin)
        self.assertIn("seed_acting.set_settings(on=body.on, per_line=body.per_line, shout=body.shout)", main)


if __name__ == "__main__":
    unittest.main()
