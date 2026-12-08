"""1.116.0: the correction page has one file picker. The file chosen at Open is sent to the server only when a started step
needs it; the separate "Attach the original" card is gone."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class OneFilePicker(unittest.TestCase):
    def setUp(self):
        self.js = (ROOT / "dub_long_edit.js").read_text(encoding="utf-8")
        self.html = (ROOT / "dub_long_edit.html").read_text(encoding="utf-8")
        self.main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.edits = (ROOT / "longdub_edits.py").read_text(encoding="utf-8")

    def test_the_attach_card_is_gone(self):
        for part in ('id="recovery"', 'id="original"', 'id="restore"'):
            self.assertNotIn(part, self.html)
        for part in ("$('recovery')", "$('restore')", "$('original')", "restoreStatus"):
            self.assertNotIn(part, self.js)
        self.assertEqual(self.html.count('type="file"'), 1)

    def test_the_opened_file_is_kept_and_sent_only_on_need(self):
        self.assertEqual(self.js.count("file: file}"), 2)                 # Open and the player dialog both keep the File
        self.assertIn("ex.code!=='needs_original'", self.js)
        self.assertIn("async function autoSend(", self.js)
        self.assertIn("file.size!==+info.size", self.js)                  # a re-saved copy is never uploaded for nothing
        self.assertNotIn("nothing is uploaded", self.js)

    def test_a_price_is_confirmed_after_the_file_was_sent(self):
        self.assertIn("ids.length&&(ids.length>1||actingNote||sent)", self.js)

    def test_the_server_marks_the_need(self):
        self.assertIn('answer["code"] = "needs_original"', self.main)
        self.assertEqual(self.edits.count("raise ValueError(NEEDS_ORIGINAL + "), 2)
        self.assertIn("payload['acting_needs_original']", self.edits)
        self.assertLess(self.edits.index("payload['token'] ="), self.edits.index("payload['acting_needs_original']"))


    def test_untick_all_is_there(self):                                    # 1.116.2
        self.assertIn('id="untick"', self.html)
        self.assertIn("$('untick').onclick=function(){if(working||!state)return;selected.clear();count();renderLines();};", self.js)
        self.assertIn("$('untick').hidden = !selected.size;", self.js)
        self.assertNotIn("'finish'", self.js); self.assertNotIn('id="finish"', self.html)      # 1.116.3: Finish corrections is gone


if __name__ == "__main__":
    unittest.main()
