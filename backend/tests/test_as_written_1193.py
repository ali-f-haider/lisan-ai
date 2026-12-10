"""1.119.3: a long-dub line set to "As written" gets the feeling only, never an acting note (the note made the voice end with a sukoon)."""
import unittest

import inworld_service


class AsWritten(unittest.TestCase):
    def test_the_acting_notes_are_left_out_only_for_as_written(self):
        r = dict(text="Lock him in irons", emotion="angry", acting_user_note="cold and clipped, final")
        self.assertIn("cold and clipped", inworld_service.row_tag(r))
        for mode in ("auto", "stop", "join"):
            self.assertIn("cold and clipped", inworld_service.row_tag(dict(r, waqf=mode)))
        self.assertEqual(inworld_service.row_tag(dict(r, waqf="exact")), inworld_service.instruction_tag("angry"))
        ai = dict(text="x", emotion="sad", acting="weary and broken", waqf="exact")
        ai["acting_for"] = inworld_service.acting_key(ai)
        self.assertEqual(inworld_service.row_tag(ai), inworld_service.instruction_tag("sad"))
        self.assertEqual(inworld_service.row_tag(dict(text="x", emotion="neutral", waqf="exact")), "")


if __name__ == "__main__":
    unittest.main()
