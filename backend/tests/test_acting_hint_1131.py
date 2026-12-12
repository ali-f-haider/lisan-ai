"""1.113.1: the film-like acting line by line (the 🎭 button), a hint that says how, and a stricter letter check."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class HintTests(unittest.TestCase):
    def test_long_dub_finished_screen(self):
        page = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        self.assertIn("id='actingHint'", page)
        self.assertIn("/dub-long-edit?project=' + encodeURIComponent(j.id)", page)
        self.assertIn("حسّن الأداء التمثيلي", page)
        self.assertEqual(page.count("actingHint: \""), 2)            # English and Arabic

    def test_short_dub_result(self):
        self.assertIn('<p class="note" id="actingHint">', (ROOT / "index.html").read_text(encoding="utf-8"))
        app = (ROOT / "app.js").read_text(encoding="utf-8")
        self.assertIn("        actingHint: {", app)
        self.assertIn("اضغط 🎭 على ذلك السطر في الخطوة 2", app)

    def test_correction_page_opens_the_project(self):
        self.assertIn("new URLSearchParams(location.search).get('project')", (ROOT / "dub_long_edit.js").read_text(encoding="utf-8"))

    def test_letter_check(self):
        src = (ROOT / "seed_acting.py").read_text(encoding="utf-8")
        self.assertIn("letter by letter", src)
        self.assertIn("you are not sure, ok is false", src)
        self.assertIn('"thinkingLevel": "medium"', src)

    def test_admin_recommends_on(self):
        # 1.120.0: every line again, now with the speaker's own voice from the film (Ali, 12 Dec 2026)
        self.assertIn("recommended: <strong>on</strong> since 1.120.0", (ROOT / "admin.html").read_text(encoding="utf-8"))
        for f in ("dub_long.html", "index.html", "app.js"):
            text = (ROOT / f).read_text(encoding="utf-8")
            self.assertNotIn("Seed", text.replace("seed_acting", ""), f)    # never named to customers


class StyleCheckTests(unittest.TestCase):
    def test_correction_style_check_uses_the_player_sound_when_needed(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        i = main.index('@app.post("/api/longdub/{job_id}/corrections/emotion")')
        route = main[i:i + 2200]
        self.assertIn("heard = longdub_edits.player_source(job)", route)
        self.assertIn("longdub_service.preview_path(heard)", route)
        self.assertIn('"code": "no_original_audio"', route)
        self.assertNotIn("Attach the original file first to check this line's style from audio.", main)

    def test_style_check_from_the_file_opened_in_the_page(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        i = main.index('@app.post("/api/longdub/{job_id}/corrections/emotion_clip")')
        route = main[i:i + 2600]
        for key in ("clip: UploadFile = File(...)", "await clip.read(3_000_001)", 'row["end"] - row["start"] > 30', "emotion_review.inspect", "raw.unlink(missing_ok=True)"):
            self.assertIn(key, route)
        js = (ROOT / "dub_long_edit.js").read_text(encoding="utf-8")
        for key in ("function localClipTools()", "createMediaStreamDestination", "new MediaRecorder(", "data.code !== 'no_original_audio'",
                    "'/corrections/emotion_clip'", "var tools = localClipTools();"):
            self.assertIn(key, js)


if __name__ == "__main__":
    unittest.main()
