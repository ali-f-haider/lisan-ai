"""1.131.0: only the speaker's own voice goes to the acting service (it refuses the original line as an acting example)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import seed_acting as sa

ROOT = Path(__file__).resolve().parent.parent


class VoiceOnly(unittest.TestCase):
    def test_default_sends_one_clip_and_the_chosen_wording(self):
        self.assertFalse(sa.PERFORMANCE_REF)
        seen = {}

        def call(key, voice, perf, prompt):
            seen.update(voice=voice, perf=perf, prompt=prompt)
            return None, "error: test"
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sa, "ready", lambda *a: True):
            v = Path(d) / "v.mp3"; v.write_bytes(b"x")
            sa.take("j", "قِفْ هُنَا.", v, None, Path(d) / "o.wav", "k", "g", call=call)
        self.assertIsNone(seen["perf"])
        self.assertIn("@Audio1", seen["prompt"])
        self.assertNotIn("@Audio2", seen["prompt"])
        self.assertIn("at a natural pace", seen["prompt"])

    def test_long_dub_skips_the_slowed_original(self):
        src = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn("if stretch and stretch > 1.02 and seed_acting.PERFORMANCE_REF:", src)
        self.assertIn("if long_ and not seed_acting.PERFORMANCE_REF:", src)


if __name__ == "__main__":
    unittest.main()
