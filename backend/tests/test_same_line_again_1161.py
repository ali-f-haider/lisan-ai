"""1.116.1: dubbing the same unchanged line again must make a new take.

Ali, 9 Dec 2026: "I was generating the lines till I get the desired acting ... after 8 times it stops dubbing the line ... the
dubbing dies silently". The same lines at the same price named the same job, so a second identical request was answered with
the finished job of the first one: nothing was dubbed, nothing was charged and the page showed nothing."""
import shutil
import unittest
from unittest.mock import patch

import test_dub_revision as base
import longdub_service as ld, longdub_edits as edits


class SameLineAgain(unittest.TestCase):
    def setUp(self): base.CorrectionTests.setUp(self)
    def tearDown(self): base.CorrectionTests.tearDown(self)

    def test_a_finished_pass_is_not_answered_again(self):
        q = edits.quote(self.parent, ['one'])
        with patch.object(ld, 'start_worker'):
            first = edits.start(self.parent, ['one'], q['token'])
        first['status'] = 'done'; ld._save(first)
        again = edits.quote(self.parent, ['one'])
        self.assertEqual(again['token'], q['token'])            # nothing changed: the same price check
        with patch.object(ld, 'start_worker') as worker:
            second = edits.start(self.parent, ['one'], again['token'])
        self.assertNotEqual(second['id'], first['id'])
        self.assertEqual(second['status'], 'confirmed')
        worker.assert_called_once_with(second['id'])

    def test_a_second_click_while_it_runs_is_still_refused(self):
        q = edits.quote(self.parent, ['one'])
        with patch.object(ld, 'start_worker'):
            edits.start(self.parent, ['one'], q['token'])
        with self.assertRaises(ValueError):
            edits.start(self.parent, ['one'], q['token'])


if __name__ == "__main__":
    unittest.main()
