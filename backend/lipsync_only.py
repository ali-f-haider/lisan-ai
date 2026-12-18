"""Lip-sync only (1.115.0): the customer brings a video and its finished dubbed audio track, Lisan moves the lips.

Ali's idea (5 Dec 2026): someone who already has a dubbed track (from Lisan, or from anywhere else) should not have to dub a
video again just to get the lips moved. The fourth tab of the mode switch, "Lip-sync only" (/lipsync), takes:
  1. the video (MP4, MOV, MKV, WEBM, AVI), up to the long-dub length limit;
  2. the finished audio track exactly as it should sound in the video (voice and background), the same length as the video.
What happens:
  - measuring (free): the length of both files is compared (at most 2 s apart), the frame rate and size of the picture are read,
    and the VAD model of the speech recognition (vad_utils) finds where somebody speaks in the AUDIO. The speaking stretches are
    planned into clips of 4-15 s exactly like the long dub's lip-sync (longdub_service.plan_lipsync_clips): only those clips go to
    the engine; everything between them keeps the original picture.
  - the price: the admin's lip-sync price per second (Lip-Sync tab, by resolution) for every second of every planned clip,
    shown before anything is paid. Ali (5 Dec 2026): a clip the engine delivered is paid whatever it looks like; a clip the
    engine did not deliver (refused, failed, timed out: the provider does not bill it) is given back.
  - the work: each clip goes to Wan 3.0 (the admin's provider: Alibaba directly or Topview), clips that fail keep the original
    picture, everything is joined back to the exact length, and the customer's own audio track is put under it unchanged.
    The free-tier logo and the customer's EU "AI modified" label are added as on every other video (watermark.finish_video).
Files live in DATA_DIR/lipsync_only/<id>/ (the record job.json, the two uploads, the work folder). The uploads and the work
folder are deleted when the job ends; the finished video stays in OUTPUT_DIR for KEEP_DAYS. Every step is written to the
long-dub event log (admin Logs tab, search by the order's id).
"""
import json
import math
import os
import re
import shutil
import threading
import time
import uuid
from fractions import Fraction
from pathlib import Path

from config import DATA_DIR, OUTPUT_DIR
import ffmpeg_utils
import longdub_service as ld

ROOT = Path(DATA_DIR) / "lipsync_only"
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus")
MAX_VIDEO_BYTES = ld.MAX_UPLOAD_BYTES
MAX_AUDIO_BYTES = 1024 * 1024 * 1024
CHUNK = ld.CHUNK_BYTES
LENGTH_SLACK = 2.0            # seconds the audio may differ from the video
MIN_SEC = 4.0
MAX_OPEN_PER_USER = 3         # orders not yet finished
KEEP_DAYS = 30                # the finished video
UNPAID_KEEP_HOURS = 48        # an order that was measured but never paid
SPEECH_THRESHOLD = 0.5
SPEECH_JOIN = 0.35            # pauses shorter than this stay inside one speaking stretch
SPEECH_MIN = 0.25
_RUN = threading.Semaphore(2)              # lip-sync-only orders at work at the same time (each sends up to 3 clips)
_LOCK = threading.RLock()
_RUNNING = set()


_FACTOR = {"480P": 0.5, "720P": 1.0, "1080P": 2.0}       # the same as config.LIPSYNC_RES_FACTOR (used if that cannot be read)


def _res(value):
    s = str(value or "").strip().upper().replace(" ", "")
    if s.isdigit():
        s += "P"
    return s if s in _FACTOR else "720P"


def _rate(base, res):
    """Credits per second at this resolution, from the admin's 720P price."""
    try:
        from config import lipsync_rate
        return float(lipsync_rate(base, res))
    except Exception:
        return round(float(base) * _FACTOR[_res(res)], 4)


# ------------------------------------------------------------------ records

def _dir(job_id):
    return ROOT / job_id


def _valid(job_id):
    return bool(re.fullmatch(r"[0-9a-f\-]{36}", str(job_id or "")))


