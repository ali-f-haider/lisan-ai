"""The new design of the short-dub page and its admin switch (1.113.0)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import short_design

ROOT = Path(__file__).resolve().parent.parent
PAGE = "<!DOCTYPE html>\n<html>\n<head>\n<title>x</title>\n</head>\n<body>\n<p>hi</p>\n</body>\n</html>"


class SwitchTests(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.p = [mock.patch.object(short_design, "_FOLDER", d), mock.patch.object(short_design, "_FILE", d / "settings.json")]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def test_old_design_until_switched_on(self):
        self.assertEqual(short_design.settings(), {"new": False})
        self.assertFalse(short_design.use_new())
        self.assertTrue(short_design.use_new("new"))           # the admin's preview link
        short_design.set_settings(True)
        self.assertTrue(short_design.use_new())
        self.assertFalse(short_design.use_new("old"))
        self.assertTrue(short_design.use_new("anything else"))

    def test_page(self):
        self.assertEqual(short_design.apply(PAGE, False), PAGE)
        html = short_design.apply(PAGE, True)
        self.assertIn('<html class="sd-new">', html)
        self.assertIn('<link rel="stylesheet" href="/short_new.css">\n</head>', html)
        self.assertIn('<script src="/short_new.js" defer></script>\n</body>', html)
        self.assertEqual(short_design.apply(html, True), html)    # never added twice

    def test_real_page_has_the_tags(self):
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        html = short_design.apply(page, True)
        for key in ('<html class="sd-new">', "/short_new.css", "/short_new.js"):
            self.assertIn(key, html)


class WiringTests(unittest.TestCase):
    def test_server_and_admin(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        for key in ("def home(design: str = \"\"):", "short_design.apply(html, short_design.use_new(design))", '@app.get("/short_new.js")',
                    '@app.get("/short_new.css")', '@app.get("/api/admin/short_design")', '@app.post("/api/admin/short_design")'):
            self.assertIn(key, main)
        admin = (ROOT / "admin.html").read_text(encoding="utf-8")
        for key in ('id="sdNew" onchange="sdSave()"', "sdLoad();", "/app?design=new", "/app?design=old"):
            self.assertIn(key, admin)

    def test_new_design_files(self):
        js = (ROOT / "short_new.js").read_text(encoding="utf-8")
        for key in ('classList.contains("sd-new")', 'hookRender("renderTable", lineCards)', 'hookRender("renderSpeakerVoices", markVoices)',
                    "confirmTimeline", "/api/source/", "ارفع الفيديو", "راجع النص العربي", "اختر صوتاً لكل متحدث", "دبلجتك العربية"):
            self.assertIn(key, js)
        self.assertNotIn("Seed", js)
        for key in ("function renumber(t)", "the Step 3 list", "قائمة الخطوة 3", "#notifyPanel, #notifyHistoryPanel, .ld-overlay, .lt-bubble", "written.get(t) === t.nodeValue"):
            self.assertIn(key, js)      # old step numbers in messages are shown as the new ones, once
        css = (ROOT / "short_new.css").read_text(encoding="utf-8")
        self.assertIn("html.sd-new #mobileBlockOverlay { display: none !important; }", css)
        for line in css.splitlines():
            line = line.strip()
            if line and not line.startswith(("/*", "@media", "}")) and "{" in line:
                self.assertTrue(line.startswith("html.sd-new"), line)     # nothing changes in the old design


if __name__ == "__main__":
    unittest.main()
