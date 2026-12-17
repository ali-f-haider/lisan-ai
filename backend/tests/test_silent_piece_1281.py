"""1.128.1: a piece of pure digital silence is not sent to the vocal separator (it failed on silence)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import longdub_service as ld

ROOT = Path(__file__).resolve().parent.parent


class SilentPiece(unittest.TestCase):
    def _wav(self, d, name, src):
        p = Path(d) / name
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-t", "2", "-i", src,
                        "-ac", "2", "-ar", str(ld.SAMPLE_RATE), "-acodec", "pcm_s16le", str(p)], check=True)
        return p

    def test_silence_and_sound(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(ld._silent_wav(self._wav(d, "s.wav", "anullsrc=r=44100:cl=stereo")))
            self.assertFalse(ld._silent_wav(self._wav(d, "t.wav", "sine=f=440")))
        self.assertFalse(ld._silent_wav("/no/such/file.wav"))

    def test_wired_before_the_separator(self):
        src = (ROOT / "longdub_service.py").read_text(encoding="utf-8")
        self.assertIn("if _silent_wav(piece):", src)
        self.assertLess(src.index("if _silent_wav(piece):"), src.index("v, b = ffmpeg_utils.separate_vocals(str(piece), str(sep_dir))"))


if __name__ == "__main__":
    unittest.main()
