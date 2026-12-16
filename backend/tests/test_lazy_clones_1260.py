"""1.126.0: voices are copied only for speakers with a line in the standard voice."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import longdub_service as ld
import seed_acting


def tone(path, sec):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=200:duration={sec}",
                    "-ac", "1", "-ar", "44100", str(path)], check=True)
    return Path(path)


class WhenLazy(unittest.TestCase):
    def test_only_when_every_line_is_acted(self):
        with patch.object(seed_acting, "ready", lambda *a: True):
            self.assertTrue(ld._lazy_clones({"acting": 100, "acting_ids": None}))
            self.assertFalse(ld._lazy_clones({"acting": 10, "acting_ids": ["s1"]}))     # only the shouted lines
            self.assertFalse(ld._lazy_clones({"acting": 0, "acting_ids": None}))
            self.assertFalse(ld._lazy_clones({"acting": 100}))                          # old plans without the field
        with patch.object(seed_acting, "ready", lambda *a: False):
            self.assertFalse(ld._lazy_clones({"acting": 100, "acting_ids": None}))


class Measure(unittest.TestCase):
    def test_samples_and_measuring_voices(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            job = {"id": "jx"}
            def sample(job_, spid, rows, out):
                return (tone(out / f"ref_{spid}.wav", 4.0), 4.0) if spid == "A" else (None, 0.0)
            with patch.object(ld, "job_dir", lambda i: d / "job"), patch.object(ld, "_clone_sample", sample), \
                 patch.object(ld, "_stock_voice", lambda g, k: {"voice_id": f"stock-{g}"}), \
                 patch.object(ld, "_list_gender", lambda job, s: "female" if s == "B" else None), \
                 patch.object(ld, "_save", lambda j: None), patch.object(ld, "_ev", lambda *a, **k: None):
                dub = {}
                m = ld._measure_voices(job, dub, ["A", "B"], [{"speaker_id": "A"}, {"speaker_id": "B"}], d, {})
            self.assertEqual(m, {"A": "stock-male", "B": "stock-female"})
            self.assertTrue((d / "job" / "editrefs" / "A.wav").exists())
            self.assertFalse((d / "job" / "editrefs" / "B.wav").exists())

    def test_no_ready_made_voice_means_old_order(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with patch.object(ld, "job_dir", lambda i: d / "job"), patch.object(ld, "_clone_sample", lambda *a: (None, 0.0)), \
                 patch.object(ld, "_stock_voice", lambda g, k: None), patch.object(ld, "_save", lambda j: None):
                self.assertIsNone(ld._measure_voices({"id": "j"}, {}, ["A"], [], d, {}))


class Final(unittest.TestCase):
    def test_only_standard_lines_are_spoken_again(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); (d / "lines").mkdir(); (d / "fit").mkdir()
            rows = [{"segment_id": "a", "speaker_id": "A", "start": 0.0}, {"segment_id": "b", "speaker_id": "B", "start": 2.0}]
            dub = {"lines": {"a": {"engine": "seed", "seg": "a"}, "b": {"seg": "b", "start": 2.0, "chars": 9, "pace": "x"}},
                   "ctx": {"b": {"slot": 1.0, "room": 1.5, "tag": "[calm] ", "gap": 0.5, "text": "نص"}}}
            spoken, prepared = [], []
            def tts(v, text, waqf, gap, mode):
                spoken.append((v, text)); return b"mp3", ""
            with patch.object(ld, "_tts_with_retry", tts), patch.object(ld, "_save", lambda j: None), \
                 patch.object(ld, "_ev", lambda *a, **k: None), patch.object(ld, "_mark", lambda *a, **k: None), \
                 patch.object(ld, "_fit_line", lambda raw, out, slot, room, ref, start: {"dur": 0.9, "tempo": 1.0}), \
                 patch.object(ld, "_voice_text", lambda t, w, g: t):
                ld._final_voices({"id": "j"}, dub, rows, lambda s: f"clone-{s}", None, d, prepare=lambda s: prepared.extend(s))
            self.assertEqual(prepared, ["B"])
            self.assertEqual(spoken, [("clone-B", "[calm] نص")])
            self.assertTrue(dub["lines"]["b"]["final_voice"]); self.assertEqual(dub["lines"]["b"]["chars"], 9)
            self.assertEqual(dub["lines"]["a"]["engine"], "seed")


class Refund(unittest.TestCase):
    def test_refund_for_voices_never_copied(self):
        got = []
        dub = {"voices": {"A": "v"}}
        with patch.object(ld, "_remaining", lambda job, kind: 99), \
             patch.object(ld, "_refund", lambda job, uid, n, kind, why: got.append((n, why)) or True), \
             patch.object(ld, "_save", lambda j: None), patch.object(ld, "_ev", lambda *a, **k: None):
            ld._refund_unused_clones({"id": "j"}, "u", dub, ["A", "B", "C"], {"clone_each": 5}, {})
            ld._refund_unused_clones({"id": "j"}, "u", dub, ["A", "B", "C"], {"clone_each": 5}, {})      # once only
        self.assertEqual(got, [(5, "clone:B"), (5, "clone:C")])


class Wiring(unittest.TestCase):
    def test_run_uses_it(self):
        src = Path(ld.__file__).read_text(encoding="utf-8")
        self.assertIn("lazy_ = _lazy_clones(plan)", src)
        self.assertIn("_final_voices(job, dub, rows, voice_for, loud_ref, d, prepare=_ensure_voices)", src)
        self.assertIn("_refund_unused_clones(job, uid, dub, sp_ids, plan, names)", src)


if __name__ == "__main__":
    unittest.main()