def load(job_id):
    if not _valid(job_id):
        return None
    try:
        return json.loads((_dir(job_id) / "job.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def save(job):
    job["updated"] = time.time()
    d = _dir(job["id"])
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "job.json.tmp"
    with _LOCK:
        tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "job.json")


def all_jobs():
    out = []
    if not ROOT.exists():
        return out
    for d in ROOT.iterdir():
        j = load(d.name) if d.is_dir() else None
        if j:
            out.append(j)
    return out


def list_for(uid):
    return sorted((public(j) for j in all_jobs() if j.get("uid") == uid), key=lambda j: -(j.get("created") or 0))


def _ev(job, step, status="ok", detail="", credits=None):
    ld._ev(job, "lipsync_only_" + step, status, detail, credits)


def _mark(job, status, percent, message):
    job.update(status=status, percent=int(percent), message=message)
    save(job)


def public(job):
    """What the page may see."""
    q = job.get("quote") or {}
    return {"id": job["id"], "name": job.get("name"), "status": job.get("status"), "percent": job.get("percent", 0),
            "message": job.get("message", ""), "error": job.get("error", ""), "created": job.get("created"),
            "video_name": job.get("video", {}).get("name"), "audio_name": job.get("audio", {}).get("name"),
            "duration": job.get("duration"), "resolution": job.get("resolution"),
            "quote": {k: q.get(k) for k in ("credits", "seconds", "n", "short", "per_sec", "time_min", "time_max")} if q else None,
            "uploaded": {w: len(set(job.get(w, {}).get("received") or [])) >= int(job.get(w, {}).get("chunks") or 0) for w in ("video", "audio")},
            "chunk_bytes": CHUNK, "chunks": {w: job.get(w, {}).get("chunks") for w in ("video", "audio")},
            "result": job.get("result"), "warnings": job.get("warnings") or []}


# ------------------------------------------------------------------ upload

def create(uid, video_name, video_size, audio_name, audio_size, name="", resolution=None):
    """A new order waiting for its two files. Returns (job, None) or (None, (message, http status))."""
    vext, aext = Path(video_name or "").suffix.lower(), Path(audio_name or "").suffix.lower()
    if vext not in VIDEO_EXTS:
        return None, ("The video must be MP4, MOV, MKV, WEBM or AVI.", 400)
    if aext not in AUDIO_EXTS:
        return None, ("The audio track must be MP3, WAV, M4A, AAC, FLAC or OGG.", 400)
    try:
        video_size, audio_size = int(video_size), int(audio_size)
    except (TypeError, ValueError):
        return None, ("Missing file size.", 400)
    if video_size <= 0 or audio_size <= 0:
        return None, ("One of the files is empty.", 400)
    if video_size > MAX_VIDEO_BYTES:
        return None, (f"The video is {video_size / 1048576:.0f} MB. The limit is {MAX_VIDEO_BYTES // 1048576} MB.", 413)
    if audio_size > MAX_AUDIO_BYTES:
        return None, (f"The audio track is {audio_size / 1048576:.0f} MB. The limit is {MAX_AUDIO_BYTES // 1048576} MB.", 413)
    if sum(1 for j in all_jobs() if j.get("uid") == uid and j.get("status") not in ("done", "failed")) >= MAX_OPEN_PER_USER:
        return None, (f"You already have {MAX_OPEN_PER_USER} lip-sync orders that are not finished. Finish or delete one first.", 429)
    try:
        free = shutil.disk_usage(str(DATA_DIR)).free
    except Exception:
        free = None
    if free is not None and free < (video_size + audio_size) * 3 + 1024 * 1024 * 1024:
        return None, ("We can't accept new uploads right now. Please try again in a little while.", 503)
    job_id = str(uuid.uuid4())
    clean = re.sub(r"\s+", " ", str(name or "")).strip()[:120] or Path(video_name).stem[:120] or "Lip-sync"
    job = {"id": job_id, "uid": uid, "name": clean, "created": time.time(), "status": "uploading", "percent": 0,
           "message": "Uploading…", "error": "", "resolution": _res(resolution),
           "video": {"name": str(video_name)[:200], "ext": vext, "size": video_size, "chunks": int(math.ceil(video_size / float(CHUNK))), "received": []},
           "audio": {"name": str(audio_name)[:200], "ext": aext, "size": audio_size, "chunks": int(math.ceil(audio_size / float(CHUNK))), "received": []},
           "ops": {}, "paid": 0, "clips_state": {}}
    save(job)
    _ev(job, "created", "ok", f"video={job['video']['name']} ({video_size} bytes), audio={job['audio']['name']} ({audio_size} bytes), resolution={job['resolution']}")
    return job, None


def _part(job, which):
    return _dir(job["id"]) / f"{which}{job[which]['ext']}"


def write_chunk(job, which, index, data):
    if which not in ("video", "audio") or job.get("status") != "uploading":
        return False, "This upload is no longer accepting data."
    f = job[which]
    try:
        index = int(index)
    except (TypeError, ValueError):
        return False, "The upload was interrupted. Please try again."
    if index < 0 or index >= f["chunks"]:
        return False, "The upload was interrupted. Please try again."
    expected = CHUNK if index < f["chunks"] - 1 else f["size"] - CHUNK * (f["chunks"] - 1)
    if len(data) != expected:
        return False, "The upload was interrupted. Please try again."
    path = _part(job, which)
    with _LOCK:
        fresh = load(job["id"]) or job
        with open(path, "r+b" if path.exists() else "w+b") as fh:
            fh.seek(index * CHUNK)
            fh.write(data)
        if index not in fresh[which]["received"]:
            fresh[which]["received"].append(index)
        done = sum(len(set(fresh[w]["received"])) for w in ("video", "audio"))
        fresh["percent"] = int(100 * done / max(1, fresh["video"]["chunks"] + fresh["audio"]["chunks"]))
        save(fresh)
    return True, None


def finish_upload(job):
    """Both files in: measure them (in the background). Returns (True, None) or (False, (message, status))."""
    if job.get("status") != "uploading":
        return (True, None) if job.get("status") in ("measuring", "quoted") else (False, ("This order is already past the upload.", 409))
    for w in ("video", "audio"):
        f = job[w]
        p = _part(job, w)
        if len(set(f["received"])) != f["chunks"] or not p.exists() or p.stat().st_size != f["size"]:
            return False, ("The upload didn't finish. Please try again.", 409)
    _mark(job, "measuring", 0, "Checking your files…")
    threading.Thread(target=_measure, args=(job["id"],), daemon=True, name=f"lipsync-only-measure-{job['id'][:8]}").start()
    return True, None


# ------------------------------------------------------------------ measuring and price

def speech_spans(audio_path):
    """[(start, end)] seconds where somebody speaks in a (mixed) audio track, from the speech recognition's VAD model."""
    import numpy as np
    import subprocess
    from faster_whisper.vad import get_vad_model
    # decoded by ffmpeg (not by the speech recognition's own decoder), 16 kHz mono, then the same VAD call as vad_utils
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(audio_path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True, check=True, timeout=1800).stdout
    audio = np.frombuffer(raw, dtype=np.float32).copy()
    n = (len(audio) // 512) * 512
    if n == 0:
        return []
    model = get_vad_model()
    try:
        probs = model(audio[:n].reshape(1, -1), num_samples=512).reshape(-1)       # faster-whisper 1.1.1 (requirements.txt): 2D
    except (AssertionError, ValueError):
        probs = np.asarray(model(audio[:n], num_samples=512)).reshape(-1)        # newer versions: 1D
    step = 512 / 16000.0
    times = [i * step for i in range(len(probs))]
    spans, cur = [], None
    for t, p in zip(times, probs):
        if float(p) >= SPEECH_THRESHOLD:
            if cur is None:
                cur = [t, t + step]
            else:
                cur[1] = t + step
        elif cur is not None:
            spans.append(cur)
            cur = None
    if cur is not None:
        spans.append(cur)
    joined = []
    for s in spans:
        if joined and s[0] - joined[-1][1] < SPEECH_JOIN:
            joined[-1][1] = s[1]
        else:
            joined.append(list(s))
    return [(round(a, 3), round(b, 3)) for a, b in joined if b - a >= SPEECH_MIN]


def price(spans, total, fps, frames, per_sec, resolution):
    """The clips that would be lip-synced and what they cost (the same plan the work uses)."""
    clips, short = ld.plan_lipsync_clips(spans, total, fps, frames)
    for c in clips:
        c["credits"] = max(1, int(round(c["dur"] * per_sec)))
    secs = sum(c["dur"] for c in clips)
    rng = ld.lipsync_range(secs) if clips else {"lipsync_min": 0, "lipsync_max": 0}
    return {"clips": clips, "short": short, "seconds": round(secs, 1), "per_sec": per_sec, "resolution": resolution,
            "credits": sum(c["credits"] for c in clips), "n": len(clips), "time_min": rng["lipsync_min"], "time_max": rng["lipsync_max"]}


def _audio_len(path):
    try:
        return float(ffmpeg_utils.get_media_duration(path) or 0)
    except Exception:
        return 0.0


def _measure(job_id):
    job = load(job_id)
    if not job:
        return
    try:
        cfg = ld.Hooks.pricing() or {}
        vid, aud = _part(job, "video"), _part(job, "audio")
        geo = ld._video_geometry(vid, raw=True)
        if geo is None:
            raise ValueError("We could not read a picture in the video file. Please upload the video again (MP4 works best).")
        fps, sw, sh = geo
        frames = ld._video_frames(vid)
        vlen, alen = _audio_len(vid), _audio_len(aud)
        if vlen < MIN_SEC:
            raise ValueError(f"The video must be at least {MIN_SEC:.0f} seconds long.")
        max_min = float(cfg.get("max_min") or 60)
        if vlen > max_min * 60 + 1:
            raise ValueError(f"The video is {vlen / 60:.0f} minutes long. The limit is {max_min:.0f} minutes.")
        if alen <= 0:
            raise ValueError("We could not read the audio track. Please upload it again (MP3 or WAV works best).")
        if abs(alen - vlen) > LENGTH_SLACK:
            raise ValueError(f"The audio track is {alen:.1f} s long and the video {vlen:.1f} s. They must be the same length "
                             f"(at most {LENGTH_SLACK:.0f} s apart): export the audio for the whole video.")
        work = _dir(job_id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        wav = work / "audio.wav"
        # the customer's track, made exactly as long as the video (a little silence added or the extra end cut)
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(aud), "-af", "apad", "-t", f"{vlen:.6f}", "-ac", "2", "-ar", "44100",
                                 "-acodec", "pcm_s16le", str(wav)])
        _mark(job, "measuring", 50, "Finding where people speak…")
        spans = speech_spans(wav)
        per_sec = _rate(float(cfg.get("lipsync_per_sec") or 40), job["resolution"])
        quote = price(spans, vlen, fps, frames, per_sec, job["resolution"])
        job = load(job_id) or job
        job.update(fps=str(fps), sw=sw, sh=sh, frames=frames, duration=round(vlen, 3), audio_duration=round(alen, 3),
                   speech=[list(s) for s in spans], quote=quote)
        if not quote["clips"]:
            job["error"] = ("We found no speaking stretch of at least 4 seconds in your audio track, so there is nothing to "
                            "lip-sync. Nothing was charged.")
            _mark(job, "failed", 0, job["error"])
            _ev(job, "measured", "partial", f"video {vlen:.1f}s, audio {alen:.1f}s, {len(spans)} speech stretches, no clip of 4 s or more")
            _cleanup_inputs(job)
            return
        _mark(job, "quoted", 100, "Ready. Check the price and start.")
        _ev(job, "measured", "ok", f"video {vlen:.1f}s {sw}x{sh} at {fps} fps, audio {alen:.1f}s; {len(spans)} speech stretches; "
                                   f"{quote['n']} clips, {quote['seconds']}s, {quote['credits']} credits at {per_sec}/s ({job['resolution']}); "
                                   f"{quote['short']} short moments keep the original picture")
    except Exception as ex:
        job = load(job_id) or job
        msg = str(ex) if isinstance(ex, ValueError) else "We could not read your files. Please try again."
        if not isinstance(ex, ValueError):
            print(f"[lipsync-only] measuring {job_id} failed: {type(ex).__name__}: {ex}")
        job["error"] = msg
        _mark(job, "failed", 0, msg)
        _ev(job, "measured", "failed", f"{type(ex).__name__}: {ex}"[:300])
        _cleanup_inputs(job)


# ------------------------------------------------------------------ paying

def confirm(job, credits_seen):
    """The customer accepted the price shown. Charges it once, then the work starts. (True, None) or (False, (msg, status))."""
    if job.get("status") in ("queued", "working", "done"):
        return True, None
    if job.get("status") != "quoted":
        return False, ("This order is not ready to start.", 409)
    q = job.get("quote") or {}
    if int(credits_seen or -1) != int(q.get("credits") or 0):
        return False, ("The price changed. Please check it again.", 409)
    uid, amount = job["uid"], int(q["credits"])
    bal = ld.Hooks.get_credits(uid)
    if bal is not None and bal < amount:
        return False, (f"This lip-sync costs {amount} credits and you have {bal}. Please buy more credits first.", 402)
    op = job["ops"].get("charge")
    if not op:
        op = job["ops"]["charge"] = {"id": str(uuid.uuid4()), "amount": amount, "refunds": {}}
        save(job)
    ok = ld.Hooks.charge(uid, amount, "lipsync", job["id"], operation_id=op["id"])
    if ok is None:
        return False, ("The payment could not be confirmed. Please try again in a moment.", 503)
    if not ok:
        return False, ("You don't have enough credits for this lip-sync. Please buy more credits first.", 402)
    job["paid"] = amount
    _mark(job, "queued", 0, "Waiting for a free place…")
    _ev(job, "paid", "ok", f"{amount} credits for {q.get('n')} clips", amount)
    start(job["id"])
    return True, None


def _refund(job, amount, key):
    op = (job.get("ops") or {}).get("charge")
    if not op or amount <= 0 or key in (op.get("refunds") or {}):
        return True
    try:
        ok = ld.Hooks.refund(job["uid"], int(amount), job["id"], debit_id=op["id"], key=key)
    except Exception as ex:
        print(f"[lipsync-only] refund for {job['id']} not confirmed: {ex}")
        ok = False
    if ok:
        op.setdefault("refunds", {})[key] = int(amount)
        job["paid"] = max(0, int(job.get("paid") or 0) - int(amount))
        save(job)
        _ev(job, "refund", "ok", f"{key}: {amount} credits back", amount)
    else:
        _ev(job, "refund", "failed", f"{key}: {amount} credits not confirmed yet")
    return bool(ok)


# ------------------------------------------------------------------ the work

def start(job_id):
    with _LOCK:
        if job_id in _RUNNING:
            return
        _RUNNING.add(job_id)
    threading.Thread(target=_work, args=(job_id,), daemon=True, name=f"lipsync-only-{job_id[:8]}").start()


def _provider():
    import config
    p = (ld.Hooks.pricing() or {}).get("lipsync_provider") or ""
    if p == "eleven" and config.ELEVENLABS_API_KEY:      # 1.129.0
        return "eleven"
    if p == "topview" and config.TOPVIEW_API_KEY:
        return "topview"
    return "wan3"


def available():
    """Can lip-sync only run at all (switched on, a provider key, the file storage the engine reads clips from)."""
    try:
        import config
        import r2_backup
        if not config.LIPSYNC_ENABLED or config.LIPSYNC_TEST_MODE:
            return False
        if _provider() == "eleven":          # 1.129.0: Eleven Lipsync takes the files directly (no R2 staging)
            return True
        if not r2_backup._enabled():
            return False
        return bool((config.DASHSCOPE_API_KEY and config.DASHSCOPE_WORKSPACE_ID) or config.TOPVIEW_API_KEY)
    except Exception:
        return False


def _work(job_id):
    try:
        with _RUN:
            job = load(job_id)
            if not job or job.get("status") not in ("queued", "working"):
                return
            _run(job)
    finally:
        with _LOCK:
            _RUNNING.discard(job_id)


def _run(job):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    jid = job["id"]
    q = job["quote"]
    clips = q["clips"]
    fps = Fraction(job["fps"])
    res = job["resolution"]
    w, h = ld._tier_size(job["sw"], job["sh"], res, True)
    iw, ih = ld._tier_size(job["sw"], job["sh"], res, False)
    total = float(job["duration"])
    n_total = ld._n_frames(total, fps, job.get("frames"))
    d = _dir(jid)
    src, wav = _part(job, "video"), d / "work" / "audio.wav"
    ldir = d / "work" / "lip"
    ldir.mkdir(parents=True, exist_ok=True)
    provider = _provider()
    state = job.setdefault("clips_state", {})
    _mark(job, "working", 2, "Lip-syncing…")
    _ev(job, "started", "info", f"{len(clips)} clips, {q['seconds']}s, {w}x{h} at {fps} fps, {res}, provider {provider}")
    try:
        pieces, pos = [], 0
        for k, c in enumerate(clips):
            if c["f0"] > pos:
                pieces.append(("gap", pos, c["f0"], None))
            pieces.append(("clip", c["f0"], c["f1"], k))
            pos = c["f1"]
        if pos < n_total:
            pieces.append(("gap", pos, n_total, None))
        idx = {p[3]: i for i, p in enumerate(pieces) if p[0] == "clip"}

        def pfile(i):
            return ldir / f"p{i:04d}.mp4"

        todo = [k for k in range(len(clips)) if not (state.get(str(k), {}).get("state") in ("done", "failed") and pfile(idx[k]).exists())]
        finished = {"n": len(clips) - len(todo)}

        def worker(k):
            c = clips[k]
            t0 = time.time()
            task, err = ld._engine_clip(job, src, wav, c["f0"], c["f1"], fps, iw, ih, ldir, f"k{k:03d}", res, provider=provider)
            if err is None:
                try:
                    ld._encode_engine_output(ldir / f"k{k:03d}_raw.mp4", c["f0"], c["f1"], fps, w, h, pfile(idx[k]))
                except Exception as ex:
                    err = ex
            for suffix in ("_in.mp4", "_dub.mp3", "_raw.mp4"):
                try:
                    (ldir / f"k{k:03d}{suffix}").unlink()
                except Exception:
                    pass
            return {"k": k, "ok": err is None, "why": "" if err is None else f"{type(err).__name__}: {err}"[:300], "task": task, "secs": time.time() - t0}

        pool = ThreadPoolExecutor(max_workers=ld.LIPSYNC_PARALLEL)
        try:
            futs = [pool.submit(worker, k) for k in todo]
            for i, (kind, f0, f1, k) in enumerate(pieces):
                if kind == "gap" and not pfile(i).exists():
                    ld._encode_from_source(src, f0, f1, fps, w, h, pfile(i))
            for fut in as_completed(futs):
                r = fut.result()
                k = r["k"]
                c = clips[k]
                st = state.setdefault(str(k), {})
                label = f"clip {k + 1}/{len(clips)} ({c['dur']:.1f}s at {c['f0'] / float(fps):.1f}s)"
                if r["ok"]:
                    st.update(state="done", task=r["task"], secs=round(r["secs"], 1))
                    _ev(job, "clip", "ok", f"{label} task={r['task']} {r['secs']:.0f}s")
                else:
                    # the engine delivered nothing: this part keeps its original picture and its price is given back
                    ld._encode_from_source(src, c["f0"], c["f1"], fps, w, h, pfile(idx[k]))
                    st.update(state="failed", task=r["task"], why=r["why"])
                    _ev(job, "clip", "failed", f"{label} task={r['task']} {r['why']}")
                    _refund(job, int(c.get("credits", 0)), f"clip:{k}")
                finished["n"] += 1
                job["clips_state"] = state
                _mark(job, "working", 2 + int(88 * finished["n"] / max(1, len(clips))), f"Lip-syncing (part {finished['n']} of {len(clips)})…")
            pool.shutdown(wait=True)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        n_done = sum(1 for k in range(len(clips)) if state.get(str(k), {}).get("state") == "done")
        if n_done == 0:
            raise ValueError("The lip-sync engine could not make any part of this video. Your credits were given back.")
        _mark(job, "working", 92, "Putting your video together…")
        lst = ldir / "list.txt"
        lst.write_text("".join(f"file '{pfile(i).name}'\n" for i in range(len(pieces))), encoding="utf-8")
        picture = ldir / "picture.mp4"
        with ld._FF_LOCAL:
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(picture)])
        final = OUTPUT_DIR / f"{jid}_lipsync_only.mp4"
        tmp = d / "work" / "final.mp4"
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(picture), "-i", str(wav), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                                 "-c:a", "aac", "-b:a", "192k"] + ld._mux_length(picture) + ["-movflags", "+faststart", str(tmp)])
        try:
            import watermark as _wmk
            logo = bool(ld.Hooks.watermark(job["uid"]))
            label = ld.Hooks.ai_label(job["uid"]) or ""
            if logo or label:
                _mark(job, "working", 96, "Adding the free-version watermark…" if logo else "Adding the AI label…")
            _wr = _wmk.finish_video(tmp, logo=logo, label=label)
            if logo or label or not _wr["ok"]:
                _ev(job, "watermark", "ok" if _wr["ok"] else "failed", _wr["reason"])
        except Exception as ex:
            print(f"[lipsync-only] watermark for {jid}: {ex}")
        os.replace(tmp, final)
        n_failed = len(clips) - n_done
        if n_failed:
            job.setdefault("warnings", []).append(
                f"{n_failed} of {len(clips)} parts could not be lip-synced and keep the original mouth movement; their price was given back.")
        job["result"] = {"file": final.name, "size": final.stat().st_size, "clips": len(clips), "synced": n_done,
                         "finished": time.time(), "duration": total}
        _mark(job, "done", 100, "Your lip-synced video is ready.")
        _ev(job, "done", "ok" if not n_failed else "partial", f"{n_done} of {len(clips)} clips lip-synced; {job.get('paid')} credits kept")
        _cleanup_inputs(job)
    except Exception as ex:
        job = load(jid) or job
        for k, c in enumerate(clips):
            if (job.get("clips_state") or {}).get(str(k), {}).get("state") != "done":
                _refund(job, int(c.get("credits", 0)), f"clip:{k}")
        msg = str(ex) if isinstance(ex, ValueError) else "The lip-sync stopped because of an error. The parts not finished were given back."
        if not isinstance(ex, ValueError):
            print(f"[lipsync-only] {jid} failed: {type(ex).__name__}: {ex}")
        job["error"] = msg
        _mark(job, "failed", 0, msg)
        _ev(job, "failed", "failed", f"{type(ex).__name__}: {ex}"[:300])
        _cleanup_inputs(job)


