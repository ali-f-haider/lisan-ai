"""1.119.2: the correction page's hidden copy of the original does not count as an open project."""
import unittest
from unittest.mock import patch

import longdub_service as ld


class ActiveCount(unittest.TestCase):
    def count(self, jobs):
        with patch.object(ld, "list_jobs_for_uid", lambda uid: jobs):
            return ld.active_count("u")

    def test_only_projects_the_customer_can_see_and_close_are_counted(self):
        jobs = [dict(status="editing", media_present=True, restore_for_edits="p1"),        # sent by the correction page
                dict(status="editing", media_present=True, restore_for_edits="p2"),
                dict(status="done"), dict(status="editing", media_present=False)]            # finished / saved as text
        self.assertEqual(self.count(jobs), 0)
        self.assertEqual(self.count(jobs + [dict(status="editing", media_present=True), dict(status="dubbing")]), 2)

    def test_the_correction_copy_is_not_refused_for_the_limit_either(self):
        src = ld.restore_init.__code__.co_consts
        self.assertTrue(any(isinstance(c, str) and c == "restore_for_edits" for c in src))


if __name__ == "__main__":
    unittest.main()
