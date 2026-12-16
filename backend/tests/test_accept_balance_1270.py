"""1.127.0: accepting a long-dub estimate needs only the part charged now; the rest is checked after the review."""
import unittest, re
from pathlib import Path
from unittest import mock

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


def _job(total=2727):
    return {"id": "j1", "status": "estimated", "paid": {"fee": 5, "analysis": 0},
            "estimate": {"total": total, "analysis": 125, "flat": 10, "speaker_check": 336, "speech_check": 85}}


class AcceptBalance(unittest.TestCase):
    def _accept(self, bal):
        job = _job()
        with mock.patch.object(ld.Hooks, "capacity", lambda *a, **k: (True, None, None)), \
             mock.patch.object(ld.Hooks, "get_credits", lambda uid: bal), \
             mock.patch.object(ld, "_ev", lambda *a, **k: None), \
             mock.patch.object(ld, "_charge", lambda *a, **k: True), \
             mock.patch.object(ld, "_debit_ok", lambda r: False):
            return ld.accept(job, "u1", agreed=True)

    def test_below_now_is_refused(self):
        ok, err = self._accept(555)
        self.assertFalse(ok)
        self.assertEqual(err[1], 402)
        self.assertIn("556", err[0])

    def test_enough_for_now_passes_the_balance_check(self):
        # 600 credits do not cover the guessed 2722, but they cover the 556 charged now: the balance check lets it through
        # (the stubbed payment then fails with 503, which proves the balance check did not stop it).
        ok, err = self._accept(600)
        self.assertFalse(ok)
        self.assertEqual(err[1], 503)


class Page(unittest.TestCase):
    def test_page_compares_with_the_part_charged_now(self):
        t = (ROOT / "dub_long.html").read_text(encoding="utf-8")
        self.assertIn("bal < nowDue", t)
        self.assertIn("T.notEnough(nowDue, bal)", t)
        self.assertEqual(len(re.findall(r"estLaterTopUp:", t)), 2)


if __name__ == "__main__":
    unittest.main()