# ------------------------------------------------------------------ housekeeping

def _cleanup_inputs(job):
    for w in ("video", "audio"):
        try:
            _part(job, w).unlink()
        except Exception:
            pass
    shutil.rmtree(_dir(job["id"]) / "work", ignore_errors=True)


def delete(job):
    if job.get("status") in ("queued", "working", "measuring"):
        return False, ("This order is being worked on. Please wait until it finishes.", 409)
    if job.get("result"):
        try:
            (OUTPUT_DIR / job["result"]["file"]).unlink()
        except Exception:
            pass
    shutil.rmtree(_dir(job["id"]), ignore_errors=True)
    return True, None


def resume():
    """At start-up: orders that were being measured or worked on when the server stopped carry on (finished clips are kept)."""
    for j in all_jobs():
        if j.get("status") == "measuring":
            threading.Thread(target=_measure, args=(j["id"],), daemon=True).start()
        elif j.get("status") in ("queued", "working"):
            start(j["id"])


def housekeeping():
    """Removes finished videos after KEEP_DAYS, orders measured but never paid after UNPAID_KEEP_HOURS, uploads never finished
    after a day. Never raises."""
    now = time.time()
    for j in all_jobs():
        try:
            age = now - float(j.get("updated") or j.get("created") or now)
            st = j.get("status")
            if (st in ("done", "failed") and age > KEEP_DAYS * 86400) or (st == "quoted" and age > UNPAID_KEEP_HOURS * 3600) \
                    or (st == "uploading" and age > 86400):
                delete(j)
        except Exception:
            pass
