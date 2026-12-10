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
        self.assertIn("acting_ids = seed_acting.auto_ids(rows, FAL_API_KEY, GEMINI_API_KEY)", service)
        self.assertIn("acting = seed_acting.line_price(acting_lines)", service)
        self.assertIn('"acting_ids": seed_acting.auto_ids(read_segments(job), FAL_API_KEY, GEMINI_API_KEY)', service)
        self.assertIn("if only is not None and sid not in only:", service)
        self.assertIn("voice_level.voice_gain(it[\"orig\"], it[\"dub\"], it.get(\"peak\"), None, GAIN_MAX_DB, PEAK_CEIL_DB)", service)

    def test_the_admin_page_has_the_switch(self):
        admin = (ROOT / "admin.html").read_text(encoding="utf-8")
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('id="saShout"', admin); self.assertIn("shout: document.getElementById('saShout').checked", admin)
        self.assertIn("seed_acting.set_settings(on=body.on, per_line=body.per_line, shout=body.shout)", main)


if __name__ == "__main__":
    unittest.main()
