"""1.128.0: a stopped dub goes back to the review; the confirm step needs the price without reserves; estimates kept 3 days;
length checked before upload; acting in the first waiting time; header credits open the buy page."""
import unittest
from pathlib import Path
from unittest import mock

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent
read = lambda n: (ROOT / n).read_text(encoding="utf-8")


class BackToReview(unittest.TestCase):
    def test_failed_dub_returns_to_review(self):
        job = {"id": "j-fail", "uid": "u", "status": "failed", "filename": "x.mp4", "dub": {"lines": {"a": 1}},
               "dub_plan": {"acting": 4}, "paid": {"fee": 5, "analysis": 10, "dub": 0}}
        with mock.patch.object(ld, "read_segments", lambda j: [{"segment_id": "a"}]), \
             mock.patch.object(ld, "_save", lambda j: None), mock.patch.object(ld, "_ev", lambda *a, **k: None), \
             mock.patch.object(ld, "_wd", lambda j: Path("/nonexistent-dir")):
            self.assertTrue(ld._back_to_review(job, "We couldn't finish dubbing this video"))
        self.assertEqual(job["status"], "editing")
        self.assertNotIn("dub", job)
        self.assertNotIn("dub_plan", job)
        self.assertEqual(job["dub_failed"]["lines_done"], 1)

    def test_no_lines_stays_failed(self):
        job = {"id": "j2", "status": "failed"}
        with mock.patch.object(ld, "read_segments", lambda j: []):
            self.assertFalse(ld._back_to_review(job, "x"))
        self.assertEqual(job["status"], "failed")

    def test_fail_calls_it_only_for_the_dub(self):
        src = read("longdub_service.py")
        self.assertIn('kept = _back_to_review(job, message) if (refund_kind == "dub" and not pending) else False', src)
        self.assertIn('job.pop("dub_failed", None)', src)


class ConfirmNeedsPriceWithoutReserves(unittest.TestCase):
    def test_price_has_need_min(self):
        src = read("longdub_service.py")
        self.assertIn('need_min = due - reserves', src)
        self.assertIn('charge_now = min(int(price["due"]), int(bal))', src)
        self.assertIn('"shorten": shorten_kept,', src)
        self.assertIn('"acting": acting_kept,', src)

    def test_page_uses_need_min(self):
        t = read("dub_long.html")
        self.assertIn("var short = p.credits == null || p.credits < needMin;", t)
        self.assertEqual(t.count("priceReserveNote:"), 2)


class Smaller(unittest.TestCase):
    def test_estimate_kept_three_days(self):
        self.assertEqual(ld.STALE_HOURS["estimated"], 72)

    def test_waiting_time_counts_acting(self):
        with mock.patch.object(ld, "_speed_factor", lambda k: 1.0):
            a = ld.estimate_times(600)
            b = ld.estimate_times(600, acting=True)
        self.assertGreater(b["dub_max"], a["dub_max"])

    def test_length_read_before_upload(self):
        t = read("dub_long.html")
        self.assertIn("function readMediaSeconds(file)", t)
        self.assertIn("T.tooLongPre(fmtMin(sec), maxMinL)", t)

    def test_arabic_minutes(self):
        t = read("dub_long.html")
        self.assertNotIn('maxMin + " دقائق', t)
        self.assertIn("function arMinutes(n)", t)

    def test_no_buy_button_and_credits_link(self):
        self.assertNotIn('btn.id = "buyBtn"', read("app.js"))
        self.assertIn('badge.onclick = function () { openBuyModal(); };', read("app.js"))
        for p in ("dub_long.html", "text_voice.html", "lipsync_only.html", "account.html", "dub_long_edit.html"):
            self.assertIn('<a href="/pricing" class="credits-badge"', read(p), p)


if __name__ == "__main__":
    unittest.main()
