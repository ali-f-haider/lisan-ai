"""1.128.2: the music repair count is kept until its inputs change; the page says what the price check is doing."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


class MusicCountKept(unittest.TestCase):
    def test_counted_once_then_reused_until_lines_change(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            (wd / "background.wav").write_bytes(b"x")
            rows = [{"segment_id": "a", "text": "hi", "start": 1.0, "end": 2.0}]
            calls = []
            fake_count = lambda *a, **k: calls.append(1) or 3
            job = {"id": "j"}
            with mock.patch.object(ld, "_wd", lambda j: wd), mock.patch.object(ld, "read_segments", lambda j: rows), \
                 mock.patch.object(ld, "_job_pricing", lambda j: {"music_fill_credits": 10}), \
                 mock.patch.object(ld.dub_background, "speech_spans", lambda *a, **k: []), \
                 mock.patch.object(ld.dub_background, "mute", lambda bg, v, muted, s: muted), \
                 mock.patch.object(ld.dub_background, "count_repairs", fake_count), \
                 mock.patch.object(ld, "FAL_API_KEY", "k"), mock.patch.object(ld.music_fill, "ENABLED", True):
                self.assertEqual(ld.music_quote(job)["repairs"], 3)
                self.assertEqual(ld.music_quote(job)["repairs"], 3)
                self.assertEqual(len(calls), 1)
                rows[0]["end"] = 2.5
                ld.music_quote(job)
                self.assertEqual(len(calls), 2)


class Page(unittest.TestCase):
    def test_progress_text(self):
        t = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        self.assertEqual(t.count("checkingTash: function (n)"), 2)
        self.assertIn('id = "priceProgress"', t)


if __name__ == "__main__":
    unittest.main()
