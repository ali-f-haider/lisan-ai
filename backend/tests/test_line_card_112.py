"""Every line as a tidy card on the long-dub page and the correction page (1.112.0)."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class WiringTests(unittest.TestCase):
    def test_both_pages_use_the_card(self):
        for page in ("dub_long.html", "dub_long_edit.html"):
            self.assertIn('<script src="/line_card.js"></script>', (ROOT / page).read_text(encoding="utf-8"), page)
        ld = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        ed = (ROOT / "dub_long_edit.js").read_text(encoding="utf-8")
        self.assertIn("card = LisanLineCard.build({", ld)
        self.assertIn("var card=LisanLineCard.build({", ed)
        for text in (ld, ed):
            for key in ("arabicIcons:", "more: [bMan, removalBtn]".replace(" ", "") if text is ed else "more: [bMan, removalBtn]", ".fit("):
                self.assertIn(key, text if text is ld else text.replace(" ", ""))
        self.assertIn('@app.get("/line_card.js")', (ROOT / "main.py").read_text(encoding="utf-8"))
        css = (ROOT / "longdub_editor.css").read_text(encoding="utf-8")
        for key in (".ld-seg.lc {", ".lc-menu.open", ".lc-fit.long", ".ld-colhead { display: none; }"):
            self.assertIn(key, css)
        card = (ROOT / "line_card.js").read_text(encoding="utf-8")
        self.assertIn("window.LisanLineCard = { build: build, icon: icon, fitOf: fitOf };", card)
        self.assertIn("مناسب", card)


if __name__ == "__main__":
    unittest.main()
