"""1.117.1: one Account-page switch for the two "ready" emails; the "could not be finished" email always arrives."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import email_prefs

ROOT = Path(__file__).resolve().parent.parent
UID = "9890244e-1157-476a-8070-4301502dda6b"


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.patch = patch.object(email_prefs, "_FOLDER", self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_on_unless_switched_off_and_back_on_again(self):
        self.assertTrue(email_prefs.wants_ready(UID))
        self.assertTrue(email_prefs.set_ready(UID, False))
        self.assertFalse(email_prefs.wants_ready(UID))
        self.assertTrue(email_prefs.wants_ready("aaaaaaaa-0000-4000-8000-000000000000"))      # only this person
        self.assertTrue(email_prefs.set_ready(UID, True))
        self.assertTrue(email_prefs.wants_ready(UID))

    def test_an_unreadable_file_or_a_strange_id_means_the_email_is_sent(self):
        (self.dir / "state.json").write_text("{not json", encoding="utf-8")
        self.assertTrue(email_prefs.wants_ready(UID))
        self.assertTrue(email_prefs.wants_ready(None))
        self.assertFalse(email_prefs.set_ready("../x", False))

    def test_a_deleted_account_leaves_nothing(self):
        email_prefs.set_ready(UID, False)
        email_prefs.forget(UID)
        self.assertNotIn(UID, (self.dir / "state.json").read_text(encoding="utf-8"))


class Wiring(unittest.TestCase):
    def test_both_ready_emails_ask_the_switch_and_the_failure_email_does_not(self):
        service = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        edits = (ROOT / "longdub_edits.py").read_text(encoding="utf-8")
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        ready = service.index('Hooks.send_email(uid, "Your dubbed video is ready"')
        self.assertIn("if not Hooks.wants_ready_email(uid):", service[ready - 400:ready])
        failed = service.index('Hooks.send_email(uid, "Your Lisan AI long video could not be finished"')
        self.assertNotIn("wants_ready_email", service[failed - 600:failed])
        self.assertIn("if ld.Hooks.wants_ready_email(job['uid']):", edits)
        self.assertIn("wants_ready_email=email_prefs.wants_ready", main)
        self.assertIn("email_prefs.forget(uid)", main)

    def test_the_account_page_has_the_switch_in_both_languages(self):
        page = (ROOT / "account.html").read_text(encoding="utf-8")
        for part in ('id="readyBox"', "function saveReady()", "loadReady();", "/api/email/prefs",
                     "Email me when a long dub or my corrections are ready.", "أرسلوا لي بريداً إلكترونياً عند جاهزية الدبلجة الطويلة أو التصحيحات."):
            self.assertIn(part, page)


if __name__ == "__main__":
    unittest.main()
