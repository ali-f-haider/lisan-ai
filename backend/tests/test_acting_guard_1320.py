"""1.132.0: a dub stops (back to review, credits back) when the acting service fails on many lines for a technical reason."""
import unittest
from pathlib import Path

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


class Guard(unittest.TestCase):
    def test_many_technical_errors_stop_the_dub(self):
        sids = [f"s{i}" for i in range(10)]
        acting = {s: "error: [{'msg': 'The prompt does not refer'}]" for s in sids[:5]}
        acting.update({s: "seed" for s in sids[5:]})
        why = ld._acting_service_broken({"acting": acting}, sids)
        self.assertIn("5 of 10", why)
        self.assertIn("The prompt does not refer", why)

    def test_content_refusals_and_word_errors_do_not(self):
        sids = [f"s{i}" for i in range(10)]
        acting = {s: "refused: content" for s in sids[:5]}
        acting.update({s: "words: missing" for s in sids[5:]})
        self.assertEqual(ld._acting_service_broken({"acting": acting}, sids), "")

    def test_few_errors_do_not(self):
        sids = [f"s{i}" for i in range(40)]
        acting = {s: "error: x" for s in sids[:6]}           # 6 of 40 = 15 %
        self.assertEqual(ld._acting_service_broken({"acting": acting}, sids), "")
        self.assertEqual(ld._acting_service_broken({"acting": {"a": "error", "b": "error"}}, ["a", "b"]), "")   # under 5 lines

    def test_wired_before_the_copied_voices(self):
        src = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        i = src.index("broken_ = _acting_service_broken(dub, list(act_pend_ or {}))")
        self.assertLess(i, src.index("_final_voices(job, dub, rows, voice_for, loud_ref, d, prepare=_ensure_voices)"))
        self.assertIn('_ev(job, "acting_service_failed", "failed", broken_)', src)


if __name__ == "__main__":
    unittest.main()
