"""1.119.4: the Tashkeel button completes words that carry only some marks, keeps every mark the person set, and is never silent."""
import unittest
from pathlib import Path
from unittest.mock import patch

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


class Words(unittest.TestCase):
    def test_fully_marked_words_are_complete(self):
        for w in ("الْحَدِيدِ", "يَقُولُونَ", "كِتَابًا", "عَلَى", "اللَّهِ", "الشَّمْسُ", "أُولَٰئِكَ", "مُوسَى", "فَلْنُوثِقْهُ", "بِالْحَدِيدِ."):
            self.assertFalse(ld._word_partial(w), w)

    def test_a_word_with_only_its_ending_or_one_mark_is_partial(self):
        for w in ("الحديدَ", "بالحديدِ.", "يقولونَ", "كتابًا"):
            self.assertTrue(ld._word_partial(w), w)
        self.assertFalse(ld._word_partial("الحديد"))          # no marks at all: that is the old case (_word_needs_tashkeel)
        self.assertFalse(ld._word_partial("مِن"))              # a short word with one missing mark is let be

    def test_the_button_has_work_only_when_a_word_is_bare_or_partial(self):
        self.assertFalse(ld.button_needs_tashkeel("فَلْنُوثِقْهُ بِالْحَدِيدِ."))
        self.assertTrue(ld.button_needs_tashkeel("فَلْنُوثِقْهُ بالحديدَ."))
        self.assertTrue(ld.button_needs_tashkeel("فَلْنُوثِقْهُ بالحديد."))


class Merge(unittest.TestCase):
    def test_the_persons_marks_stay_and_only_missing_ones_are_added(self):
        mine = "فَلْنُوثِقْهُ بالحديدَ."
        theirs = "فَلْنُوثِقْهُ بِالْحَدِيدِ."              # the AI would have put kasra at the end
        self.assertEqual(ld.merge_tashkeel(mine, theirs, complete=True), "فَلْنُوثِقْهُ بِالْحَدِيدَ.")
        self.assertEqual(ld.merge_tashkeel(mine, theirs), mine)          # the automatic pass keeps partly marked words as they are

    def test_a_word_whose_letters_changed_is_kept(self):
        self.assertEqual(ld.merge_tashkeel("بالحديدَ", "بِالْحَدِيثِ", complete=True), "بالحديدَ")
        self.assertEqual(ld.merge_tashkeel("الحديدَ هنا", "الْحَدِيدِ", complete=True), "الحديدَ هنا")   # different word count

    def test_a_hamza_the_ai_restores_on_the_alef_does_not_block_the_word(self):
        self.assertEqual(ld._complete_word("اكبرُ", "أَكْبَرُ"), "أَكْبَرُ")


class Button(unittest.TestCase):
    def job(self, text):
        return {"id": "j", "status": "editing"}, [{"segment_id": "s", "arabic_text": text}]

    def test_nothing_to_do_is_reported_and_no_ai_call_is_made(self):
        job, rows = self.job("فَلْنُوثِقْهُ بِالْحَدِيدِ.")
        with patch.object(ld, "read_segments", lambda j: rows), patch("gemini_service.add_tashkeel_lines") as ai:
            self.assertEqual(ld.tashkeel_line(job, "s"), (True, ld.TASHKEEL_COMPLETE, rows[0]["arabic_text"]))
            ai.assert_not_called()

    def test_a_partial_word_is_sent_with_the_complete_rule(self):
        job, rows = self.job("فَلْنُوثِقْهُ بالحديدَ.")
        saved = []
        with patch.object(ld, "read_segments", lambda j: rows), patch.object(ld, "_write_segments", lambda j, r: saved.append(r)), \
                patch("gemini_service.add_tashkeel_lines", return_value={"s": "فَلْنُوثِقْهُ بِالْحَدِيدِ."}) as ai:
            ok, msg, new = ld.tashkeel_line(job, "s")
        self.assertEqual((ok, new), (True, "فَلْنُوثِقْهُ بِالْحَدِيدَ."))
        self.assertTrue(ai.call_args.kwargs.get("complete"))

    def test_both_pages_say_so_instead_of_staying_silent(self):
        self.assertIn("if(data.tashkeel_complete) notify('info'", (ROOT / "dub_long_edit.js").read_text(encoding="utf-8"))
        self.assertIn("if (r.data.complete) { alertMsg(T.tashkeelComplete); return; }", (ROOT / "dub_long.html").read_text(encoding="utf-8"))
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('result["tashkeel_complete"] = True', main)
        self.assertIn('"complete": msg == longdub_service.TASHKEEL_COMPLETE', main)


if __name__ == "__main__":
    unittest.main()
