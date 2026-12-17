"""1.128.3: the correction page acts its lines at the same time (it did them one after another)."""
import shutil
import threading
import time
import unittest
from unittest.mock import patch

import test_dub_revision as base
from test_dub_revision import ld, edits, ff, DATA


class EditActingParallel(base.CorrectionTests):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe required')
    def test_lines_are_acted_at_the_same_time(self):
        tone = DATA / 'sample.mp3'
        ff.run_ffmpeg(['ffmpeg', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-c:a', 'libmp3lame', str(tone)])
        ff.run_ffmpeg(['ffmpeg', '-y', '-f', 'lavfi', '-i', 'sine=frequency=110:duration=96', '-af', 'volume=0.3', '-c:a', 'aac', str(self.effects)])
        refs = ld.job_dir(self.parent['id']) / 'editrefs'; refs.mkdir(exist_ok=True)
        ff.run_ffmpeg(['ffmpeg', '-y', '-i', str(tone), str(refs / 's1.wav')])
        ids = ['one', 'crossing']
        q = edits.quote(self.parent, ids)
        with patch.object(ld, 'start_worker'):
            job = edits.start(self.parent, ids, q['token'])
        job['correction_plan']['acting_ids'] = ids
        live, most, seen = [0], [0], []
        lock = threading.Lock()

        def fake_act(own, parent, row, voice, work, fit, meta, *a):
            with lock:
                live[0] += 1; most[0] = max(most[0], live[0])
            time.sleep(0.4)
            own.setdefault('acting', {})[row['segment_id']] = 'no sample'
            seen.append(own is job)
            with lock:
                live[0] -= 1
            return meta
        with patch.object(ld, '_tts_with_retry', return_value=(tone.read_bytes(), None)), patch.object(edits, '_acting_take', fake_act):
            edits.run(job)
        self.assertEqual(job['status'], 'done', job.get('error'))
        self.assertEqual(most[0], 2)                         # both lines were being acted at once
        self.assertEqual(seen, [False, False])               # the threads never touch the job record that is saved
        self.assertEqual(job['acting'], {'one': 'no sample', 'crossing': 'no sample'})


if __name__ == '__main__':
    unittest.main()
