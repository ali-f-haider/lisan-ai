"""Lip-sync only (1.115.0): upload a video and its dubbed audio track, pay only the parts the engine delivers."""
import subprocess
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import lipsync_only as lo
import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


def _video(path, secs):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=duration={secs}:size=320x240:rate=25",
                    "-f", "lavfi", "-i", f"sine=frequency=200:duration={secs}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest", str(path)], check=True)
    return Path(path)


def _audio(path, secs):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}", str(path)], check=True)
    return Path(path)


def _real_config():
    import importlib.util
    spec = importlib.util.spec_from_file_location("config", ROOT / "config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Base(unittest.TestCase):
    def setUp(self):
        import sys
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.dict(sys.modules, {"config": _real_config()}),mock.patch.object(lo, "ROOT", self.tmp / "orders"), mock.patch.object(lo, "OUTPUT_DIR", self.tmp),
                        mock.patch.object(ld, "_ev"), mock.patch.object(lo, "CHUNK", 1024 * 1024)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _upload(self, vsecs=12, asecs=12):
        v, a = _video(self.tmp / "v.mp4", vsecs), _audio(self.tmp / "a.mp3", asecs)
        job, err = lo.create("u1", "v.mp4", v.stat().st_size, "a.mp3", a.stat().st_size, "Test", "720P")
        self.assertIsNone(err)
        for which, f in (("video", v), ("audio", a)):
            data = f.read_bytes()
            for i in range(0, len(data), lo.CHUNK):
                ok, msg = lo.write_chunk(lo.load(job["id"]), which, i // lo.CHUNK, data[i:i + lo.CHUNK])
                self.assertTrue(ok, msg)
        return lo.load(job["id"])


class MeasureTests(_Base):
    def test_measure_and_price(self):
        job = self._upload()
        with mock.patch.object(lo, "speech_spans", return_value=[(1.0, 6.5), (8.0, 8.2)]), \
                mock.patch.object(ld.Hooks, "pricing", staticmethod(lambda: {"lipsync_per_sec": 40, "max_min": 60})), \
                mock.patch("threading.Thread") as th:
            ok, _ = lo.finish_upload(job)
            self.assertTrue(ok)
            lo._measure(job["id"])
        job = lo.load(job["id"])
        self.assertEqual(job["status"], "quoted")
        q = job["quote"]
        self.assertEqual(q["n"], 1)
        self.assertEqual(q["credits"], sum(c["credits"] for c in q["clips"]))
        self.assertGreaterEqual(q["seconds"], 4.0)
        self.assertIn("short", q)                             # moments under 4 s that keep the original picture

    def test_lengths_must_match(self):
        job = self._upload(12, 6)
        with mock.patch.object(ld.Hooks, "pricing", staticmethod(lambda: {"lipsync_per_sec": 40, "max_min": 60})), mock.patch("threading.Thread"):
            lo.finish_upload(job)
            lo._measure(job["id"])
        job = lo.load(job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("same length", job["error"])
        self.assertFalse((lo._dir(job["id"]) / "video.mp4").exists())     # the uploads are removed

    def test_bad_types(self):
        self.assertIsNotNone(lo.create("u", "a.txt", 10, "b.mp3", 10)[1])
        self.assertIsNotNone(lo.create("u", "a.mp4", 10, "b.txt", 10)[1])


class WorkTests(_Base):
    def _quoted(self):
        job = self._upload()
        with mock.patch.object(lo, "speech_spans", return_value=[(1.0, 6.5)]), \
                mock.patch.object(ld.Hooks, "pricing", staticmethod(lambda: {"lipsync_per_sec": 40, "max_min": 60})), mock.patch("threading.Thread"):
            lo.finish_upload(job)
            lo._measure(job["id"])
        return lo.load(job["id"])

    def _fake_clip(self, ok=True):
        def clip(job, src, wav, f0, f1, fps, w, h, work, tag, res=None, provider=None):
            if not ok:
                return "task", Exception("refused")
            ld._encode_from_source(src, f0, f1, fps, w, h, work / f"{tag}_raw.mp4")
            return "task", None
        return clip

    def test_paid_then_done(self):
        job = self._quoted()
        charges, refunds = [], []
        with mock.patch.object(ld.Hooks, "charge", staticmethod(lambda uid, amount, action, job_id, seconds=None, operation_id=None: charges.append((amount, action)) or True)), \
                mock.patch.object(lo, "start"):
            ok, _ = lo.confirm(job, job["quote"]["credits"])
        self.assertTrue(ok)
        self.assertEqual(charges, [(job["quote"]["credits"], "lipsync")])
        job = lo.load(job["id"])
        with mock.patch.object(ld, "_engine_clip", side_effect=self._fake_clip(True)), \
                mock.patch.object(ld.Hooks, "refund", staticmethod(lambda *a, **k: refunds.append(a) or True)):
            lo._run(job)
        job = lo.load(job["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        out = self.tmp / job["result"]["file"]
        self.assertTrue(out.exists())
        self.assertAlmostEqual(float(ld.ffmpeg_utils.get_media_duration(out)), 12.0, delta=0.3)
        self.assertEqual(refunds, [])
        self.assertFalse((lo._dir(job["id"]) / "work").exists())

    def test_failed_clip_is_given_back(self):
        job = self._quoted()
        with mock.patch.object(lo, "start"):
            lo.confirm(job, job["quote"]["credits"])
        job = lo.load(job["id"])
        refunds = []
        with mock.patch.object(ld, "_engine_clip", side_effect=self._fake_clip(False)), \
                mock.patch.object(ld.Hooks, "refund", staticmethod(lambda uid, amount, job_id, debit_id=None, key=None: refunds.append((amount, key)) or True)):
            lo._run(job)
        job = lo.load(job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(refunds, [(job["quote"]["clips"][0]["credits"], "clip:0")])
        self.assertEqual(job["paid"], 0)

    def test_price_must_match(self):
        job = self._quoted()
        self.assertFalse(lo.confirm(job, job["quote"]["credits"] + 1)[0])


class WiringTests(unittest.TestCase):
    def test_routes_page_and_switch(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        for key in ('@app.get("/lipsync")', '@app.post("/api/lipsync_only")', '@app.put("/api/lipsync_only/{job_id}/chunk")',
                    '@app.post("/api/lipsync_only/{job_id}/uploaded")', '@app.post("/api/lipsync_only/{job_id}/start")',
                    '@app.get("/api/lipsync_only/{job_id}/download")', "lipsync_only.resume()", '"lipsync_provider":'):
            self.assertIn(key, main)
        sw = (ROOT / "mode_switch.js").read_text(encoding="utf-8")
        self.assertIn('tab("lipsync", "/lipsync", "👄"', sw)
        page = (ROOT / "lipsync_only.html").read_text(encoding="utf-8")
        for key in ('data-mode="lipsync"', "/api/lipsync_only/", "مزامنة الشفاه فقط", "credits: o.quote.credits"):
            self.assertIn(key, page)
        self.assertNotIn("Alibaba", page)
        self.assertNotIn("Topview", page)
        ldsrc = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn('if provider == "topview":', ldsrc)


if __name__ == "__main__":
    unittest.main()
