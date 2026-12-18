"""Long dub -- engine for videos of several minutes (the normal Step 1
flow is limited to 15/30 seconds because everything in it works on one clip
held in memory at once).

How this keeps the server calm
------------------------------
* The upload arrives in small resumable chunks (never one giant request).
* Every heavy step works on a ~40 second PIECE, one piece at a time, using the
  same Demucs / Whisper / pyannote tools the short flow already uses -- so the
  peak memory is the same as for a normal 30-second clip.
* Every heavy unit runs inside the SAME one-at-a-time slot the short flow uses
  (whisper_service._transcribe_queue). Between pieces a long job checks whether
  anybody else is waiting and, if so, gives the slot up and re-queues behind
  them, so a 10-minute job never blocks someone's 20-second clip for more than
  one piece.
* All state lives in one small job.json per job on the persistent volume
  (DATA_DIR/longjobs/<job_id>/), written atomically after every checkpoint, so
  a redeploy/restart resumes exactly where the job stopped instead of losing it.

Nothing in here touches the short flow's files: working files live in their own
folder, which the app's periodic clean-up (it only looks at uploads/ and
outputs/ top-level files) never sees.

Money is handled through Hooks (set once by main.py) so this module never has
to import main.py.
"""
import languages, lang_text, language_prompts
import json
import math
import voice_admin
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import numpy as np
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

from config import DATA_DIR, OUTPUT_DIR, GEMINI_API_KEY, HF_TOKEN, INWORLD_API_KEY, FAL_API_KEY
from resource_meter import metered as _metered      # measures what each job costs on Railway (see resource_meter.py)
import ffmpeg_utils
import voice_clean
import bg_duck
import music_fill
import dub_audio
import dub_background
import delivery
import emotion_listen
import addressee_ask
import arabic_rewrite_guard
import dub_review
from shortdub_billing import debit_confirmed as _debit_ok
import lang_check
import subs_align
import line_tidy
import speaker_trace
import pitch_check
import line_planner
import gender_context
import speaker_vote_live
import line_sense
import image_unit
import face_unit
import seed_acting
import dub_timing

LONG_DIR = DATA_DIR / "longjobs"
LONG_DIR.mkdir(parents=True, exist_ok=True)

VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi")
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg")
ALLOWED_EXTS = VIDEO_EXTS + AUDIO_EXTS

CHUNK_BYTES = 8 * 1024 * 1024            # upload chunk size the page uses
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB hard ceiling on the source file
MIN_SEC = 20.0                           # shorter than this: use the normal app
DEFAULT_MAX_MIN = 60                     # overridden by admin (longDubMaxMin)
MAX_ACTIVE_PER_USER = 2                  # long jobs one user may have holding a video on the server at once
MAX_PROJECTS_PER_USER = 25               # unfinished projects one user may keep (saved ones hold text only)
try:      # hours without activity before a project's video is taken off the server (the text stays)
    PARK_HOURS = float(os.environ.get("LONGDUB_PARK_HOURS") or 24)
except ValueError:
    PARK_HOURS = 24.0
try:      # days a saved project (text only) is kept when nobody opens it
    PROJECT_KEEP_DAYS = float(os.environ.get("LONGDUB_PROJECT_KEEP_DAYS") or 90)
except ValueError:
    PROJECT_KEEP_DAYS = 90.0
NAME_MAX = 80
DESC_MAX = 500
MAX_CONCURRENT_WORKERS = 2               # long jobs running at once, whole server
MAX_SEGMENTS = 6000                      # sanity ceiling on transcript lines

PIECE_TARGET = 40.0                      # aim for ~40 s pieces...
PIECE_MIN = 20.0                         # ...never shorter than this (except the last)
PIECE_MAX = 55.0                         # ...never longer than this
TRANSLATE_BATCH = 15                     # lines per translation request

# Estimate assumptions (before the real text exists): a minute of speech is
# about 1000 characters of dubbed Arabic including the emotion tags, and two
# speakers. The exact price is computed from the real edited text later.
EST_CHARS_PER_MIN = 1000
EST_SPEAKERS = 2

SAMPLE_RATE = 44100

MAX_SPEAKERS = 20      # (was 8; scenes with a crowd of named people exist. Each speaker costs one voice, so the price estimate grows with the number; above 12 the assignment is less accurate and the upload note says so)
# Bump when the wording of what the user is told with the offer changes, so a
# complaint can be matched to the exact terms that were shown.
TERMS_VERSION = "2026-10-05-corrections"

# Time estimates: how many seconds of work per second of video, until real
# measurements from finished jobs replace these (see _record_speed).
DEFAULT_SPEED = {"analysis": 4.0, "dubbing": 0.8, "lipsync": 60.0}   # seconds of waiting per second of video (lip-sync: per clip second; the engine needs ~15 min per 15 s clip)
DUB_BASE_SEC = 120          # fixed part of a dubbing run (start-up, clones, final assembly)

# Lip-sync (optional). The lip-sync engine (Wan 3.0, see lipsync_service.py)
# takes clips of 4-15 seconds only, so a long video is lip-synced clip by clip:
# only the stretches where somebody speaks, each clip at most LIPSYNC_MAX_CLIP
# seconds, a few at a time, then everything is joined back into one video.
LIPSYNC_MIN_CLIP = 4.2      # engine minimum is 4 s; a little margin for frame rounding
LIPSYNC_MAX_CLIP = 14.5     # engine maximum is 15 s
LIPSYNC_HEAD = 0.2          # seconds of picture before the first word of a clip
LIPSYNC_TAIL = 0.6          # ...and after the last one (dubbed lines may run a bit long)
LIPSYNC_PARALLEL = 3        # clips of one job at the engine at the same time
LIPSYNC_MAX_SIZE = (1280, 720)   # lip-synced videos are delivered in up to 720p, the size the price is calibrated for
# Picture touch-up per lip-synced clip, applied to Wan's clip before it is joined
# (Ali's hand test in CapCut, 2026-10-02: clip 1 a little bigger, clip 2 a little
# less exposed with deeper blacks, so the cut between them is less visible).
# Keys are clip numbers as planned (1 = first clip). "zoom": picture enlarged by that
# factor around its centre and cropped back to the frame; "exposure": brightness change
# (-0.01 = 1% darker); "blacks": shadows deepened (-0.02 = 2%). Clips without an entry
# are left as Wan made them. Set the Railway variable LIPSYNC_FIX=off to switch it all off.
LIPSYNC_FIX = {1: {"zoom": 1.02}, 2: {"exposure": -0.01, "blacks": -0.02}}
LIPSYNC_FIX_ON = os.environ.get("LIPSYNC_FIX", "on").strip().lower() not in ("off", "0", "false", "no")
DEFAULT_LIPSYNC_MAX_MIN = 3      # overridden by admin (longDubLipsyncMaxMin)
LIPSYNC_RETRY_WAITS = (0, 30, 90)
_LIPSYNC_SLOTS = threading.Semaphore(4)   # clips at the engine at once, whole server
_FF_LOCAL = threading.Semaphore(1)        # local video encodes, one at a time, whole server

_LOCK = threading.RLock()
_JOBS = {}          # job_id -> job dict (memory copy of job.json)
_JOB_LOCKS = {}     # job_id -> Lock (serialises chunk writes / saves per job)
_ACCOUNT_LOCKS = {} # serializes storage reservations within this server process
_RUNNING = set()    # job_ids that currently have a worker thread
_worker_slots = threading.Semaphore(MAX_CONCURRENT_WORKERS)
_slot_state = threading.local()      # .held -- does this worker thread hold one of the slots?


def _job_pricing(job):
    """The price list this job is priced with: the website's own, or -- for a job made through the public API with a
    price percentage other than 100 -- that same list scaled by the percentage the job was created with
    (api_settings.scale_pricing). The estimate, the charge, the exact price, the music repair and every refund all
    read it through here, so they cannot disagree."""
    cfg = Hooks.pricing()
    api = job.get("api") if isinstance(job, dict) else None
    pct = api.get("price_percent") if isinstance(api, dict) else None
    if pct is None or pct == 100:
        return cfg
    import api_settings
    return api_settings.scale_pricing(cfg, pct)


class Hooks:
    """Set once by main.py -- see configure(). Defaults do nothing so the
    module can also be imported by tests."""
    get_credits = staticmethod(lambda uid: None)
    charge = staticmethod(lambda uid, amount, action, job_id, seconds=None, operation_id=None: True)
    refund = staticmethod(lambda uid, amount, job_id, debit_id=None, key=None: True)
    send_email = staticmethod(lambda uid, subject, text: False)
    wants_ready_email = staticmethod(lambda uid: True)      # the Account page switch for the two "ready" emails (email_prefs.py, 1.117.1)
    email_error = staticmethod(lambda: "")       # why the last send_email failed (for the event log)
    pricing = staticmethod(lambda: {})
    # log_event(uid, job_id, step, status, detail, credits) writes one row to
    # the long_dub_events table (best effort, never raises).
    log_event = staticmethod(lambda uid, job_id, step, status, detail="", credits=None: None)
    # allowed(uid) -> (True, "") or (False, "message"): Studio-plan check.
    allowed = staticmethod(lambda uid: (True, ""))
    # watermark(uid) -> True when this user's finished files carry the free-tier watermark (see watermark.py).
    watermark = staticmethod(lambda uid: False)
    # ai_label(uid) -> "tl" / "tr" / "bl" / "br" or "": the customer's EU "AI modified" label (see ai_label.py).
    ai_label = staticmethod(lambda uid: "")
    capacity = staticmethod(lambda job, need: (True, "", 200))


READY_EMAIL_FOOT = "You can switch these emails off on your Account page (Files tab): https://lisanai.org/account"


def configure(**kwargs):
    for k, v in kwargs.items():
        setattr(Hooks, k, staticmethod(v))


# ------------------------------------------------------------------ helpers

def _now():
    return time.time()


def _ev(job, step, status="ok", detail="", credits=None):
    """One line in the job's permanent record (long_dub_events table) -- what
    happened, whether it worked, and why not. Also printed to the server log.
    Never raises: logging must never break the job itself."""
    try:
        print(f"[longdub] {job['id']} {step} {status} {detail}"[:400])
        Hooks.log_event(job.get("uid"), job["id"], step, status, str(detail)[:1500], credits)
    except Exception:
        pass


def job_dir(job_id):
    return LONG_DIR / job_id


def _valid_id(job_id):
    return bool(job_id) and bool(re.fullmatch(r"[0-9a-f\-]{36}", str(job_id)))


def _lock_for(job_id):
    with _LOCK:
        lk = _JOB_LOCKS.get(job_id)
        if lk is None:
            lk = _JOB_LOCKS[job_id] = threading.RLock()
        return lk


def account_lock(uid):
    with _LOCK:
        return _ACCOUNT_LOCKS.setdefault(uid, threading.RLock())


def _save(job):
    """Atomic write of job.json (temp file + rename) so a crash mid-write can
    never leave a half-written state file."""
    job["updated"] = _now()
    d = job_dir(job["id"])
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "job.json.tmp"
    with _lock_for(job["id"]):
        tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "job.json")


# ------------------------------------------------------------ money safety
# Every charge gets its own operation ID, written into the job BEFORE the money moves. Every refund takes its ID
# from the charge it returns plus a fixed name for the reason. A restart, a retry or a lost reply therefore repeats
# the SAME request, and the ledger answers with the earlier result instead of charging or refunding a second time.
# The job's "paid" figures are always recomputed from this record, so repeating a step cannot drift them.
# A job charged before this record existed has no ID: its refunds use the older single-shot path.

def _ops(job):
    ops = job.get("ops")
    if not isinstance(ops, dict):
        ops = job["ops"] = {}
    return ops


def _refunded_of(entry):
    return sum(int(v) for v in (entry.get("refunds") or {}).values())


def _paid_key(slot):
    return "music_fill" if slot.startswith("music_fill:") else slot


def _sync_paid(job):
    """paid[...] = what was charged minus what was confirmed refunded, for every charge that has a record."""
    totals = dict((_ops(job).get("legacy") or {}))       # amounts paid before this record existed
    for slot, entry in _ops(job).items():
        if isinstance(entry, dict) and entry.get("id"):
            key = _paid_key(slot)
            totals[key] = totals.get(key, 0) + max(0, int(entry.get("amount", 0)) - _refunded_of(entry))
    for key, value in totals.items():
        job["paid"][key] = value


def _charge(job, slot, uid, amount, action):
    """Charge once per slot. The ID is saved first; when it cannot be saved nothing is charged."""
    amount = int(amount)
    ops = _ops(job)
    entry = ops.get(slot)
    if not (isinstance(entry, dict) and entry.get("id") and entry.get("amount") == amount
            and entry.get("action") == action and not entry.get("refunds")):
        if isinstance(entry, dict) and entry.get("id"):
            ops.setdefault("archive", []).append(entry)       # an earlier, already-returned payment keeps its record
        key = _paid_key(slot)
        legacy = ops.setdefault("legacy", {})
        if key not in legacy and not any(_paid_key(s) == key for s, e in ops.items() if isinstance(e, dict) and e.get("id")):
            legacy[key] = int(job["paid"].get(key, 0) or 0)  # a payment made by an older version, kept as it was
        ops[slot] = {"id": str(uuid.uuid4()), "amount": amount, "action": action}
        _save(job)
    return Hooks.charge(uid, amount, action, job["id"], operation_id=ops[slot]["id"])


def _refund(job, uid, amount, slot, key):
    """Return `amount` credits of the payment recorded in `slot`. True ONLY when the ledger confirmed it.
    Nothing in the job changes unless it did."""
    amount = int(amount)
    if amount <= 0:
        return True
    entry = _ops(job).get(slot)
    entry = entry if isinstance(entry, dict) and entry.get("id") else None
    if entry is not None and key in (entry.get("refunds") or {}):
        return True                      # this exact refund was already confirmed and recorded
    try:
        confirmed = Hooks.refund(uid, amount, job["id"], debit_id=entry["id"] if entry else None, key=key)
    except Exception as ex:
        print(f"[longdub] refund not confirmed for {job['id']} ({key}): {ex}")
        return False
    if not confirmed:
        print(f"[longdub] refund not confirmed for {job['id']} ({key})")
        return False
    if entry is not None:
        entry.setdefault("refunds", {})[key] = amount
        _sync_paid(job)
    else:
        paid_key = _paid_key(slot)
        job["paid"][paid_key] = max(0, int(job["paid"].get(paid_key, 0)) - amount)
        legacy = _ops(job).get("legacy")
        if isinstance(legacy, dict) and paid_key in legacy:
            legacy[paid_key] = max(0, int(legacy[paid_key]) - amount)
    try:
        _save(job)
    except OSError as ex:
        print(f"[longdub] refund confirmed but job not saved for {job['id']}: {ex}")
    return True


def _remaining(job, slot):
    """What is still refundable on the payment in `slot` (falls back to the plain paid figure for older jobs)."""
    entry = _ops(job).get(slot)
    if isinstance(entry, dict) and entry.get("id"):
        return max(0, int(entry.get("amount", 0)) - _refunded_of(entry))
    return max(0, int(job["paid"].get(_paid_key(slot), 0) or 0))


def _music_slots(job):
    return [s for s, e in _ops(job).items() if s.startswith("music_fill:") and isinstance(e, dict) and e.get("id")]


def load_job(job_id):
    """Memory copy first, then disk. Returns None when unknown/invalid."""
    if not _valid_id(job_id):
        return None
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            return job
        p = job_dir(job_id) / "job.json"
        if not p.exists():
            return None
        try:
            job = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        _JOBS[job_id] = job
        return job


def list_jobs_for_uid(uid):
    out = []
    if not LONG_DIR.exists():
        return out
    for d in LONG_DIR.iterdir():
        if not d.is_dir():
            continue
        job = load_job(d.name)
        if job and job.get("uid") == uid:
            out.append(job)
    out.sort(key=lambda j: j.get("created", 0), reverse=True)
    return out


def _set(job, **kw):
    """Update in-memory progress fields (cheap; not persisted)."""
    job.update(kw)


def _ffprobe_json(path, entries):
    cmd = ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "json", str(path)]
    out = subprocess.check_output(cmd, timeout=120)
    return json.loads(out.decode() or "{}")


PUBLIC_FIELDS = ("id", "filename", "size", "status", "stage", "percent", "message", "duration",
                 "has_video", "estimate", "paid", "error", "n_segments", "speakers", "created",
                 "updated", "received_count", "total_chunks", "warnings", "price", "result",
                 "stated_speakers", "speakers_chosen", "detected_speakers", "speaker_list", "lipsync", "name", "description",
                 "media_present", "restoring", "parked_at", "redo_of", "subtitle", "glossary", "edit_of", "restore_for_edits", "speaker_count_ask", "speaker_merge_ask")


def result_file(job):
    """Path of the finished file if it still exists on disk, else None."""
    r = job.get("result") or {}
    name = r.get("file")
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    p = OUTPUT_DIR / name
    return p if p.exists() else None


# Separate tracks (optional, chosen when the dubbing is confirmed): the dubbed voices alone and the music / sound
# effects alone, each at the level it has in the final file, so the two together are the final mix again. They are
# saved next to the final file under names that end in these suffixes, which makes the normal storage count, the
# storage period and the backup treat them like the final file (main.py _FINAL_OUTPUT_SUFFIXES).
TRACK_KINDS = {"voices": "_final_voices.m4a", "effects": "_final_effects.m4a"}


def track_file(job, which):
    """Path of a separate track if it was made and still exists, else None."""
    suffix = TRACK_KINDS.get(which)
    if not suffix or job.get("status") != "done":
        return None
    p = OUTPUT_DIR / f"{job['id']}{suffix}"
    return p if p.exists() else None


def public_view(job):
    from voice_admin import retention_days
    v = {k: job.get(k) for k in PUBLIC_FIELDS if k in job}
    v["voice_retention_days"] = retention_days(DATA_DIR)
    if "speaker_list" in v and not image_unit.enabled():      # (the face check's gender mark uses the same field, so the picture's gender switch no longer hides it)
        v["speaker_list"] = [{k: val for k, val in s.items() if k not in ("picture_gender_check", "picture_advice", "picture_gender_hint")} for s in v["speaker_list"]]
    v["source_language"] = languages.get(job.get("source_language")).code
    if "picture_option" in job:
        v["picture_option"] = bool(job["picture_option"])
    if job.get("language_mismatch"):
        v["language_mismatch"] = job["language_mismatch"]
    v["received_count"] = len(job.get("received", []))
    v["total_chunks"] = job.get("total_chunks", 0)
    if job.get("status") == "uploading" and isinstance(job.get("link"), dict):
        import link_fetch                  # the video comes from a link the server downloads (link_fetch.py)
        v["link"] = link_fetch.view(job)
    v["name"] = project_name(job)
    v["description"] = job.get("description") or ""
    v["media_present"] = has_media(job)
    ra = job.get("reattach")
    if ra and job.get("status") == "editing":
        v["received_count"] = len(ra.get("received", []))
        v["total_chunks"] = ra.get("total_chunks", 0)
        v["reattaching"] = True
    if job.get("status") in ("confirmed", "dubbing"):      # 1.124.0: the page shows the time so far and an estimate of the time left
        plan_ = job.get("dub_plan") or {}
        t0_ = (job.get("dub") or {}).get("started") or plan_.get("confirmed_at")
        if t0_:
            v["dub_time"] = {"elapsed": int(max(0, time.time() - float(t0_))), "min": int(plan_.get("time_min") or 0),
                             "max": int(plan_.get("time_max") or 0)}
    if job.get("status") == "editing" and isinstance(job.get("dub_failed"), dict):
        v["dub_failed"] = {"message": job["dub_failed"].get("message") or "", "at": job["dub_failed"].get("at")}
    if job.get("status") == "estimated":      # 1.128.0: the page says until when the estimate is kept
        v["expires_at"] = float(job.get("updated") or _now()) + STALE_HOURS["estimated"] * 3600
    if job.get("status") == "done":
        v["file_available"] = result_file(job) is not None
        v["tracks"] = [k for k in TRACK_KINDS if track_file(job, k) is not None]
    return v


# ---------------------------------------------------------------- estimate

STATS_PATH = LONG_DIR / "stats.json"


def _load_stats():
    try:
        return json.loads(STATS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _speed_factor(kind):
    """Seconds of work per second of video for this kind of stage: the median
    of the last real runs on this server once there are at least 2, else the
    built-in default."""
    runs = _load_stats().get(kind) or []
    ratios = sorted(e / m for m, e in runs if m > 0 and e > 0 and _plausible_speed(kind, e / m))
    if len(ratios) >= 2:
        return ratios[len(ratios) // 2]
    return DEFAULT_SPEED[kind]


def _plausible_speed(kind, ratio):
    """A run that took 8x longer than normal (stalled, paused, machine asleep,
    waiting on a queue) or 10x shorter (failed early) says nothing about how long
    the next job will take, so it is ignored both when recording and when
    reading old stats."""
    d = DEFAULT_SPEED[kind]
    return d / 10.0 <= ratio <= d * 8.0


def _record_speed(kind, media_sec, elapsed_sec):
    """Remember how long a finished stage really took so future estimates get
    more accurate (last 30 runs kept)."""
    try:
        if float(media_sec) <= 0 or not _plausible_speed(kind, float(elapsed_sec) / float(media_sec)):
            print(f"[longdub] not recording unusual {kind} run: {elapsed_sec:.0f}s for {media_sec:.0f}s of media")
            return
        with _LOCK:
            st = _load_stats()
            runs = st.get(kind) or []
            runs.append([round(float(media_sec), 1), round(float(elapsed_sec), 1)])
            st[kind] = runs[-30:]
            tmp = STATS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(st), encoding="utf-8")
            os.replace(tmp, STATS_PATH)
    except Exception as ex:
        print(f"[longdub] could not record speed: {ex}")


def estimate_times(duration_sec, lipsync=False, acting=False):
    """Rough waiting time, as minute ranges: analysis (transcribe/translate),
    dubbing, and both together. The user's own reviewing time is not included.
    With lip-sync the lip-sync waiting time is reported separately
    (lipsync_min/max) and is part of the totals.
    acting (1.128.0): film-like acting is on; its takes (the slowest part of a dub) are counted the same way as in dub_price,
    with the guessed number of lines (ACTING_EST_LINES_PER_MIN). Before, the first estimate left them out."""
    a = _speed_factor("analysis") * duration_sec
    d = _speed_factor("dubbing") * duration_sec + DUB_BASE_SEC
    if acting:
        try:
            d += math.ceil(max(0.0, float(duration_sec)) / 60.0 * ACTING_EST_LINES_PER_MIN) * 45.0 / max(1, seed_acting.settings()["workers"])
        except Exception:
            pass

    def rng(x):
        lo = max(1, int(x * 0.7 / 60))
        hi = max(lo + 1, int(math.ceil(x * 1.6 / 60)))
        return lo, hi
    a_lo, a_hi = rng(a)
    d_lo, d_hi = rng(d)
    out = {"analysis_min": a_lo, "analysis_max": a_hi, "dub_min": d_lo, "dub_max": d_hi,
           "total_min": a_lo + d_lo, "total_max": a_hi + d_hi}
    if lipsync:
        out.update(lipsync_range(duration_sec))
        out["total_min"] += out["lipsync_min"]
        out["total_max"] += out["lipsync_max"]
    return out


def lipsync_range(clip_seconds):
    """Waiting time (minutes) for lip-syncing clip_seconds of video: the
    engine works on clips of at most 15 seconds, LIPSYNC_PARALLEL at a time.
    The real speed is learned from finished jobs (stats 'lipsync')."""
    x = _speed_factor("lipsync") * max(0.0, float(clip_seconds)) / LIPSYNC_PARALLEL
    lo = max(1, int(x * 0.5 / 60))
    hi = max(lo + 1, int(math.ceil(x * 1.5 / 60)))
    return {"lipsync_min": lo, "lipsync_max": hi}


def _lip_res(value=None):
    from config import lipsync_res
    return lipsync_res(value)


def _lip_rate(cfg, res=None):
    """Credits per second of lip-sync at this resolution (the admin's price is the 720P one)."""
    from config import lipsync_rate
    return lipsync_rate(float(cfg.get("lipsync_per_sec", 40)), res)


def compute_estimate(duration_sec, cfg, speakers=2, lipsync=False, lip_res=None, *, has_video=False, picture=False):
    """Cost of the whole job, shown to the user before anything expensive
    runs. cfg = Hooks.pricing():
      fee               -- small fixed charge for producing this estimate
      analysis_per_min  -- transcribe + speaker detection + translate, per minute
      flat              -- flat processing fee per long dub (server time: the same
                           for a 2-minute and a 40-minute video), charged together
                           with the analysis when the user accepts
      chars_per_credit  -- text-to-speech rate
      clone_credits     -- per cloned speaker voice
      merge_credits     -- final assembly
      lipsync_per_sec   -- lip-sync, per second of the clips that are lip-synced
    The fee is NOT extra: it counts toward the total. With lip-sync the
    estimate carries its highest possible price (every second of the video);
    the exact price is fixed later, after editing, and only covers the
    seconds where somebody actually speaks."""
    minutes = max(0.0, float(duration_sec)) / 60.0
    speakers = max(1, min(MAX_SPEAKERS, int(speakers or 2)))
    fee = int(cfg.get("fee", 3))
    analysis = int(math.ceil(minutes * float(cfg.get("analysis_per_min", 2))))
    flat = max(0, int(cfg.get("flat", 0) or 0))
    cpc = max(1, int(cfg.get("chars_per_credit", 60)))
    voice = int(math.ceil(minutes * EST_CHARS_PER_MIN / cpc))
    clone_each = int(cfg.get("clone_credits", 5))
    clones = clone_each * speakers
    merge = max(1, int(cfg.get("merge_credits", 1)))
    per_sec = _lip_rate(cfg, lip_res)
    lip = int(math.ceil(max(0.0, float(duration_sec)) * per_sec)) if lipsync else 0
    # the speaker check (two extra listening requests, see speaker_vote_live.py): flat + per minute, only for videos it can run on
    sc_flat, sc_min = max(0, int(cfg.get("speaker_check_flat", 0) or 0)), max(0.0, float(cfg.get("speaker_check_per_min", 0) or 0))
    speaker_check = (sc_flat + int(math.ceil(minutes * sc_min))) if (sc_flat or sc_min) and speaker_vote_live.fits(duration_sec) else 0
    # the second listen (speech_second.py), priced the same way
    sp_flat, sp_min = max(0, int(cfg.get("speech_check_flat", 0) or 0)), max(0.0, float(cfg.get("speech_check_per_min", 0) or 0))
    import speech_second
    speech_check = ((sp_flat + int(math.ceil(minutes * sp_min))) if (sp_flat or sp_min) and speech_second.ENABLED
                    and speaker_vote_live.fits(duration_sec) else 0)
    picture_active = bool(picture and has_video and image_unit.enabled() and image_unit.fits(duration_sec))
    picture_charge = (max(0, int(cfg.get("picture_flat", 0) or 0)) +
                      int(math.ceil(minutes * max(0.0, float(cfg.get("picture_per_min", 0) or 0))))) if picture_active else 0
    shorten = _shorten_reserve(cfg, duration_sec)
    acting = _acting_estimate(duration_sec)
    total = fee + analysis + flat + speaker_check + speech_check + picture_charge + voice + clones + merge + lip + shorten + acting
    return {
        "minutes": round(minutes, 2), "fee": fee, "analysis": analysis, "flat": flat, "speaker_check": speaker_check, "speech_check": speech_check, "voice": voice,
        "shorten": shorten, **({"acting": acting} if acting else {}),
        "clones": clones, "clone_each": clone_each, "merge": merge, "total": total,
        **({"picture": picture_charge} if picture_active else {}),
        "speakers": speakers, "assumed_speakers": speakers,
        "lipsync_wanted": bool(lipsync), "lipsync": lip, "lipsync_per_sec": per_sec if lipsync else 0,
        "lipsync_res": _lip_res(lip_res) if lipsync else None,
        "times": estimate_times(float(duration_sec), bool(lipsync), acting=bool(acting)), "terms_version": TERMS_VERSION,
    }


# ------------------------------------------------------------------ upload

def has_media(job):
    """Does the server still hold this job's video/audio? (Jobs made before
    projects existed always do.)"""
    return bool(job.get("media_present", True))


def project_name(job):
    n = (job.get("name") or "").strip()
    if n:
        return n
    return Path(job.get("filename") or "").stem or "Untitled project"


def clean_project_text(name, description):
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:NAME_MAX]
    description = str(description or "").replace("\r", "").strip()[:DESC_MAX]
    return name, description


def active_count(uid):
    """Jobs that hold a video on the server right now. A saved project (text
    only) is not counted: it takes almost no room. Nor is the copy of the original
    that the correction page sends when a step needs it (restore_for_edits, 1.119.2):
    the customer never opened it as a project and cannot close it, and it is removed
    by itself after a day -- two of them blocked every new long dub (Ali, 13 Dec 2026)."""
    n = 0
    for j in list_jobs_for_uid(uid):
        if j.get("status") in ("done", "failed", "cancelled", "expired"):
            continue
        if j.get("restore_for_edits"):
            continue
        if j.get("status") == "editing" and not has_media(j) and not j.get("reattach"):
            continue
        n += 1
    return n


def project_count(uid):
    return sum(1 for j in list_jobs_for_uid(uid) if j.get("status") not in ("done", "failed", "cancelled", "expired"))


def _fingerprint(path):
    """Size + the first and last megabyte: enough to tell whether a re-attached
    file is the same one, without reading a whole 2 GB file."""
    import hashlib
    path = Path(path)
    size = path.stat().st_size
    h = hashlib.sha1()
    with open(path, "rb") as f:
        h.update(f.read(1024 * 1024))
        if size > 2 * 1024 * 1024:
            f.seek(size - 1024 * 1024)
            h.update(f.read(1024 * 1024))
    return {"size": size, "sha1": h.hexdigest()}


def init_upload(uid, filename, size, speakers=2, lipsync=False, name="", description="", lip_res=None, source_language="en", speakers_chosen=True, picture=True):
    """Creates the job record + empty part file. Returns (job, None) or
    (None, (error_message, http_status))."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTS:
        return None, ("Unsupported file type. Use MP4, MOV, MKV, WEBM, AVI, MP3, WAV, M4A, AAC, FLAC or OGG.", 400)
    try:
        size = int(size)
    except Exception:
        return None, ("Missing file size.", 400)
    try:
        speakers = int(speakers)
    except Exception:
        speakers = 2
    if speakers < 1 or speakers > MAX_SPEAKERS:
        return None, (f"The number of speakers must be between 1 and {MAX_SPEAKERS}.", 400)
    lipsync = bool(lipsync)
    if lipsync and ext not in VIDEO_EXTS:
        return None, ("Lip-sync needs a video file. Choose \"without lip-sync\" for audio files.", 400)
    if lipsync and not lipsync_available():
        return None, ("Lip-sync is not available right now. Please choose \"without lip-sync\" or try again later.", 503)
    if size <= 0:
        return None, ("The file is empty.", 400)
    if size > MAX_UPLOAD_BYTES:
        return None, (f"This file is {size / 1048576:.0f} MB. The limit is {MAX_UPLOAD_BYTES // 1048576} MB.", 413)
    name, description = clean_project_text(name, description)
    if not name:
        name = Path(filename or "").stem[:NAME_MAX] or "Untitled project"
    if project_count(uid) >= MAX_PROJECTS_PER_USER:
        return None, (f"You already have {MAX_PROJECTS_PER_USER} unfinished projects. Finish or delete one first.", 429)
    if active_count(uid) >= MAX_ACTIVE_PER_USER:
        return None, (f"You can work on {MAX_ACTIVE_PER_USER} projects at the same time. Press \"Save and close\" on one of them "
                      "(or finish or delete it) and then start this one.", 429)
    try:
        free = shutil.disk_usage(str(DATA_DIR)).free
    except Exception:
        free = None
    # Need room for the upload itself plus working files (audio copies, stems).
    if free is not None and free < size * 2 + 1024 * 1024 * 1024:
        return None, ("We can't accept new uploads right now. Please try again in a little while.", 503)
    job_id = str(uuid.uuid4())
    d = job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    total_chunks = int(math.ceil(size / float(CHUNK_BYTES)))
    job = {
        "id": job_id, "uid": uid, "source_language": languages.get(source_language).code, "filename": (filename or "video")[:200], "ext": ext, "size": size,
        "name": name, "description": description, "media_present": True,
        "created": _now(), "updated": _now(), "status": "uploading", "stage": "upload",
        "percent": 0, "message": "Uploading...", "received": [], "total_chunks": total_chunks,
        "chunk_bytes": CHUNK_BYTES, "duration": 0.0, "has_video": ext in VIDEO_EXTS,
        "estimate": None, "paid": {"fee": 0, "analysis": 0, "dub": 0}, "error": "",
        "n_segments": 0, "speakers": [], "warnings": [], "stated_speakers": speakers, "speakers_chosen": bool(speakers_chosen),
        "speaker_list": [], "detected_speakers": 0,
        "lipsync": {"wanted": lipsync, "resolution": _lip_res(lip_res)},
    }
    if image_unit.enabled() and ext in VIDEO_EXTS:
        job["picture_option"] = bool(picture)
    with _LOCK:
        _JOBS[job_id] = job
    _save(job)
    _ev(job, "language_set", "ok", job["source_language"])
    _ev(job, "upload_started", "ok", f"file={job['filename']} size={size} stated_speakers={speakers if speakers_chosen else 'none (left empty; 2 is only used for the price)'} lipsync={'yes ' + _lip_res(lip_res) if lipsync else 'no'}")
    return job, None


def write_chunk(job, index, data):
    """Writes one chunk at its own offset. Returns (True, None) or (False, msg).
    Works for a first upload and for re-attaching the file of a saved project."""
    if job.get("status") == "uploading":
        holder, size = job, job["size"]
    elif job.get("status") == "editing" and job.get("reattach"):
        holder, size = job["reattach"], int((job.get("media_fp") or {}).get("size") or 0)
    else:
        return False, "This upload is no longer accepting data."
    try:
        index = int(index)
    except Exception:
        return False, "The upload was interrupted. Please try again."
    total = holder["total_chunks"]
    if index < 0 or index >= total:
        return False, "The upload was interrupted. Please try again."
    expected = CHUNK_BYTES if index < total - 1 else size - CHUNK_BYTES * (total - 1)
    if len(data) != expected:
        return False, "The upload was interrupted. Please try again."
    part = job_dir(job["id"]) / "src.part"
    with _lock_for(job["id"]):
        mode = "r+b" if part.exists() else "w+b"
        with open(part, mode) as f:
            f.seek(index * CHUNK_BYTES)
            f.write(data)
        if index not in holder["received"]:
            holder["received"].append(index)
        job["percent"] = int(100 * len(holder["received"]) / max(1, total))
    # Persist occasionally, not for every 8 MB chunk.
    if len(holder["received"]) % 8 == 0:
        _save(job)
    return True, None


def finish_upload(job, uid):
    """All chunks in -> verify, probe, compute the estimate, charge the small
    estimate fee (counts toward the total). Returns (True, None) or
    (False, (message, http_status))."""
    if job.get("status") == "estimated":
        return True, None
    if job.get("status") != "uploading":
        return False, ("This upload is already finished.", 409)
    if len(set(job["received"])) != job["total_chunks"]:
        return False, ("The upload didn't finish. Please try again.", 409)
    d = job_dir(job["id"])
    part = d / "src.part"
    if not part.exists() or part.stat().st_size != job["size"]:
        _ev(job, "upload_finished", "failed", "uploaded file damaged or incomplete")
        return False, ("The uploaded file is damaged or incomplete. Please upload it again.", 400)
    src = d / f"src{job['ext']}"
    os.replace(part, src)
    cfg = _job_pricing(job)
    try:
        info = _ffprobe_json(src, "format=duration:stream=codec_type")
        streams = [s.get("codec_type") for s in info.get("streams", [])]
        duration = float(info.get("format", {}).get("duration"))
    except Exception:
        _ev(job, "upload_finished", "failed", "file could not be read as audio/video")
        _discard(job)
        return False, ("This file couldn't be read as audio/video. Please try another file.", 400)
    if "audio" not in streams:
        _ev(job, "upload_finished", "failed", "no audio track")
        _discard(job)
        return False, ("This file has no audio track to dub.", 400)
    max_min = float(cfg.get("max_min", DEFAULT_MAX_MIN))
    if duration < MIN_SEC:
        _ev(job, "upload_finished", "failed", f"too short: {duration:.1f}s")
        _discard(job)
        return False, (f"This clip is only {duration:.0f} seconds. For clips under {MIN_SEC:.0f} seconds use the normal dubbing page.", 400)
    if duration > max_min * 60 + 1:
        _ev(job, "upload_finished", "failed", f"too long: {duration / 60:.1f} min (limit {max_min:g})")
        _discard(job)
        return False, (f"This video is {duration / 60:.1f} minutes long. The limit is {max_min:g} minutes.", 413)
    lip_wanted = bool((job.get("lipsync") or {}).get("wanted"))
    geo = None
    if lip_wanted:
        lmax = float(cfg.get("lipsync_max_min", DEFAULT_LIPSYNC_MAX_MIN))
        if duration > lmax * 60 + 1:
            _ev(job, "upload_finished", "failed", f"too long for lip-sync: {duration / 60:.1f} min (limit {lmax:g})")
            _discard(job)
            return False, (f"With lip-sync the limit is {lmax:g} minutes and this video is {duration / 60:.1f} minutes long. "
                           f"Choose \"without lip-sync\" or use a shorter video. Nothing was charged.", 413)
        if not lipsync_available():
            _ev(job, "upload_finished", "failed", "lip-sync engine is not available")
            _discard(job)
            return False, ("Lip-sync is not available right now. Please start again without lip-sync or try later. Nothing was charged.", 503)
        geo = _video_geometry(src)
        geo_raw = _video_geometry(src, raw=True)
        if geo is None or "video" not in streams:
            _ev(job, "upload_finished", "failed", "no readable video picture for lip-sync")
            _discard(job)
            return False, ("This file has no readable video picture, so it cannot be lip-synced. Nothing was charged.", 400)
    try:
        job["media_fp"] = dict(_fingerprint(src), duration=round(duration, 1))
    except Exception as ex:
        print(f"[longdub] could not fingerprint the upload: {ex}")
    job["duration"] = duration
    need = dub_review.output_budget(job["size"], duration, "video" in streams)
    permitted, why, status = Hooks.capacity(job, need)
    if not permitted:
        os.replace(src, part)
        return False, (why, status)
    job["reserved_output_bytes"] = need
    fee = int(cfg.get("fee", 3))
    bal = Hooks.get_credits(uid)
    if bal is None:
        os.replace(src, part)
        return False, ("We could not verify your balance. Please retry. Nothing was charged.", 503)
    if bal is not None and bal < fee:
        # Keep the upload so the user can top up and retry finishing.
        os.replace(src, part)
        _ev(job, "upload_finished", "failed", f"not enough credits for the estimate fee (need {fee}, have {bal})")
        return False, (f"Getting an estimate costs {fee} credits and you have {bal}. Click your credits at the top of the page to top up, then try again.", 402)
    with _lock_for(job["id"]):
        job["duration"] = round(duration, 3)
        job["has_video"] = "video" in streams and job["ext"] in VIDEO_EXTS
        job["estimate"] = compute_estimate(duration, cfg, job.get("stated_speakers", 2), lip_wanted, (job.get("lipsync") or {}).get("resolution"), has_video=job["has_video"], picture=job.get("picture_option") is True)
        if lip_wanted and geo:
            job["lipsync"].update({"fps": str(geo[0]), "w": geo[1], "h": geo[2], "frames": _video_frames(src)})
            if geo_raw:
                job["lipsync"].update({"sw": geo_raw[1], "sh": geo_raw[2]})      # the picture's own size: the chosen resolution is fitted to it
        if fee > 0 and not job["paid"]["fee"]:
            try:
                debited = _charge(job, "fee", uid, fee, "long_dub_estimate")
            except OSError:
                debited = None      # the payment record could not be saved, so nothing was charged
            if not _debit_ok(debited):
                os.replace(src, part)
                return False, ("Your payment could not be confirmed. Please retry.", 503)
            job["paid"]["fee"] = fee
            _ev(job, "estimate_fee_charged", "ok", f"{fee} credits", fee)
        job["status"] = "estimated"
        job["stage"] = "estimate"
        job["percent"] = 100
        job["message"] = "Estimate ready."
    _save(job)
    e = job["estimate"]
    _ev(job, "estimate_created", "ok",
        f"duration={duration:.1f}s total={e['total']} speakers={e['speakers']} time={e['times']['total_min']}-{e['times']['total_max']}min "
        f"lipsync={'yes (up to ' + str(e['lipsync']) + ' credits at ' + format(e['lipsync_per_sec'], 'g') + '/s)' if lip_wanted else 'no'} terms={TERMS_VERSION}")
    return True, None


def _discard(job):
    """Remove a job that never got past validation (nothing was charged)."""
    with _LOCK:
        _JOBS.pop(job["id"], None)
    shutil.rmtree(job_dir(job["id"]), ignore_errors=True)


def accept(job, uid, agreed=False):
    """User agreed to the estimate and the terms: check the balance for the part
    charged now (since 1.127.0), charge the analysis part, and start the background worker.
    Returns (True, None) or (False, (message, http_status))."""
    if job.get("status") != "estimated":
        return False, ("This job is not waiting for approval.", 409)
    if not agreed:
        return False, ("Please tick the box to confirm you have read the terms of this offer.", 400)
    permitted, why, status = Hooks.capacity(job, int(job.get("reserved_output_bytes") or 0))
    if not permitted:
        return False, (why, status)
    est = job["estimate"]
    # The flat processing fee is paid together with the analysis (that is when
    # most of the server work happens) and is booked under paid["analysis"], so
    # refunds and the "already paid" line treat it like the rest of that part.
    # Estimates made before the flat fee existed have no "flat" key (= 0).
    # The speaker check (est["speaker_check"], 0 for older estimates) is paid the same way; it is returned if the check cannot run.
    need_now = (int(est["analysis"]) + int(est.get("flat", 0) or 0) + int(est.get("speaker_check", 0) or 0) + int(est.get("speech_check", 0) or 0)
                + int(est.get("picture", 0) or 0))
    bal = Hooks.get_credits(uid)
    # 1.127.0: only the part charged now has to be covered. The rest of the estimate is a guess made before the lines exist
    # (about 12 lines a minute for the acting, a per-minute voice price), so a long film with long quiet stretches was blocked by a
    # guess (Ali, part 1: 41.5 min, 2727 credits guessed). The dubbing price is calculated from the real lines after the review and
    # its own balance check (confirm_dub: "Dubbing costs N credits and you have M") stops a dub that cannot be paid.
    if bal is None:
        return False, ("Your balance could not be verified. Please retry.", 503)
    if bal < need_now:
        _ev(job, "accepted", "failed", f"not enough credits (need {need_now} now, have {bal})")
        return False, (f"Not enough credits. The analysis costs {need_now} credits and you have {bal}. Click your credits at the top of the page to top up.", 402)
    with _lock_for(job["id"]):
        if job.get("status") != "estimated":
            return False, ("This job has already been submitted.", 409)
        job["terms_accepted"] = {"version": TERMS_VERSION, "at": _now()}
        _ev(job, "terms_accepted", "ok", f"version={TERMS_VERSION} estimate_total={est['total']}")
        if need_now > 0 and not job["paid"]["analysis"]:
            if not _debit_ok(_charge(job, "analysis", uid, need_now, "long_dub_analysis")):
                return False, ("Your payment could not be confirmed. Please retry.", 503)
            job["paid"]["analysis"] = need_now
            job["speaker_check_paid"] = int(est.get("speaker_check", 0) or 0)
            job["speech_check_paid"] = int(est.get("speech_check", 0) or 0)
            if int(est.get("picture", 0) or 0):
                job["picture_paid"] = int(est["picture"])
            _ev(job, "analysis_fee_charged", "ok", f"{need_now} credits" + (f" (of which {job['speaker_check_paid']} for the speaker check)" if job["speaker_check_paid"] else "") + (f" (of which {job['speech_check_paid']} for the second listen)" if job.get("speech_check_paid") else "") + (f" (of which {job['picture_paid']} for the picture analysis)" if job.get("picture_paid") else ""), need_now)
        job["status"] = "accepted"
        job["stage"] = "queued"
        job["percent"] = 0
        job["message"] = "Waiting for your turn..."
    _save(job)
    start_worker(job["id"])
    return True, None


def delete_job(job, uid):
    """User throws a job away (only when no worker is busy on it)."""
    import longdub_edits
    with _lock_for(job['id']):
        if job.get('uid') != uid:
            return False, ("This project does not belong to your account.", 403)
        if job["id"] in _RUNNING or job.get('status') in ('payment_pending', 'accepted', 'analyzing', 'confirmed', 'dubbing') or longdub_edits.active(job):
            return False, ("This job is being processed right now and can't be deleted yet.", 409)
        _ev(job, "deleted_by_user", "ok", f"status={job.get('status')} paid={job.get('paid')}")
        _delete_project_assets(job)
        return True, None


# ------------------------------------------------------------- projects
# A long dub is a project: the text (lines, times, translations, emotions,
# speakers) is what the user works on for a long time. The video itself is
# only needed to (1) find the words at the start and (2) cut/mix the final
# file when Dub is pressed. So a project can be "saved": the video and the
# big audio copies are removed from the server and only the text stays. To
# carry on, the user attaches the same file again and the server prepares
# the audio again. None of this costs credits.

_MEDIA_FILES = ("audio.wav", "vocals_mono.wav", "background.wav", "vocals.wav", "vocals_normalized.wav", "src.part",
                "dubbing_bg_muted.wav", "dubbing_bg_repaired.wav", "dubbing_bg_ambience.wav", "dubbing_bg_levelref.wav", "dubbing_bg_matched.wav", "dubbing_bg_bgref.wav", "dubbing_bg_final_bg.wav", "price_music_muted.wav",
                "preview.mp4", "preview.m4a", "preview.tmp.mp4", "preview.tmp.m4a")
_MEDIA_DIRS = ("pieces", "vocals", "bg", "asr", "sep")


def _remove_media(job):
    wd = _wd(job)
    for f in _MEDIA_FILES + (f"src{job.get('ext', '')}",):
        try:
            (wd / f).unlink()
        except Exception:
            pass
    for sub in _MEDIA_DIRS:
        shutil.rmtree(wd / sub, ignore_errors=True)


def park_job(job, reason="user"):
    """Save the project: keep the text, remove the video and audio copies."""
    if job["id"] in _RUNNING:
        return False, ("This project is being processed right now. Try again in a moment.", 409)
    if job.get("status") != "editing":
        return False, ("Only a project that is being reviewed can be saved and closed.", 409)
    with _lock_for(job["id"]):
        _remove_media(job)
        job["media_present"] = False
        job.pop("reattach", None)
        job["parked_at"] = _now()
        job["stage"] = "review"
        job["percent"] = 100
        job["message"] = "Saved. Attach your file again to carry on."
    _save(job)
    _ev(job, "project_saved", "ok", f"reason={reason}; text kept, video and audio removed from the server")
    return True, None


def _redo_name(uid, name):
    """"Film" -> "Film (2)"; redoing "Film (2)" gives "Film (3)": one more than the
    highest number any of this user's projects already carries for the same base name."""
    base = re.sub(r"\s*\(\d+\)\s*$", "", str(name or "")).strip() or "Untitled project"
    best = 1
    for j in list_jobs_for_uid(uid):
        m = re.fullmatch(re.escape(base) + r"(?:\s*\((\d+)\))?", project_name(j))
        if m:
            best = max(best, int(m.group(1)) if m.group(1) else 1)
    suffix = f" ({best + 1})"
    return base[:NAME_MAX - len(suffix)].rstrip() + suffix


def redo_project(job, uid, for_edits=False):
    """Make a NEW project from a finished one: the same lines, translations, speakers,
    emotions and options, so the user has nothing to edit. The new project starts "saved"
    (text only): the user attaches the original file again (free), sees the exact price and
    confirms. Nothing is charged here. Returns (True, new_job) or (False, (message, status))."""
    if job.get("status") != "done":
        return False, ("Only a finished project can be redone.", 409)
    rows = read_segments(job)
    if not rows:
        return False, ("The text of this project is no longer on the server, so it can't be redone.", 404)
    with _LOCK:
        for j in list_jobs_for_uid(uid):       # a second click (or a second tab) opens the redo that already exists
            if j.get("redo_of") == job["id"] and bool(j.get("restore_for_edits")) == bool(for_edits) and j.get("status") not in ("done", "failed", "cancelled", "expired"):
                return True, j
        if project_count(uid) >= MAX_PROJECTS_PER_USER:
            return False, (f"You already have {MAX_PROJECTS_PER_USER} unfinished projects. Finish or delete one first.", 429)
        new_id = str(uuid.uuid4())
        size = int(job.get("size") or 0)
        fp = dict(job.get("media_fp") or {})
        if not fp.get("size"):                  # a project finished before files were fingerprinted: the size is still checked
            fp = {"size": size}
            if job.get("duration"):
                fp["duration"] = round(float(job["duration"]), 1)
        old_an = job.get("analysis") or {}
        an = {"sep_done": [], "asr_done": [], "bg_failed": [], "sep_logged": True, "started": _now()}
        if old_an.get("pieces"):
            an["pieces"] = old_an["pieces"]
            an["audio_duration"] = old_an.get("audio_duration")
        an["diarized"] = True
        new = {
            "id": new_id, "uid": uid, "source_language": languages.get(job.get("source_language")).code, "filename": job.get("filename") or "video", "ext": job.get("ext") or "",
            "size": size, "name": _redo_name(uid, project_name(job)), "description": job.get("description") or "",
            "media_present": False, "created": _now(), "updated": _now(), "status": "editing", "stage": "review",
            "percent": 100, "message": "Saved. Attach your file again to carry on.",
            "received": [], "total_chunks": int(math.ceil(size / float(CHUNK_BYTES))) if size else 0,
            "chunk_bytes": CHUNK_BYTES, "duration": job.get("duration") or 0.0, "has_video": bool(job.get("has_video")),
            "estimate": json.loads(json.dumps(job.get("estimate"))), "paid": {"fee": 0, "analysis": 0, "dub": 0},
            "error": "", "n_segments": len(rows), "speakers": list(job.get("speakers") or []),
            "warnings": [], "stated_speakers": job.get("stated_speakers", 2), "speakers_chosen": job.get("speakers_chosen", True),
            "speaker_list": json.loads(json.dumps(job.get("speaker_list") or [])),
            "detected_speakers": job.get("detected_speakers", 0),
            "lipsync": (json.loads(json.dumps(job.get("lipsync") or {"wanted": False})) if lipsync_available() else {"wanted": False}),
            "media_fp": fp, "analysis": an, "parked_at": _now(), "redo_of": job["id"],
            "terms_accepted": job.get("terms_accepted"),
        }
        if "picture_option" in job:
            new["picture_option"] = bool(job["picture_option"])
            if isinstance(old_an.get("picture_unit"), dict):
                an["picture_unit"] = json.loads(json.dumps(old_an["picture_unit"]))
        if for_edits:
            new["restore_for_edits"] = job["id"]
        if job.get("glossary"):
            new["glossary"] = json.loads(json.dumps(job["glossary"]))
        nd = job_dir(new_id)
        nd.mkdir(parents=True, exist_ok=True)
        _JOBS[new_id] = new
    _write_segments(new, rows)
    old_wd = _wd(job)
    for f in ("pauses.json", "speech_spans.json", "turns.json", "speech_removals.json"):     # tiny timing maps (not there for projects finished before they were kept)
        try:
            if (old_wd / f).exists():
                shutil.copyfile(old_wd / f, nd / f)
        except Exception as ex:
            print(f"[longdub] redo: could not copy {f}: {ex}")
    _save(new)
    _ev(new, "project_redo_created", "ok", f"from {job['id']} ({project_name(job)}); {len(rows)} lines; nothing charged")
    _ev(job, "redo_started", "ok", f"new project {new_id} ({new['name']})")
    return True, new


def update_project(job, name=None, description=None):
    if job.get("status") in ("done", "failed", "cancelled", "expired"):
        return False, ("This project is finished and can't be renamed.", 409)
    nm, ds = clean_project_text(name if name is not None else job.get("name"),
                                description if description is not None else job.get("description"))
    if not nm:
        return False, ("Please give the project a name.", 400)
    with _lock_for(job["id"]):
        job["name"] = nm
        job["description"] = ds
    _save(job)
    return True, None


def restore_init(job, uid, filename, size):
    """The user chose the file again for a saved project."""
    if job.get("status") != "editing":
        return False, ("This project is not waiting for its file.", 409)
    if has_media(job):
        return False, ("This project already has its file.", 409)
    if job["id"] in _RUNNING:
        return False, ("This project is being processed right now.", 409)
    fp = job.get("media_fp") or {}
    try:
        size = int(size)
    except Exception:
        return False, ("Missing file size.", 400)
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTS or (job.get("has_video") and ext not in VIDEO_EXTS):
        return False, (f"Please choose the same {'video' if job.get('has_video') else 'audio'} file you started this project with.", 400)
    if not fp.get("size") or size != int(fp["size"]):
        return False, ("This is not the same file this project was made from. Choose the original file "
                       "(a re-saved or re-exported copy will not match).", 409)
    if active_count(uid) >= MAX_ACTIVE_PER_USER and not job.get("restore_for_edits"):      # (the correction page's own copy is never refused for this)
        return False, (f"You can work on {MAX_ACTIVE_PER_USER} projects at the same time. Press \"Save and close\" on another one first.", 429)
    try:
        free = shutil.disk_usage(str(DATA_DIR)).free
    except Exception:
        free = None
    if free is not None and free < size * 2 + 1024 * 1024 * 1024:
        return False, ("We can't accept new uploads right now. Please try again in a little while.", 503)
    with _lock_for(job["id"]):
        try:
            (job_dir(job["id"]) / "src.part").unlink()
        except Exception:
            pass
        job["reattach"] = {"received": [], "total_chunks": int(math.ceil(size / float(CHUNK_BYTES))), "ext": ext,
                           "filename": (filename or "")[:200], "started": _now()}
        job["percent"] = 0
        job["message"] = "Uploading your file again..."
    _save(job)
    _ev(job, "project_reattach_started", "ok", f"file={filename} size={size}")
    return True, None


def _cancel_reattach(job):
    job.pop("reattach", None)
    try:
        (job_dir(job["id"]) / "src.part").unlink()
    except Exception:
        pass


def finish_restore(job, uid):
    """All chunks of the re-attached file are in: check it is the same file,
    then prepare the audio again in the background (no credits involved)."""
    ra = job.get("reattach")
    if job.get("status") == "analyzing" and job.get("restoring"):
        return True, None
    if job.get("status") != "editing" or not ra:
        return False, ("This project is not waiting for its file.", 409)
    if len(set(ra["received"])) != ra["total_chunks"]:
        return False, ("The upload didn't finish. Please try again.", 409)
    fp = job.get("media_fp") or {}
    d = job_dir(job["id"])
    part = d / "src.part"
    if not part.exists() or part.stat().st_size != int(fp.get("size") or -1):
        _cancel_reattach(job)
        _save(job)
        return False, ("The uploaded file is damaged or incomplete. Please attach it again.", 400)
    same = True
    try:
        same = _fingerprint(part).get("sha1") == fp.get("sha1") if fp.get("sha1") else True
        if same and fp.get("duration"):
            dur = float(_ffprobe_json(part, "format=duration").get("format", {}).get("duration"))
            same = abs(dur - float(fp["duration"])) <= 1.0
    except Exception:
        same = False
    if not same:
        _cancel_reattach(job)
        _save(job)
        _ev(job, "project_reattach", "failed", "the file is not the one this project was made from")
        return False, ("This is not the same file this project was made from. Choose the original file.", 409)
    with _lock_for(job["id"]):
        os.replace(part, d / f"src{job['ext']}")
        if (job.get("lipsync") or {}).get("wanted") and not (job.get("lipsync") or {}).get("frames"):
            try:
                job["lipsync"]["frames"] = _video_frames(d / f"src{job['ext']}")      # old projects: exact frame count from now on
            except Exception:
                pass
        job.pop("reattach", None)
        an = job.setdefault("analysis", {})
        an["sep_done"] = []
        an["bg_failed"] = []
        an["sep_logged"] = True
        job["restoring"] = True
        job["status"] = "analyzing"
        job["stage"] = "queued"
        job["percent"] = 0
        job["message"] = "Waiting for your turn..."
    _save(job)
    _ev(job, "project_reattach", "ok", "same file confirmed; preparing the audio again (no credits)")
    start_worker(job["id"])
    return True, None


def _finish_restored_media(job, wd, vocals_all):
    """The restore run reached the end of the separation step: rebuild the
    files the dubbing needs and hand the project back for editing."""
    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(vocals_all), "-ac", "1", "-ar", str(SAMPLE_RATE),
                             "-acodec", "pcm_s16le", str(wd / "vocals_mono.wav")])
    for sub in ("pieces", "vocals", "bg", "asr", "sep"):
        shutil.rmtree(wd / sub, ignore_errors=True)
    for f in ("vocals.wav", "vocals_normalized.wav"):
        try:
            (wd / f).unlink()
        except Exception:
            pass
    job["restoring"] = False
    if job.get("restore_for_edits"):
        parent_ = load_job(job["restore_for_edits"])
        if parent_ and parent_.get("uid") == job.get("uid"):
            parent_["edit_restore_id"] = job["id"]
            _save(parent_)
    job["media_present"] = True
    job.pop("parked_at", None)
    job["status"] = "editing"
    _mark(job, "review", 100, "Ready for you to review.")
    _save(job)
    _ev(job, "project_restored", "ok", "audio prepared again; text unchanged")


# ------------------------------------------------------- piece planning

def parse_silences(stderr_text):
    gaps, pending = [], None
    for line in (stderr_text or "").splitlines():
        if "silence_start:" in line:
            try:
                pending = float(line.split("silence_start:")[1].strip())
            except Exception:
                pending = None
        elif "silence_end:" in line and pending is not None:
            try:
                end = float(line.split("silence_end:")[1].split("|")[0].strip())
                gaps.append((pending, end))
            except Exception:
                pass
            pending = None
    return gaps


def detect_silences(audio_path, noise_db="-35dB", min_sec=0.3):
    cmd = ["ffmpeg", "-nostats", "-i", str(audio_path),
           "-af", f"silencedetect=noise={noise_db}:d={min_sec}", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except Exception:
        return []
    return parse_silences(p.stderr)


def _to_sample(t):
    return round(float(t) * SAMPLE_RATE) / SAMPLE_RATE


def plan_pieces(duration, silences, target=PIECE_TARGET, pmin=PIECE_MIN, pmax=PIECE_MAX):
    """Split [0, duration] into contiguous pieces, cutting in the middle of a
    silence whenever one exists in the allowed window, so no word is cut in
    half. Boundaries are snapped to whole samples so pieces re-join exactly.
    Returns [(start, end), ...] covering the file with no gaps or overlaps."""
    mids = [((a + b) / 2.0, b - a) for (a, b) in silences if b > a]
    bounds = [0.0]
    cur = 0.0
    while duration - cur > pmax:
        lo, hi = cur + pmin, cur + pmax
        cands = [(m, l) for (m, l) in mids if lo <= m <= hi]
        if cands:
            # Prefer a cut close to the target length, rewarding longer silences.
            best = min(cands, key=lambda c: abs((c[0] - cur) - target) - min(c[1], 2.0) * 3.0)
            cut = best[0]
        else:
            cut = cur + target
        cut = _to_sample(cut)
        bounds.append(cut)
        cur = cut
    bounds.append(math.ceil(duration * SAMPLE_RATE) / SAMPLE_RATE if duration > cur else cur)
    pieces = []
    for i in range(len(bounds) - 1):
        if bounds[i + 1] - bounds[i] > 0.05:
            pieces.append((bounds[i], bounds[i + 1]))
    return pieces


# --------------------------------------------------------- worker control

def start_worker(job_id):
    with _LOCK:
        if job_id in _RUNNING:
            return False
        _RUNNING.add(job_id)
    threading.Thread(target=_worker_main, args=(job_id,), daemon=True).start()
    return True


def _worker_main(job_id):
    try:
        job = load_job(job_id)
        if not job:
            return
        _worker_slots.acquire()
        _slot_state.held = True
        try:
            job = load_job(job_id)
            if job["status"] in ("accepted", "analyzing"):
                _run_analysis(job)
            elif job["status"] in ("confirmed", "dubbing"):
                if job.get("edit_of"):
                    import longdub_edits
                    runner = longdub_edits.run
                else:
                    runner = globals().get("_run_dubbing")
                if runner:
                    runner(job)
        finally:
            if getattr(_slot_state, "held", False):
                _slot_state.held = False
                _worker_slots.release()
    finally:
        with _LOCK:
            _RUNNING.discard(job_id)


def resume_all():
    """Called once at server start: relaunch every job that was mid-run when
    the process last stopped. Jobs resume from their last checkpoint."""
    n = 0
    if not LONG_DIR.exists():
        return 0
    for d in LONG_DIR.iterdir():
        if not d.is_dir():
            continue
        job = load_job(d.name)
        if job and job.get("status") in ("accepted", "analyzing", "confirmed", "dubbing"):
            if start_worker(job["id"]):
                _ev(job, "resumed_after_restart", "info", f"status={job.get('status')}")
                n += 1
    return n


def _fail(job, message, refund_kind=None):
    """Mark the job failed, refund the charge for the stage that failed, tell
    the user by email.

    `message` may carry the raw text of a service error (a line that could not be generated, a refused request). The customer sees and is
    emailed only the customer version of it (no service names, codes or diagnostics); the admin event keeps the original."""
    uid = job["uid"]
    refunded = 0
    pending = 0
    original_message = message
    try:
        from user_errors import customer_message as _customer_message
        message = _customer_message(message)
    except Exception:
        pass
    with _lock_for(job["id"]):
        # The failure is written down BEFORE any money moves: if it cannot be saved nothing is refunded and the
        # job is not left half-failed, and a job that is saved as failed is never resumed after a restart.
        job["status"] = "failed"
        job["error"] = message
        job["message"] = message
        _save(job)
        if refund_kind and _remaining(job, refund_kind):
            back = _remaining(job, refund_kind)
            if _refund(job, uid, back, refund_kind, "fail:" + refund_kind):
                refunded += back
            else:
                pending += back
            if refund_kind == "dub":
                for slot in _music_slots(job):
                    back = _remaining(job, slot)
                    if _refund(job, uid, back, slot, "fail"):
                        refunded += back
                    else:
                        pending += back
                legacy_music = max(0, int(job["paid"].get("music_fill", 0)) - sum(_remaining(job, s) for s in _music_slots(job)))
                if legacy_music:
                    if _refund(job, uid, legacy_music, "music_fill", "fail:music_fill"):
                        refunded += legacy_music
                    else:
                        pending += legacy_music
    _save(job)
    _ev(job, "job_failed", "failed", f"{original_message} | refunded={refunded} pending={pending} kind={refund_kind}", refunded or None)
    _delete_pending_voices(job)
    # Only when every refund was confirmed: a payment whose refund is still pending stays on the failed job, so a new
    # dub can never be mixed up with it.
    kept = _back_to_review(job, message) if (refund_kind == "dub" and not pending) else False
    try:
        extra = f" We refunded {refunded} credits." if refunded else ""
        if pending:
            extra += f" {pending} credits are being returned to you; they will appear in your credit history shortly."
        if kept:
            after = ("Your project and all your lines are kept as they were. Open it on https://lisanai.org/dub-long, "
                     "check the lines if you like, and start the dubbing again.")
        else:
            after = "You can start again from https://lisanai.org/dub-long"
        Hooks.send_email(uid, "Your Lisan AI long video could not be finished",
                         f"Hi,\n\nSorry, your long video \"{job['filename']}\" could not be finished: {message.rstrip('. ')}.{extra}\n\n"
                         f"{after}\n\n-- Lisan AI")
    except Exception:
        pass


def _back_to_review(job, message):
    """1.128.0: a dub that stops is not the end of the project. Every dub failure says "please try again", but a failed
    project offered only "Start a new project" and was deleted a day later, with all the lines the customer had reviewed.
    Now the project goes back to the review (status "editing") with its lines, speakers and file; the dubbing part was
    already given back above, so pressing the dub button again pays it again (a new payment record, see _charge).
    The dubbing's own state (made lines, voices, acting) is cleared so the next run starts clean. True when it went back."""
    try:
        if not read_segments(job):
            return False
        with _lock_for(job["id"]):
            if job.get("status") != "failed":
                return False
            old = job.pop("dub", None) or {}
            job["dub_attempts"] = int(job.get("dub_attempts") or 0) + 1
            job["dub_failed"] = {"message": message, "at": _now(), "lines_done": len(old.get("lines") or {})}
            for k in ("dub_plan", "music_budget", "music_expected_repairs"):
                job.pop(k, None)
            shutil.rmtree(_wd(job) / "dub", ignore_errors=True)     # the stopped run's takes and mix: the next run makes its own
            job["status"] = "editing"
            job["stage"] = "review"
            job["percent"] = 100
            job["error"] = ""
            job["message"] = "The dubbing stopped. Your lines are kept: start the dubbing again."
        _save(job)
        _ev(job, "back_to_review", "ok", f"dubbing stopped ({message}); the project is back in the review with its lines")
        return True
    except Exception as ex:
        print(f"[longdub] {job.get('id')}: could not return to the review: {ex}")
        return False


# ------------------------------------------------------------ slot control

def _queue():
    import whisper_service
    return whisper_service._transcribe_queue


class _Slot:
    """Holds the shared one-at-a-time processing slot and lets a long job
    politely step aside between pieces when somebody else is waiting."""

    def __init__(self, job):
        self.job = job
        self.held = False

    def _on_update(self, ahead):
        if ahead <= 0:
            msg = "Waiting for your turn..."
        elif ahead == 1:
            msg = "Waiting in line - 1 video ahead of yours..."
        else:
            msg = f"Waiting in line - {ahead} videos ahead of yours..."
        self.job["message"] = msg

    def take(self):
        if not self.held:
            _queue().acquire("long_" + self.job["id"], on_update=self._on_update)
            self.held = True

    def drop(self):
        if self.held:
            self.held = False
            _queue().release()

    def yield_if_needed(self, release_model=False):
        """Between pieces: if another job is waiting, let it go first."""
        q = _queue()
        if self.held and q.has_waiters():
            if release_model:
                import whisper_service
                whisper_service._release_model()
            self.drop()
            self.take()


# --------------------------------------------------------------- analysis

def _wd(job):
    return job_dir(job["id"])


def _mark(job, stage, percent, message):
    job["stage"] = stage
    job["percent"] = int(percent)
    job["message"] = message
    try:
        import resource_meter
        resource_meter.set_stage(job.get("id"), stage)       # the cost meter splits each job by step
    except Exception:
        pass
    try:
        import app_state
        app_state.last_job_activity = time.time()
    except Exception:
        pass


def _concat_wavs(files, out_path):
    """Sample-exact join of same-format PCM wavs."""
    ffmpeg_utils.concat_audio_files(list(files), out_path)


def _silent_wav(path, peak=4):
    """1.128.1: True when this 16-bit WAV holds nothing but digital silence (every sample within +-peak of 32767, about
    -78 dB). Never raises (False when it cannot be read)."""
    try:
        import wave
        import numpy as np
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return False
            while True:
                buf = w.readframes(SAMPLE_RATE * 5)
                if not buf:
                    return True
                if int(np.abs(np.frombuffer(buf, dtype="<i2").astype(np.int32)).max()) > peak:
                    return False
    except Exception:
        return False


def _silence_wav(seconds, out_path):
    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-f", "lavfi", "-t", f"{seconds:.6f}",
                             "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo",
                             "-acodec", "pcm_s16le", str(out_path)])


EARLY_WORD_GAP = 3.0      # a first word this long before the rest of its sentence was placed too early by the recogniser


def fix_early_words(segments):
    """The speech recognition sometimes places the first word of a sentence right after the speech before it, seconds early
    ("We" at 6:30.5, "can't give in to their demands" at 6:35.2; real run, 28 Oct). That word then makes its line start too
    early and covers the pause, so a sentence heard in that pause ("Oh, Christ.") has no room. Such a word -- not ending a
    sentence or a phrase, starting a sentence, more than EARLY_WORD_GAP seconds before the next word, which goes on in small
    letters -- is moved to just before the next word, into that word's segment. Returns the number of words moved."""
    flat = []
    for si, s in enumerate(segments):
        for wi, w in enumerate(getattr(s, "words", None) or []):
            if getattr(w, "start", None) is not None and getattr(w, "end", None) is not None:
                flat.append((si, wi, w))
    moved = 0
    touched = set()
    for k in range(len(flat) - 1):
        si, wi, w = flat[k]
        sj, wj, nx = flat[k + 1]
        word, nxt = str(w.word or "").strip(), str(nx.word or "").strip()
        if not word or not nxt or float(nx.start) - float(w.end) <= EARLY_WORD_GAP or re.search(r"[.,;:!?\u2026-]$", word):
            continue
        if not nxt[:1].islower():
            continue
        if k > 0:
            pw = flat[k - 1][2]
            begins = bool(re.search(r"[.!?\u2026]$", str(pw.word or "").strip())) or float(w.start) - float(pw.end) > 0.6
            if not begins:
                continue
        d = min(0.5, max(0.1, float(w.end) - float(w.start)))
        w.start, w.end = round(float(nx.start) - d - 0.05, 3), round(float(nx.start) - 0.05, 3)
        touched.update((si, sj))
        if sj != si:                       # the word goes into the next word's segment
            segments[si].words.remove(w)
            segments[sj].words.insert(0, w)
        moved += 1
    for si in touched:
        s = segments[si]
        ws = [w for w in (getattr(s, "words", None) or []) if getattr(w, "start", None) is not None]
        if ws:
            s.start = min(float(w.start) for w in ws)
            s.end = max(float(w.end) for w in ws)
        s.text = " " + " ".join(str(w.word or "").strip() for w in (getattr(s, "words", None) or [])).strip()
    segments[:] = [s for s in segments if (getattr(s, "words", None) or str(getattr(s, "text", "") or "").strip())]
    return moved


def _shift_segments(raw, offset):
    out = []
    for s in raw:
        words = [SimpleNamespace(word=w["word"], start=w["start"] + offset, end=w["end"] + offset)
                 for w in (s.get("words") or [])]
        out.append(SimpleNamespace(start=s["start"] + offset, end=s["end"] + offset,
                                   text=s["text"], words=words))
    return out


_SENT_END = re.compile(r'[.!?\u061F\u2026]["\')\]\u201D]*$')
_NOT_SENT_END = {"mr.", "mrs.", "ms.", "dr.", "prof.", "st.", "jr.", "sr.", "vs.", "etc.", "e.g.", "i.e.", "no.", "inc.",
                 "ltd.", "co.", "mt.", "gen.", "col.", "lt.", "capt.", "sgt.", "a.m.", "p.m."}


def split_rows_by_sentence(rows, source_language="en"):
    """One row per sentence. The speech recogniser hands over stretches that can
    hold two or three sentences by the same speaker; each sentence is dubbed
    (and edited) better as its own line. Uses the word times, so every new line
    starts where its first word starts and ends where its last word ends."""
    out = []
    for r in rows:
        words = r.get("words") or []
        if len(words) < 2:
            out.append(r)
            continue
        pieces, cur = [], []
        for k, w in enumerate(words):
            cur.append(w)
            tok = str(w.get("word") or "").strip()
            if k < len(words) - 1 and ((_SENT_END.search(tok) and tok.lower() not in _NOT_SENT_END) if languages.get(source_language).code == "en" else lang_text.ends_sentence(" ".join(str(x.get("word") or "").strip() for x in cur), source_language, profile="tidy")):
                pieces.append(cur)
                cur = []
        if cur:
            pieces.append(cur)
        if len(pieces) <= 1:
            out.append(r)
            continue
        for pw in pieces:
            text = " ".join(str(w.get("word") or "").strip() for w in pw).strip()
            if not text:
                continue
            nr = dict(r)
            nr.update({"words": pw, "text": text, "start": round(float(pw[0]["start"]), 2), "end": round(float(pw[-1]["end"]), 2)})
            out.append(nr)
    return out


PAUSE_MIN_SEC = 0.6          # a real pause between two phrases (same threshold as the short flow)
PAUSE_HALF_MIN_SEC = 0.4     # a cut never leaves a piece shorter than this


def _pause_boundary(words, g0, g1):
    """Index of the last word that belongs BEFORE the silence (g0, g1), or -1.
    A word whose middle lies inside the silence is never trusted as being on
    either side of it (the recogniser's word times drift around a pause)."""
    idx = -1
    for m in range(len(words) - 1):
        mid = (float(words[m]["start"]) + float(words[m]["end"])) / 2.0
        if mid < g0:
            idx = m
        elif mid <= g1:
            continue
        else:
            break
    return idx


def _piece(row, words):
    text = " ".join(str(w.get("word") or "").strip() for w in words).strip()
    nr = dict(row)
    nr.update({"words": words, "text": text, "start": round(float(words[0]["start"]), 2), "end": round(float(words[-1]["end"]), 2)})
    return nr


def split_rows_at_pauses(rows, silences, min_gap=PAUSE_MIN_SEC):
    """Cuts a line wherever there is a real pause inside it. Two people trading
    lines (or one person taking a beat between two phrases) come out of the
    speech recogniser as one long stretch; each phrase is dubbed, timed and
    assigned better as its own line. The pause is taken from the real silence in
    the audio (silences = [(start, end)]); only when a line holds no measured
    silence does a wide gap between two words count. Returns (rows, n_cuts)."""
    cuts = [0]

    def cut(row, was_split):
        words = row.get("words") or []
        if len(words) < 2:
            return [row]
        inside = [(a, b) for (a, b) in silences
                  if a > float(row["start"]) + 0.15 and b < float(row["end"]) - 0.05 and (b - a) >= min_gap]
        best = None
        for a, b in sorted(inside, key=lambda g: g[1] - g[0], reverse=True):
            i = _pause_boundary(words, a, b)
            if 0 <= i < len(words) - 1:
                best = i
                break
        if best is None and not was_split:
            widest = 0.0
            for k in range(len(words) - 1):
                gap = float(words[k + 1]["start"]) - float(words[k]["end"])
                if gap >= min_gap and gap > widest:
                    widest, best = gap, k
        if best is None:
            return [row]
        first, second = words[:best + 1], words[best + 1:]
        if (float(first[-1]["end"]) - float(first[0]["start"]) < PAUSE_HALF_MIN_SEC
                or float(second[-1]["end"]) - float(second[0]["start"]) < PAUSE_HALF_MIN_SEC):
            return [row]
        cuts[0] += 1
        return cut(_piece(row, first), True) + cut(_piece(row, second), True)

    out = []
    for r in rows:
        out.extend(cut(r, False))
    return out, cuts[0]


SPEAKER_REVIEW_FIELDS = ("speaker_confidence", "speaker_reasons", "speaker_time_coverage")
# A line is marked "check speaker" only when it is shorter than this (seconds). Measured on one labelled clip (30 lines, 3 people):
# every wrong speaker was a reply under 0.9 s; every line over that was right. Voice matching, a second detector and forcing the
# speaker count all failed on those fragments, so the honest signal is their length. Not shown at all when only one speaker exists.
SPEAKER_CHECK_SHORT_SECONDS = 1.0

# The speaker vote (speaker_vote.py / speaker_vote_live.py): two extra listening checks decide who says each line, together with the
# app's own detector. It costs us real money per video, so it is a separate line in the estimate (flat + per minute). Since 1.82.94 the
# two checks ask Gemini 4 Argon, thinking hard (since 1.83.3); priced at its price from 1 Dec 2026 ($4 / $20 per 1M tokens): measured
# about $0.57 for 8.1 minutes (27k tokens in, 23k out with the thinking), so 4 + 6.5 per minute (8.1 min: 57 credits).
# The values come from main._ld_pricing; these are only the fallbacks.
# Since 1.84.2 both checks think hard, which costs more and varies with how much is said: Air Force One (7.4 min, 120-134 lines)
# measured $0.46 and $0.85 at today's price, i.e. $0.92-$1.70 at the December price. So the charge is a reserve of 4 + 20 per
# minute, and after the check what it really used (its tokens at the December price, 1 credit per cent) is kept and the rest is
# given back (_speaker_check_settle).
# Since 1.96.2 the reserve is 4 + 8 per minute: with the reading check on Flash and brief thinking (1.96.0) the Prophet Ahmed
# chapter 1 (13.3 min) used 64 of the 270 credits reserved; 8 per minute (111 credits there) still leaves room for a second try.
SPEAKER_CHECK_FLAT = 4
# 1.128.0: 6 per minute. Measured use is about 5 per minute (Prophet Ahmed chapter 1: 64 credits for 13.3 min); 8 tied up money
# that was given back anyway. What is not used is still given back (_speaker_check_settle).
SPEAKER_CHECK_PER_MIN = 6.0
# The second listen (speech_second.py): Argon listens to the whole voice track once more. Priced at the December price too:
# measured about $0.155 for 8.1 minutes (16k tokens in, 4.6k out), so 2 + 2 per minute (8.1 min: 19 credits). Returned if it cannot run.
SPEECH_CHECK_FLAT = 2
SPEECH_CHECK_PER_MIN = 2.0
VOTE_FIELDS = ("speaker_vote",)


# Shot cuts only bound a line's fitting room when this is on (env IMAGE_CUT_ROOM=1). Off by default: it changes how
# long a line may play, so it is switched on only after it has been listened to on real videos.
PICTURE_CUT_ROOM = os.environ.get("IMAGE_CUT_ROOM", "0").strip().lower() in ("1", "true", "yes", "on")

PICTURE_ROW_FIELDS = ("picture_gender_check", "picture_off_mic", "picture_split_suggestions")


def _clear_picture_advice(row):
    """The words, the speaker or the time of this line changed: what the picture said about it no longer describes it.
    Only the picture's own marks go (the line is remembered as stale so old screen text is not applied to it);
    the audio-based "check speaker" review is left exactly as it was."""
    if row.pop("picture_evidence", False):
        row["picture_stale"] = True
    for k in PICTURE_ROW_FIELDS:
        row.pop(k, None)


def _refresh_picture_speakers(job, rows):
    """A speaker keeps its appearance advice only while some line of that speaker still carries it. After the person
    changed lines, a mark about a voice that no longer has such lines would only mislead. Saves only when it changed
    something; never raises; never touches a voice, a gender, a text or a time."""
    try:
        if job.get("picture_option") is not True:
            return False
        flagged = {r.get("speaker") for r in rows if r.get("picture_gender_check")}
        seen = {r.get("speaker") for r in rows if r.get("picture_evidence")}
        changed = False
        for s in job.get("speaker_list") or []:
            if s.get("picture_gender_check") and s.get("name") not in flagged:
                s.pop("picture_gender_check", None)
                changed = True
            if s.get("picture_advice") and s.get("name") not in seen:
                s.pop("picture_advice", None)
                s.pop("picture_gender_hint", None)
                changed = True
        if changed:
            _save(job)
        return changed
    except Exception as ex:
        print(f"[longdub] picture speaker refresh skipped: {type(ex).__name__}")
        return False


def _clear_speaker_review(row):
    """The user changed this line's speaker or timing: the saved evidence no longer describes it, so it is dropped
    (a stale "check speaker" badge must never override the user's own correction)."""
    _clear_picture_advice(row)
    for k in SPEAKER_REVIEW_FIELDS + VOTE_FIELDS + line_tidy.CUT_FIELDS + ("gender_check",):      # (the "check where this line is cut" and "check gender" marks go with them)
        row.pop(k, None)


def _line_sense(job, rows, wd, vocals_all):
    """Does each line make sense for its speaker (line_sense.py, 8 Nov 2026)? Cuts a line that holds two people, removes words
    nobody says, and marks "check speaker" where the conversation suggests someone else. Only with two or more speakers.
    Never raises; on any problem the lines stay as they were."""
    try:
        if not line_sense.ENABLED or not GEMINI_API_KEY or len({r.get("speaker") for r in rows}) < 2:
            return rows
        import gemini_service
        import app_state
        t0 = time.time()
        audio_b64 = speaker_vote_live._audio_b64(vocals_all if vocals_all and Path(vocals_all).exists() else None, wd)
        usage = {}

        def call(key, payload, timeout):
            data, err = gemini_service.call_gemini(key, payload, timeout=timeout, models=speaker_vote_live.speaker_models())
            if isinstance(data, dict):
                u = data.get("usageMetadata") or {}
                usage.update(model=str(data.get("modelVersion") or "")[:40], tokens_in=int(u.get("promptTokenCount") or 0),
                             tokens_out=int(u.get("candidatesTokenCount") or 0), thinking=int(u.get("thoughtsTokenCount") or 0))
            return data, err
        problems = line_sense.ask(rows, audio_b64, GEMINI_API_KEY, call, record=lambda data: app_state.record_gemini(job["id"], data))
        if usage:      # paid from the speaker check's reserve since 1.96.3 (Ali, 8 Nov 2026), settled with it after the genders
            import resource_meter
            cheap = resource_meter.is_flash(usage.get("model"))
            t_in, t_out = int(usage.get("tokens_in") or 0), int(usage.get("tokens_out") or 0) + int(usage.get("thinking") or 0)
            _speaker_check_add_usage(job, {"calls": 1, "tokens_in": t_in, "tokens_out": int(usage.get("tokens_out") or 0),
                                           "tokens_thinking": int(usage.get("thinking") or 0),
                                           "cheap_in": t_in if cheap else 0, "cheap_out": t_out if cheap else 0})
        ids = {}
        for r in rows:
            if r.get("speaker") and r.get("speaker_id"):
                ids.setdefault(r["speaker"], r["speaker_id"])
        new_rows, summary = line_sense.apply(rows, problems, _split_plan, lambda rs: _new_segment_id(job, rs), ids, _clear_speaker_review)
        for r in new_rows or []:
            if r.get("sense_speaker") and not r.get("sense_speaker_id"):
                r["sense_speaker_id"] = ids.get(r["sense_speaker"])
        _ev(job, "line_sense", "ok" if new_rows is not None else "failed",
            f"{len(problems)} problem(s) found in {time.time() - t0:.0f}s" + (" (listening)" if audio_b64 else " (reading only)")
            + f"; split {len(summary['split'])}: {'; '.join(summary['split'][:10])}"
            + f" | words nobody says removed {len(summary['not_spoken'])}: {'; '.join(summary['not_spoken'][:10])}"
            + f" | marked 'check speaker' {len(summary['marked'])}: {'; '.join(summary['marked'][:10])}"
            + (f" | not done: {'; '.join(summary['refused'][:5])}" if summary["refused"] else "")
            + (f" | {usage.get('model')}, tokens in {usage.get('tokens_in')} / out {usage.get('tokens_out')} / thinking {usage.get('thinking')}" if usage else ""))
        return new_rows if new_rows is not None else rows
    except Exception as ex:
        print(f"[longdub] line sense check skipped: {type(ex).__name__}: {ex}")
        return rows


def _review_speakers(job, rows, turns, label_map, vote=None):
    """Marks lines whose speaker rests on weak evidence (a very short reply, speech overlapping, a word the detector did
    not place, ...) so the editor can say "check speaker", and compares the number of speakers found with the number the
    user stated. Only describes; it never changes a speaker, a price or a voice. Never raises."""
    try:
        import speaker_quality
        for r in rows:
            for k in SPEAKER_REVIEW_FIELDS:
                r.pop(k, None)             # (the vote evidence set just before this stays)
        voted = bool(vote and vote.get("status") == "ok")
        if not turns and not voted:
            return 0
        quality = speaker_quality.assess_rows(rows, turns, label_map) if turns else {}
        counts, reasons = {"low": 0, "medium": 0, "high": 0}, {}
        several = len({t.get("speaker") for t in turns}) > 1 and len({r.get("speaker") for r in rows}) > 1
        for r in rows:
            q = quality.get(r.get("segment_id"))
            if not q:
                if not (voted and speaker_vote_live.review_from_vote(r)):
                    continue
                q = {"speaker_confidence": "high", "speaker_reasons": [], "speaker_time_coverage": 0.0}      # no detector evidence: the vote's alone
            q = dict(q)
            try:
                short = several and 0 < float(r["end"]) - float(r["start"]) < SPEAKER_CHECK_SHORT_SECONDS
            except (KeyError, TypeError, ValueError):
                short = False
            if short:
                q["speaker_confidence"] = "low"
                if "short_reply" not in q["speaker_reasons"]:
                    q["speaker_reasons"] = list(q["speaker_reasons"]) + ["short_reply"]
            elif q["speaker_confidence"] == "low":
                q["speaker_confidence"] = "medium"      # timing quirks alone (a word between two detected turns...) are not shown
            if voted:
                v = speaker_vote_live.review_from_vote(r)      # lines the vote ruled on: its evidence replaces the detector's
                if v:
                    q.update(v)
                    sv = r.get("speaker_vote") if isinstance(r.get("speaker_vote"), dict) else {}
                    if short and (sv.get("source") in ("vote", "new") or (isinstance(sv.get("support"), int) and isinstance(sv.get("present"), int)
                                                                       and sv["support"] < sv["present"])):
                        # a very short line whose speaker the vote CHANGED (or the voters did not all back) stays "check speaker": a one-word reply is
                        # where the checks are most often wrong together (they lean on who should answer whom), so a majority does not clear it
                        q["speaker_confidence"] = "low"
                        q["speaker_reasons"] = list(dict.fromkeys(["short_reply"] + list(q.get("speaker_reasons") or [])))
            r.update(q)
            counts[q["speaker_confidence"]] = counts.get(q["speaker_confidence"], 0) + 1
            if q["speaker_confidence"] == "low":
                for why in q["speaker_reasons"]:
                    reasons[why] = reasons.get(why, 0) + 1
        review = speaker_quality.count_mismatch(turns, _stated_count(job) or None)
        used = len({r.get("speaker") for r in rows})
        if voted:       # after the vote the number to compare is the speakers that really have lines
            try:
                stated_n = _stated_count(job)
                review = {"stated": stated_n, "detected": used, "needs_review": stated_n != used} if stated_n >= 1 else None
            except (TypeError, ValueError):
                review = None
        detail = (f"{len(rows)} lines: {counts['low']} to check, {counts['medium']} medium, {counts['high']} sure; "
                  f"{len({t.get('speaker') for t in turns})} speakers detected, {used} with lines, "
                  f"{_stated_count(job) or 'no number'} stated by the user")
        if reasons:
            detail += "; why: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:6])
        job["speaker_count_review"] = review
        # The number of speakers the user gave is a fact, so there is no "we found N, you said M" warning and no "another speaker was
        # found" message; the figures stay in the log line below and in speaker_count_review.
        _ev(job, "speaker_check", "partial" if counts["low"] else "ok", detail)
        return counts["low"]
    except Exception as ex:
        print(f"[longdub] speaker check skipped: {ex}")
        return 0


def set_picture_option(job, uid, wanted):
    """Free quote change, before the paid analysis is accepted."""
    with _lock_for(job["id"]):
        if job.get("uid") != uid or job.get("status") != "estimated":
            return False, ("This option can only be changed before analysis starts.", 409)
        if not job.get("has_video") or "picture_option" not in job or not image_unit.enabled():
            return False, ("Picture analysis is unavailable for this project.", 409)
        job["picture_option"] = wanted is True
        lip = job.get("lipsync") or {}
        job["estimate"] = compute_estimate(job["duration"], _job_pricing(job), job.get("stated_speakers", 2),
                                           bool(lip.get("wanted")), lip.get("resolution"), has_video=True, picture=wanted is True)
        _save(job)
    return True, None


def _picture_refund(job, fraction=None):
    """Freeze one proportional target and use the existing durable refund key.

    Proposed whole-credit policy: ceil in the customer's favour, at most paid.
    The target never grows on a replay; new work needs a new accepted quote.
    """
    try:
        paid = int(job.get("picture_paid") or 0)
        if paid <= 0:
            return 0
        if "picture_refund_target" not in job:
            f = image_unit._number(fraction, 0.)
            target = min(paid, max(0, int(math.ceil(paid * min(1., max(0., f))))))
            if target <= 0:
                return 0
            job["picture_refund_target"] = target
            _save(job)  # the target precedes the external money operation
        target = int(job["picture_refund_target"])
        if target <= 0 or job.get("picture_refund_done"):
            return 0
        if _refund(job, job["uid"], target, "analysis", "picture_unused"):
            job["picture_refund_done"] = True
            job.pop("picture_refund_pending", None)
            _save(job)
            _ev(job, "picture_refunded", "ok", f"{target} credits returned", target)
            return target
        job["picture_refund_pending"] = target
        _save(job)
    except Exception as ex:
        print(f"[longdub] picture refund will retry: {type(ex).__name__}")
    return 0


def _run_picture(job, rows, wd):
    if job.get("picture_option") is not True:
        return None
    if not image_unit.enabled() or not job.get("has_video"):
        _picture_refund(job, 1.)
        return None
    _mark(job, "speakers", 87, "Looking at the picture...")
    result = image_unit.analyse(job["id"], rows, wd / f"src{job['ext']}", wd, GEMINI_API_KEY,
                                duration=job.get("duration"), source_language=job.get("source_language", "en"),
                                people=job.get("speaker_vote_people") or _stated_people(job))
    job.setdefault("analysis", {})["picture_unit"] = result
    _save(job)
    _u = result.get("usage") or {}
    _ev(job, "picture_unit", "ok" if result["status"] == "ok" else "partial",
        f"{result['summary']} {int(_u.get('calls') or 0)} requests, tokens in {int(_u.get('tokens_in') or 0)} / out {int(_u.get('tokens_out') or 0)} / thinking {int(_u.get('tokens_thinking') or 0)}, "
        f"cost ${float(result.get('usd') or 0):.4f}{' (saved answers reused, nothing new bought)' if result.get('reused') else ''}{' (cost not fully known)' if result.get('cost_unknown') else ''}")
    _ev(job, "picture_cuts", "info", f"{len(result['cuts'])} shot cuts; suggestions only")
    items = [item for chunk in result.get("chunks", []) for item in (chunk.get("answer") or {}).get("screen_text", [])]
    _ev(job, "picture_text", "info", f"{len(image_unit.screen_text_context(items, rows))} possible names or terms")
    _picture_refund(job, result.get("refund_fraction", 1.))
    return result


FACE_WAIT_SEC = 900      # the longest the analysis waits for the face scan before it goes on without it


def _clock(t):
    try:
        t = float(t)
        return f"{int(t // 60)}:{t % 60:04.1f}"
    except (TypeError, ValueError):
        return "?"


def _face_start(job, src, wd):
    """Starts the face scan in the background (once; a finished scan is reused after a restart). Never raises."""
    try:
        if face_unit.start(src, wd, duration=job.get("duration")):
            job.setdefault("analysis", {})["face_unit"] = {"status": "running"}
        else:
            ok, why = face_unit.available()
            job.setdefault("analysis", {})["face_unit"] = {"status": "off", "why": why or "no video"}
    except Exception as ex:
        print(f"[longdub] face scan not started: {type(ex).__name__}: {ex}")


def _face_frames(job, wd):
    """The finished face scan, or None (and the reason is logged once)."""
    an = job.setdefault("analysis", {})
    if not job.get("has_video"):
        return None
    ok, why = face_unit.available()
    if not ok:
        if an.get("face_unit", {}).get("logged") is not True:
            an["face_unit"] = {"status": "off", "why": why, "logged": True}
            _ev(job, "face_check", "info", f"face check not run: {why}")
        return None
    if not (Path(wd) / face_unit.DONE_FILE).exists():
        face_unit.start(Path(wd) / f"src{job['ext']}", wd, duration=job.get("duration"))      # (a restart: the scan runs again)
        _mark(job, "speakers", 89, "Looking at who speaks on screen...")
    frames = face_unit.wait(wd, FACE_WAIT_SEC)
    if frames is None and an.get("face_unit", {}).get("logged") is not True:
        err = ""
        try:
            err = (Path(wd) / "face_scan.error").read_text(encoding="utf-8")
        except Exception:
            pass
        an["face_unit"] = {"status": "failed", "why": err or "not finished in time", "logged": True}
        _ev(job, "face_check", "partial", f"face check not used: {err or 'the scan did not finish in time'}")
    return frames


def _face_check(job, rows, wd):
    """After the vote: lines that the same face speaks, alone on screen in one shot, go to one speaker (never emptying a speaker), and
    lines that two different faces on screen together speak as one speaker are marked 'check speaker'. Logged in detail."""
    frames = _face_frames(job, wd)
    if not frames:
        return None
    judged = face_unit.judge(frames, rows)
    by_id = {r["segment_id"]: r for r in rows}
    moves = face_unit.same_face_moves(judged, rows)
    for sid, old, new in moves:
        r = by_id[sid]
        r["speaker"] = new
        v = r.get("speaker_vote") if isinstance(r.get("speaker_vote"), dict) else {}
        r["speaker_vote"] = dict(v, source="face", badge=bool(v.get("badge")), reasons=list(v.get("reasons") or []))
    flags = face_unit.two_faces(judged, rows, frames)
    for sid in flags:
        r = by_id[sid]
        v = r.get("speaker_vote") if isinstance(r.get("speaker_vote"), dict) else {"source": "face", "support": 0, "present": 0}
        r["speaker_vote"] = dict(v, badge=True, reasons=list(dict.fromkeys(list(v.get("reasons") or []) + ["two_faces"])))
    kinds = {}
    for j in judged.values():
        kinds[j["kind"]] = kinds.get(j["kind"], 0) + 1
    summary = {"status": "ok", "frames": len(frames), "speaking": kinds.get("speaker", 0), "unclear": kinds.get("unclear", 0),
               "nobody": kinds.get("nobody", 0), "moved": len(moves), "two_faces": len(flags)}
    job.setdefault("analysis", {})["face_unit"] = summary
    _save(job)
    try:
        scan = json.loads((Path(wd) / face_unit.DONE_FILE).read_text(encoding="utf-8"))
    except Exception:
        scan = {}
    moved = "; ".join(f"{sid} {_clock(by_id[sid].get('start'))} {old} -> {new}" for sid, old, new in moves[:12])
    two = {}
    for sid, sp in flags.items():
        two.setdefault(sp, []).append(f"{sid} {_clock(by_id[sid].get('start'))}")
    _ev(job, "face_check", "ok",
        f"{len(frames)} frames looked at ({scan.get('frames_with_faces', '?')} with faces, scan {scan.get('seconds', '?')} s, our own server); "
        f"{len(rows)} lines: a face clearly speaks {summary['speaking']}, two mouths move {summary['unclear']}, nobody visible speaks {summary['nobody']}; "
        f"{len(moves)} line(s) given to the speaker their face speaks as{(': ' + moved) if moved else ''}; "
        f"{len(flags)} line(s) marked 'check speaker' because two different faces speak as one speaker"
        + ("".join(f"; {sp}: " + ", ".join(v[:8]) for sp, v in two.items()) if two else ""))
    return summary


def _face_genders(job, rows, wd):
    """The gender of the face that clearly speaks a speaker's lines (Gemini looks at small crops of that face only). Same rules as the
    picture: the person's own choice, the words and every sure result stay; a strong face result (alone on screen in at least two lines)
    sets a guessed gender; a weaker one fills an empty gender (marked not sure) or confirms the same one; a different answer only flags."""
    if not face_unit.GENDER or not GEMINI_API_KEY:
        return None
    frames = face_unit.load(wd)
    if not frames:
        return None
    judged = face_unit.judge(frames, rows)
    crops = face_unit.pick_crops(judged, rows)
    if not crops:
        return None
    tmp = Path(wd) / "face_crops"
    tmp.mkdir(exist_ok=True)
    try:
        src = Path(wd) / f"src{job['ext']}"
        ready = []
        for c in crops:
            out = tmp / f"{c['id']}.jpg"
            if face_unit.crop(src, c["frame"], c["box"], out):
                ready.append(dict(c, path=str(out)))
        points = {}
        answers, usage = face_unit.ask_genders(job["id"], ready, GEMINI_API_KEY, details=points)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)      # the face pictures are never kept
    found = face_unit.speaker_genders(ready, answers)
    by_id = {r["segment_id"]: r for r in rows}
    told = []
    for sp in job.get("speaker_list") or []:
        res = found.get(sp.get("name"))
        if not res or sp.get("gender_source") == "chosen":
            continue
        g, strong = res["gender"], res["strong"]
        current = sp.get("gender") if sp.get("gender") in ("male", "female") else ""
        # Sure results that a face does not overrule: the words, and a sure listening or picture result. A pitch alone is not among them: an
        # old man's rough voice measured 190-246 Hz line by line (a woman's range) while his face, clearly speaking, was a man's.
        # Ali's rule: guaranteed evidence overrules everything. A face clearly seen speaking in two lines or more (strong) is guaranteed: it
        # overrules every voice result -- pitch, the listener, hearing in the scene -- because noise, shouting or a radio can fool them all.
        # Only the person's own choice (skipped above) and the words (also guaranteed: the person looks) are not overruled.
        sure_now = bool(current) and (sp.get("gender_source") == "text" or (not strong and not sp.get("gender_uncertain") and sp.get("gender_source") != "pitch"))
        if not sure_now and not strong:
            # two looks that agree beat an unsure voice guess (real run, 28 Oct: the hijacker's face, seen twice, said a man; the pitch, unsure,
            # said a woman): the face seen speaking in two lines. (Since 1.86.1 the picture check gives no gender, so it is no second look.)
            strong = int(res.get("seen") or 0) >= 2
        where = ", ".join(f"{s} {_clock(by_id[s].get('start'))}" for s in res["ids"] if s in by_id)
        if current and current != g and (sure_now or not strong):
            sp["picture_gender_check"] = {"reason": "gender_looks_different", "visual_advice": g, "pitch_advice": current, "manual_choice_unchanged": False}
            sp["gender_uncertain"] = True      # two opinions: the person looks (nothing is changed)
            told.append(f"{sp.get('name')}: the speaking face looks {g}, the {sp.get('gender_source') or 'earlier'} result says {current}; flagged, not changed ({where})")
            continue
        if current == g or strong or not current:
            before = f"{current or '?'} from {sp.get('gender_source') or 'none'}{', unsure' if sp.get('gender_uncertain') else ''}"
            sp["gender"], sp["gender_source"] = g, "seen"
            sp["gender_uncertain"] = not (strong or current == g)      # a single weak sighting with nothing to compare stays 'not sure'
            told.append(f"{sp.get('name')}: {g} (was {before}){'' if not sp['gender_uncertain'] else ', still marked not sure'}; {res['seen']} face(s) seen speaking: {where}")
    _save(job)
    u = usage or {}
    # each face's points (face_features: one point per visible male or female feature), so the decision can be checked
    seg_of = {c["id"]: c.get("segment_id") for c in ready}
    counted = "; ".join(f"{cid} ({seg_of.get(cid)} {_clock(by_id[seg_of[cid]].get('start')) if seg_of.get(cid) in by_id else '?'}) "
                        f"{s.get('gender')} M{s.get('M')} F{s.get('F')}" for cid, s in sorted(points.items()))
    _ev(job, "face_gender", "ok", f"{len(ready)} face crops looked at by Gemini ({len(answers)} decided by the points of visible features), tokens in "
        f"{int(u.get('promptTokenCount') or 0)} / out {int(u.get('candidatesTokenCount') or 0) + int(u.get('thoughtsTokenCount') or 0)}; "
        + ("; ".join(told) if told else "no gender changed") + (f"; points per face: {counted}" if counted else ""))
    return found


def _picture_context(job, rows):
    if not image_unit.enabled() or not job.get("has_video") or job.get("picture_option") is not True:
        return ""
    result = (job.get("analysis") or {}).get("picture_unit") or {}
    items = [item for chunk in result.get("chunks", []) for item in (chunk.get("answer") or {}).get("screen_text", [])]
    return image_unit.glossary_block(image_unit.screen_text_context(items, [r for r in rows if not r.get("picture_stale")])) if any(not r.get("picture_stale") for r in rows) else ""


def _picture_advice(job, rows, result):
    if not isinstance(result, dict) or result.get("status") not in ("ok", "partial"):
        return
    final = {r["segment_id"]: r["speaker"] for r in rows if not r.get("picture_stale")}
    attributes = image_unit.person_attributes(result, final)
    speakers = job.get("speaker_list") or []
    suspicious = {}
    if image_unit.GENDER_DECIDE and image_unit.GENDER_MODE != "off":      # off since 1.86.1: the picture check no longer judges gender
        # What the picture shows without any doubt is set now, before the translation (Arabic marks gender). The person's own choice is never touched,
        # a gender the WORDS proved or a sure listening result is not overruled by a face, and a picture that is only weak (see image_unit.sighting_genders)
        # never overrules any voice opinion: those cases are flagged for the person instead.
        sure = image_unit.sighting_genders(attributes)
        _clock = {r.get("segment_id"): f"{int(float(r.get('start') or 0) // 60)}:{float(r.get('start') or 0) % 60:04.1f}" for r in rows if isinstance(r, dict)}
        def _where(name):      # the lines (with their time) the decision rests on, so the exact moments can be looked at
            ids = (attributes.get(name) or {}).get("gender_ids") or []
            return ", ".join(f"{i} {_clock.get(i, '?')}" for i in ids[:6]) + (" ..." if len(ids) > 6 else "")
        for s in speakers:
            g, strong = sure.get(s.get("name"), (None, False))
            if not g or s.get("gender_source") == "chosen":
                continue
            current = s.get("gender") if s.get("gender") in ("male", "female") else ""
            # The video picture never sets a gender on its own (1.85.2). It watches a small, silent copy of the whole video and once called the
            # F-15 pilot a woman five times "alone in the frame, high confidence" while his face was hidden by a helmet and an oxygen mask
            # (one of the five frames showed nobody at all). Its answer is kept as a hint: the face check (a face really found and cut out,
            # then judged by the points of its visible features) uses it as a second look that agrees; a different answer only flags.
            s["picture_gender_hint"] = {"gender": g, "strong": bool(strong), "lines": attributes[s["name"]].get("gender_lines"),
                                        "alone": attributes[s["name"]].get("gender_alone_lines")}
            if current and current != g:
                suspicious[s["name"]] = {"reason": "gender_looks_different", "visual_advice": g, "pitch_advice": current, "manual_choice_unchanged": False}
                _ev(job, "picture_gender_flag", "info", f"{s.get('name')}: the picture suggests {g} but the {s.get('gender_source') or 'earlier'} result says {current}; "
                    f"the picture alone never decides, nothing changed, the speaker is flagged. Sightings: {_where(s.get('name'))}")
                continue
            _ev(job, "picture_gender_hint", "info", f"{s.get('name')}: the picture suggests {g}" + (f", the same as the {s.get('gender_source') or 'earlier'} result" if current else "")
                + f"; a hint only, nothing changed. Sightings: {_where(s.get('name'))}")
    pitch = {s["name"]: s.get("gender") for s in speakers}
    chosen = {s["name"]: s.get("gender") for s in speakers if s.get("gender_source") == "chosen"}
    conflicts = image_unit.gender_conflicts(attributes, pitch, chosen)
    conflicts.update(suspicious)
    off_mic = set(image_unit.off_mic_lines(result))
    splits = image_unit.plan_cut_splits(rows, result.get("cuts"))
    for s in speakers:
        if attributes.get(s["name"]):
            s["picture_advice"] = attributes[s["name"]]
        if s["name"] in conflicts:
            s["picture_gender_check"] = conflicts[s["name"]]
    marked = set()
    for r in rows:
        if r.get("picture_stale"):
            continue
        r["picture_evidence"] = True
        if r["speaker"] in conflicts and r["speaker"] not in marked:      # one mark per speaker (the first line), not one on every line
            r["picture_gender_check"] = True
            marked.add(r["speaker"])
        if r["segment_id"] in off_mic:
            r["picture_off_mic"] = True
        suggested = [x for x in splits if x["segment_id"] == r["segment_id"]]
        if suggested:
            r["picture_split_suggestions"] = suggested
    # These are second opinions; gender, voice_id, text, times and manual choices stay as they were.


def _picture_mood(job, row):
    if not image_unit.enabled() or job.get("picture_option") is not True or row.get("picture_stale"):
        return None
    result = (job.get("analysis") or {}).get("picture_unit") or {}
    for chunk in result.get("chunks", []):
        for answer in (chunk.get("answer") or {}).get("lines", []):
            if answer.get("id") == row.get("segment_id"):
                return image_unit.mood_hint(answer.get("delivery"), row.get("emotion"), answer.get("confidence"))
    return None


def _picture_cuts(job):
    if not image_unit.enabled() or job.get("picture_option") is not True:
        return []
    return image_unit._cuts(((job.get("analysis") or {}).get("picture_unit") or {}).get("cuts"))


def _speaker_check_refund(job, why):
    """The speaker check could not run on this video: the extra charge for it is returned (once). Never raises."""
    try:
        amount = int(job.get("speaker_check_paid") or 0)
        if amount <= 0:
            return 0
        if _refund(job, job["uid"], amount, "analysis", "speaker_check_unused"):
            job["speaker_check_paid"] = 0
            _save(job)
            _ev(job, "speaker_check_refunded", "ok", f"{amount} credits: {why}", amount)
            return amount
        job["speaker_check_refund_pending"] = amount
        _save(job)
        _ev(job, "speaker_check_refunded", "partial", f"{amount} credits not yet confirmed: {why}")
    except Exception as ex:
        print(f"[longdub] speaker check refund skipped: {ex}")
    return 0


def _speaker_check_add_usage(job, usage):
    """Adds what a request of the speaker check used to the job's count (kept with the job, so a resumed run still knows it)."""
    try:
        if int((usage or {}).get("calls") or 0) <= 0:
            return
        an = job.setdefault("analysis", {})
        u = an.setdefault("speaker_check_usage", {"calls": 0, "tokens_in": 0, "tokens_out": 0, "tokens_thinking": 0})
        for k in ("calls", "tokens_in", "tokens_out", "tokens_thinking", "cheap_in", "cheap_out"):
            u[k] = int(u.get(k) or 0) + int(usage.get(k) or 0)
        _save(job)
    except Exception as ex:
        print(f"[longdub] speaker check usage not kept: {ex}")


def _speaker_check_settle(job, usage=None):
    """After the speaker check ran: keep what it really used (its tokens at the December price of the strongest model, 1 credit per
    cent, plus the flat part, scaled like this job's price list) and give back the rest of the reserve. Once. Never raises."""
    try:
        paid = int(job.get("speaker_check_paid") or 0)
        if paid <= 0 or job.get("speaker_check_settled"):
            return 0
        an = job.setdefault("analysis", {})
        if usage:
            _speaker_check_add_usage(job, usage)
        u = an.get("speaker_check_usage")
        if not u:
            return 0          # nothing measured (saved answers from an older version): the reserve stands
        import datetime as _dt
        import resource_meter
        # what the usual (Flash) model answered (the reading check since 1.96.0) is priced at ITS highest announced price, the rest
        # at the highest announced price of the model the speaker checks use (config.SPEAKER_MODELS; Argon by default; 1.110.2)
        import config as _config
        rin, rout = resource_meter.peak_rates((list(getattr(_config, "SPEAKER_MODELS", None) or []) or ["gemini-4-argon"])[0])
        fin, fout = resource_meter.peak_rates("flash")
        c_in, c_out = int(u.get("cheap_in") or 0), int(u.get("cheap_out") or 0)
        a_in = max(0, int(u["tokens_in"]) - c_in)
        a_out = max(0, int(u["tokens_out"]) + int(u["tokens_thinking"]) - c_out)
        usd = a_in / 1e6 * rin + a_out / 1e6 * rout + c_in / 1e6 * fin + c_out / 1e6 * fout
        cfg = _job_pricing(job)
        # 1 credit per cent, times the price percentage of a public-API job (1.96.2: no longer the per-minute reserve divided by its
        # default, so a changed reserve never changes what the check really costs the customer)
        api = job.get("api") if isinstance(job.get("api"), dict) else {}
        try:
            scale = float(api.get("price_percent")) / 100.0 if api.get("price_percent") is not None else 1.0
        except (TypeError, ValueError):
            scale = 1.0
        used = int(cfg.get("speaker_check_flat", SPEAKER_CHECK_FLAT) or 0) + int(math.ceil(usd * 100 * scale))
        back = paid - used
        job["speaker_check_settled"] = True
        if back <= 0:
            _save(job)
            _ev(job, "speaker_check_settled", "ok", f"used {used} of {paid} credits (${usd:.3f} at the December price): nothing to give back")
            return 0
        if _refund(job, job["uid"], back, "analysis", "speaker_check_unused_part"):
            job["speaker_check_paid"] = paid - back
            _save(job)
            _ev(job, "speaker_check_settled", "ok", f"used {used} of {paid} credits (${usd:.3f} at the December price): {back} credits back", back)
            return back
        job["speaker_check_settled"] = False
        _save(job)
        _ev(job, "speaker_check_settled", "partial", f"{back} credits not yet confirmed; tried again on the next run")
    except Exception as ex:
        print(f"[longdub] speaker check settlement skipped: {ex}")
    return 0


def _speech_check_refund(job, why):
    """The second listen could not run (or was not needed): its charge is returned (once). Never raises."""
    try:
        amount = int(job.get("speech_check_paid") or 0)
        if amount <= 0:
            return 0
        if _refund(job, job["uid"], amount, "analysis", "speech_check_unused"):
            job["speech_check_paid"] = 0
            _save(job)
            _ev(job, "speech_check_refunded", "ok", f"{amount} credits: {why}", amount)
            return amount
        job["speech_check_refund_pending"] = amount
        _save(job)
        _ev(job, "speech_check_refunded", "partial", f"{amount} credits not yet confirmed: {why}")
    except Exception as ex:
        print(f"[longdub] second listen refund skipped: {ex}")
    return 0


def _run_detection(slot, vocals_all, exact_n=0, min_n=0):
    """One run of the voice detector over the whole vocals track. exact_n >= 1: exactly that many voices (falls back to "at least"
    and then to no hint when that fails, e.g. on very little speech); else min_n as a minimum. Returns the turns (a list, maybe empty),
    or None when the detector could not run at all. Always gives the processing slot and the model memory back."""
    import whisper_service
    slot.take()
    try:
        try:
            if exact_n >= 1:
                return whisper_service.get_speaker_turns(str(vocals_all), HF_TOKEN, exact_n)
            return whisper_service.get_speaker_turns(str(vocals_all), HF_TOKEN, 0, min_speakers=min_n)
        except Exception as ex_first:
            print(f"[longdub] speaker detection ({'exactly ' + str(exact_n) if exact_n >= 1 else 'at least ' + str(min_n)}) failed ({ex_first}); retrying")
            try:
                if exact_n >= 1:
                    return whisper_service.get_speaker_turns(str(vocals_all), HF_TOKEN, 0, min_speakers=exact_n)
                return whisper_service.get_speaker_turns(str(vocals_all), HF_TOKEN, 0)
            except Exception as ex_second:
                print(f"[longdub] speaker detection retry failed ({ex_second}); trying without a hint")
                return whisper_service.get_speaker_turns(str(vocals_all), HF_TOKEN, 0)
    except Exception as ex:
        print(f"[longdub] speaker detection failed: {ex}")
        return None
    finally:
        try:
            whisper_service._release_diarization_pipeline(HF_TOKEN)
        except Exception:
            pass
        slot.drop()


def _find_voices(job, wd, vocals_all, slot):
    """Step 4 of the analysis. The detector first runs with the stated number of speakers as a minimum. If it finds more real voices
    than the user said, the job pauses and asks (status "speaker_count"; the answer arrives in choose_speaker_count and the job
    resumes here). The number the user ends up with is a fact: the turns used from then on come from a detection with exactly that many
    voices (the first run is reused when it already has exactly that many). Returns (state, turns, exact): state is "ok", "skipped"
    (no speaker model), "failed" (nothing found) or "asked" (paused)."""
    import speaker_count
    if not HF_TOKEN:
        return "skipped", [], False
    stated = _stated_count(job)       # 0 when the person left the box empty: the detector then decides alone and nothing is asked
    free_path = Path(wd) / "turns_free.json"
    free = None
    if free_path.exists():
        try:
            free = json.loads(free_path.read_text(encoding="utf-8"))
        except Exception:
            free = None
    if free is None:
        _mark(job, "speakers", 46, "Detecting who is speaking...")
        free = _run_detection(slot, vocals_all, 0, stated)
        if free is None:
            job.setdefault("warnings", []).append("We couldn't tell the speakers apart, so every line was assigned to Speaker 1.")
            return "failed", [], False
        free_path.write_text(json.dumps(free), encoding="utf-8")
    if not free:
        return "failed", [], False
    ask = speaker_count.ask_for(free, stated)
    choice = job.get("speaker_count_choice")
    if ask and choice is None and SPEAKER_COUNT_ASK:
        job["speaker_count_ask"] = ask
        job["status"] = "speaker_count"
        job["message"] = "Waiting for your answer about the number of speakers."
        _save(job)
        _ev(job, "speaker_count_asked", "partial",
            f"you said {ask['stated']}, the detector found {ask['found']} voices with real speech (seconds each: {', '.join(str(s) for s in ask['seconds'])})")
        return "asked", free, False
    k = int(choice) if choice else stated
    if choice and k != stated:
        job["stated_speakers_asked"] = stated
        job["stated_speakers"] = k
        _save(job)
    if k >= 1 and speaker_count.clusters(free) != k:
        _mark(job, "speakers", 48, f"Detecting who is speaking, with exactly {k} voices...")
        fixed = _run_detection(slot, vocals_all, k, 0)
        if fixed:
            return "ok", fixed, speaker_count.clusters(fixed) == k
    return "ok", free, k >= 1 and speaker_count.clusters(free) == k


def choose_speaker_count(job, count):
    """The user's answer to "you said N, we found M": keep N or take M. Resumes the paused analysis. Returns (True, None) or (False, (message, status))."""
    import speaker_count
    # The paused worker thread is still finishing (it saved the question a moment ago): give it a few seconds to let go
    # instead of telling the user to try again.
    for _ in range(50):
        with _LOCK:
            if job["id"] not in _RUNNING:
                break
        time.sleep(0.1)
    with _LOCK:
        if job["id"] in _RUNNING:
            return False, ("Please wait a moment for the analysis to pause, then try again.", 409)
    with _lock_for(job["id"]):
        if job.get("status") != "speaker_count":
            return False, ("The number of speakers can only be chosen while the analysis is waiting for it.", 409)
        ask = job.get("speaker_count_ask") or {}
        k = speaker_count.valid_choice(count, ask)
        if k is None:
            return False, ("Choose one of the two numbers shown.", 400)
        job["speaker_count_choice"] = k
        job.pop("speaker_count_ask", None)
        job["status"] = "accepted"
        job["message"] = ""
        _save(job)
        _ev(job, "speaker_count_chosen", "ok", f"you said {ask.get('stated')}, found {ask.get('found')}; the job continues with {k}")
        start_worker(job["id"])
    return True, None


SPEAKER_COUNT_ASK = os.environ.get("LONGDUB_ASK_SPEAKER_COUNT", "1") != "0"       # LONGDUB_ASK_SPEAKER_COUNT=0: never pause to ask


def choose_speaker_merge(job, choice):
    """The user's answer to "you said N, the checks tell only M people apart": "keep" (N stays; the speakers without lines are empty and lines
    can be moved to them in the editor) or "use" (the project continues with M). Resumes the paused analysis. Returns (True, None) or
    (False, (message, status))."""
    for _ in range(50):      # the paused worker thread is still finishing: give it a few seconds to let go
        with _LOCK:
            if job["id"] not in _RUNNING:
                break
        time.sleep(0.1)
    with _LOCK:
        if job["id"] in _RUNNING:
            return False, ("Please wait a moment for the analysis to pause, then try again.", 409)
    with _lock_for(job["id"]):
        ask = job.get("speaker_merge_ask")
        if job.get("status") != "speaker_count" or not isinstance(ask, dict):
            return False, ("This can only be chosen while the analysis is waiting for it.", 409)
        if choice not in ("keep", "use"):
            return False, ("Choose one of the two answers shown.", 400)
        job["speaker_merge_choice"] = choice
        if choice == "use":
            job["stated_speakers_asked"] = ask.get("stated")
            job["stated_speakers"] = int(ask.get("found") or 1)
        job.pop("speaker_merge_ask", None)
        job["status"] = "accepted"
        job["message"] = ""
        _save(job)
        _ev(job, "speaker_merge_chosen", "ok", f"you said {ask.get('stated')}, the checks told {ask.get('found')} apart; "
            + (f"the project continues with {ask.get('found')}" if choice == "use" else f"{ask.get('stated')} stay, the lines are yours to move"))
        start_worker(job["id"])
    return True, None


def _stated_count(job):
    """The number of speakers the person really typed at upload (1 to MAX_SPEAKERS), or 0. The upload form sends 2 when the box is left
    empty, only so the price estimate has a number; that 2 is not something they said, so it is never taken as fact. Jobs from before
    this flag existed count as typed."""
    if job.get("speakers_chosen") is False:
        return 0
    try:
        n = int(job.get("stated_speakers") or 0)
    except (TypeError, ValueError):
        return 0
    return n if 1 <= n <= MAX_SPEAKERS else 0


def _stated_people(job):
    """The number of speakers the user gave at upload (1 to MAX_SPEAKERS), or None when there is none. It is taken as fact."""
    n = _stated_count(job)
    return n if n >= 1 else None


STATED_FIRST = os.environ.get("LONGDUB_STATED_FIRST", "1").strip().lower() not in ("0", "off", "no", "false")      # 0: the detector's grouping decides again


def _swap_note(summary):
    """Log text for the keep mode's swap: which detector speakers no check backed gave their place to which new person."""
    sw = summary.get("swapped") or []
    if not sw:
        return ""
    rename = summary.get("rename") or {}
    new = [rename.get(x, x) for x in (summary.get("new_speakers") or [])]
    return ("; " + str(len(sw)) + " detector speaker(s) no check backed gave their place to a person the checks agree on: "
            + ", ".join(f"{d['old']} ({d['old_lines']} line(s))" for d in sw) + " -> " + ", ".join(new))


_CANDIDATE_WHY = {"new_disabled": "no free place", "new_speaker_limit": "no free place", "too_few_lines": "too few lines",
                  "too_little_support": "the checks did not agree on enough lines"}


def _vote_why(summary):
    """Log text: people the checks found that got no speaker of their own, and the detector's speakers no check backs."""
    out = ""
    cands = summary.get("candidates") or []
    if cands:
        out += ("; people the checks found but not given a speaker: " + ", ".join(
            f"from {c.get('first')} ({c.get('lines')} lines, {c.get('backed_lines')} backed by 2 checks: {_CANDIDATE_WHY.get(c.get('reason'), c.get('reason'))})"
            for c in cands[:6]))
    if summary.get("unbacked"):
        out += "; detector speakers no check backs: " + ", ".join(str((summary.get("rename") or {}).get(x, x)) for x in summary["unbacked"])
    return out


KEEP_DETECTED = os.environ.get("LONGDUB_KEEP_DETECTED", "1").strip().lower() not in ("0", "off", "no", "false")      # 0: the vote may merge speakers even when the detector found the user's number


def _checks_name_everyone(votes, people):
    """True when the check that reads the dialogue, and the one that listens when it answered, each told at least `people` different people apart."""
    try:
        d = (votes or {}).get("dialogue")
        if speaker_vote_live.people_named(d) < people:
            return False
        a = (votes or {}).get("audio")
        return not a or speaker_vote_live.people_named(a) >= people
    except Exception:
        return False


def _vote_speakers(job, rows, wd, vocals_all):
    """Who says each line, decided by a vote (speaker_vote.py): the dialogue, the voices and the app's own detector.
    Changes row["speaker"] (and may add a new speaker); returns a summary dict whose "status" is "ok" only when the vote acted.
    On any problem the rows stay as the detector left them and the charge for the check is returned. Never raises."""
    summary = {"status": "skipped"}
    usage = {}
    try:
        an = job.setdefault("analysis", {})
        dur = float(an.get("audio_duration") or job.get("duration") or 0)
        if not speaker_vote_live.fits(dur):
            _ev(job, "speaker_vote", "skipped", f"video of {dur / 60:.1f} min is outside the check's limit")
        else:
            _mark(job, "speakers", 88, "Checking who says each line...")
            people = job.get("speaker_vote_people") or _stated_people(job)       # the user's number of speakers is a fact: the checks are told it and may not add another speaker
            if people and not job.get("speaker_vote_people"):
                job["speaker_vote_people"] = int(people)      # the number the saved answers were made for (a later choice of the user does not make them stale)
            _src = {"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}
            votes = speaker_vote_live.collect(job["id"], rows, vocals_all, wd, GEMINI_API_KEY, people=people, **_src)
            _det = speaker_trace.snapshot(rows)       # (for the per-line log) who the detector said, before the check changes anything
            _orig = {r["segment_id"]: r["speaker"] for r in rows}
            _same_number = bool(people and int(people) >= 2 and KEEP_DETECTED and len(set(_orig.values())) == int(people))

            def _run_vote(v):
                for r in rows:      # always start from what the detector said
                    r["speaker"] = _orig[r["segment_id"]]
                    r.pop("speaker_vote", None)
                picture = an.get("picture_unit") if job.get("picture_option") is True and image_unit.enabled() else None
                extra = {"picture": picture} if isinstance(picture, dict) and picture.get("status") in ("ok", "partial") else {}
                if _same_number:
                    # The detector found exactly the user's number: those are the speakers. The vote corrects who says which line, but it may
                    # neither add a speaker nor empty one (a speaker it would empty keeps the detector's lines, marked 'check speaker').
                    # In real runs the vote merged 1-3 of these speakers away, and rebuilding from scratch after that mixed people up.
                    return speaker_vote_live.apply(rows, v, allow_new=False, keep=True, **extra)
                # A stated number is a fact: no speaker beyond it, but when the detector found fewer the vote may fill the gap (lines the
                # checks agree on, the usual minimum of lines and support still apply).
                if (people and int(people) >= 2 and STATED_FIRST and (job.get("speaker_merge_choice") == "keep" or not SPEAKER_COUNT_ASK)
                        and _checks_name_everyone(v, int(people))):
                    # The user was told what was found, and kept their number: it wins over the detector. Both checks told that many people
                    # apart, so those people ARE the speakers (one letter, one speaker); the detector's grouping is not used.
                    _res = speaker_vote_live.apply(rows, v, allow_new=True, max_new=int(people) - 1, min_new_lines=1, new_support=1, fresh=True, **extra)
                    if _res.get("status") == "ok":
                        return _res
                _gap = (int(people) - len({_orig[k] for k in _orig})) if people else None
                if _gap is not None and _gap > 0:
                    if job.get("speaker_merge_choice") == "keep":      # the user was told what the checks found and insisted on their number: it wins
                        return speaker_vote_live.apply(rows, v, allow_new=True, max_new=_gap, min_new_lines=1, new_support=1, cap=int(people), **extra)
                    return speaker_vote_live.apply(rows, v, allow_new=True, max_new=_gap, min_new_lines=2, cap=int(people), **extra)
                return speaker_vote_live.apply(rows, v, allow_new=people is None, **extra)

            def _n_people():
                return len({r["speaker"] for r in rows})

            summary = _run_vote(votes)
            usage = dict(votes.get("usage") or {})
            reask_note = ""
            if people and int(people) >= 2 and summary["status"] == "ok" and _n_people() < int(people):
                # The user said N people speak and the vote ended with fewer: both checks look once more, told how few they named.
                _first_n = _n_people()
                more = speaker_vote_live.reask(job["id"], rows, votes, vocals_all, wd, GEMINI_API_KEY, people, **_src)
                _mu = more.get("usage") or {}
                usage["usd"] = round(float(usage.get("usd") or 0) + float(_mu.get("usd") or 0), 5)
                for _k in ("calls", "tokens_in", "tokens_out", "tokens_thinking"):
                    usage[_k] = int(usage.get(_k) or 0) + int(_mu.get(_k) or 0)
                if more.get("changed"):
                    votes2 = dict(votes)
                    for _k in more["changed"]:
                        votes2[_k] = more[_k]
                    s2 = _run_vote(votes2)
                    if s2["status"] == "ok" and _n_people() > _first_n:
                        votes, summary = votes2, s2
                    else:
                        summary = _run_vote(votes)      # the second look did not help: the first answer stands
                reask_note = (f"; second look by {', '.join(more.get('asked') or []) or 'nobody'}"
                              f" ({'saved answers reused' if more.get('reused') else 'new requests'}): people with lines {_first_n} -> {_n_people()} of {people}")
            _kept = {r["speaker"] for r in rows}       # the detector's names that still exist after the check (a merged one is gone)
            summary["rename"] = speaker_vote_live.compact_names(rows) if summary["status"] == "ok" else {}
            try:
                summary["trace"] = speaker_trace.build(rows, speaker_trace.carry(_det, _kept, summary.get("rename")), summary.get("by_line")) if summary["status"] == "ok" else []
            except Exception:
                summary["trace"] = []
            if people and int(people) >= 2 and summary["status"] == "ok" and _n_people() < int(people):
                _per = {}
                for r in rows:
                    _per[r["speaker"]] = _per.get(r["speaker"], 0) + 1
                summary["fewer"] = {"stated": int(people), "found": _n_people(), "lines": sorted(_per.values(), reverse=True)}
            an["speaker_vote"] = {k: summary.get(k) for k in ("status", "changed", "badged", "merged", "voters")}
            an["speaker_vote"]["new_speakers"] = len(summary.get("new_speakers") or [])
            an["speaker_vote"]["usd"] = usage.get("usd")
            _save(job)
            got = [k for k in ("dialogue", "audio") if votes.get(k)]
            _ev(job, "speaker_vote", "ok" if summary["status"] == "ok" else "skipped",
                f"{len(rows)} lines; answers from {len(got)} of 2 checks ({', '.join(got) or 'none'}){' (saved answers reused)' if votes.get('reused') else ''}"
                f"; people named: " + ", ".join(f"{k} {speaker_vote_live.people_named(votes.get(k))}" for k in ("dialogue", "audio")) + f"; stated {people or 'none'}{reask_note}; "
                f"result {summary['status']}{' (your number of speakers decided, the detector was not used)' if summary.get('fresh') else ''}"
                f"{' (the detector found your number: its speakers were kept, ' + str(summary.get('restored', 0)) + ' line(s) given back to a speaker the vote would have emptied)' if _same_number and summary['status'] == 'ok' else ''}{(_swap_note(summary) + _vote_why(summary)) if summary['status'] == 'ok' else ''}; {summary.get('changed', 0)} lines moved, {len(summary.get('new_speakers') or [])} speaker(s) added, "
                f"{summary.get('merged', 0)} merged, {summary.get('badged', 0)} to check; "
                f"{usage.get('calls', 0)} requests{(' (' + ', '.join(f'{k}: {m}' for k, m in sorted((votes.get('models') or {}).items())) + ')') if votes.get('models') else ''}, tokens in {usage.get('tokens_in', 0)} / out {usage.get('tokens_out', 0)} / thinking {usage.get('tokens_thinking', 0)}, "
                f"cost ${float(usage.get('usd') or 0):.4f}" + (f"; answers ended: {', '.join(usage.get('finish') or [])}" if usage.get("finish") else ""))
    except Exception as ex:
        print(f"[longdub] speaker vote skipped: {type(ex).__name__}: {ex}")
        summary = {"status": "error"}
    if summary.get("status") != "ok":
        for r in rows:
            r.pop("speaker_vote", None)
        _speaker_check_refund(job, "the speaker check could not run on this video")
    else:
        _speaker_check_add_usage(job, usage)      # settled after the genders, which may ask once more (see _detect_speaker_genders)
    return summary


def rows_from_raw(raw_segments, turns, speaker_label_map, silences=None, source_language="en"):
    """Same row building as whisper_service.transcribe_worker (speaker-turn
    grouping, 15 s cap per line, merge of mid-sentence splits), copied so the
    short flow stays untouched."""
    import whisper_service as ws
    result = []
    seg_index = 0
    for segment in raw_segments:
        segment_words = getattr(segment, "words", None) or []
        groups = ws.group_words_by_speaker(segment_words, turns) if turns else []
        if groups:
            for raw_speaker, words in groups:
                for chunk in ws.chunk_words_by_duration(words, 15.0):
                    speaker = speaker_label_map.get(raw_speaker, "Speaker 1") if raw_speaker else "Speaker 1"
                    text = " ".join((w.word or "").strip() for w in chunk).strip()
                    if not text:
                        continue
                    result.append({
                        "segment_id": f"seg_{seg_index}",
                        "start": round(float(chunk[0].start), 2), "end": round(float(chunk[-1].end), 2),
                        "text": text, "speaker": speaker, "gender": "male", "emotion": "neutral",
                        "arabic_text": "",
                        "words": [{"word": w.word, "start": round(float(w.start), 3), "end": round(float(w.end), 3)} for w in chunk],
                    })
                    seg_index += 1
        else:
            for part in ws.split_segment(segment, max_duration=15.0, source_language=source_language):
                speaker = "Speaker 1"
                part_words = []
                if turns:
                    raw_speaker = ws.assign_speaker_by_words(segment_words, part["start"], part["end"], turns)
                    if not raw_speaker:
                        raw_speaker = ws.assign_speaker_for_segment(part["start"], part["end"], turns)
                    if raw_speaker:
                        speaker = speaker_label_map.get(raw_speaker, "Speaker 1")
                for w in segment_words:
                    wst, wen = getattr(w, "start", None), getattr(w, "end", None)
                    if wst is None or wen is None:
                        continue
                    mid = (float(wst) + float(wen)) / 2.0
                    if part["start"] - 0.01 <= mid <= part["end"] + 0.01:
                        part_words.append({"word": w.word, "start": round(float(wst), 3), "end": round(float(wen), 3)})
                result.append({
                    "segment_id": f"seg_{seg_index}", "start": part["start"], "end": part["end"],
                    "text": part["text"], "speaker": speaker, "gender": "male", "emotion": "neutral",
                    "arabic_text": "", "words": part_words,
                })
                seg_index += 1
    result = ws.merge_mid_sentence_rows(ws.smooth_speaker_islands(split_rows_by_sentence(result))) if languages.get(source_language).code == "en" else ws.merge_mid_sentence_rows(ws.smooth_speaker_islands(split_rows_by_sentence(result, source_language), source_language), source_language)
    if silences:
        try:
            result, _n_cuts = split_rows_at_pauses(result, silences)
            print(f"[longdub] pause cuts: {_n_cuts} line(s) cut at a real pause")
        except Exception as ex:
            print(f"[longdub] pause cutting skipped: {ex}")
    for i, r in enumerate(result):
        r["segment_id"] = f"seg_{i}"
    return result


def _log_resource(args, kwargs, res):
    _ev(args[0], "resource_use", "info", res["text"])


@_metered("longdub_analysis", lambda job, *a, **k: job["id"], after=_log_resource)
def _run_analysis(job):
    """extract audio -> cut pieces -> separate vocals/background per piece ->
    speaker detection (whole file, one pass) -> transcribe per piece ->
    translate in small batches -> ready to edit. Every step checkpoints, so a
    restart continues instead of starting over."""
    source_language = languages.get(job.get("source_language")).code
    wd = _wd(job)
    src = wd / f"src{job['ext']}"
    try:
        resumed = job.get("status") == "analyzing"
        job["status"] = "analyzing"
        an = job.setdefault("analysis", {})
        an.setdefault("sep_done", [])
        an.setdefault("asr_done", [])
        if resumed:
            an["resumed"] = True
        an.setdefault("started", _now())
        _save(job)
        _ev(job, "analysis_started", "info", "resumed from checkpoint" if resumed else "first run")

        # 1. audio track -------------------------------------------------
        audio = wd / "audio.wav"
        if not audio.exists():
            _mark(job, "extract", 2, "Extracting the audio...")
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "2", "-ar", str(SAMPLE_RATE),
                                     "-acodec", "pcm_s16le", str(audio)])
            _ev(job, "audio_extracted", "ok", f"{audio.stat().st_size // 1048576} MB")
        # 2. pieces --------------------------------------------------------
        if not an.get("pieces"):
            _mark(job, "plan", 4, "Finding natural pauses to split at...")
            sil = detect_silences(audio)
            dur = ffmpeg_utils.get_media_duration(audio)
            an["pieces"] = [list(p) for p in plan_pieces(dur, sil)]
            an["audio_duration"] = dur
            _save(job)
            _ev(job, "pieces_planned", "ok", f"{len(an['pieces'])} pieces, audio {dur:.1f}s")
        pieces = an["pieces"]
        n = len(pieces)
        (wd / "pieces").mkdir(exist_ok=True)
        (wd / "vocals").mkdir(exist_ok=True)
        (wd / "bg").mkdir(exist_ok=True)
        slot = _Slot(job)
        has_video = bool(job.get("has_video"))
        if has_video:
            _face_start(job, src, wd)      # the face check looks at the picture in the background, while the sound is prepared

        # 3. separate vocals from background, one piece at a time ---------
        for i, (b0, b1) in enumerate(pieces):
            if i in an["sep_done"]:
                continue
            _mark(job, "separate", 5 + int(40 * i / n),
                  f"Separating voices from background music (part {i + 1} of {n})...")
            piece = wd / "pieces" / f"p{i:03d}.wav"
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-ss", f"{b0:.6f}", "-t", f"{b1 - b0:.6f}", "-i", str(audio),
                                     "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", str(piece)])
            vocals_dst = wd / "vocals" / f"p{i:03d}.wav"
            bg_dst = wd / "bg" / f"p{i:03d}.wav"
            if _silent_wav(piece):
                # 1.128.1: a piece of pure digital silence (a film's quiet stretch) is not sent to the separator. The separator
                # divides by the loudness of the piece, gets "not a number" for silence and failed twice (Ali's part 1, piece 56
                # of 64), and the customer was told that part would have no background sound. Silence has no voices: the piece
                # itself is the background.
                shutil.copy(piece, bg_dst)
                _silence_wav(b1 - b0, vocals_dst)
                _ev(job, "separation", "ok", f"piece {i + 1}/{n}: silent, not separated")
            elif True:      # video and audio files alike: music, ambience and crowd reactions live in the background
                ok = False
                slot.take()
                try:
                    for attempt in range(2):
                        try:
                            sep_dir = wd / "sep" / f"p{i:03d}"
                            v, b = ffmpeg_utils.separate_vocals(str(piece), str(sep_dir))
                            if Path(v).exists() and Path(b).exists():
                                # Re-encode to one fixed PCM format so every
                                # piece (including a silence stand-in) joins
                                # byte-exactly later.
                                for srcf, dstf in ((v, vocals_dst), (b, bg_dst)):
                                    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(srcf), "-ac", "2",
                                                             "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le", str(dstf)])
                                ok = True
                                break
                        except Exception as ex:
                            print(f"[longdub] separation of part {i} failed (attempt {attempt + 1}): {ex}")
                        finally:
                            shutil.rmtree(wd / "sep" / f"p{i:03d}", ignore_errors=True)
                finally:
                    slot.drop()
                if not ok:
                    shutil.copy(piece, vocals_dst)
                    _silence_wav(b1 - b0, bg_dst)
                    if i not in an.setdefault("bg_failed", []):
                        an["bg_failed"].append(i)
                    job.setdefault("warnings", []).append(
                        f"We couldn't separate the background sound for part {i + 1} of {n} of your {'video' if has_video else 'audio'}, so that part will have no background sound.")
                    _ev(job, "separation", "failed", f"piece {i + 1}/{n}: separation failed twice; used the original sound and silent background")
            try:
                piece.unlink()
            except Exception:
                pass
            an["sep_done"].append(i)
            _save(job)
            time.sleep(0.05)

        if not an.get("sep_logged"):
            _ev(job, "separation", "ok", f"{n} pieces" + ("" if has_video else " (audio file)"))
            an["sep_logged"] = True
        vocals_all = wd / "vocals.wav"
        if not vocals_all.exists():
            _concat_wavs([wd / "vocals" / f"p{i:03d}.wav" for i in range(n)], vocals_all)
        # (an audio job started before audio files were separated has no background pieces: it just has no background)
        if not (wd / "background.wav").exists() and all((wd / "bg" / f"p{i:03d}.wav").exists() for i in range(n)):
            _concat_wavs([wd / "bg" / f"p{i:03d}.wav" for i in range(n)], wd / "background.wav")
        if job.get("restoring"):
            _finish_restored_media(job, wd, vocals_all)      # a saved project getting its audio back: text is untouched
            return

        # 4. speaker detection over the whole vocals track ---------------
        turns_path = wd / "turns.json"
        if not an.get("diarized"):
            _found, turns, exact = _find_voices(job, wd, vocals_all, slot)
            if _found == "asked":
                return       # paused: the user is asked whether to change the number of speakers (choose_speaker_count resumes the job)
            turns_path.write_text(json.dumps(turns), encoding="utf-8")
            an["diarized"] = True
            _save(job)
            if _found == "skipped":
                _ev(job, "speaker_detection", "skipped", "no HF_TOKEN configured")
            elif turns:
                secs = {}
                for t in turns:
                    secs[t["speaker"]] = secs.get(t["speaker"], 0.0) + max(0.0, t["end"] - t["start"])
                _ev(job, "speaker_detection", "ok",
                    f"{len(secs)} speakers, {len(turns)} turns ("
                    + (f"{'exactly' if exact else 'at least'} {_stated_count(job)} asked for" if _stated_count(job) else "no number given by the user, the detector decided")
                    + "); seconds each: "
                    + ", ".join(f"{k} {v:.0f}" for k, v in sorted(secs.items(), key=lambda kv: -kv[1])))
            else:
                _ev(job, "speaker_detection", "failed", "no speaker turns returned")
        turns = json.loads(turns_path.read_text(encoding="utf-8")) if turns_path.exists() else []

        # 5. transcribe piece by piece -------------------------------------
        (wd / "asr").mkdir(exist_ok=True)
        import whisper_service
        slot.take()
        try:
            for i, (b0, b1) in enumerate(pieces):
                if i in an["asr_done"]:
                    continue
                _mark(job, "transcribe", 52 + int(33 * i / n), f"Transcribing (part {i + 1} of {n})...")
                slot.yield_if_needed(release_model=True)
                if lang_check.ENABLED:      # is this part really spoken in English? (a warning only, see lang_check.py)
                    try:
                        _lj = lang_check.judge_file(whisper_service._get_model(), wd / "vocals" / f"p{i:03d}.wav", max_windows=1)
                        for _x in _lj:
                            _x["t0"], _x["t1"] = round(float(b0), 1), round(float(b1), 1)
                        (wd / "asr" / f"p{i:03d}.lang.json").write_text(json.dumps(_lj), encoding="utf-8")
                    except Exception as ex:
                        print(f"[longdub] language check of part {i} skipped: {ex}")
                segs_gen, _info = whisper_service._get_model().transcribe(
                    str(wd / "vocals" / f"p{i:03d}.wav"), beam_size=5, language=languages.get(source_language).whisper_code,
                    word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
                raw = []
                for s in segs_gen:
                    raw.append({"start": float(s.start), "end": float(s.end), "text": s.text,
                                "words": [{"word": w.word, "start": float(w.start), "end": float(w.end)}
                                          for w in (getattr(s, "words", None) or [])
                                          if w.start is not None and w.end is not None]})
                (wd / "asr" / f"p{i:03d}.json").write_text(json.dumps(raw), encoding="utf-8")
                an["asr_done"].append(i)
                _save(job)
        finally:
            try:
                whisper_service._release_model()
            except Exception:
                pass
            slot.drop()
        _ev(job, "transcription", "ok", f"{n} pieces")

        judged_ = []
        for i_ in range(n):
            lp_ = wd / "asr" / f"p{i_:03d}.lang.json"
            if lp_.exists():
                judged_.extend(json.loads(lp_.read_text(encoding="utf-8")))
        mismatch = lang_check.mismatch(judged_, source_language) if lang_check.ENABLED else None
        if mismatch:
            job.update(status="language_mismatch", language_mismatch=mismatch, message=mismatch["message"])
            _save(job)
            _ev(job, "language_mismatch", "partial", mismatch["detected"])
            return

        # 6. build lines ----------------------------------------------------
        _mark(job, "build", 86, "Building the transcript...")
        raw_all = []
        for i, (b0, b1) in enumerate(pieces):
            raw = json.loads((wd / "asr" / f"p{i:03d}.json").read_text(encoding="utf-8"))
            raw_all.extend(_shift_segments(raw, b0))
        try:     # where words are spoken: lets the final mix tell laughter/applause from speech
            _sp = []
            for _s in raw_all:
                _ws = [(_w.start, _w.end) for _w in (_s.words or []) if _w.start is not None and _w.end is not None]
                _sp.extend(_ws if _ws else [(_s.start, _s.end)])
            (wd / "speech_spans.json").write_text(json.dumps([[round(float(a), 3), round(float(z), 3)] for a, z in _sp]), encoding="utf-8")
        except Exception as ex:
            print(f"[longdub] could not keep the speech map: {ex}")
        try:
            _early = fix_early_words(raw_all)
            if _early:
                print(f"[longdub] {_early} first word(s) placed seconds too early moved next to their sentence")
        except Exception as ex:
            print(f"[longdub] early-word check skipped: {ex}")
        label_map = {}
        for t in sorted(turns, key=lambda x: x["start"]):
            if t["speaker"] not in label_map:
                label_map[t["speaker"]] = f"Speaker {len(label_map) + 1}"
        silences = []
        pauses_path = wd / "pauses.json"
        if pauses_path.exists():
            try:
                silences = [tuple(x) for x in json.loads(pauses_path.read_text(encoding="utf-8"))]
            except Exception:
                silences = []
        elif vocals_all.exists():
            try:
                silences = detect_silences(vocals_all, noise_db="-30dB", min_sec=PAUSE_MIN_SEC)
                pauses_path.write_text(json.dumps(silences), encoding="utf-8")
            except Exception as ex:
                print(f"[longdub] pause detection failed: {ex}")
        rows = rows_from_raw(raw_all, turns, label_map, silences, source_language=source_language)
        _kept = _kept_start(raw_all, rows)      # every sentence the speech recognition heard must stay in a line (speech_kept.py)
        try:     # what the detector said and what became of it (for the server log; short clips only)
            if len(turns) <= 80:
                print(f"[longdub] {job['id']} turn_map: " + " ".join(
                    f"{t['start']:.1f}-{t['end']:.1f}={label_map.get(t['speaker'], t['speaker'])[-1:]}" for t in sorted(turns, key=lambda x: x['start'])))
            if len(rows) <= 60:
                print(f"[longdub] {job['id']} line_map: " + " ".join(
                    f"{r['start']:.1f}-{r['end']:.1f}={str(r['speaker'])[-1:]}" for r in rows))
        except Exception:
            pass
        if not rows:
            _fail(job, "No speech was found in this video", "analysis")
            return
        if len(rows) > MAX_SEGMENTS:
            _fail(job, "This video has too much speech to dub in one go. Please split it into shorter videos.", "analysis")
            return
        rows = _apply_subtitle(job, rows)     # the user's subtitle file (optional), before the translation
        if (job.get("subtitle") or {}).get("result", {}).get("ok"):
            _kept = None      # the user's subtitle decides the words
        # a second listen fills in what was missed or misheard (after the subtitle step: only a subtitle that was really used replaces it;
        # real run, 28 Oct: a subtitle of another film matched nothing, yet the second listen had been skipped and refunded)
        rows = _second_listener(job, rows, wd, vocals_all, turns, label_map, source_language)
        try:      # the picture is an extra opinion: whatever goes wrong with it, the dub goes on with the sound alone
            _picture = _run_picture(job, rows, wd)
        except Exception as ex:
            print(f"[longdub] picture analysis skipped: {type(ex).__name__}")
            _picture = None
        vote = _vote_speakers(job, rows, wd, vocals_all)     # changes who says which line when the checks clearly agree
        if vote.get("fewer") and not job.get("speaker_merge_choice") and SPEAKER_COUNT_ASK:
            # The user said N people speak, and even after a second look the checks tell fewer apart: nothing is merged behind their back.
            f = vote["fewer"]
            job["speaker_merge_ask"] = {"stated": f["stated"], "found": f["found"], "lines": f["lines"]}
            job["status"] = "speaker_count"
            job["message"] = "Waiting for your answer about the number of speakers."
            _save(job)
            _ev(job, "speaker_merge_asked", "partial",
                f"you said {f['stated']}; after a second look the checks tell only {f['found']} people apart (lines each: {', '.join(str(n) for n in f['lines'])})")
            return       # paused: the user chooses (choose_speaker_merge resumes the job; the checks' answers are saved, nothing is paid twice)
        if vote.get("fresh"):
            label_map = {raw: "~" + name for raw, name in label_map.items()}      # the speakers are the user's people now: the detector's names mean nothing
        elif vote.get("rename"):
            label_map = {raw: vote["rename"].get(name, "~" + name) for raw, name in label_map.items()}
        _kept_check(_kept, "speaker check", rows)
        try:      # who speaks on screen (face_unit.py, our own server): the same face in one shot is one speaker; two faces as one speaker are marked
            _face_check(job, rows, wd)
        except Exception as ex:
            print(f"[longdub] face check skipped: {type(ex).__name__}: {ex}")
        _kept_check(_kept, "face check", rows)
        try:      # the pitch check (pitch_check.py): free, local; moves a line only when the voice's pitch clearly belongs to another speaker
            if vocals_all.exists():
                _pc = pitch_check.run(rows, vocals_all)
            else:
                _pc = {"status": "skipped", "text": "no voice recording to measure"}
            _ev(job, "pitch_check", "ok" if _pc["status"] == "ok" else "info", _pc["text"])
        except Exception as ex:
            print(f"[longdub] pitch check skipped: {ex}")
        _kept_check(_kept, "pitch check", rows)
        _init_speakers(job, rows)
        try:      # free clean-up at the edges between speakers (line_tidy.py): a split phrase is joined, a stray sentence beginning moves to its speaker
            rows, _tidy = line_tidy.tidy_lines(rows, vocals_all if vocals_all.exists() else None, source_language=source_language)
            _ev(job, "lines_tidied", "ok", ", ".join(f"{k}={v}" for k, v in _tidy.items()))
        except Exception as ex:
            print(f"[longdub] line clean-up skipped: {ex}")
        _kept_check(_kept, "line clean-up", rows)
        if line_planner.ENABLED and GEMINI_API_KEY:      # TRIAL, off unless LD_LINE_PLANNER=1: the AI suggests where lines should be cut; every change is checked by rules first
            try:
                rows, _plan = line_planner.plan_lines(job["id"], rows, GEMINI_API_KEY, vocals_all if vocals_all.exists() else None, source_language=source_language)
                _ev(job, "lines_planned", "ok", ", ".join(f"{k}={v}" for k, v in _plan.items() if k != "refusals"))
            except Exception as ex:
                print(f"[longdub] line planner skipped: {ex}")
            _kept_check(_kept, "line planner", rows)
        try:      # a line that starts long before its first sound of speech is started where the speech really begins (line_tidy.snap_starts): ONLY the start moves, nothing is cut
            if vocals_all.exists():
                rows, _snap = line_tidy.snap_starts(rows, vocals_all)
                if _snap:
                    _ev(job, "line_starts", "ok", f"{len(_snap)} line(s) started later, at their first sound of speech: " + ", ".join(f"{sid} {pitch_check._clock(o)} -> {pitch_check._clock(n)}" for sid, o, n in _snap[:30]))
        except Exception as ex:
            print(f"[longdub] line starts skipped: {ex}")
        _kept_check(_kept, "line starts", rows)
        try:      # 1.117.0: the recogniser states most lines about a third of a second before their voice; start and end move to the real sound (line_tidy.tighten_times): times only, later only
            if vocals_all.exists():
                rows, _tight = line_tidy.tighten_times(rows, vocals_all)
                if _tight["moved"]:
                    _shift = sorted(n - o for _sid, o, n, _e0, _e1 in _tight["moved"] if n != o)
                    _ev(job, "line_times", "ok", f"{_tight['starts']} start(s) and {_tight['ends']} end(s) moved to the real sound of the voice"
                        + (f"; starts later by {_shift[len(_shift) // 2]:.2f} s in the middle, {_shift[-1]:.2f} s at most" if _shift else ""))
        except Exception as ex:
            print(f"[longdub] line times skipped: {ex}")
        _kept_check(_kept, "line times", rows)
        rows = _kept_restore(job, _kept, rows)
        _review_speakers(job, rows, turns, label_map, vote=vote)
        rows = _line_sense(job, rows, wd, vocals_all)
        _write_segments(job, rows)
        try:      # who said each line at each step, for the job log (reads only; nothing is decided here)
            _t_sum, _t_rows = speaker_trace.report(rows, vote.get("trace") or [])
            _ev(job, "speaker_trace", "info", _t_sum)
            for _t_row in _t_rows:
                _ev(job, "speaker_trace_lines", "info", _t_row)
        except Exception as ex:
            print(f"[longdub] speaker trace skipped: {ex}")
        _answer_sheet_score(job, rows)      # test clips with a hand-made answer sheet (eval/): who-says-which-line score in the log
        _ev(job, "transcript_built", "ok", f"{len(rows)} lines, {job['detected_speakers']} speakers detected, "
                                           f"{_stated_count(job) or 'no number'} stated by the user; "
                                           f"{len(silences)} pauses of {PAUSE_MIN_SEC:g}s+ measured")

        # Is the speech really English? A warning only: the transcription is fixed to English, so another
        # language would come out as a translation or in its own letters, and Arabic would be dubbed into Arabic.
        try:
            judged_ = []
            for i_ in range(n):
                lp_ = wd / "asr" / f"p{i_:03d}.lang.json"
                if lp_.exists():
                    judged_.extend(json.loads(lp_.read_text(encoding="utf-8")))
            l_msg, l_det = lang_check.summarize(judged_, source_language=source_language) if lang_check.ENABLED else (None, "switched off")
            t_msg, t_det = lang_check.text_check(rows, source_language=source_language)
            w_msg = l_msg or t_msg
            if w_msg:
                job.setdefault("warnings", []).append(w_msg)
            _ev(job, "language_check", "partial" if w_msg else "ok", f"{l_det}; {t_det}")
            _save(job)
        except Exception as ex:
            print(f"[longdub] language check skipped: {ex}")

        # 7. translate in small batches ------------------------------------
        _detect_speaker_genders(job, rows, vocals_all if vocals_all.exists() else None)
        try:
            _picture_advice(job, rows, _picture)
        except Exception as ex:
            print(f"[longdub] picture advice skipped: {type(ex).__name__}")
        try:      # the gender of the face that clearly speaks (a small crop to Gemini: man or woman)
            _face_genders(job, rows, wd)
        except Exception as ex:
            print(f"[longdub] face genders skipped: {type(ex).__name__}: {ex}")
        _speaker_check_settle(job)        # the speaker check's reserve: what its requests used is kept, the rest given back
        _translate_all(job, rows)
        # 7b. the AI listens to each line's isolated voice for its delivery (emotion); falls back to the text guess without speed tags
        _mark(job, "translate", 98, "Listening to how each line is spoken...")
        _listen_and_merge(job, rows, wd, vocals_all=vocals_all)
        _write_segments(job, rows)
        missing_ar = sum(1 for r in rows if not (r.get("arabic_text") or "").strip())
        _ev(job, "translation", "ok" if not missing_ar else "partial",
            f"{len(rows) - missing_ar} of {len(rows)} lines translated")

        # 8. done: free the big intermediates, keep what dubbing needs ------
        # (a mono copy of the separated voices stays: it is the reference for
        # cloning and for volume matching later)
        try:
            if not (wd / "vocals_mono.wav").exists():      # already made for the emotion check
                ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(vocals_all), "-ac", "1", "-ar", str(SAMPLE_RATE),
                                         "-acodec", "pcm_s16le", str(wd / "vocals_mono.wav")])
        except Exception as ex:
            print(f"[longdub] could not keep a mono voices copy: {ex}")
        for sub in ("pieces", "vocals", "bg", "asr", "sep"):
            shutil.rmtree(wd / sub, ignore_errors=True)
        for f in ("vocals.wav", "vocals_normalized.wav"):
            try:
                (wd / f).unlink()
            except Exception:
                pass
        job["speakers"] = [sp["name"] for sp in job["speaker_list"]]
        job["n_segments"] = len(rows)
        try:
            _subs_path(job).unlink()          # used (or not usable): the subtitle text is not kept
        except Exception:
            pass
        job["status"] = "editing"
        _mark(job, "review", 100, "Ready for you to review.")
        _save(job)
        elapsed = _now() - an.get("started", _now())
        _ev(job, "analysis_done", "ok", f"{elapsed:.0f}s for {an.get('audio_duration', 0):.0f}s of audio"
            + (" (resumed run)" if an.get("resumed") else ""))
        if not an.get("resumed"):
            _record_speed("analysis", an.get("audio_duration", 0), elapsed)
        # (No e-mail here on purpose: the only e-mail a user gets is the one saying the dubbed file is ready.)
    except Exception as ex:
        import traceback
        print(f"[longdub] analysis failed for {job['id']}: {ex}\n{traceback.format_exc()}")
        _ev(job, "analysis_failed", "failed", f"{type(ex).__name__}: {ex}"[:600])
        if job.get("restoring"):
            # The project's text is safe: go back to "saved" so the user can attach the file again. Nothing was charged.
            _remove_media(job)
            job.update({"restoring": False, "media_present": False, "status": "editing", "stage": "review",
                        "percent": 100, "message": "We couldn't prepare your file. Please attach it again."})
            job.setdefault("warnings", []).append("We couldn't prepare your file this time. Your text is safe - please attach the file again.")
            _save(job)
            return
        _fail(job, "We couldn't finish preparing this video. Please try again, or try another file", "analysis")


# ------------------------------------------------------------- subtitle file (optional)
#
# The user may add the English subtitle of the video. After the speech has been
# transcribed and BEFORE the translation, the subtitle's wording is put into
# the transcript's lines (see subs_align.py), so the Arabic is made from the
# corrected English. The subtitle may belong to a whole film while the video is
# only a few minutes of it: the matching is done by the words, everything
# outside the video is ignored. If nothing matches, the transcript stays as it
# was and the user is told. It costs nothing.

def _subs_path(job):
    return job_dir(job["id"]) / "subs.txt"


def attach_subtitle(job, text, filename, mode="auto", add_missed=False):
    """Save the user's subtitle for this project (before the estimate is accepted).
    Returns (True, None) or (False, (message, http_status))."""
    if job.get("status") not in ("uploading", "estimated"):
        return False, ("A subtitle file can only be added before you accept the estimate.", 409)
    text = str(text or "")
    ok, info = subs_align.check_file(text, filename, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
    if not ok:
        return False, (subs_align.reason_message(info, job.get("source_language")), 400)
    mode = mode if mode in subs_align.MODES else "auto"
    p = _subs_path(job)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    with _lock_for(job["id"]):
        job["subtitle"] = {"name": str(filename or "subtitle")[:120], "mode": mode, "add_missed": bool(add_missed), "cues": int(info)}
    _save(job)
    _ev(job, "subtitle_attached", "ok", f"{job['subtitle']['name']} cues={info} mode={mode} add_missed={bool(add_missed)}")
    return True, None


def remove_subtitle(job):
    if job.get("status") not in ("uploading", "estimated"):
        return False, ("A subtitle file can only be removed before you accept the estimate.", 409)
    try:
        _subs_path(job).unlink()
    except Exception:
        pass
    with _lock_for(job["id"]):
        job.pop("subtitle", None)
    _save(job)
    _ev(job, "subtitle_removed", "ok", "")
    return True, None


EVAL_DIR = Path(__file__).resolve().parent / "eval"


def _answer_sheet_score(job, rows):
    """When the video is one of our test clips (a file in eval/ with the same file name and length), the log gets its score:
    how many lines have the right speaker, by the answer sheet a person made. Only a log line; never changes anything."""
    try:
        dur = float((job.get("analysis") or {}).get("audio_duration") or 0)
        for f in sorted(EVAL_DIR.glob("*_reference.json")):
            ref = json.loads(f.read_text(encoding="utf-8"))
            if ref.get("clip") != job.get("filename") or abs(float(ref.get("duration_sec") or 0) - dur) > 1.0:
                continue
            import sys as _sys
            _tools = str(Path(__file__).resolve().parent / "tools")
            if _tools not in _sys.path:
                _sys.path.insert(0, _tools)
            import answer_score
            sc = answer_score.score(ref, rows)
            def _c(t):
                return f"{int(float(t) // 60)}:{float(t) % 60:04.1f}"
            _ev(job, "answer_sheet_score", "info",
                f"{f.name}: lines right {sc['lines_right']} of {sc['lines_scored']} ({100 * sc['line_accuracy']:.1f}%), speaking time right "
                f"{100 * (sc['time_accuracy'] or 0):.1f}%; people {sc['people_real']} real, {sc['people_app']} in the app; never found: "
                f"{', '.join(sc['people_never_matched']) or 'none'}; wrong: "
                + "; ".join(f"{_c(m['time'])} {m['real']} as {m['app_means'] or m['app']} \"{m['text'][:30]}\"" for m in sc["mistakes"][:40])
                + (f"; not in the app's lines: " + "; ".join(f"{_c(m['time'])} \"{m['text'][:30]}\"" for m in sc["missing"][:10]) if sc["missing"] else ""))
            return sc
    except Exception as ex:
        print(f"[longdub] answer sheet score skipped: {type(ex).__name__}: {ex}")
    return None


def _second_listener(job, rows, wd, vocals_all, turns, label_map, source_language="en"):
    """speech_second.py: the strongest model listens to the whole voice track once; a sentence the speech recognition missed becomes
    a line, a line it clearly misheard gets the second listener's words. Both are marked 'check text'. Never fails the job."""
    try:
        import speech_second
        sub_used = bool((job.get("subtitle") or {}).get("result", {}).get("ok"))
        if not speech_second.ENABLED or not GEMINI_API_KEY or not vocals_all.exists() or sub_used or not rows:
            _speech_check_refund(job, "your own subtitle gives the words" if sub_used else "the second listen could not run on this video")
            return rows
        _mark(job, "build", 86, "Listening once more for anything missed...")
        heard = speech_second.listen(job["id"], vocals_all, wd, GEMINI_API_KEY, (job.get("analysis") or {}).get("audio_duration"),
                                     languages.get(source_language).english_name)
        if not heard.get("lines"):
            _ev(job, "second_listener", "skipped", f"no usable answer ({heard.get('model') or 'no model answered'}); the transcript stays as heard")
            _speech_check_refund(job, "the second listen gave no usable answer")
            return rows
        voiced = (lambda lo, hi: speech_second.voiced_spans(vocals_all, lo, hi)) if vocals_all.exists() else None
        plan = speech_second.compare(rows, heard["lines"], clip_end=(job.get("analysis") or {}).get("audio_duration"), voiced=voiced)
        at = None
        if turns:
            import whisper_service as ws
            at = lambda t: label_map.get(ws.speaker_at_time(t, turns))
        rows, added, changed = speech_second.apply(rows, plan, speaker_at=at)
        note = speech_second.summary(heard, added, changed)
        if plan.get("left_out"):      # what the second listener heard but was not added: too short, or no voice sounds there
            note += "; not added (too short, or no voice sounds there): " + "; ".join(f'"{t[:30]}"' for t in plan["left_out"][:8])
        try:      # one person per line: cut where the second listener heard a new sentence or a new speaker
            rows, cuts = speech_second.cut_at_sentences(rows, heard["lines"])
            if cuts:
                note += f"; {cuts} line(s) cut where a new sentence or another person starts"
        except Exception as ex:
            print(f"[longdub] sentence cut skipped: {type(ex).__name__}: {ex}")
        try:      # words heard where the second listener heard nothing at all: maybe not speech (marked, not removed)
            unheard = speech_second.mark_unheard(rows, heard["lines"])
            if unheard:
                note += f"; {len(unheard)} line(s) marked 'check text' (heard by the speech recognition only, maybe not speech): " + \
                        "; ".join(f'{speech_second.clock(r["start"])} "{str(r.get("text") or "")[:40]}"' for r in unheard[:6])
        except Exception as ex:
            print(f"[longdub] unheard check skipped: {type(ex).__name__}: {ex}")
        _ev(job, "second_listener", "ok", note[:1400])
        return rows
    except Exception as ex:
        print(f"[longdub] second listen skipped: {type(ex).__name__}: {ex}")
        _speech_check_refund(job, "the second listen could not run on this video")
        return rows


def _kept_start(raw_all, rows):
    try:
        import speech_kept
        k = speech_kept.Tracker(raw_all)
        k.check("lines built", rows)
        return k
    except Exception as ex:
        print(f"[longdub] speech check skipped: {type(ex).__name__}")
        return None


def _kept_check(kept, step, rows):
    if kept is not None:
        kept.check(step, rows)


def _kept_restore(job, kept, rows):
    """Sentences the recognition heard that one of our steps lost come back as their own line (marked 'check speaker')."""
    if kept is None:
        return rows
    try:
        import speech_kept
        rows, back = kept.restore(rows)
        note = speech_kept.summary(kept, back)
        if note:
            _ev(job, "speech_kept", "partial" if back else "info", note)
        return rows
    except Exception as ex:
        print(f"[longdub] speech restore skipped: {type(ex).__name__}: {ex}")
        return rows


def _apply_subtitle(job, rows):
    """Called by the analysis between 'build the lines' and 'translate'. Returns the rows to go on with.
    Never fails the job: a subtitle that can't be used just leaves the transcript as it is."""
    sub = job.get("subtitle")
    if not sub:
        return rows
    p = _subs_path(job)
    if not p.exists():
        return rows
    try:
        text = p.read_text(encoding="utf-8")
        new_rows, rep = subs_align.correct_rows(rows, text, sub.get("name", ""), mode=sub.get("mode", "auto"),
                                                add_missed=bool(sub.get("add_missed")), **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
        result = {k: rep.get(k) for k in ("ok", "reason", "mode", "changed", "style", "split", "added", "missed",
                                           "unmatched", "ignored_cues", "found_from", "found_to", "cues") if k in rep}
        if rep.get("ok"):
            if len(new_rows) > MAX_SEGMENTS:
                result.update({"ok": False, "reason": "too_many"})
            else:
                new_rows.sort(key=lambda r: (float(r.get("start") or 0), float(r.get("end") or 0)))
                for i, r in enumerate(new_rows):
                    r["segment_id"] = f"seg_{i}"
                rows = new_rows
        sub["result"] = result
        _ev(job, "subtitle_applied", "ok" if result.get("ok") else "partial",
            ", ".join(f"{k}={v}" for k, v in result.items()))
    except Exception as ex:
        import traceback
        print(f"[longdub] subtitle step skipped: {ex}\n{traceback.format_exc()}")
        sub["result"] = {"ok": False, "reason": "error"}
        _ev(job, "subtitle_applied", "failed", f"{type(ex).__name__}: {ex}"[:300])
    _save(job)
    return rows


# ------------------------------------------------------------- segments

def _seg_path(job):
    return _wd(job) / "segments.json"


def _write_segments(job, rows):
    p = _seg_path(job)
    # Every write uses its OWN temporary file. With one shared name, two saves at the same moment (a speaker
    # rename and a line edit, a double click) fought over it: the first rename moved the file away and the second
    # one failed with "No such file or directory", which the person saw as a server error.
    tmp = p.with_name(f"segments.{uuid.uuid4().hex[:10]}.tmp")
    try:
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass            # already renamed into place (the normal case)


def read_segments(job):
    p = _seg_path(job)
    if not p.exists():
        return []
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(value, list) and not image_unit.enabled():
            for row in value:
                if isinstance(row, dict):
                    row.pop("picture_gender_check", None)
        return value
    except Exception:
        return []


# ------------------------------------------------------------- glossary
#
# The user's own list of terms ("Neo = Ã™â€ Ã™Å Ã™Ë†"): names, places, brand and technical words that must always be written
# the same way in Arabic. The list is handed to the translation (the first one at the analysis, "Translate again" and
# the "Apply to the lines" button), only with the terms that occur in the lines being translated. Free of charge.

GLOSSARY_MAX = 60               # terms per project
GLOSSARY_TERM_MAX = 80          # characters on each side of a term
_GLOSS_SPLIT = re.compile(r"\s*(?:=>|->|\u2192|=|\t)\s*")
GLOSSARY_FIX_MAX = 60           # lines re-translated by one press of "Apply to the lines"


def parse_glossary(text):
    """'English = Arabic' per line -> ([{en, ar}], number_of_lines_that_could_not_be_read). A blank line or a line
    starting with # is ignored; a term written twice keeps its first meaning."""
    out, bad, seen = [], 0, set()
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = _GLOSS_SPLIT.split(line, maxsplit=1)
        if len(parts) != 2:
            bad += 1
            continue
        en, ar = parts[0].strip(), parts[1].strip()
        if not en or not ar or len(en) > GLOSSARY_TERM_MAX or len(ar) > GLOSSARY_TERM_MAX or not re.search(r"[A-Za-z]", en):
            bad += 1
            continue
        k = en.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append({"en": en, "ar": ar})
        if len(out) >= GLOSSARY_MAX:
            break
    return out, bad


def set_glossary(job, text):
    """Save the project's glossary. Allowed until the dubbing is confirmed. Returns (True, {glossary, bad}) or (False, (msg, status))."""
    if job.get("status") not in ("uploading", "estimated", "editing"):
        return False, ("The glossary can only be changed before the dubbing starts.", 409)
    entries, bad = parse_glossary(text)
    with _lock_for(job["id"]):
        if entries:
            job["glossary"] = entries
        else:
            job.pop("glossary", None)
    _save(job)
    _ev(job, "glossary_saved", "ok", f"{len(entries)} terms, {bad} lines not understood")
    return True, {"glossary": entries, "bad": bad}


def _gloss_has(entry, english):
    """Does this English text contain the term as a whole word (any capitals)?"""
    try:
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(entry["en"]) + r"(?![A-Za-z0-9])", english or "", re.I) is not None
    except Exception:
        return False


def _norm_ar(t):
    """Arabic for comparing: no vowel marks or tatweel, one form of alef, ya and ta marbuta."""
    t = _strip_marks(str(t or "")).replace("\u0640", "")
    for a in "\u0623\u0625\u0622\u0671":
        t = t.replace(a, "\u0627")
    return t.replace("\u0649", "\u064A").replace("\u0629", "\u0647")


def glossary_check(job, rows=None):
    """(ids of lines that do not use a glossary term they contain, ids of such lines the user wrote by hand)."""
    entries = job.get("glossary") or []
    missing, mine = [], []
    if not entries:
        return missing, mine
    for r in (rows if rows is not None else read_segments(job)):
        ar = _norm_ar(r.get("arabic_text"))
        if not ar.strip():
            continue
        for e in entries:
            if _gloss_has(e, r.get("text")) and _norm_ar(e["ar"]) not in ar:
                (mine if r.get("ar_set") else missing).append(r["segment_id"])
                break
    return missing, mine


def glossary_apply(job):
    """Translate again the lines that contain a glossary term but do not use it (lines the user typed by hand are
    left alone). Returns (True, {fixed, still, mine, remaining}) or (False, (msg, status))."""
    if job.get("status") != "editing":
        return False, ("This job is not open for editing.", 409)
    if not job.get("glossary"):
        return False, ("The glossary is empty.", 400)
    rows = read_segments(job)
    missing, mine = glossary_check(job, rows)
    todo_ids = missing[:GLOSSARY_FIX_MAX]
    by_id = {r["segment_id"]: r for r in rows}
    todo = [by_id[i] for i in todo_ids]
    before = {r["segment_id"]: r.get("arabic_text") or "" for r in todo}
    results, all_flags = {}, {}
    for i in range(0, len(todo), TRANSLATE_BATCH):
        part = todo[i:i + TRANSLATE_BATCH]
        results.update(_translate_batch(job["id"], part, job.get("glossary"), gender=_gender_args(job, rows, part), flags=all_flags, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {})))
    with _lock_for(job["id"]):
        cur = read_segments(job)          # the user may have kept typing while the AI worked: only untouched lines are replaced
        cur_by = {r["segment_id"]: r for r in cur}
        for sid, (ar, emo) in results.items():
            r = cur_by.get(sid)
            if r is None or not ar or (r.get("arabic_text") or "") != before.get(sid) or r.get("ar_set"):
                continue
            r["arabic_text"] = ar          # only the wording changes: the delivery (listened to) stays
            _apply_gender_flags([r], all_flags)
        _write_segments(job, cur)
    still, mine2 = glossary_check(job)
    fixed = max(0, len(missing) - len(still))
    _ev(job, "glossary_applied", "ok", f"{len(todo)} lines translated again, {fixed} now use the glossary, {len(still)} still do not, {len(mine2)} written by hand left alone")
    return True, {"fixed": fixed, "still": len(still), "mine": len(mine2), "remaining": max(0, len(missing) - len(todo))}


GENDER_REDO_MAX = 40      # lines translated again by one press (the page presses again until none are left)


def retranslate_for_gender(job, speaker_id):
    """The person changed a speaker's gender: translate again the lines of that speaker and the lines next to them (which may
    be said to that speaker). Lines whose Arabic the person typed are left alone. A line is done once; the page repeats the call
    until `remaining` is 0. Returns (True, {done, remaining, skipped_by_hand}) or (False, (msg, status))."""
    if job.get("status") != "editing":
        return False, ("This job is not open for editing.", 409)
    sp = next((s for s in job.get("speaker_list", []) if s.get("id") == speaker_id), None)
    if not sp:
        return False, ("Speaker not found.", 404)
    token = f"{sp.get('gender') or '?'}:{sp.get('gender_source') or ''}"
    rows = read_segments(job)
    order = sorted(rows, key=lambda r: float(r.get("start") or 0))
    near = set()
    for i, r in enumerate(order):
        if r.get("speaker_id") == speaker_id:
            for j in range(max(0, i - gender_context.CONTEXT_LINES), min(len(order), i + gender_context.CONTEXT_LINES + 1)):
                near.add(order[j]["segment_id"])
    affected = [r for r in order if r["segment_id"] in near and (r.get("text") or "").strip()]
    by_hand = sum(1 for r in affected if r.get("ar_set"))
    todo = [r for r in affected if not r.get("ar_set") and r.get("gender_redo") != token]
    part = todo[:GENDER_REDO_MAX]
    results, flags = {}, {}
    for i in range(0, len(part), TRANSLATE_BATCH):
        results.update(_translate_batch(job["id"], part[i:i + TRANSLATE_BATCH], job.get("glossary"),
                                        gender=_gender_args(job, rows, part[i:i + TRANSLATE_BATCH]), flags=flags, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {})))
    with _lock_for(job["id"]):
        cur = read_segments(job)       # the person may have kept typing meanwhile: only untouched lines are replaced
        cur_by = {r["segment_id"]: r for r in cur}
        before = {r["segment_id"]: r.get("arabic_text") or "" for r in part}
        for r0 in part:
            r = cur_by.get(r0["segment_id"])
            if r is None or r.get("ar_set") or (r.get("arabic_text") or "") != before[r0["segment_id"]]:
                continue
            got = results.get(r0["segment_id"])
            if got and got[0]:
                r["arabic_text"] = got[0]          # only the wording changes: the delivery (listened to) stays
                r["gender_redo"] = token
                _apply_gender_flags([r], flags)
        _write_segments(job, cur)
    done = len(part)
    _ev(job, "gender_retranslated", "ok", f"{sp.get('name')} is now {sp.get('gender') or 'unknown'} ({sp.get('gender_source') or 'none'}): {done} lines translated again, {by_hand} typed by hand left alone")
    return True, {"done": done, "remaining": max(0, len(todo) - done), "skipped_by_hand": by_hand}


def _speaker_genders(job):
    """{speaker name: {gender, source, uncertain}} from the speaker list (what the person chose, what was heard, or unknown)."""
    return {sp["name"]: {"gender": gender_context.clean(sp.get("gender")), "source": sp.get("gender_source") or "",
                         "uncertain": bool(sp.get("gender_uncertain", True))}
            for sp in (job.get("speaker_list") or []) if sp.get("name")}


def _gender_args(job, rows_all, batch):
    """What the translator needs to get the Arabic gender and number right for these lines (see gender_context.py)."""
    try:
        genders = _speaker_genders(job)
        roles = {sp["name"]: sp["role"] for sp in (job.get("speaker_list") or []) if sp.get("name") and sp.get("role")}
        ids = [r["segment_id"] for r in batch]
        code = languages.get(job.get("source_language")).code
        if code != "en":
            return language_prompts.gender_context(rows_all, ids, genders, code, roles=roles)
        return {"speakers": gender_context.speaker_table(genders, roles),
                "lines": gender_context.build_context(rows_all, ids, genders, roles, asked=_addressee_answers(job, rows_all, ids, genders))}
    except Exception as ex:
        print(f"[longdub] gender context skipped: {ex}")
        return None


def _addressee_answers(job, rows_all, ids, genders):
    """{segment_id: who the line is said to} from the question asked before the translation (addressee_ask.py), for the lines
    `ids` whose English is still the one that was asked about. Never raises."""
    try:
        saved = (job.get("analysis") or {}).get("addressees") or {}
        if not saved:
            return None
        names = {sp.get("id"): sp.get("name") for sp in (job.get("speaker_list") or []) if sp.get("id")}
        by_id = {r.get("segment_id"): r for r in rows_all or []}
        out = {}
        for sid in ids:
            r = by_id.get(sid) or {}
            got = addressee_ask.resolve(saved.get(sid), r.get("text"), names, genders)
            if got and not (got.get("said_to") and got["said_to"] == r.get("speaker")):     # never "said to himself"
                out[sid] = got
        return out
    except Exception as ex:
        print(f"[longdub] addressee answers skipped: {ex}")
        return None


def _ask_addressees(job, rows):
    """Before the translation (English videos): for every line that says "you" or gives a command and has no sir / ma'am / title,
    the AI reads the conversation around it and says who it is said to (addressee_ask.py). Asked once per line: a resumed run or a
    second translation uses the saved answer while the line's English is the same. Its price goes onto the job. Never raises."""
    try:
        if not addressee_ask.ENABLED or not GEMINI_API_KEY or languages.get(job.get("source_language")).code != "en":
            return 0
        an = job.setdefault("analysis", {})
        saved = dict(an.get("addressees") or {})
        genders = _speaker_genders(job)
        roles = {sp["name"]: sp["role"] for sp in (job.get("speaker_list") or []) if sp.get("name") and sp.get("role")}
        todo = []
        for r in rows:
            t = str(r.get("text") or "").strip()
            if not t or not addressee_ask.needs_question(t) or gender_context.address_cue(t):
                continue
            if gender_context._role_speaker(t, r.get("speaker"), genders, roles):
                continue
            old = saved.get(r["segment_id"])
            if old and str(old.get("text") or "").strip() == t:
                continue
            todo.append(r["segment_id"])
        if not todo:
            return 0
        _mark(job, "translate", 88, "Reading the conversation...")
        import gemini_service
        from app_state import record_gemini
        order = sorted(rows, key=lambda r: float(r.get("start") or 0))
        got = addressee_ask.ask(order, todo, GEMINI_API_KEY,
                                lambda key, payload, timeout: gemini_service.call_gemini(key, payload, timeout=timeout),
                                record=lambda data: record_gemini(job["id"], data))
        saved.update(got)
        an["addressees"] = saved
        _save(job)
        _ev(job, "addressees_asked", "ok" if len(got) == len(todo) else "partial",
            f"who each line is said to: {addressee_ask.summary(got)}" + (f"; {len(todo) - len(got)} of {len(todo)} not answered (they keep the neighbour hint)" if len(got) < len(todo) else ""))
        return len(got)
    except Exception as ex:
        print(f"[longdub] addressee question skipped: {type(ex).__name__}: {ex}")
        return 0


def _apply_gender_flags(batch, flags):
    """The translator's answer about who each line is said to, and the "check gender" mark on a line that had to guess."""
    for r in batch:
        got = (flags or {}).get(r.get("segment_id"))
        if not got:
            continue
        addressee, check = got
        if addressee:
            r["addressee"] = addressee
        if check:
            r["gender_check"] = True
        else:
            r.pop("gender_check", None)


def _detect_speaker_genders(job, rows, src):
    """Before the translation: the gender of each speaker. The person's own choice (set on the speaker panel) is kept;
    the others are heard in the separated voice, then judged by pitch. Never raises."""
    lst = job.get("speaker_list") or []
    try:
        chosen = {sp["name"]: sp["gender"] for sp in lst if sp.get("gender_source") == "chosen" and sp.get("gender")}
        segs = [{"speaker": r["speaker"], "start": r["start"], "end": r["end"]} for r in rows]
        found = gender_context.detect_genders(job["id"], src if src and Path(src).exists() else None, segs, chosen,
                                              work=_wd(job) / "gender_tmp", key=GEMINI_API_KEY)
        # What the WORDS show (names, titles, he/she, jobs) beats a voice guess; the person's own choice beats both.
        people = gender_context.read_transcript_people(job["id"], rows, GEMINI_API_KEY, source_language=languages.get(job.get("source_language")).code)
        found, roles = gender_context.combine_people(found, people)
        heard_note = ""
        # every speaker whose gender the words or the person did not settle (measured 28 Oct 2026: 20 of 20 speakers right on the two
        # test clips, about $0.04 a clip; only an unsure result is replaced, a sure one that disagrees is marked for the person)
        unsure = [n for n, info in found.items() if info.get("source") not in ("chosen", "text")]
        if unsure and src and Path(src).exists() and GEMINI_API_KEY:
            try:      # the strongest model hears these speakers in the whole scene (part of the speaker check, paid from its reserve)
                audio = speaker_vote_live._audio_b64(src, _wd(job))
                heard, h_usage = gender_context.hear_in_context(job["id"], audio, rows, unsure, GEMINI_API_KEY)
                _speaker_check_add_usage(job, h_usage)
                before = {n: dict(found[n]) for n in unsure}
                changed = gender_context.apply_context(found, heard)
                heard_note = "; heard in the scene: " + (", ".join(
                    f"{n} {heard[n]['gender']}{'' if heard[n]['sure'] else ' (not sure)'}"
                    + (f" (was {before[n].get('gender') or '?'} from {before[n].get('source') or 'none'})" if n in changed else "")
                    for n in unsure if n in heard) or "no usable answer")
            except Exception as ex:
                print(f"[longdub] hearing speakers in the scene skipped: {ex}")
        for sp in lst:
            info = found.get(sp.get("name"))
            if info:
                sp["gender"], sp["gender_source"], sp["gender_uncertain"] = info["gender"], info["source"], info["uncertain"]
            if roles.get(sp.get("name")):
                sp["role"] = roles[sp["name"]]
        _ev(job, "speaker_genders", "ok", (", ".join(f"{sp.get('name')}={sp.get('gender') or '?'}({sp.get('gender_source') or 'none'}"
                                                     f"{', unsure' if sp.get('gender_uncertain') else ''})" for sp in lst) + heard_note)[:1400])
    except Exception as ex:
        print(f"[longdub] speaker gender skipped: {ex}")


def _translate_batch(job_id, batch, glossary=None, paces=None, gender=None, flags=None, _again=True, source_language="en"):
    """Returns {segment_id: (arabic, emotion)} for the batch, {} on failure. glossary = the project's term list:
    only the terms that really occur in this batch's English are sent to the translator. gender = what _gender_args built;
    flags (a dict, filled in) gets {segment_id: (addressee, gender_check)}."""
    import gemini_service
    from models import Segment
    segs = [Segment(segment_id=r["segment_id"], start=r["start"], end=r["end"], speaker=r["speaker"],
                    text=r["text"]) for r in batch]
    hits = []
    for e in glossary or []:
        if any(_gloss_has(e, r.get("text")) for r in batch):
            hits.append(e)
    for attempt in range(2):
        try:
            picture_context = _picture_context(_JOBS.get(job_id) or {}, batch)
            res = gemini_service.translate_segments(job_id, segs, GEMINI_API_KEY, glossary=hits or None,
                                                      paces={k: v for k, v in (paces or {}).items() if k in {x["segment_id"] for x in batch}} or None,
                                                      gender=gender, source_language=source_language, **({"picture_context": picture_context} if picture_context else {}))
            if isinstance(res, dict) and res.get("status") == "success":
                out = {}
                for it in res.get("translated_segments", []):
                    if isinstance(it, dict) and it.get("segment_id"):
                        # the text alone never decides a speed: pacing words are dropped here, only listening may add one
                        out[str(it["segment_id"])] = (str(it.get("arabic_text") or "").strip(),
                                                      emotion_listen.merge(str(it.get("emotion") or "neutral"), None, "unknown"))
                        if flags is not None and gender:
                            flags[str(it["segment_id"])] = gender_context.read_flags(it)
                if flags is not None and gender:
                    _settle_addressees(job_id, batch, gender, glossary, paces, flags, out, _again, source_language=source_language)
                if _again:          # (not again for a line the addressee check had translated a second time: it is in this batch)
                    _check_tashkeel(job_id, out, gender)
                return out
        except Exception as ex:
            print(f"[longdub] translate batch failed (attempt {attempt + 1}): {ex}")
        time.sleep(3)
    return {}


TASHKEEL_CHECK = os.environ.get("LONGDUB_TASHKEEL_CHECK", "1").strip() != "0"     # "0": the translator's marks are used as they come
TASHKEEL_CHECK_MAX_SHARE = 0.4      # a proofread line that changes more than this share of its words is not taken (it was re-vowelled, not corrected)
_TASHKEEL_LOG = {}                  # job id -> [(segment id, old word, new word)], read by _translate_all for the job's log
_WORD_SPLIT = re.compile(r"(\s+)")
_PROTECTED_END = ("\u062a", "\u0643")      # ت, ك: their last vowel says who speaks / who is spoken to (قلتَ/قلتِ, لَكَ/لَكِ)


def _last_letter_re():
    return re.compile("([\u0621-\u064A\u0671-\u06D3])([" + _MARKS + "]*)([^\u0621-\u064A\u0671-\u06D3]*)$")     # (_MARKS is defined further down)


def _last_letter_marks(word):
    """(last Arabic letter, the marks on it) of a word that may end in punctuation."""
    m = _last_letter_re().search(word)
    return (m.group(1), "".join(sorted(m.group(2)))) if m else ("", "")


def _with_ending_of(new, old):
    """`new` with the marks on its last letter taken from `old` (same letters)."""
    m, k = _last_letter_re().search(new), _last_letter_re().search(old)
    if not m or not k:
        return old
    return new[:m.start(2)] + k.group(2) + new[m.end(2):]


def _merge_proofread(old, new, speaker_gender=None, addressee=None):
    """The translator's line with the proofreader's corrections, word by word. A word is taken only when its letters are the
    same. The ENDING (the marks on the last letter) is the translator's: the proofreader may add one where there was none,
    never change one (the grammatical ending can be read two ways in many lines and the proofreader changed its mind from one
    run to the next; a final ت / ك / أنت says who speaks and who is spoken to; the spoken stop form is made later, arabic_waqf).
    A line whose words do not line up, that would change the gender of who speaks or is spoken to, or that changes too many
    words, is kept as it was. Returns (text, [(old word, new word)])."""
    a, b = _WORD_SPLIT.split(old or ""), _WORD_SPLIT.split(new or "")
    if len(a) != len(b) or not _same_letters(old, new):
        return old, []
    out, changes = [], []
    for x, y in zip(a, b):
        if x == y or not y.strip() or not _same_letters(x, y) or x.strip() != x:
            out.append(x)
            continue
        lx, mx = _last_letter_marks(x)
        ly, my = _last_letter_marks(y)
        bare = _strip_marks(x).strip("\u060c\u061b\u061f.,!?:;\"'\u00ab\u00bb()")
        if bare[:1] in ("\u0648", "\u0641") and _strip_marks(bare[1:]) in ("\u0623\u0646\u062a", "\u0627\u0646\u062a"):
            bare = bare[1:]
        if re.match("(?:[\u0648\u0641][\u064b-\u0652]*)?\u0627[\u064f\u0650]", x):
            out.append(x)           # a command that starts with a plain alif keeps the translator's vowels (it follows the alif rule;
            continue                # the proofreader once made «اِخْرَسْ» «اُخْرُسْ», a verb that does not exist)
        if mx != my and (mx or lx in _PROTECTED_END or bare in ("\u0623\u0646\u062a", "\u0627\u0646\u062a")):
            y = _with_ending_of(y, x)          # the ending stays the translator's; a correction inside the word is still taken
            if y == x:
                out.append(x)
                continue
        out.append(y)
        changes.append((x, y))
    words = sum(1 for w in a if w.strip() and _AR_LETTER.search(w))
    if not changes or len(changes) > max(2, int(TASHKEEL_CHECK_MAX_SHARE * words)):
        return old, []
    text = "".join(out)
    if arabic_rewrite_guard.conflict(old, text, speaker_gender, addressee):
        return old, []
    return text, changes


def _check_tashkeel(job_id, out, gender=None):
    """After the translation: a second, separate request proofreads the vowel marks the translator wrote (it sometimes
    writes «المَكَالَمَة» for «المُكَالَمَة» in one line and right in the next). Only corrections that pass _merge_proofread are
    taken. Changes `out` {segment_id: (arabic, emotion)} in place. Never raises; with no answer the lines stay as they are."""
    if not TASHKEEL_CHECK or not GEMINI_API_KEY:
        return
    try:
        import gemini_service
        items = [{"segment_id": sid, "arabic_text": ar} for sid, (ar, _emo) in out.items() if ar and _MARK_RE.search(ar)]
        got = gemini_service.check_tashkeel_lines(job_id, items, GEMINI_API_KEY) if items else None
        lines = (gender or {}).get("lines") or {}
        for sid, new in (got or {}).items():
            if sid not in out or not new:
                continue
            ar, emo = out[sid]
            ctx = lines.get(sid) or {}
            addressee = ctx.get("addressee_is") if ctx.get("addressee_is") in ("male", "female") else None
            fixed, changes = _merge_proofread(ar, new, ctx.get("speaker_gender") if ctx.get("speaker_gender") in ("male", "female") else None, addressee)
            if changes:
                out[sid] = (fixed, emo)
                _TASHKEEL_LOG.setdefault(job_id, []).extend((sid, x, y) for x, y in changes)
    except Exception as ex:
        print(f"[longdub] tashkeel check skipped: {type(ex).__name__}: {ex}")


def _settle_addressees(job_id, batch, gender, glossary, paces, flags, out, again, source_language="en"):
    """A line that says "sir" / "ma'am", or says "Your Honor" to a known judge, has a CERTAIN addressee (see gender_context.build_context).
    If the translator's answer names someone else, the line is translated once more; if it still does, it gets the "check gender" mark."""
    lines = (gender or {}).get("lines") or {}
    wrong = [r for r in batch if lines.get(r["segment_id"], {}).get("addressee_is")
             and r["segment_id"] in flags and flags[r["segment_id"]][0] != lines[r["segment_id"]]["addressee_is"]]
    if not wrong:
        return
    if again:
        sub = {}
        got = _translate_batch(job_id, wrong, glossary, paces, gender=gender, flags=sub, _again=False, source_language=source_language)
        for r in wrong:
            sid = r["segment_id"]
            if sid in got and got[sid][0] and sid in sub:
                out[sid], flags[sid] = got[sid], sub[sid]
    for r in wrong:
        sid = r["segment_id"]
        if flags[sid][0] != lines[sid]["addressee_is"]:
            flags[sid] = (lines[sid]["addressee_is"], True)       # still disagrees: a person looks at it


def _row_paces(rows, source_language="en"):
    """{segment_id: "slow" | "normal" | "fast" | "unknown"}: how fast the speaker really speaks in each line (measured, see delivery.py)."""
    if languages.get(source_language).code != "en":
        return {str(r.get("segment_id")): "unknown" for r in rows}
    order = sorted(rows, key=lambda r: float(r.get("start") or 0))
    return {r["segment_id"]: delivery.pace(order, i) for i, r in enumerate(order)}


def _ground_rows(rows, source_language="en"):
    """A speed tag of the delivery (rushed, very fast, slowly, drawn out) must agree with the measured pace of the speaker: the AI reads the
    text only and calls a frightened sentence "rushed" even when the speaker is slow. A delivery the user picked is never touched.
    Returns the number of lines changed; never raises."""
    changed = 0
    try:
        paces = _row_paces(rows, source_language=source_language)
        for r in rows:
            if r.get("emotion_set"):
                continue
            new = delivery.ground(r.get("emotion"), paces.get(r["segment_id"], "unknown"))
            if new != r.get("emotion"):
                r["emotion"] = new
                changed += 1
    except Exception as ex:
        print(f"[longdub] delivery grounding skipped: {ex}")
    return changed


def ground_emotions(job):
    """_ground_rows for the saved lines of a job (run before the price is fixed, so the price already counts the final tags)."""
    try:
        rows = read_segments(job)
        before = {r["segment_id"]: r.get("emotion") for r in rows}
        n = _ground_rows(rows, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
        if not n:
            return 0
        with _lock_for(job["id"]):
            fresh = {x["segment_id"]: x for x in read_segments(job)}
            for r in rows:
                f = fresh.get(r["segment_id"])
                if f is not None and not f.get("emotion_set") and f.get("emotion") == before.get(r["segment_id"]):
                    f["emotion"] = r["emotion"]
            _write_segments(job, [fresh[r["segment_id"]] for r in rows if r["segment_id"] in fresh])
        _ev(job, "delivery_grounding", "ok", f"{n} speed tag(s) matched to the measured pace of the speaker")
        return n
    except Exception as ex:
        print(f"[longdub] delivery grounding failed: {ex}")
        return 0


def _listen_and_merge(job, rows, wd=None, selected_ids=None, vocals_all=None):
    """The delivery of the automatic lines (never a line whose delivery the user picked): the AI LISTENS to the isolated voice of each
    line (emotion_listen), the text guess only fills in where listening gave nothing, and a speed tag (slowly / rushed) is added only
    when the listener (high confidence) and the measured pace of the speaker agree and it fits the emotion. The cost of listening is part
    of the dubbing price (no separate charge). selected_ids = only these lines (an edit); all rows are still sent as text context.
    Changes the rows in place; never raises; returns the number of lines that were really listened to."""
    try:
        wd = wd or job_dir(job["id"])
        vocals = wd / "vocals_mono.wav"
        if not vocals.exists() and vocals_all is not None:
            try:
                ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(vocals_all), "-ac", "1", "-ar", str(SAMPLE_RATE),
                                         "-acodec", "pcm_s16le", str(vocals)])
            except Exception as ex:
                print(f"[longdub] could not make the mono voices copy for the emotion check: {ex}")
        heard = {}
        if vocals.exists() and GEMINI_API_KEY:
            heard = emotion_listen.listen(job["id"], rows, vocals, GEMINI_API_KEY, cache_dir=wd / "emotion_listen_cache",
                                          max_workers=2, selected_ids=selected_ids, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {})) or {}
        paces = _row_paces(rows, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
        import inworld_service
        fallbacks, acted = set(), 0
        for r in rows:
            sid = r.get("segment_id")
            if r.get("emotion_set") or (selected_ids is not None and sid not in selected_ids):
                continue
            r["emotion"] = emotion_listen.merge(r.get("emotion"), heard.get(sid), paces.get(sid, "unknown"))
            ev_ = heard.get(sid) if isinstance(heard.get(sid), dict) else {}
            if ev_.get("direction") and ev_.get("confidence") in ("high", "medium"):
                # The acting note heard in the original voice goes to the Arabic voice (inworld_service.row_tag), 1.96.0.
                r["acting"] = ev_["direction"]
                r["acting_for"] = inworld_service.acting_key(r)
                acted += 1
            else:
                r.pop("acting", None)
                r.pop("acting_for", None)
            if sid not in heard:  # even a weak audio answer keeps precedence; never replace a chosen style
                hint = _picture_mood(job, r)
                if hint:
                    r["emotion"] = hint
            try:
                dur_ = float(r["end"]) - float(r["start"])
            except Exception:
                dur_ = 0.0
            if sid not in heard and 0.3 <= dur_ <= 30:
                fallbacks.add(sid)
        _ev(job, "emotions", "partial" if fallbacks else "ok", emotion_listen.summary(rows, heard, fallbacks)[:540] + f" Acting notes: {acted}.")
        return len(heard)
    except Exception as ex:
        print(f"[longdub] emotion listening skipped: {ex}")
        return 0


def _translate_all(job, rows):
    total = len(rows)
    missing = 0
    _ask_addressees(job, rows)          # who each "you" / command is said to, read from the conversation (English videos)
    paces = _row_paces(rows, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
    for i in range(0, total, TRANSLATE_BATCH):
        batch = rows[i:i + TRANSLATE_BATCH]
        _mark(job, "translate", 88 + int(10 * i / max(1, total)), f"Translating to Arabic ({min(i + TRANSLATE_BATCH, total)} of {total} lines)...")
        flags = {}
        got = _translate_batch(job["id"], batch, job.get("glossary"), paces=paces, gender=_gender_args(job, rows, batch), flags=flags, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
        _apply_gender_flags(batch, flags)
        for r in batch:
            if r["segment_id"] in got and got[r["segment_id"]][0]:
                r["arabic_text"], r["emotion"] = got[r["segment_id"]]
            else:
                missing += 1
    _ground_rows(rows, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
    fixed = _TASHKEEL_LOG.pop(job["id"], [])
    if TASHKEEL_CHECK:
        _ev(job, "tashkeel_checked", "ok", f"{len(fixed)} word(s) in {len({sid for sid, _x, _y in fixed})} line(s) corrected"
            + ("".join(f"; {sid} \u00ab{x}\u00bb -> \u00ab{y}\u00bb" for sid, x, y in fixed[:60]) if fixed else ""))
    if missing:
        job.setdefault("warnings", []).append(
            f"{missing} line(s) could not be translated automatically. Please type the Arabic for them, or use 'Translate again'.")


MAX_TEXT_LEN = 2000


# ------------------------------------------------------------- tashkeel
#
# Before the price is fixed (and again when the user confirms) every Arabic word
# that has no tashkeel (vowel marks) gets it. Words that already carry marks are
# never touched, and the AI's answer is accepted word by word only when the
# letters are exactly the ones the user had.

TASHKEEL_BATCH = 25
_MARKS = "\u064B\u064C\u064D\u064E\u064F\u0650\u0651\u0652\u0653\u0654\u0655\u0670"
_AR_LETTER = re.compile("[\u0621-\u064A\u0671-\u06D3]")
_MARK_RE = re.compile("[" + _MARKS + "]")


def _strip_marks(t):
    return _MARK_RE.sub("", t)


def _same_letters(a, b):
    """Same letters, ignoring marks and the hamza on an alef (a diacritizer
    restoring \u0623/\u0625 for a bare alef is correct spelling, not a change of word)."""
    def norm(t):
        return _strip_marks(t).replace("\u0623", "\u0627").replace("\u0625", "\u0627").replace("\u0622", "\u0627").replace("\u0671", "\u0627")
    return norm(a) == norm(b)


def _word_needs_tashkeel(w):
    """An Arabic word (2+ letters) that has no vowel mark at all."""
    return len(_AR_LETTER.findall(w)) >= 2 and not _MARK_RE.search(w)


# 1.119.4: the Tashkeel BUTTON also completes a word that carries only some of its marks (Ali, 11 Dec 2026: he set the ending of
# a word, pressed the button and nothing happened, because one mark made the word count as done). The automatic pass is unchanged.
_ALEF_LIKE = set("\u0627\u0622\u0671\u0649")        # alef, alef madda, alef wasla, alef maqsura: never carry a vowel of their own
_NORM_ALEF = str.maketrans({"\u0623": "\u0627", "\u0625": "\u0627", "\u0622": "\u0627", "\u0671": "\u0627"})
TASHKEEL_COMPLETE = "tashkeel_complete"              # what the buttons answer when every word already has its tashkeel


def _units(word):
    """[[character, its marks]] of a word: every mark is attached to the character before it."""
    out = []
    for ch in word:
        if _MARK_RE.match(ch) and out:
            out[-1][1] += ch
        else:
            out.append([ch, ""])
    return out


def _missing_marks(word):
    """How many letters of a word lack a mark they would carry in full tashkeel. Letters that are left bare in full tashkeel are
    not counted: alef forms, the waw of a long u after damma, the yaa of a long i after kasra, and the lam of the article."""
    letters = [u for u in _units(word) if _AR_LETTER.match(u[0]) and u[0] != "\u0640"]
    missing = 0
    for i, (ch, mk) in enumerate(letters):
        if mk or ch in _ALEF_LIKE:
            continue
        prev = letters[i - 1][1] if i else ""
        if (ch == "\u0648" and "\u064F" in prev) or (ch == "\u064A" and "\u0650" in prev):
            continue
        if ch == "\u0644" and 0 < i <= 3 and letters[i - 1][0] in ("\u0627", "\u0671"):
            continue
        missing += 1
    return missing


def _word_partial(w):
    """An Arabic word that carries some marks but clearly not all (two or more letters still lack theirs)."""
    return len(_AR_LETTER.findall(w)) >= 2 and bool(_MARK_RE.search(w)) and _missing_marks(w) >= 2


def button_needs_tashkeel(text):
    """True when the Tashkeel button has something to do on this line: a word without marks, or one with only some."""
    return any(_word_needs_tashkeel(w) or _word_partial(w) for w in (text or "").split())


def _complete_word(mine, theirs):
    """`mine` with the marks of `theirs` added on the letters that have none; every mark of `mine` stays. None when the letters differ."""
    a, b = _units(mine), _units(theirs)
    if len(a) != len(b) or any(x[0].translate(_NORM_ALEF) != y[0].translate(_NORM_ALEF) for x, y in zip(a, b)):
        return None
    # a bare alef the AI wrote with its hamza (أ / إ) takes the hamza: correct spelling, as for words that had no marks
    return "".join((y[0] if x[0] == "\u0627" and y[0] in "\u0623\u0625" else x[0]) + (x[1] or y[1]) for x, y in zip(a, b))


def needs_tashkeel(text):
    """True when the automatic pass (price / confirm) should add tashkeel to this line. A line that already carries
    tashkeel (added by the user, by the Tashkeel button or by the translation) is left exactly as it is."""
    t = text or ""
    if _MARK_RE.search(t):
        return False
    return any(_word_needs_tashkeel(w) for w in t.split())


def tashkeel_line(job, segment_id):
    """The Tashkeel button of one line: adds tashkeel to every word of the Arabic text that has none (words that
    already have it are kept). Returns (ok, message, arabic_text). Nothing is charged."""
    import gemini_service
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None
    rows = read_segments(job)
    r = next((x for x in rows if x["segment_id"] == segment_id), None)
    if not r:
        return False, "Line not found.", None
    text = (r.get("arabic_text") or "").strip()
    if not text:
        return False, "There is no Arabic text on this line yet.", None
    if not button_needs_tashkeel(text):
        return True, TASHKEEL_COMPLETE, r["arabic_text"]          # already fully marked: nothing to do (the page says so)
    got = None
    for attempt in range(2):
        try:
            got = gemini_service.add_tashkeel_lines(job["id"], [{"segment_id": segment_id, "arabic_text": text}], GEMINI_API_KEY, complete=True)
        except Exception as ex:
            print(f"[longdub] tashkeel button failed (attempt {attempt + 1}): {ex}")
            got = None
        if got is not None:
            break
        time.sleep(1.5)
    if got is None:
        return False, "We couldn't add the diacritics just now. Please try again in a moment.", None
    new = merge_tashkeel(text, got.get(segment_id, ""), complete=True)
    if new == text:
        return False, "The diacritics could not be added to this line. Please try again.", None
    with _lock_for(job["id"]):
        fresh = read_segments(job)
        row = next((x for x in fresh if x["segment_id"] == segment_id), None)
        if row is None:
            return False, "Line not found.", None
        if (row.get("arabic_text") or "").strip() != text:      # the user kept typing meanwhile: keep their text
            return False, "The line was changed while the diacritics were being added. Please try again.", None
        row["arabic_text"] = new
        _write_segments(job, fresh)
    return True, "", new


def merge_tashkeel(original, returned, complete=False):
    """Original text with tashkeel taken from `returned` for the words that
    had none (and, with complete=True, the missing marks of the words that had
    only some). Returns the new text (== original when nothing could be used)."""
    parts = re.split(r"(\s+)", original)
    words = [x for x in returned.split()] if isinstance(returned, str) else []
    toks = [x for x in parts[0::2] if x != ""]
    if len(words) != len(toks):
        return original
    it = iter(words)
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1 or part == "":
            out.append(part)
            continue
        cand = next(it)
        if _word_needs_tashkeel(part) and _same_letters(cand, part) and _MARK_RE.search(cand):
            out.append(cand)
        elif complete and _word_partial(part) and _same_letters(cand, part):
            out.append(_complete_word(part, cand) or part)
        else:
            out.append(part)
    return "".join(out)


def ensure_tashkeel(job):
    """Adds tashkeel to every line that lacks it. Returns (lines_changed, None)
    or (0, error message) when the AI service did not answer (nothing changed)."""
    import gemini_service
    ground_emotions(job)          # before the price is fixed: the speed tags agree with the measured pace of the speaker
    rows = read_segments(job)
    todo = [r for r in rows if (r.get("arabic_text") or "").strip() and needs_tashkeel(r["arabic_text"])]
    if not todo:
        return 0, None
    changed = 0
    unresolved = 0
    for i in range(0, len(todo), TASHKEEL_BATCH):
        batch = todo[i:i + TASHKEEL_BATCH]
        got = None
        for attempt in range(2):
            try:
                got = gemini_service.add_tashkeel_lines(
                    job["id"], [{"segment_id": r["segment_id"], "arabic_text": r["arabic_text"]} for r in batch], GEMINI_API_KEY)
            except Exception as ex:
                print(f"[longdub] tashkeel batch failed (attempt {attempt + 1}): {ex}")
                got = None
            if got is not None:
                break
            time.sleep(2)
        if got is None:
            _ev(job, "tashkeel", "failed", f"the AI service did not answer for {len(batch)} lines")
            return 0, "We couldn't add the diacritics just now. Nothing was charged. Please try again in a moment."
        for r in batch:
            new = merge_tashkeel(r["arabic_text"], got.get(r["segment_id"], ""))
            if new != r["arabic_text"]:
                r["arabic_text"] = new
                changed += 1
            if needs_tashkeel(r["arabic_text"]):
                unresolved += 1
    if changed:
        with _lock_for(job["id"]):
            fresh = {x["segment_id"]: x for x in read_segments(job)}
            for r in todo:
                if r["segment_id"] in fresh and fresh[r["segment_id"]].get("arabic_text") != r["arabic_text"]:
                    fresh[r["segment_id"]]["arabic_text"] = r["arabic_text"]
            _write_segments(job, [fresh[x["segment_id"]] for x in rows if x["segment_id"] in fresh])
    _ev(job, "tashkeel", "ok" if not unresolved else "partial",
        f"{changed} of {len(todo)} lines got tashkeel" + (f", {unresolved} still have words without" if unresolved else ""))
    return changed, None


MIN_LINE_SEC = 0.3        # shortest line the editor allows
MAX_LINE_SEC = 60.0       # longest line the editor allows
NEW_LINE_SEC = 2.0        # default length of a line the user inserts
OVERLAP_OK = 0.05         # two lines may not overlap by more than this


def _fmt_t(sec):
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    return f"{m}:{sec - 60 * m:04.1f}"


def _total_secs(job):
    return float((job.get("analysis") or {}).get("audio_duration") or job.get("duration") or 0)


def _by_start(rows):
    """Rows in time order (rows that start together keep their order)."""
    return [r for _, r in sorted(enumerate(rows), key=lambda p: (float(p[1].get("start") or 0), p[0]))]


def _time_error(rows, seg_id, start, end, total):
    """Why (start, end) can't be this line's time, or None when it can."""
    if start < 0:
        return "A line can't start before the beginning of the video."
    if total and end > total + 0.01:
        return f"A line can't end after the end of the video ({_fmt_t(total)})."
    if end - start < MIN_LINE_SEC:
        return f"A line must be at least {MIN_LINE_SEC:g} seconds long."
    if end - start > MAX_LINE_SEC:
        return f"A line can be at most {MAX_LINE_SEC:g} seconds long. Split it into two lines."
    for o in rows:
        if o.get("segment_id") == seg_id:
            continue
        ov = min(end, float(o["end"])) - max(start, float(o["start"]))
        if ov > OVERLAP_OK:
            return (f"This time overlaps another line ({_fmt_t(o['start'])} Ã¢â‚¬â€œ {_fmt_t(o['end'])}). "
                    "Change that line's time first, or choose a free gap.")
    return None


def clean_emotion(value):
    """Only known delivery words are kept (at most 3, comma separated); anything
    else, or an empty value, becomes 'neutral'."""
    import inworld_service
    from config import CANONICAL_EMOTIONS
    allowed = set(CANONICAL_EMOTIONS) | set(inworld_service.INWORLD_EXTRA_TAGS)
    kept = []
    for p in str(value or "").lower().split(","):
        p = " ".join(p.split())
        if p in allowed and p not in kept:
            kept.append(p)
    kept = [p for p in kept if p != "neutral"] or ["neutral"]
    return ", ".join(kept[:3])


def update_segments(job, edits):
    """edits = [{segment_id, text?, arabic_text?, speaker_id?, emotion?, waqf?}]. The
    text, the speaker and the emotion of a line are saved here; times, inserting and deleting
    lines have their own calls (set_line_time, insert_line, delete_line)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing."
    with _lock_for(job["id"]):
        rows = read_segments(job)
        by_id = {r["segment_id"]: r for r in rows}
        sp_names = {sp["id"]: sp["name"] for sp in job.get("speaker_list", [])}
        changed = 0
        for e in edits or []:
            r = by_id.get(str(e.get("segment_id", "")))
            if not r:
                continue
            if e.get("speaker_id") in sp_names and e["speaker_id"] != r.get("speaker_id"):
                r["speaker_id"] = e["speaker_id"]
                r["speaker"] = sp_names[e["speaker_id"]]
                _clear_speaker_review(r)
                changed += 1
            if isinstance(e.get("text"), str):
                if e["text"][:MAX_TEXT_LEN] != r.get("text"):
                    _clear_picture_advice(r)      # (only the picture's marks; the audio review stays)
                    for k in line_tidy.CUT_FIELDS:      # the person edited the words: the "check the cut" mark is done
                        r.pop(k, None)
                    r.pop("text_check", None)       # ... and so is "check text"
                    r.pop("text_first", None)
                r["text"] = e["text"][:MAX_TEXT_LEN]
                changed += 1
            if e.get("gender_ok") is True and r.get("gender_check"):       # "the gender in this Arabic line is right" (pressed on the mark)
                r.pop("gender_check", None)
                changed += 1
            if e.get("text_ok") is True and r.get("text_check"):       # "these words are right" (pressed on the mark)
                r.pop("text_check", None)
                r.pop("text_first", None)
                changed += 1
            if e.get("cut_ok") is True and r.get("cut_check"):       # "this cut is right" (pressed on the mark)
                for k in line_tidy.CUT_FIELDS:
                    r.pop(k, None)
                changed += 1
            if isinstance(e.get("arabic_text"), str):
                new_ar = e["arabic_text"][:MAX_TEXT_LEN]
                if new_ar != (r.get("arabic_text") or ""):
                    r["ar_set"] = True          # typed by the user: the glossary check leaves this line alone
                    r.pop("gender_check", None)     # the person wrote the Arabic: the "check gender" mark is done
                r["arabic_text"] = new_ar
                changed += 1
            if isinstance(e.get("waqf"), str):
                import arabic_waqf
                w = arabic_waqf.clean_mode(e["waqf"])
                if w != r.get("waqf", "auto"):
                    r["waqf"] = w
                    changed += 1
            if isinstance(e.get("emotion"), str):
                emo = clean_emotion(e["emotion"])
                if emo != r.get("emotion"):
                    r["emotion"] = emo
                    r["emotion_set"] = True
                    changed += 1
        if changed:
            _refresh_picture_speakers(job, rows)
            _write_segments(job, rows)
    return True, changed


UNHEARD_SHARE = 0.3       # a line with less than this share of its time overlapping speech the AI heard counts as "not heard by the AI"


def _speech_spans(job):
    """Where the AI heard words (written at analysis). None for a job that has no such map."""
    p = _wd(job) / "speech_spans.json"
    if not p.exists():
        return None
    try:
        sp = sorted((float(a), float(z)) for a, z in json.loads(p.read_text(encoding="utf-8")))
        return sp
    except Exception:
        return None


def unheard_ids(job, rows):
    """Ids of the lines whose time range holds (almost) no speech the AI heard: lines the user added or
    timed by hand where the AI found nothing. (Empty for jobs made before the speech map existed.)"""
    import bisect
    spans = _speech_spans(job)
    if spans is None:
        return set()
    starts = [a for a, _ in spans]
    out = set()
    for r in rows:
        try:
            a, b = float(r["start"]), float(r["end"])
        except Exception:
            continue
        dur = max(0.001, b - a)
        covered = 0.0
        i = max(0, bisect.bisect_left(starts, a - 90.0))
        while i < len(spans) and spans[i][0] < b:
            covered += max(0.0, min(spans[i][1], b) - max(spans[i][0], a))
            i += 1
        if min(covered, dur) / dur < UNHEARD_SHARE:
            out.add(r.get("segment_id"))
    return out


# A small playable copy of the original for the "Enter man." player: any browser can play it and seek in it,
# whatever the original format (MKV, AVI ...). Made the first time the player is opened; removed when the project is saved.
_PREVIEW_LOCKS = {}
_PREVIEW_SEM = threading.Semaphore(2)


def preview_path(job):
    return _wd(job) / ("preview.mp4" if job.get("has_video") else "preview.m4a")


def ensure_preview(job):
    """Returns (path, None) or (None, (message, http_status))."""
    if job.get("status") != "editing":
        return None, ("The player is available while you review a project.", 409)
    if not has_media(job):
        return None, ("Your video is not on our servers right now. Choose the file in the player, or attach it to the project.", 409)
    wd = _wd(job)
    src = wd / f"src{job['ext']}"
    if not src.exists():
        return None, ("Your video is not on our servers right now.", 409)
    out = preview_path(job)
    if out.exists() and out.stat().st_size > 1000 and out.stat().st_mtime >= src.stat().st_mtime:
        return out, None
    with _LOCK:
        lk = _PREVIEW_LOCKS.setdefault(job["id"], threading.Lock())
    with lk:
        if out.exists() and out.stat().st_size > 1000:
            return out, None
        tmp = wd / ("preview.tmp.mp4" if job.get("has_video") else "preview.tmp.m4a")
        with _PREVIEW_SEM:
            try:
                if job.get("has_video"):
                    cmd = ["ffmpeg", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                           "-vf", "scale='min(640,iw)':-2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                           "-g", "24", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                           "-movflags", "+faststart", str(tmp)]
                else:
                    cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                           "-movflags", "+faststart", str(tmp)]
                ffmpeg_utils.run_ffmpeg(cmd)
                os.replace(tmp, out)
            except Exception as ex:
                print(f"[longdub] player copy failed for {job['id']}: {ex}")
                try:
                    tmp.unlink()
                except Exception:
                    pass
                return None, ("We couldn't prepare the player for this file. Please try again.", 500)
    return out, None


def set_line_time(job, segment_id, start, end, manual=False):
    """Change when one line starts and ends (to the millisecond). manual=True
    means the user set the times by ear with the player. Returns (ok, message, rows)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None
    try:
        start, end = round(float(start), 3), round(float(end), 3)
    except (TypeError, ValueError):
        return False, "Enter the times as numbers (for example 1:23.5 or 83.5).", None
    if not (math.isfinite(start) and math.isfinite(end)):
        return False, "Enter the times as numbers (for example 1:23.5 or 83.5).", None
    total = _total_secs(job)
    if total and end > total and end - total <= 0.01:
        end = round(total, 3)
    with _lock_for(job["id"]):
        rows = read_segments(job)
        r = next((x for x in rows if x["segment_id"] == segment_id), None)
        if not r:
            return False, "Line not found.", None
        err = _time_error(rows, segment_id, start, end, total)
        if err:
            return False, err, None
        if not r.get("manual_time") and not r.get("added"):
            r.setdefault("source_start", r["start"])
            r.setdefault("source_end", r["end"])
        r["start"], r["end"] = start, end
        _clear_speaker_review(r)
        if manual:
            r["manual_time"] = True
        rows = _by_start(rows)
        _refresh_picture_speakers(job, rows)
        _write_segments(job, rows)
    _ev(job, "line_time_changed", "ok", f"{segment_id} -> {start}-{end}" + (" (set by ear with the player)" if manual else ""))
    return True, "", rows


def _new_segment_id(job, rows):
    top = -1
    for r in rows:
        m = re.fullmatch(r"seg_(\d+)", str(r.get("segment_id", "")))
        if m:
            top = max(top, int(m.group(1)))
    n = max(int(job.get("seg_counter") or 0), top + 1)
    job["seg_counter"] = n + 1
    return f"seg_{n}"


def insert_line(job, after_id):
    """Add an empty line right after the given line, in the free time between
    it and the next line. Returns (ok, message, rows, new_segment_id)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None, None
    total = _total_secs(job)
    with _lock_for(job["id"]):
        rows = read_segments(job)
        if len(rows) >= MAX_SEGMENTS:
            return False, f"A project can have at most {MAX_SEGMENTS} lines.", None, None
        idx = next((i for i, x in enumerate(rows) if x["segment_id"] == after_id), None)
        if idx is None:
            return False, "Line not found.", None, None
        a = rows[idx]
        a_end = float(a["end"])
        later = [float(o["start"]) for o in rows if o is not a and float(o["start"]) >= a_end - OVERLAP_OK
                 and float(o["start"]) > float(a["start"])]
        limit = min(later) if later else total
        start = round(a_end, 2)
        end = round(min(start + NEW_LINE_SEC, limit), 2)
        if end - start < MIN_LINE_SEC:
            return False, ("There is no free time after this line for a new one. Shorten this line's time (or the next "
                           "line's) first, then insert."), None, None
        err = _time_error(rows, "", start, end, total)
        if err:
            return False, err, None, None
        sid = _new_segment_id(job, rows)
        rows.insert(idx + 1, {
            "segment_id": sid, "start": start, "end": end, "text": "", "arabic_text": "",
            "speaker": a.get("speaker"), "speaker_id": a.get("speaker_id"), "gender": a.get("gender") or "male",
            "emotion": "neutral", "words": [], "added": True})
        rows = _by_start(rows)
        _write_segments(job, rows)
    _save(job)
    _ev(job, "line_inserted", "ok", f"{sid} after {after_id} at {start}-{end}")
    return True, "", rows, sid


def _split_plan(row, position):
    """Where to cut a line's English text. Returns (plan, None) or (None, message).
    The cut is moved to the nearest gap between two words; the two new times come
    from the recognised word times when they still match the text, otherwise from
    how far into the text the cut is."""
    text = str(row.get("text") or "")
    toks = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
    if len(toks) < 2:
        return None, "This line has only one word, so it can't be split."
    try:
        pos = int(position)
    except (TypeError, ValueError):
        pos = -1
    if pos <= 0 or pos >= len(text.rstrip()):
        return None, "Click in the English text, between the words where the second part starts, then press Split."
    k = sum(1 for (s, e) in toks if e <= pos)
    for (s, e) in toks:
        if s < pos < e and (pos - s) > (e - pos):
            k += 1
    if k < 1 or k > len(toks) - 1:
        return None, "Click between two words in the middle of the text, then press Split."
    left, right = text[:toks[k - 1][1]].strip(), text[toks[k][0]:].strip()
    start, end = float(row["start"]), float(row["end"])
    words = row.get("words") or []
    if len(words) == len(toks):
        w_left, w_right = words[:k], words[k:]
        t1 = float(w_left[-1]["end"])
        t2 = float(w_right[0]["start"])
    else:
        w_left, w_right = [], []
        frac = len(left) / float(max(1, len(left) + len(right)))
        t1 = t2 = start + (end - start) * frac
    t1, t2 = round(max(t1, start + MIN_LINE_SEC), 2), round(min(t2, end - MIN_LINE_SEC), 2)
    if t2 < t1:
        t1 = t2 = round((t1 + t2) / 2.0, 2)
    if t1 - start < MIN_LINE_SEC - 1e-6 or end - t2 < MIN_LINE_SEC - 1e-6:
        return None, f"One of the two lines would be shorter than {MIN_LINE_SEC:g} seconds. Put the cut nearer the middle of the line."
    return {"left": left, "right": right, "t1": t1, "t2": t2, "w_left": w_left, "w_right": w_right}, None


def split_line(job, segment_id, position):
    """Cut one line in two at a place in its English text (the user clicks
    between two words). Both parts keep the speaker; both are translated again
    together so each Arabic line matches its own English. Returns
    (ok, message, rows, new_segment_id)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None, None
    rows = read_segments(job)
    if len(rows) >= MAX_SEGMENTS:
        return False, f"A project can have at most {MAX_SEGMENTS} lines.", None, None
    r0 = next((x for x in rows if x["segment_id"] == segment_id), None)
    if not r0:
        return False, "Line not found.", None, None
    plan, err = _split_plan(r0, position)
    if err:
        return False, err, None, None
    first = dict(r0)
    second = dict(r0)
    _clear_speaker_review(first)
    _clear_speaker_review(second)
    first.update({"text": plan["left"], "words": plan["w_left"], "end": plan["t1"], "arabic_text": ""})
    second.update({"text": plan["right"], "words": plan["w_right"], "start": plan["t2"], "arabic_text": "", "added": True})
    with _lock_for(job["id"]):
        rows = read_segments(job)
        cur = next((x for x in rows if x["segment_id"] == segment_id), None)
        if not cur or cur.get("text") != r0.get("text"):
            return False, "The line changed while it was being split. Please try again.", None, None
        new_id = _new_segment_id(job, rows)
    second["segment_id"] = new_id
    flags = {}
    got = _translate_batch(job["id"], [first, second], gender=_gender_args(job, [x for x in rows if x["segment_id"] != segment_id] + [first, second], [first, second]), flags=flags, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
    _apply_gender_flags([first, second], flags)
    if not all(got.get(x["segment_id"], ("",))[0] for x in (first, second)):
        return False, "The translation service didn't answer, so nothing was changed. Please try again.", None, None
    for x in (first, second):
        x["arabic_text"], emo = got[x["segment_id"]]
        if not x.get("emotion_set"):
            x["emotion"] = emo
    _listen_and_merge(job, _by_start([x for x in rows if x["segment_id"] != segment_id] + [first, second]),
                      selected_ids={segment_id, new_id})
    with _lock_for(job["id"]):
        rows = read_segments(job)
        idx = next((i for i, x in enumerate(rows) if x["segment_id"] == segment_id), None)
        if idx is None or rows[idx].get("text") != r0.get("text"):
            return False, "The line changed while it was being split. Please try again.", None, None
        rows[idx:idx + 1] = [first, second]
        rows = _by_start(rows)
        _refresh_picture_speakers(job, rows)
        _write_segments(job, rows)
    _save(job)
    _ev(job, "line_split", "ok", f"{segment_id} -> {segment_id} + {new_id} at {plan['t1']}/{plan['t2']}")
    return True, "", rows, new_id


def delete_line(job, segment_id):
    """Remove one line. Returns (ok, message, rows)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None
    with _lock_for(job["id"]):
        rows = read_segments(job)
        keep = [r for r in rows if r["segment_id"] != segment_id]
        if len(keep) == len(rows):
            return False, "Line not found.", None
        _refresh_picture_speakers(job, keep)
        _write_segments(job, keep)
    _ev(job, "line_deleted", "ok", segment_id)
    return True, "", keep


def retranslate_line(job, segment_id):
    if job.get("status") != "editing":
        return False, "This job is not open for editing.", None
    rows = read_segments(job)
    r = next((x for x in rows if x["segment_id"] == segment_id), None)
    if not r:
        return False, "Line not found.", None
    if not (r.get("text") or "").strip():
        return False, "There is no English text to translate.", None
    flags = {}
    got = _translate_batch(job["id"], [r], job.get("glossary"), gender=_gender_args(job, rows, [r]), flags=flags, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
    _apply_gender_flags([r], flags)
    if segment_id not in got or not got[segment_id][0]:
        return False, "The translation service didn't answer. Please try again.", None
    new_ar, new_emo = got[segment_id]
    r["arabic_text"] = new_ar
    r.pop("ar_set", None)
    if not r.get("emotion_set"):      # a delivery the user picked is never overwritten
        r["emotion"] = new_emo
        _listen_and_merge(job, rows, selected_ids={segment_id})     # listens again only when the line's English/time/speaker/voice changed
    _write_segments(job, rows)
    return True, "", r["arabic_text"]


def line_emotion(job, segment_id):
    r = next((x for x in read_segments(job) if x["segment_id"] == segment_id), None)
    return (r or {}).get("emotion") or "neutral"


# ------------------------------------------------------------ speakers

def _speaker_num(name):
    m = re.search(r"(\d+)\s*$", name or "")
    return int(m.group(1)) if m else 10 ** 6


def _init_speakers(job, rows):
    """Builds the speaker list from what was detected, and adds empty speakers
    up to the number the user said at upload (so the count he gave is honoured;
    lines can then be moved to them)."""
    names = sorted({r["speaker"] for r in rows}, key=lambda n: (_speaker_num(n), n))
    lst = [{"id": f"sp{i + 1}", "name": n} for i, n in enumerate(names)]
    by_name = {sp["name"]: sp["id"] for sp in lst}
    for r in rows:
        r["speaker_id"] = by_name[r["speaker"]]
    detected = len(lst)
    stated = max(1, min(MAX_SPEAKERS, _stated_count(job) or detected))
    k = len(lst)
    while len(lst) < stated:
        k += 1
        nm = f"Speaker {k}"
        while any(sp["name"].lower() == nm.lower() for sp in lst):
            k += 1
            nm = f"Speaker {k}"
        lst.append({"id": f"sp{len(lst) + 1}", "name": nm})
    job["speaker_list"] = lst
    job["detected_speakers"] = detected


def set_speakers(job, speakers):
    """Replace the speaker list (rename / add / remove). A speaker can only be
    removed when no line is assigned to it. Returns (ok, message)."""
    if job.get("status") != "editing":
        return False, "This job is not open for editing."
    if not isinstance(speakers, list) or not (1 <= len(speakers) <= MAX_SPEAKERS):
        return False, f"You can have between 1 and {MAX_SPEAKERS} speakers."
    existing = {sp["id"] for sp in job.get("speaker_list", [])}
    nums = [int(re.sub(r"\D", "", i) or 0) for i in existing] or [0]
    next_num = max(nums) + 1
    new, names, used_ids = [], set(), set()
    for item in speakers:
        name = re.sub(r"\s+", " ", str((item or {}).get("name", ""))).strip()[:40]
        if not name:
            return False, "Every speaker needs a name."
        if name.lower() in names:
            return False, f'Two speakers are called "{name}". Give each one a different name.'
        names.add(name.lower())
        sid = str((item or {}).get("id") or "")
        if sid not in existing or sid in used_ids:
            sid = f"sp{next_num}"
            next_num += 1
        used_ids.add(sid)
        entry = {"id": sid, "name": name}
        old = next((sp for sp in job.get("speaker_list", []) if sp.get("id") == sid), {})
        keep = {k: old[k] for k in ("gender", "gender_source", "gender_uncertain") if k in old}
        if old.get("role"):
            entry["role"] = old["role"]                         # what the dialogue showed (judge, lawyer ...): not edited on the panel
        if "gender" not in (item or {}):
            entry.update(keep)                                  # the panel said nothing about gender: unchanged
        else:
            g = gender_context.clean(item.get("gender"))
            if g and not (old.get("gender") == g and old.get("gender_source") == "chosen"):
                entry.update(gender=g, gender_source="chosen", gender_uncertain=False)      # the person's own choice: certain
            elif g:
                entry.update(keep)
            elif old.get("gender_source") == "chosen":
                entry.update(gender="", gender_source="", gender_uncertain=True)       # back to "Auto": heard again at the next translation
            else:
                entry.update(keep)
        new.append(entry)
    kept = {sp["id"]: sp["name"] for sp in new}
    # Same project lock the other line edits take: reading the lines, renaming and writing them back is one step, so
    # a line edit made at the same moment cannot be lost or collide with it.
    with _lock_for(job["id"]):
        rows = read_segments(job)
        for r in rows:
            if r.get("speaker_id") not in kept:
                return False, "A speaker that still has lines can't be removed. Move its lines to another speaker first."
        for r in rows:
            r["speaker"] = kept[r["speaker_id"]]
        _write_segments(job, rows)
        job["speaker_list"] = new
        job["speakers"] = [sp["name"] for sp in new]
        _save(job)
    _ev(job, "speakers_updated", "ok", "speakers: " + ", ".join(sp["name"] for sp in new))
    return True, ""


def merge_speakers(job, from_id, into_id):
    """Two speakers become one (the same person, or two small parts the person wants spoken by one voice, Ali 8 Nov 2026): every
    line of `from_id` moves to `into_id` and `from_id` is removed. Free. Returns (True, {"moved": n}) or (False, (message, status))."""
    if job.get("status") != "editing":
        return False, ("This job is not open for editing.", 409)
    lst = job.get("speaker_list", [])
    src = next((sp for sp in lst if sp.get("id") == from_id), None)
    dst = next((sp for sp in lst if sp.get("id") == into_id), None)
    if not src or not dst:
        return False, ("Speaker not found.", 404)
    if src is dst:
        return False, ("Choose two different speakers.", 400)
    with _lock_for(job["id"]):
        rows = read_segments(job)
        moved = 0
        for r in rows:
            if r.get("speaker_id") == from_id:
                r["speaker_id"], r["speaker"] = into_id, dst["name"]
                moved += 1
        _write_segments(job, rows)
        job["speaker_list"] = [sp for sp in lst if sp.get("id") != from_id]
        job["speakers"] = [sp["name"] for sp in job["speaker_list"]]
        _save(job)
    _ev(job, "speakers_merged", "ok", f"{src.get('name')} -> {dst.get('name')}: {moved} lines moved")
    return True, {"moved": moved}


# ------------------------------------------------------ price + confirm

# ------------------------------------------------------------- lip-sync
#
# What "with lip-sync" does, step by step:
#   1. At confirm time the clips are planned from the edited text (so the price
#      is exact): only stretches where somebody speaks, each 4.2-14.5 seconds,
#      cut in the pauses between lines, snapped to exact video frames.
#   2. After the dub is mixed, every clip goes (picture + the dubbed speech of
#      that stretch) to the lip-sync engine, a few at a time.
#   3. A clip the engine cannot do is refunded and keeps the original picture.
#   4. All pieces (lip-synced clips + untouched stretches) are joined back into
#      one silent video of the exact original length; the audio of the final
#      file is always OUR mix, never the engine's.

_STD_FPS = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
            Fraction(50), Fraction(60000, 1001), Fraction(60)]


def lip_provider():
    """1.129.0: the long dub's lip-sync engine. "eleven" when the admin chose Eleven Lipsync and its key is set; otherwise Wan 3.0
    at Alibaba directly, as before (the long dub never used Topview)."""
    try:
        import config
        if (Hooks.pricing() or {}).get("lipsync_provider") == "eleven" and config.ELEVENLABS_API_KEY:
            return "eleven"
    except Exception:
        pass
    return "wan3"


def lipsync_available():
    """True when everything the lip-sync engine needs is configured: switched
    on, not in test mode, and the chosen engine's keys -- Eleven Lipsync: its key
    (files go up directly); Wan 3.0: Alibaba key + workspace and the R2 storage the
    clips are staged in."""
    try:
        import config
        import r2_backup
        if not (config.LIPSYNC_ENABLED and config.LIPSYNC_LONG_ENABLED and not config.LIPSYNC_TEST_MODE):
            return False
        if lip_provider() == "eleven":
            return True
        return bool(config.DASHSCOPE_API_KEY and config.DASHSCOPE_WORKSPACE_ID and r2_backup._enabled())
    except Exception:
        return False


def _pick_fps(text):
    """Frame rate to deliver at: the source's own, snapped to the usual
    broadcast rates when it is within 2% of one (29.97, 25, ...); rates that are
    not sensible (variable or broken metadata) become 30."""
    try:
        n, d = str(text).split("/")
        v = float(n) / float(d)
    except Exception:
        return Fraction(30)
    if not (8.0 <= v <= 120.0):
        return Fraction(30)
    best = min(_STD_FPS, key=lambda f: abs(float(f) - v))
    if abs(float(best) - v) / float(best) < 0.02:
        return best
    return Fraction(v).limit_denominator(1001)


def _capped_size(w, h):
    """Picture size lip-synced videos are delivered in: the source size, but
    at most 1280x720 (720x1280 upright), even numbers."""
    w, h = max(2, int(w)), max(2, int(h))
    s = min(1.0, LIPSYNC_MAX_SIZE[0] / float(max(w, h)), LIPSYNC_MAX_SIZE[1] / float(min(w, h)))
    return max(2, int(w * s) // 2 * 2), max(2, int(h * s) // 2 * 2)


def _video_geometry(path, raw=False):
    """(frame rate as Fraction, width, height as the picture is SHOWN) of the
    first video stream, or None. The size is capped at 1280x720 unless raw=True."""
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,avg_frame_rate,r_frame_rate:stream_tags=rotate:stream_side_data=rotation",
             "-of", "json", str(path)], timeout=60)
        st = (json.loads(out.decode() or "{}").get("streams") or [None])[0]
        if not st:
            return None
        w, h = int(st["width"]), int(st["height"])
        rot = 0
        try:
            rot = int(float((st.get("tags") or {}).get("rotate", 0)))
        except Exception:
            pass
        for sd in st.get("side_data_list") or []:
            if "rotation" in sd:
                try:
                    rot = int(float(sd["rotation"]))
                except Exception:
                    pass
        if abs(rot) % 180 == 90:
            w, h = h, w
        fps = _pick_fps(st.get("avg_frame_rate") if st.get("avg_frame_rate") not in (None, "0/0") else st.get("r_frame_rate"))
        if raw:
            return fps, w, h
        cw, ch = _capped_size(w, h)
        return fps, cw, ch
    except Exception:
        return None


def _tier_size(sw, sh, res, upscale=True):
    """Picture size for a lip-sync resolution tier: the source's shape fitted into the tier's box
    (854x480, 1280x720 or 1920x1080, upright videos the other way round), even numbers.
    upscale=False never makes the picture bigger than the source."""
    from config import LIPSYNC_RES_BOX, lipsync_res
    bl, bs = LIPSYNC_RES_BOX[lipsync_res(res)]
    sw, sh = max(2, int(sw)), max(2, int(sh))
    s = min(bl / float(max(sw, sh)), bs / float(min(sw, sh)))
    if not upscale:
        s = min(1.0, s)
    return max(2, int(round(sw * s / 2.0)) * 2), max(2, int(round(sh * s / 2.0)) * 2)


def _video_frames(path):
    """Exact number of picture frames in the first video stream (read from the
    file's header, no decoding), or None when the file does not say."""
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=nb_frames",
             "-of", "json", str(path)], timeout=60)
        n = int(((json.loads(out.decode() or "{}").get("streams") or [{}])[0]).get("nb_frames"))
        return n if n > 0 else None
    except Exception:
        return None


def _mux_length(video_path):
    """ffmpeg options that end the finished file where the PICTURE ends.
    "-shortest" ended it where the (slightly shorter) sound ended, and with a copied
    picture that cut off the last frames of the video (a video of 29.43 s came back as
    29.40 s). The sound is cut at the end of the picture instead, and never makes it shorter."""
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration", "-of", "csv=p=0",
             str(video_path)], timeout=60).decode().strip().splitlines()
        d = float(out[0]) if out and out[0] not in ("", "N/A") else 0.0
        if d <= 0:
            d = float(ffmpeg_utils.get_media_duration(video_path) or 0)
        if d > 0.5:
            return ["-t", f"{d:.6f}"]
    except Exception:
        pass
    return ["-shortest"]


def _n_frames(total, fps, frames=None):
    """How many frames the finished picture has. The video's own frame count
    when it is known (and agrees with the length of the sound within 2 s),
    else the length times the frame rate ROUNDED to the nearest frame (it used
    to be rounded down, which lost the last frame of many videos)."""
    fr = float(fps)
    try:
        n = int(frames or 0)
    except Exception:
        n = 0
    if n > 0 and abs(n / fr - float(total)) <= 2.0:
        return n
    return int(round(float(total) * fr))


def plan_lipsync_clips(lines, total, fps, frames=None):
    """lines: [(start, end)] of the dubbed lines; total: length in seconds;
    fps: Fraction. Returns (clips, short) where clips is a list of
    {"f0", "f1", "dur"} (frame numbers; frame f is at f/fps seconds) that are
    sorted, never overlap, and last LIPSYNC_MIN_CLIP..LIPSYNC_MAX_CLIP seconds,
    and short is the number of speaking moments too short (and too boxed in by
    neighbouring clips) to become a clip -- those keep the original picture.
    Deterministic: the same input always gives the same plan (the price shown
    to the user is computed from it)."""
    fr = float(fps)
    n_total = _n_frames(total, fps, frames)
    body = LIPSYNC_MAX_CLIP - LIPSYNC_HEAD - LIPSYNC_TAIL
    items = []
    for s, e in sorted((max(0.0, float(a)), min(float(total), float(b))) for a, b in lines):
        if e - s <= 0.01:
            continue
        pieces = int(math.ceil((e - s) / body))
        for k in range(pieces):
            items.append((s + (e - s) * k / pieces, s + (e - s) * (k + 1) / pieces))
    groups, cur = [], None
    for s, e in items:
        if cur is not None and (e + LIPSYNC_TAIL) - (cur[0] - LIPSYNC_HEAD) <= LIPSYNC_MAX_CLIP:
            cur[1] = max(cur[1], e)
        else:
            if cur is not None:
                groups.append(cur)
            cur = [s, e]
    if cur is not None:
        groups.append(cur)
    # frame boundaries; between two neighbouring groups the cut is midway
    # between the last word of one and the first word of the next
    bounds = []
    for k, (s, e) in enumerate(groups):
        t0 = max(0.0, s - LIPSYNC_HEAD)
        t1 = min(float(total), e + LIPSYNC_TAIL)
        if bounds and t0 < bounds[-1][1]:
            b = (groups[k - 1][1] + s) / 2.0
            bounds[-1][1] = min(bounds[-1][1], b)
            t0 = b
        bounds.append([t0, t1])
    clips = []
    for t0, t1 in bounds:
        f0, f1 = int(round(t0 * fr)), int(round(t1 * fr))
        f0, f1 = max(0, f0), min(n_total, f1)
        if f1 > f0:
            clips.append({"f0": f0, "f1": f1})
    # no overlap after rounding
    for k in range(1, len(clips)):
        if clips[k]["f0"] < clips[k - 1]["f1"]:
            clips[k]["f0"] = clips[k - 1]["f1"]
    clips = [c for c in clips if c["f1"] > c["f0"]]
    # too short: grow into free picture on either side, else give up on it
    min_f = int(math.ceil(LIPSYNC_MIN_CLIP * fr))
    max_f = int(math.floor(LIPSYNC_MAX_CLIP * fr))
    short = 0
    out = []
    for k, c in enumerate(clips):
        lo = out[-1]["f1"] if out else 0
        hi = clips[k + 1]["f0"] if k + 1 < len(clips) else n_total
        need = min_f - (c["f1"] - c["f0"])
        if need > 0:
            right = min(need, hi - c["f1"])
            c["f1"] += right
            need -= right
            left = min(need, c["f0"] - lo)
            c["f0"] -= left
            need -= left
        if need > 0:
            short += 1
            continue
        if c["f1"] - c["f0"] > max_f:      # rounding only; never more than a frame or two
            c["f1"] = c["f0"] + max_f
        out.append(c)
    for c in out:
        c["dur"] = round((c["f1"] - c["f0"]) / fr, 3)
    return out, short


def lipsync_price(job, rows, cfg):
    """Exact lip-sync price for the text as it stands now. rows: the dubbed
    lines (with Arabic text). Returns a dict, or None when lip-sync was not
    chosen for this job."""
    ls = job.get("lipsync") or {}
    if not ls.get("wanted"):
        return None
    res = _lip_res(ls.get("resolution"))
    per_sec = _lip_rate(cfg, res)
    total = float((job.get("analysis") or {}).get("audio_duration") or job.get("duration") or 0)
    fps = Fraction(ls.get("fps") or "30")
    clips, short = plan_lipsync_clips([(r["start"], r["end"]) for r in rows], total, fps, ls.get("frames"))
    for c in clips:
        c["credits"] = max(1, int(round(c["dur"] * per_sec)))
    secs = sum(c["dur"] for c in clips)
    lo_hi = lipsync_range(secs) if clips else {"lipsync_min": 0, "lipsync_max": 0}
    return {"clips": clips, "short": short, "seconds": round(secs, 1), "per_sec": per_sec, "resolution": res,
            "credits": sum(c["credits"] for c in clips), "n": len(clips),
            "time_min": lo_hi["lipsync_min"], "time_max": lo_hi["lipsync_max"]}


def _enc_common():
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an",
            "-threads", "2", "-movflags", "+faststart"]


def _encode_from_source(src, f0, f1, fps, w, h, out):
    """Exactly f1-f0 frames of the source, in the delivery format."""
    tmp = out.with_name(out.stem + ".tmp.mp4")
    vf = f"fps={fps},scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=3"
    with _FF_LOCAL:
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-ss", f"{float(f0 / fps):.6f}", "-i", str(src), "-vf", vf,
                                 "-frames:v", str(f1 - f0)] + _enc_common() + [str(tmp)])
    os.replace(tmp, out)


def _fix_filters(fix, w, h):
    """ffmpeg filters for one clip's touch-up (see LIPSYNC_FIX), as a string
    that starts with a comma, or '' when there is nothing to do."""
    if not fix or not LIPSYNC_FIX_ON:
        return ""
    f = ""
    z = float(fix.get("zoom") or 1.0)
    if abs(z - 1.0) > 1e-6:
        zw, zh = max(w, int(round(w * z / 2.0)) * 2), max(h, int(round(h * z / 2.0)) * 2)
        f += f",scale={zw}:{zh}:flags=lanczos,crop={w}:{h}"
    ex = float(fix.get("exposure") or 0.0)
    bl = float(fix.get("blacks") or 0.0)
    if abs(ex) > 1e-9 or abs(bl) > 1e-9:
        # luma only, on the video range 16..235: darker overall by `ex`, and the dark tones
        # pushed further down by `bl` (the effect fades out towards the bright tones)
        yn = "((val-16)/219)"
        expr = f"16+219*clip((1+({ex}))*{yn}+({bl})*pow(1-{yn},2),0,1)"
        f += f",lutyuv=y='{expr}'"
    return f


def _encode_engine_output(raw, f0, f1, fps, w, h, out, fix=None):
    """The engine's clip, brought to the delivery format and to exactly
    f1-f0 frames (its own frame rate/size/length may differ a little).
    fix: optional touch-up for this clip (LIPSYNC_FIX entry)."""
    tmp = out.with_name(out.stem + ".tmp.mp4")
    vf = (f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p{_fix_filters(fix, w, h)},tpad=stop_mode=clone:stop_duration=3")
    with _FF_LOCAL:
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(raw), "-vf", vf, "-frames:v", str(f1 - f0)] + _enc_common() + [str(tmp)])
    os.replace(tmp, out)


# ---- what was sent to the lip-sync engine and what it sent back, kept for a week so a bad clip can be examined
LIPDBG_DIR = DATA_DIR / "lipdebug"
LIPDBG_KEEP_DAYS = 7
LIPDBG_MAX_BYTES = 250 * 1024 * 1024        # per project; beyond that nothing more is kept for it


def _lipdebug_cleanup():
    try:
        if not LIPDBG_DIR.exists():
            return
        old = time.time() - LIPDBG_KEEP_DAYS * 86400
        for dd in LIPDBG_DIR.iterdir():
            try:
                if dd.is_dir() and dd.stat().st_mtime < old:
                    shutil.rmtree(dd, ignore_errors=True)
            except Exception:
                pass
    except Exception:
        pass


def _lipdebug_dir(job_id):
    d = LIPDBG_DIR / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _lipdebug_room(d):
    try:
        return sum(f.stat().st_size for f in d.iterdir() if f.is_file()) < LIPDBG_MAX_BYTES
    except Exception:
        return False


def _brief_media(path):
    """One line about a media file: size/rate/length of its picture, length of its sound, and how loud and how silent the sound is."""
    out = []
    try:
        pr = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,duration:format=duration",
             "-of", "json", str(path)], timeout=60).decode() or "{}")
        v = next((x for x in pr.get("streams", []) if x.get("codec_type") == "video"), None)
        a = next((x for x in pr.get("streams", []) if x.get("codec_type") == "audio"), None)
        if v:
            fr = v.get("avg_frame_rate") or ""
            try:
                n, dn = fr.split("/"); fr = f"{float(n) / float(dn):.2f}"
            except Exception:
                pass
            out.append(f"picture {v.get('width')}x{v.get('height')} {fr}fps {float(v.get('duration') or (pr.get('format') or {}).get('duration') or 0):.2f}s")
        else:
            out.append("no picture")
        if a:
            out.append(f"sound {a.get('codec_name')} {float(a.get('duration') or (pr.get('format') or {}).get('duration') or 0):.2f}s")
        else:
            out.append("no sound track")
        if a:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "volumedetect,silencedetect=noise=-40dB:d=0.3",
                                "-f", "null", "-"], capture_output=True, timeout=120).stderr.decode(errors="ignore")
            mean = re.search(r"mean_volume:\s*(-?[\d.]+) dB", r)
            mx = re.search(r"max_volume:\s*(-?[\d.]+) dB", r)
            sil = 0.0
            first_sound, last_sound = None, None
            starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", r)]
            ends = [(float(x), float(y)) for x, y in re.findall(r"silence_end:\s*(-?[\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", r)]
            sil = sum(d for _, d in ends)
            dur = float(a.get("duration") or (pr.get("format") or {}).get("duration") or 0)
            if starts and starts[-1] > 0 and len(starts) > len(ends):
                sil += max(0.0, dur - starts[-1])
            if ends and (not starts or starts[0] <= 0.05):
                first_sound = ends[0][0]
            if starts and len(starts) > len(ends):
                last_sound = starts[-1]
            out.append(f"level mean {mean.group(1) if mean else '?'} dB, peak {mx.group(1) if mx else '?'} dB, silent {sil:.1f}s"
                       + (f", sound starts at {first_sound:.1f}s" if first_sound is not None else "")
                       + (f", sound ends at {last_sound:.1f}s" if last_sound is not None else ""))
    except Exception as ex:
        out.append(f"(could not be examined: {ex})")
    return "; ".join(out)


def _engine_clip(job, src, dub_full, f0, f1, fps, w, h, work, tag, res=None, provider=None):
    """Lip-sync one clip. Returns (task_id, None) on success, (task_id, error)
    on failure. Runs in a worker thread and never touches the job dict.
    provider: None / "wan3" = Alibaba directly (the long dub), "topview" = the same Wan 3.0 through Topview (lip-sync only, 1.115.0),
    "eleven" = Eleven Lipsync (1.129.0)."""
    import lipsync_service
    from config import DASHSCOPE_API_KEY, DASHSCOPE_WORKSPACE_ID, DASHSCOPE_REGION
    t0 = float(f0 / fps)
    dur = float((f1 - f0) / fps)
    inp = work / f"{tag}_in.mp4"
    aud = work / f"{tag}_dub.mp3"
    raw = work / f"{tag}_raw.mp4"
    prog = {}
    try:
        with _FF_LOCAL:
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-ss", f"{t0:.6f}", "-i", str(src), "-t", f"{dur:.6f}",
                                     "-map", "0:v:0", "-map", "0:a:0?",
                                     "-vf", f"scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p",
                                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "96k",
                                     "-threads", "2", "-movflags", "+faststart", str(inp)])
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-ss", f"{t0:.6f}", "-t", f"{dur:.6f}", "-i", str(dub_full),
                                     "-ac", "2", "-ar", "44100", "-codec:a", "libmp3lame", "-q:a", "2", str(aud)])
        # keep exactly what the engine is given, and describe it in the project's record
        kept_dir = None
        try:
            kept_dir = _lipdebug_dir(job["id"])
            if _lipdebug_room(kept_dir):
                shutil.copy2(inp, kept_dir / f"{tag}_in_video.mp4")
                shutil.copy2(aud, kept_dir / f"{tag}_in_audio.mp3")
            else:
                kept_dir = None
            _ev(job, "lipsync_input", "info", f"clip {int(tag[1:]) + 1}: asked {res or 'automatic'}; VIDEO sent: {_brief_media(inp)} | AUDIO sent: {_brief_media(aud)}")
        except Exception as ex:
            kept_dir = None
            print(f"[longdub] could not keep the clip inputs: {ex}")
        last = None
        for wait in LIPSYNC_RETRY_WAITS:
            if wait:
                time.sleep(wait)
            try:
                with _LIPSYNC_SLOTS:
                    if provider == "eleven":          # 1.129.0: Eleven Lipsync (no public staging needed)
                        from config import ELEVENLABS_API_KEY
                        lipsync_service._elevenlabs_lipsync(inp, aud, ELEVENLABS_API_KEY, raw, prog, job["id"], res)
                    elif provider == "topview":
                        from config import TOPVIEW_API_KEY
                        lipsync_service._topview_wan3_lipsync(inp, aud, TOPVIEW_API_KEY, raw, prog, job["id"], res)
                    else:
                        lipsync_service._alibaba_wan3_lipsync(inp, aud, DASHSCOPE_API_KEY, DASHSCOPE_WORKSPACE_ID,
                                                              DASHSCOPE_REGION, raw, prog, job["id"], None, res)
                last = None
                break
            except Exception as ex:
                last = ex
                msg = str(ex)
                # only failures that happened BEFORE a task existed are worth repeating
                if not (re.match(r"Lip-sync create HTTP (429|500|502|503|504)", msg) or msg.startswith("Could not stage")):
                    break
        if last is not None:
            return prog.get("generation_id"), last
        if not raw.exists() or raw.stat().st_size < 1000:
            return prog.get("generation_id"), Exception("the engine returned no picture")
        try:
            _ev(job, "lipsync_output", "info", f"clip {int(tag[1:]) + 1}: task={prog.get('generation_id')} seed={prog.get('seed')} resolution={prog.get('resolution')}; "
                                               f"engine returned: {_brief_media(raw)}")
            if kept_dir is not None and _lipdebug_room(kept_dir):
                shutil.copy2(raw, kept_dir / f"{tag}_engine_output.mp4")
                try:
                    import lipsync_service as _ls
                    prompt_ = getattr(_ls, "WAN3_DUB_PROMPT", "")
                except Exception:
                    prompt_ = ""
                (kept_dir / f"{tag}_info.json").write_text(json.dumps({
                    "task": prog.get("generation_id"), "seed": prog.get("seed"), "resolution": prog.get("resolution"), "asked_resolution": res,
                    "prompt": prompt_}, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as ex:
            print(f"[longdub] could not keep the engine output: {ex}")
        return prog.get("generation_id"), None
    except Exception as ex:
        return prog.get("generation_id"), ex


def _run_lipsync(job, dub_full, kept, total, d):
    """Lip-sync stage. Returns the path of the joined picture-only video, or
    None when nothing could be lip-synced (the original picture is then used
    as it is). Resumable: finished clips are kept on disk and in job['dub']['lip']."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    wd = _wd(job)
    uid = job["uid"]
    dub = job["dub"]
    plan = (job.get("dub_plan") or {}).get("lipsync") or {}
    clips = plan.get("clips") or []
    if not clips:
        _ev(job, "lipsync", "info", "no speaking stretch long enough for a lip-sync clip")
        return None
    ls = job["lipsync"]
    fps = Fraction(ls["fps"])
    # The resolution the user paid for (older projects have none: the picture keeps its own size, capped at 720p,
    # and the engine picks its tier from it as before).
    res = plan.get("resolution") or ls.get("resolution")
    res = _lip_res(res) if res else None
    if res and ls.get("sw") and ls.get("sh"):
        w, h = _tier_size(ls["sw"], ls["sh"], res, True)            # delivered picture size
        iw, ih = _tier_size(ls["sw"], ls["sh"], res, False)         # what the engine is given (never enlarged)
    else:
        w, h = int(ls["w"]), int(ls["h"])
        iw, ih = w, h
    _lipdebug_cleanup()
    n_total = _n_frames(total, fps, ls.get("frames"))
    src = wd / f"src{job['ext']}"
    ldir = d / "lip"
    ldir.mkdir(parents=True, exist_ok=True)
    state = dub.setdefault("lip", {})

    # order of pieces on the timeline: untouched stretch, clip, untouched stretch...
    pieces, pos = [], 0
    for k, c in enumerate(clips):
        if c["f0"] > pos:
            pieces.append(("gap", pos, c["f0"], None))
        pieces.append(("clip", c["f0"], c["f1"], k))
        pos = c["f1"]
    if pos < n_total:
        pieces.append(("gap", pos, n_total, None))

    def pfile(j):
        return ldir / f"p{j:03d}.mp4"

    def clip_done(k):
        j = [i for i, p in enumerate(pieces) if p[3] == k][0]
        return state.get(str(k), {}).get("state") in ("done", "failed", "skipped") and pfile(j).exists()

    todo = [k for k in range(len(clips)) if not clip_done(k)]
    n_clips = len(clips)
    _ev(job, "lipsync", "info", f"{n_clips} clips ({sum(c['dur'] for c in clips):.1f}s), {len(todo)} still to do, {w}x{h} at {fps} fps, "
                                f"resolution {res or 'automatic'}, "
                                f"picture touch-up {'on' if LIPSYNC_FIX_ON else 'off'}")
    started = time.time()
    finished = {"n": n_clips - len(todo)}

    def worker(k):
        c = clips[k]
        f0, f1 = c["f0"], c["f1"]
        t0, t1 = float(f0 / fps), float(f1 / fps)
        spoken = any(it["start"] < t1 and it["start"] + it["allowed"] > t0 for it in kept)
        if not spoken:
            return {"k": k, "status": "skipped", "why": "no dubbed speech was left in this stretch", "task": None, "secs": 0}
        j = [i for i, p in enumerate(pieces) if p[3] == k][0]
        t_start = time.time()
        task, err = _engine_clip(job, src, dub_full, f0, f1, fps, iw, ih, ldir, f"k{k:03d}", res, provider=lip_provider())
        if err is None:
            try:
                _encode_engine_output(ldir / f"k{k:03d}_raw.mp4", f0, f1, fps, w, h, pfile(j), LIPSYNC_FIX.get(k + 1))
            except Exception as ex:
                err = ex
        for suffix in ("_in.mp4", "_dub.mp3", "_raw.mp4"):
            try:
                (ldir / f"k{k:03d}{suffix}").unlink()
            except Exception:
                pass
        if err is not None:
            return {"k": k, "status": "failed", "why": f"{type(err).__name__}: {err}"[:300], "task": task, "secs": time.time() - t_start}
        return {"k": k, "status": "done", "why": "", "task": task, "secs": time.time() - t_start}

    def refund_clip(k, why):
        st = state.setdefault(str(k), {})
        if st.get("refunded"):
            return
        credits = int(clips[k].get("credits", 0))
        if credits and _remaining(job, "dub") >= credits:
            if _refund(job, uid, credits, "dub", f"clip:{k}"):
                st["refunded"] = credits
                _ev(job, "lipsync_refund", "ok", f"clip {k + 1}: {why}: {credits} credits back", credits)
            else:
                _ev(job, "lipsync_refund", "failed", f"clip {k + 1}: the refund was not confirmed and will be retried")

    def fallback_piece(k):
        j = [i for i, p in enumerate(pieces) if p[3] == k][0]
        _encode_from_source(src, clips[k]["f0"], clips[k]["f1"], fps, w, h, pfile(j))

    # The waiting for the engine is done WITHOUT holding a worker slot, so a
    # long lip-sync never blocks other people's jobs. What is left after it
    # (joining the pieces, the final file) is light, so the slot is not taken
    # back; the worker thread simply won't release it a second time.
    if getattr(_slot_state, "held", False):
        _slot_state.held = False
        _worker_slots.release()
    pool = ThreadPoolExecutor(max_workers=LIPSYNC_PARALLEL)
    futs = []
    try:
        futs = [pool.submit(worker, k) for k in todo]
        # untouched stretches are encoded while the engine is busy
        for j, (kind, f0, f1, k) in enumerate(pieces):
            if kind == "gap" and not pfile(j).exists():
                _encode_from_source(src, f0, f1, fps, w, h, pfile(j))
        for fut in as_completed(futs):
            r = fut.result()
            k = r["k"]
            c = clips[k]
            label = f"clip {k + 1}/{n_clips} ({c['dur']:.1f}s at {c['f0'] / float(fps):.1f}s)"
            st = state.setdefault(str(k), {})
            if r["status"] == "done":
                st.update({"state": "done", "task": r["task"], "secs": round(r["secs"], 1)})
                _ev(job, "lipsync_clip", "ok", f"{label} task={r['task']} {r['secs']:.0f}s")
                if not job["dub"].get("resumed"):
                    _record_speed("lipsync", c["dur"], r["secs"])
            else:
                fallback_piece(k)
                st.update({"state": r["status"], "task": r["task"], "why": r["why"]})
                _ev(job, "lipsync_clip", "failed" if r["status"] == "failed" else "skipped", f"{label} task={r['task']} {r['why']}")
                refund_clip(k, "clip not lip-synced")
            finished["n"] += 1
            _mark(job, "lipsync", 86 + int(9 * finished["n"] / max(1, n_clips)), f"Lip-syncing (clip {finished['n']} of {n_clips})...")
            _save(job)
        pool.shutdown(wait=True)
    except BaseException:
        for f in futs:
            f.cancel()
        pool.shutdown(wait=False)
        raise

    n_done = sum(1 for k in range(n_clips) if state.get(str(k), {}).get("state") == "done")
    n_failed = sum(1 for k in range(n_clips) if state.get(str(k), {}).get("state") == "failed")
    n_skip = sum(1 for k in range(n_clips) if state.get(str(k), {}).get("state") == "skipped")
    if n_done == 0:
        _ev(job, "lipsync", "failed", f"no clip could be lip-synced ({n_failed} failed, {n_skip} without speech); original picture kept")
        job.setdefault("warnings", []).append(
            "The lip-sync could not be done for this video, so the original picture was kept. The price of the lip-sync was refunded.")
        return None
    # join everything into one picture-only video of the exact length
    lst = ldir / "list.txt"
    lst.write_text("".join(f"file '{pfile(j).name}'\n" for j in range(len(pieces))), encoding="utf-8")
    out = d / "video_lip.mp4"
    with _FF_LOCAL:
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                                 "-movflags", "+faststart", str(out)])
    got = ffmpeg_utils.get_media_duration(out)
    want = n_total / float(fps)
    if abs(got - want) > 0.2:
        raise Exception(f"joined picture is {got:.2f}s long, expected {want:.2f}s")
    if n_failed or n_skip:
        job.setdefault("warnings", []).append(
            f"{n_failed + n_skip} of {n_clips} parts of the video could not be lip-synced and keep the original mouth movement; "
            "their price was refunded.")
    _ev(job, "lipsync", "ok" if not n_failed else "partial",
        f"{n_done} of {n_clips} clips lip-synced, {n_failed} failed, {n_skip} without speech, {time.time() - started:.0f}s")
    return out


def _refund_all_lipsync(job, why):
    """The lip-sync stage broke as a whole: give back every lip-sync credit
    that has not been given back yet, and go on with the original picture."""
    uid = job["uid"]
    plan = (job.get("dub_plan") or {}).get("lipsync") or {}
    state = job.setdefault("dub", {}).setdefault("lip", {})
    todo = []
    for k, c in enumerate(plan.get("clips") or []):
        st = state.setdefault(str(k), {})
        cr = int(c.get("credits", 0))
        if not st.get("refunded") and cr:
            todo.append((k, cr))
    back = sum(cr for _, cr in todo)
    if back and _remaining(job, "dub") >= back:
        if _refund(job, uid, back, "dub", "lipstage:" + ",".join(str(k) for k, _ in todo)):
            for k, cr in todo:
                state[str(k)]["refunded"] = cr
            _ev(job, "lipsync_refund", "ok", f"lip-sync stage failed ({why}): {back} credits back", back)
        else:
            _ev(job, "lipsync_refund", "failed", "the refund was not confirmed and will be retried")
    job.setdefault("warnings", []).append("The lip-sync could not be completed, so the original picture was kept. Its price was refunded.")
    _save(job)


def _line_pitches(job, rows):
    """{segment_id: median pitch in Hz} of the lines' original voices, for the shouted-line rule (seed_acting.shout_by_pitch).
    Measured once from the separated voices and kept in the job folder by each line's times, so asking the price again costs
    nothing and nothing is written into the lines themselves. Lines without a steady pitch are left out. Never raises."""
    out = {}
    try:
        wd = _wd(job)
        cache_file = wd / "line_pitch.json"
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
        vocals = next((p for p in (wd / "vocals_mono.wav", wd / "vocals.wav") if p.exists()), None)
        new = False
        if vocals is not None:
            import soundfile as sf
            with sf.SoundFile(str(vocals)) as f:
                sr = f.samplerate
                for r in rows:
                    key = f"{float(r['start']):.2f}-{float(r['end']):.2f}"
                    if key in cache:
                        continue
                    a, b = float(r["start"]) - pitch_check.EDGE_SEC, float(r["end"]) + pitch_check.EDGE_SEC
                    hz = 0.0
                    if b - a >= 0.2:
                        f.seek(max(0, int(a * sr)))
                        x = f.read(int((b - a) * sr), dtype="float32", always_2d=True)
                        if x.size:
                            n_, med_, _spread = pitch_check.line_pitch(x.mean(axis=1), sr)
                            hz = round(float(med_), 1) if n_ >= pitch_check.MIN_VOICED_FRAMES else 0.0
                    cache[key] = hz
                    new = True
        if new:
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, cache_file)
        for r in rows:
            hz = cache.get(f"{float(r['start']):.2f}-{float(r['end']):.2f}")
            if hz:
                out[r["segment_id"]] = float(hz)
    except Exception as ex:
        print(f"[longdub] line pitches not measured: {type(ex).__name__}: {ex}")
    return out


def _shout_heard(job, rows):
    """Ids of the lines the original VOICE marks as shouted (pitch far above the speaker's usual). [] when it cannot be measured."""
    try:
        genders = {s.get("id"): s.get("gender") for s in (job.get("speaker_list") or [])}
        return seed_acting.shout_by_pitch(rows, _line_pitches(job, rows), genders)
    except Exception:
        return []


def dub_price(job, cfg=None):
    """Exact price of the dubbing stage, from the text as it stands now."""
    cfg = cfg or _job_pricing(job)
    import inworld_service
    rows = read_segments(job)
    names = {sp["id"]: sp["name"] for sp in job.get("speaker_list", [])}
    chars = 0
    lines = 0
    without = 0
    used = {}
    for r in rows:
        ar = (r.get("arabic_text") or "").strip()
        if not ar:
            if (r.get("text") or "").strip():
                without += 1
            continue
        chars += len(inworld_service.row_tag(r)) + len(ar)
        lines += 1
        used[r.get("speaker_id")] = used.get(r.get("speaker_id"), 0) + 1
    cpc = max(1, int(cfg.get("chars_per_credit", 60)))
    clone_each = int(cfg.get("clone_credits", 5))
    voice = int(math.ceil(chars / float(cpc))) if chars else 0
    clones = clone_each * len(used)
    merge = max(1, int(cfg.get("merge_credits", 1)))
    shorten = _shorten_reserve(cfg, job.get("duration") or 0) if lines else 0
    acting_ids = seed_acting.auto_ids(rows, FAL_API_KEY, GEMINI_API_KEY, _shout_heard(job, rows))      # None = every line (1.111.0); otherwise the shouted lines (1.119.0)
    acting_lines = lines if acting_ids is None else len(acting_ids)
    acting = seed_acting.line_price(acting_lines + int(math.ceil(acting_lines * ACT_RETAKE_SHARE)))     # 1.123.0: room for second takes
    acting_base = seed_acting.line_price(acting_lines) if acting else 0
    due = voice + clones + merge + shorten + acting
    lip = lipsync_price(job, [r for r in rows if (r.get("arabic_text") or "").strip()], cfg)
    if lip:
        due += lip["credits"]
    # 1.128.0: the reserves (second takes, shortening) are not needed to start. need_min is what the balance must cover;
    # confirm() charges as much of the full price as the balance holds, and what the balance cannot hold is not charged.
    reserves = shorten + max(0, acting - acting_base)
    need_min = due - reserves
    already = int(job["paid"].get("fee", 0)) + int(job["paid"].get("analysis", 0))
    dur = float(job.get("duration") or 0)
    d = _speed_factor("dubbing") * dur + DUB_BASE_SEC
    if acting:      # each take takes about 40 s (made, then checked word by word), a few at the same time (measured 1 Dec 2026)
        d += acting_lines * 45.0 / max(1, seed_acting.settings()["workers"])
    lo = max(1, int(d * 0.7 / 60))
    hi = max(lo + 1, int(math.ceil(d * 1.6 / 60)))
    if lip:
        lo += lip["time_min"]
        hi += lip["time_max"]
    return {
        "lines": lines, "chars": chars, "voice": voice, "clones": clones, "clone_each": clone_each,
        "merge": merge, "shorten": shorten, "acting": acting, "acting_base": acting_base, "reserves": reserves, "need_min": need_min,
        "due": due, "already_paid": already, "total": already + due,
        "lines_without_arabic": without, "chars_per_credit": cpc,
        "speakers_used": [{"id": k, "name": names.get(k, "?"), "lines": v} for k, v in used.items()],
        "time_min": lo, "time_max": hi,
        "lipsync": ({"clips": lip["n"], "seconds": lip["seconds"], "credits": lip["credits"], "per_sec": lip["per_sec"],
                     "resolution": lip["resolution"],
                     "short": lip["short"], "time_min": lip["time_min"], "time_max": lip["time_max"]} if lip else None),
    }


def set_lipsync_resolution(job, uid, res):
    """Change the lip-sync resolution of a project that has not been paid for yet
    (before the estimate is accepted, or while the text is being reviewed)."""
    ls = job.get("lipsync") or {}
    if not ls.get("wanted"):
        return False, ("This project was started without lip-sync.", 409)
    if job.get("status") not in ("estimated", "editing"):
        return False, ("The resolution can only be changed before you accept the estimate or while you review the text.", 409)
    res = _lip_res(res)
    with _lock_for(job["id"]):
        job["lipsync"]["resolution"] = res
        if job.get("status") == "estimated" and job.get("estimate"):
            try:
                job["estimate"] = compute_estimate(job.get("duration") or 0, _job_pricing(job), job.get("stated_speakers", 2), True, res, has_video=job.get("has_video"), picture=job.get("picture_option") is True)
            except Exception as ex:
                print(f"[longdub] could not refresh the estimate after a resolution change: {ex}")
    _save(job)
    _ev(job, "lipsync_resolution", "ok", f"lip-sync resolution set to {res}")
    return True, None


def _music_quote_key(wd, rows, removals):
    """1.128.2: everything the music repair count depends on, as one short text: the speech map, each line's times (as
    speech_spans reads them), the removed speech and the sound files (size and time). A change to any of them counts again."""
    import hashlib

    def stat_(p):
        try:
            s = Path(p).stat()
            return [s.st_size, int(s.st_mtime)]
        except Exception:
            return None
    parts = {
        "map": stat_(wd / "speech_spans.json"),
        "rows": [[bool(r.get("text")), bool(r.get("added")), bool(r.get("manual_time")), r.get("source_start"), r.get("source_end"),
                  r.get("start"), r.get("end")] for r in rows],
        "removals": removals if removals is not None else stat_(wd / "speech_removals.json"),
        "files": [stat_(wd / n) for n in ("background.wav", "vocals_mono.wav", "audio.wav")],
        "v": 1,
    }
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def music_quote(job, removals=None):
    wd = _wd(job)
    bg = wd / "background.wav"
    if not bg.exists():
        return {"repairs": 0, "max_credits": 0}
    fee = max(0, int(_job_pricing(job).get("music_fill_credits", 10)))
    try:
        rows_ = read_segments(job)
        spans = dub_background.speech_spans(wd / "speech_spans.json", rows_, removals=removals)
        # 1.128.2: the count is kept and made again only when what it depends on changes (the speech times, the removed
        # speech, the sound files). It read the whole background of the film on every "Check the price" (minutes on a
        # 41-minute film, every click).
        key_ = _music_quote_key(wd, rows_, removals)
        cache_ = wd / "music_quote.json"
        count = None
        try:
            c_ = json.loads(cache_.read_text(encoding="utf-8"))
            if c_.get("key") == key_:
                count = int(c_["count"])
        except Exception:
            count = None
        if count is None:
            muted = wd / "price_music_muted.wav"
            clean = dub_background.mute(bg, wd / "vocals_mono.wav", muted, spans)
            count = dub_background.count_repairs(clean, spans, wd / "price_music.pcm", original=bg, recording=wd / "audio.wav", vocals=wd / "vocals_mono.wav") if clean == muted else 0
            try:
                cache_.write_text(json.dumps({"key": key_, "count": int(count)}), encoding="utf-8")
            except Exception:
                pass
        if count and (not FAL_API_KEY or not music_fill.ENABLED):
            raise ValueError("Music inpainting is unavailable right now.")
    except Exception as ex:
        # The music under the speech cannot be rebuilt (or the music service is down): no question is asked and nothing is
        # charged. The background is silent while people speak and unchanged elsewhere.
        print(f"[longdub] {job.get('id')}: music not preserved: {str(ex)[:300]}")
        return {"repairs": 0, "max_credits": 0, "each": fee, "kept": False, "note": str(ex)[:300]}
    return {"repairs": count, "max_credits": count * fee, "each": fee, "kept": True}


def confirm(job, uid, expected_due, room="", tracks=False, keep_music=True, music_budget=0, delivery_mode=""):
    """User reviewed everything and accepts the exact price: charge it and
    start the dubbing. Returns (True, None) or (False, (message, status))."""
    if job.get("status") != "editing":
        return False, ("This job is not waiting for confirmation.", 409)
    if not has_media(job):
        return False, ("Attach your original file again to continue. Your text is saved.", 409)
    added, terr = ensure_tashkeel(job)      # words typed without tashkeel get it (this changes the price)
    if terr:
        return False, (terr, 503)
    price = dub_price(job)
    if price["lines"] <= 0:
        return False, ("There is no Arabic text to dub yet.", 400)
    if not INWORLD_API_KEY:
        _ev(job, "dub_confirmed", "failed", "voice service (Inworld) is not configured")
        return False, ("Voice generation is temporarily unavailable. Nothing was charged. Please try again later.", 503)
    try:
        if int(expected_due) != price["due"]:
            return False, ("The price changed because the text was edited. Please check the new price and confirm again.", 409)
    except (TypeError, ValueError):
        return False, ("Please review the price and confirm again.", 400)
    lip_plan = None
    if (job.get("lipsync") or {}).get("wanted"):
        if not lipsync_available():
            _ev(job, "dub_confirmed", "failed", "lip-sync engine is not available")
            return False, ("Lip-sync is not available right now. Nothing was charged. Please try again later.", 503)
        cfg = _job_pricing(job)
        lp = lipsync_price(job, [r for r in read_segments(job) if (r.get("arabic_text") or "").strip()], cfg)
        if lp["credits"] != (price.get("lipsync") or {}).get("credits"):
            return False, ("The price changed. Please check the new price and confirm again.", 409)
        lip_plan = {"per_sec": lp["per_sec"], "resolution": lp["resolution"], "credits": lp["credits"], "seconds": lp["seconds"], "short": lp["short"],
                    "clips": [{"f0": c["f0"], "f1": c["f1"], "dur": c["dur"], "credits": c["credits"]} for c in lp["clips"]]}
    try:
        mq = music_quote(job) if keep_music else {"max_credits": 0}
    except Exception as ex:
        return False, (str(ex), 503)
    if mq.get("kept") is False:
        keep_music = False      # the quote already said the music cannot be rebuilt: silent background, no charge
    if mq["max_credits"] != int(music_budget):
        return False, ("The music repair price changed. Review the new maximum price.", 409)
    bal = Hooks.get_credits(uid)
    if bal is None:
        return False, ("We could not verify your balance. Nothing was charged. Please retry.", 503)
    # 1.128.0: the balance has to cover the dubbing without its reserves (need_min). Before, it had to cover the reserves and the
    # music repair maximum as well, so a customer who could pay the real price was blocked by money that is mostly given back.
    # As much of the full price as the balance holds is charged; reserve that does not fit is simply not charged (the second
    # takes and shortenings still happen; _acting_refund / _shorten_refund cap what is kept at what was charged). Music repairs
    # are paid one by one while they are made, each only when the balance still covers it (unchanged).
    need_min = int(price.get("need_min", price["due"]))
    if bal < need_min:
        _ev(job, "dub_confirmed", "failed", f"not enough credits (need {need_min}, have {bal})")
        return False, (f"Not enough credits. Dubbing needs {need_min} credits and you have {bal}. Click your credits at the top of the page to top up.", 402)
    charge_now = min(int(price["due"]), int(bal))
    room_ = charge_now - need_min
    acting_retake = max(0, int(price.get("acting") or 0) - int(price.get("acting_base") or 0))
    acting_kept = int(price.get("acting_base") or 0) + min(acting_retake, room_)
    room_ -= min(acting_retake, room_)
    shorten_kept = min(int(price.get("shorten") or 0), room_)
    if charge_now < price["due"]:
        _ev(job, "reserve_reduced", "ok", f"balance {bal}: charged {charge_now} of {price['due']} (acting reserve {acting_kept} of "
            f"{int(price.get('acting') or 0)}, shortening reserve {shorten_kept} of {int(price.get('shorten') or 0)}); the rest is not charged")
    with _lock_for(job["id"]):
        if job.get("status") != "editing":
            return False, ("This job has already been submitted.", 409)
        if not _debit_ok(_charge(job, "dub", uid, charge_now, "long_dub_dub")):
            return False, ("Your payment could not be confirmed. Please retry.", 503)
        job["paid"]["dub"] = charge_now
        job["music_budget"] = mq["max_credits"]
        job["music_expected_repairs"] = mq.get('repairs', 0)
        job["dub_plan"] = {"chars": price["chars"], "cpc": price["chars_per_credit"], "clone_each": price["clone_each"],
                           "merge": price["merge"], "lines": price["lines"], "shorten": shorten_kept,
                           "acting": acting_kept, "acting_per_line": seed_acting.settings()["per_line"],
                           "acting_ids": seed_acting.auto_ids(read_segments(job), FAL_API_KEY, GEMINI_API_KEY, _shout_heard(job, read_segments(job))),      # None = every line
                           "shout_ids": sorted(set(_shout_heard(job, read_segments(job))) | {r_["segment_id"] for r_ in read_segments(job) if seed_acting.is_shout(r_)}),
                           "speakers": [s["id"] for s in price["speakers_used"]], "confirmed_at": _now(),
                           "time_min": int(price.get("time_min") or 0), "time_max": int(price.get("time_max") or 0)}
        if lip_plan is not None:
            job["dub_plan"]["lipsync"] = lip_plan
        job["room_pref"] = room if room in ROOM_CHOICES else "auto"
        job["want_tracks"] = bool(tracks)
        job["music_pref"] = "keep" if keep_music else "silence"     # music under the original voices: kept where possible / silenced as before
        job["delivery_mode"] = clean_delivery_mode(delivery_mode)   # how the voice speaks: "" = not chosen (the server setting / the provider's default)
        job["status"] = "confirmed"
        job["stage"] = "queued"
        job["percent"] = 0
        job["message"] = "Waiting for your turn..."
        job.pop("dub_failed", None)
    _save(job)
    _ev(job, "dub_confirmed", "ok",
        f"due={price['due']} (voice {price['voice']}, clones {price['clones']}, merge {price['merge']}"
        + (f", film-like acting {price['acting']}" if price.get("acting") else "")
        + (f", lip-sync {lip_plan['credits']} for {len(lip_plan['clips'])} clips / {lip_plan['seconds']}s at {lip_plan['per_sec']:g}/s" if lip_plan else "")
        + f") chars={price['chars']} lines={price['lines']} speakers={len(price['speakers_used'])}"
        + (f" delivery={job['delivery_mode']}" if job.get("delivery_mode") else "")
        + (f" charged={charge_now} (balance held less than the reserves)" if charge_now < price["due"] else ""), charge_now)
    start_worker(job["id"])
    return True, None


# --------------------------------------------------------------- dubbing

# Room sound choices offered before the dubbing starts: the measured room of the original, with how much of it is
# kept (the measurement is an estimate from separated voices and can read a little strong on recordings with laughter,
# music or crowd noise, so the default already takes a few dB off), or none at all.
def _room_lines_text(lines, decisions):
    """"0:00-1:44 small room, 0.31 s (49 lines); 2:55-3:45 dry (outdoors) (12 lines); ..." -- the room each stretch of the original got,
    neighbouring lines with the same room joined into one stretch (times of the original). "" when nothing is known. Never raises."""
    try:
        items = sorted(((float(l["orig_mid"]), decisions.get(l["sid"])) for l in lines or [] if decisions.get(l.get("sid"))), key=lambda x: x[0])
        runs = []
        for t, lab in items:
            if runs and runs[-1][2] == lab:
                runs[-1][1] = t
                runs[-1][3] += 1
            else:
                runs.append([t, t, lab, 1])

        def mmss(x):
            x = max(0, int(round(x)))
            return f"{x // 60}:{x % 60:02d}"
        out = "; ".join(f"{mmss(a)}-{mmss(b)} {lab} ({n} line{'s' if n != 1 else ''})" for a, b, lab, n in runs)
        return out if len(out) <= 1490 else out[:1480] + " ..."
    except Exception:
        return ""


ROOM_TRIM_DEFAULT = float(os.environ.get("LONGDUB_ROOM_TRIM_DB", "-4"))
ROOM_FALLBACK = os.environ.get("LONGDUB_ROOM_FALLBACK", "1").strip().lower() not in ("0", "off", "no", "false")      # 0: a room measured on too few phrases is left out, as before
ROOM_CHOICES = {"auto": ROOM_TRIM_DEFAULT, "lighter": ROOM_TRIM_DEFAULT - 4.0, "much_lighter": ROOM_TRIM_DEFAULT - 8.0, "off": None}


DUB_CHUNK_SPAN = 45.0          # seconds of dubbed speech mixed per ffmpeg call
# The app's "good" stretching values (same as tempo_mode "good" in the normal
# flow: eleven_service.py / tts_service.py). Every long dub uses them by default.
# A line that is still too long after stretching is allowed to continue into the
# silence after it (never over the next line) -- see _plan_timeline.
TEMPO_MIN = 0.85
try:      # the fastest a line may be played before its wording is shortened (env LONGDUB_TEMPO_MAX, 1.1 - 1.5)
    TEMPO_MAX = min(1.5, max(1.1, float(os.environ.get("LONGDUB_TEMPO_MAX") or 1.25)))
except ValueError:
    TEMPO_MAX = 1.25
try:      # the last-resort speed (env LONGDUB_TEMPO_HARD, 1.25 - 1.6): used only to avoid cutting a line, after rephrasing
    TEMPO_HARD = min(1.6, max(1.25, float(os.environ.get("LONGDUB_TEMPO_HARD") or 1.4)))
except ValueError:
    TEMPO_HARD = 1.4
NOCUT_MIN_LETTERS = 6          # when a line would otherwise be cut, even a short line may be reworded (not below this many letters)
MAX_FAILED_LINE_SHARE = 0.10   # more failed lines than this and the whole job fails (refunded)


def _delete_pending_voices(job):
    """Delete every temporary cloned voice this job still has on Inworld.
    Finished projects keep voices for the admin-configured period after last correction use.
    Explicit finish, failure and project deletion release them. Anything that can't be deleted right
    now stays listed and is retried by the hourly housekeeping."""
    ids = list(job.get("voices_pending_delete") or [])
    if not ids:
        return
    import inworld_service
    remaining = []
    for vid in ids:
        res = {"ok": False, "error": "no key"}
        if INWORLD_API_KEY:
            res = inworld_service.delete_voice(vid, INWORLD_API_KEY)
        if res.get("ok") or "404" in str(res.get("error", "")):
            _ev(job, "voice_deleted", "ok", vid)
        else:
            remaining.append(vid)
            _ev(job, "voice_deleted", "failed", f"{vid}: {res.get('error')}")
    job["voices_pending_delete"] = remaining
    if job_dir(job["id"]).exists():
        _save(job)


def sweep_voices():
    """Retry deleting temporary voices left behind (e.g. Inworld was down when
    the job ended)."""
    if not LONG_DIR.exists():
        return
    import voice_admin
    from config import DATA_DIR as voice_data_dir
    days = voice_admin.retention_days(voice_data_dir)
    import longdub_edits
    for d in LONG_DIR.iterdir():
        if not d.is_dir():
            continue
        with _lock_for(d.name):
            job = load_job(d.name)
            if job and longdub_edits.active(job):
                continue
            if job and job.get("status") == "provider_cleanup":
                if job["id"] in _RUNNING:
                    continue
                if job.get("voices_pending_delete"):
                    _delete_pending_voices(job)
                if not job.get("voices_pending_delete"):
                    directory = job_dir(job["id"])
                    if directory.resolve().parent != LONG_DIR.resolve():
                        raise RuntimeError("The voice cleanup directory is outside the project folder.")
                    shutil.rmtree(directory)
                    with _LOCK:
                        _JOBS.pop(job["id"], None)
                continue
            if job and job.get("voices_pending_delete") and job["id"] not in _RUNNING \
                    and job.get("status") not in ("payment_pending", "confirmed", "dubbing") and not (job.get("edit_assets") and job.get("status") == "done"
                             and (voice_admin.expires_at(job, days) or float("inf")) > _now()):
                _delete_pending_voices(job)
                if job.get("status") == "done":
                    job.setdefault("dub", {})["voices"] = {}
                    _save(job)


# A copied voice made from only a second or two of speech sounds unlike the
# speaker and unstable from line to line. Below this much clear speech the
# speaker borrows another voice instead (same gender when there is one) and the
# clone fee is returned. Changeable with the Railway variable CLONE_MIN_REFERENCE_SECONDS.
try:
    CLONE_MIN_REFERENCE_S = max(0.5, float(os.environ.get("CLONE_MIN_REFERENCE_SECONDS") or 3.0))
except ValueError:
    CLONE_MIN_REFERENCE_S = 3.0


def _speaker_gender(rows, spid):
    """The gender most of this speaker's lines were marked with (or None)."""
    count = {}
    for r in rows:
        if r.get("speaker_id") == spid and r.get("gender") in ("male", "female"):
            count[r["gender"]] = count.get(r["gender"], 0) + 1
    if not count:
        return None
    return max(sorted(count), key=lambda g: count[g])


def _list_gender(job, spid):
    """The gender of a speaker in the speaker list (chosen by the person, or heard), else None."""
    sp = next((x for x in (job or {}).get("speaker_list") or [] if x.get("id") == spid), None)
    g = gender_context.clean((sp or {}).get("gender"))
    return g if g in ("male", "female") else None


def _pick_donor(spid, good, rows, job=None):
    """Which already-copied speaker lends a voice to `spid`: the one with the
    most lines among those of the same gender, else the one with the most
    lines overall. Ties go to the earlier speaker, so a restart picks the same.
    The gender comes from the speaker list first (8 Nov 2026: unknownWoman 1, whose lines had been moved to her from men,
    was given a man's voice because only the old marks on her lines were read)."""
    def lines(s):
        return sum(1 for r in rows if r.get("speaker_id") == s)

    def gender_of(s):
        return _list_gender(job, s) or _speaker_gender(rows, s)
    gender = gender_of(spid)
    same = [s for s in good if gender and gender_of(s) == gender]
    pool = same or list(good)
    best = max(lines(s) for s in pool)
    return next(s for s in pool if lines(s) == best)


def _stock_voice(gender, api_key):
    """One of our ready-made voices of this gender (one made for Arabic first), or None."""
    try:
        import inworld_service
        voices = (inworld_service.fetch_library(api_key) or {}).get("voices") or []
        pick = [v for v in voices if v.get("gender") == gender]
        pick.sort(key=lambda v: (not v.get("arabic"), str(v.get("voice_id") or "")))
        return pick[0] if pick else None
    except Exception as ex:
        print(f"[longdub] no stock voice: {type(ex).__name__}: {ex}")
        return None


def _clone_sample(job, spid, rows, out_dir):
    """One reference clip (up to ~20 s, well under Inworld's 30 s limit) for a
    speaker, cut from that speaker's longest lines in the separated voices.
    Lines found only by ear are added when the heard ones do not reach
    CLONE_MIN_REFERENCE_S. Returns (path or None, seconds)."""
    wd = _wd(job)
    ref = wd / "vocals_mono.wav"
    if not ref.exists():
        ref = wd / "audio.wav"
    total = float(job.get("analysis", {}).get("audio_duration") or 0) or ffmpeg_utils.get_media_duration(ref)
    cands = [r for r in rows if r.get("speaker_id") == spid and (r.get("text") or "").strip()
             and r["end"] - r["start"] > 0.3]
    _un = set()
    try:     # a voice is copied from clear speech the AI heard; lines found only by ear are used only to reach the minimum
        _un = set(unheard_ids(job, rows))
    except Exception:
        pass
    raised = _raised_ids(job, rows, spid, cands)
    cands.sort(key=lambda r: (r.get("segment_id") in _un, r.get("segment_id") in raised, -(r["end"] - r["start"])))
    parts, acc = [], 0.0
    for r in cands:
        if acc >= 20.0:
            break
        if r.get("segment_id") in _un and acc >= CLONE_MIN_REFERENCE_S:
            break
        a = max(0.0, float(r["start"]) - 0.35)
        b = min(total, float(r["end"]) + 0.35)
        d = min(b - a, 28.0 - acc)
        if d < 0.3:
            continue
        out = out_dir / f"ref_{spid}_{len(parts)}.wav"
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-ss", f"{a:.3f}", "-t", f"{d:.3f}", "-i", str(ref), "-vn", "-ac", "1",
                                 "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le", str(out)])
        if out.exists() and out.stat().st_size > 2000:
            parts.append(out)
            acc += d
    if acc < 0.5 or not parts:
        return None, acc
    final = out_dir / f"ref_{spid}.wav"
    if len(parts) == 1:
        shutil.copy(parts[0], final)
    else:
        _concat_wavs(parts, final)
    if acc < 1.0:
        padded = out_dir / f"ref_{spid}_pad.wav"
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(final), "-af", f"apad=pad_dur={1.15 - acc:.3f}", "-ac", "1",
                                 "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le", str(padded)])
        final = padded
        acc = 1.15
    for p in parts:
        try:
            p.unlink()
        except Exception:
            pass
    return final, acc


RAISED_PITCH = 1.3      # 1.120.0: a line this much higher than the speaker's usual pitch is raised (calling out, shouting)


def _raised_ids(job, rows, spid, cands):
    """1.120.0: the ids of this speaker's lines spoken clearly above his usual pitch. Ali's film, part 2a: Mohammad's longest
    lines were him calling out to Quraysh (about 200 Hz against his usual 90-110 Hz), so the voice sample, built from the
    longest lines, was 17 of 21 seconds of a raised voice. Those lines now come last; they are still used when nothing else is
    there. Never raises."""
    try:
        hz = _line_pitches(job, rows)
        mine = sorted(hz[r["segment_id"]] for r in rows if r.get("speaker_id") == spid and hz.get(r["segment_id"]))
        if len(mine) < 3:
            return set()
        usual = mine[len(mine) // 2]
        return {r["segment_id"] for r in cands if hz.get(r["segment_id"], 0) > RAISED_PITCH * usual}
    except Exception:
        return set()


def _clone_with_retry(name, wav, source_language="en"):
    import inworld_service
    # The sample is English speech, so the voice is labelled English (see
    # inworld_service.CLONE_SAMPLE_LANGUAGE, changeable with the Railway variable
    # INWORLD_CLONE_LANGUAGE). If the service refuses the label, the default
    # one is tried.
    last = ""
    lang = inworld_service.CLONE_SAMPLE_LANGUAGE if languages.get(source_language).code == "en" else languages.get(source_language).whisper_code
    for attempt in range(3):
        try:
            return inworld_service.clone_voice_from_file(name, wav, INWORLD_API_KEY, language_code=lang), ""
        except Exception as ex:
            last = inworld_service._http_error_detail(ex)
            if languages.get(source_language).code == "en" and lang != inworld_service.DEFAULT_LANGUAGE and "language" in str(last).lower():
                lang = inworld_service.DEFAULT_LANGUAGE
            time.sleep(5 * (attempt + 1))
    return None, last


def _voice_text(text, waqf="auto", gap=None):
    """The exact text submitted for speech, also retained in line metadata."""
    from arabic_waqf import pausal
    return pausal(text, waqf, gap)


def clean_delivery_mode(value):
    """How the voice speaks (Inworld deliveryMode): stable, balanced or creative; "" = the customer did not choose."""
    value = str(value or "").strip().lower()
    return value if value in ("stable", "balanced", "creative") else ""


TTS_NOTE = threading.local()       # what the last _tts_with_retry of this thread went through (TTS_NOTE.info), for the callers' logs


_TAG_START = re.compile("^\\s*\\[[^\\]\u0600-\u06FF]*\\]\\s*")      # an instruction for the voice: English words in brackets
_ODD_MARKS = re.compile("[\u06D6-\u06ED\u0640\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF\u061C\u00AD]")
_BRACKETS = re.compile(r"[\[\]{}<>\u00AB\u00BB\uFD3E\uFD3F]")
_HARAKAT = re.compile("[\u0610-\u061A\u064B-\u065F\u0670]")


def _empty_audio_texts(text):
    """[(name, text)]: the cleaned copies tried, one request each, when the voice gave empty audio (1.96.4). The voice reads text in
    square brackets as an instruction (a line that is all brackets says nothing), and Quran marks, tatweel and invisible direction
    marks are not letters; as a last try the line is read without its vowel marks."""
    out, seen = [], {text}
    no_tag = _TAG_START.sub("", text, count=1)
    no_sounds = re.sub(r"\[(?:" + "|".join(re.escape(v) for v in SOUNDS.values()) + r")\]", " ", no_tag)   # a sound is never read as a word
    clean = re.sub(r"\s+", " ", _BRACKETS.sub(" ", _ODD_MARKS.sub("", no_sounds))).strip()
    plain = re.sub(r"\s+", " ", _HARAKAT.sub("", clean)).strip()
    for name, t in (("without the instruction", no_tag), ("cleaned", clean), ("without vowel marks", plain)):
        if t and t not in seen and re.search(r"[^\W\d_]", t):
            out.append((name, t))
            seen.add(t)
    return out


def text_shape(text):
    """What a line is made of, without its words (for the logs of a failed line): counts of Arabic letters, vowel marks, Quran
    marks, Latin letters, digits, brackets, invisible marks and other symbols, and whether it starts with an instruction."""
    t = str(text or "")
    known = re.compile("[\\w\\s.,!?;:'\"()\\-\u060C\u061B\u061F\u06D4\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
    rest = _BRACKETS.sub("", _ODD_MARKS.sub("", t))
    return {"chars": len(t), "arabic": len(re.findall("[\u0621-\u064A\u0671-\u06D3]", t)), "harakat": len(_HARAKAT.findall(t)),
            "quran_marks": len(re.findall("[\u06D6-\u06ED]", t)), "latin": len(re.findall("[A-Za-z]", t)),
            "digits": len(re.findall(r"\d", t)), "brackets": len(_BRACKETS.findall(t)),
            "invisible": len(re.findall("[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF\u061C\u00AD]", t)),
            "other": len(known.sub("", rest)), "tag": bool(_TAG_START.match(t))}


# Human sounds a person writes into a Text to voice line as (LAUGH), (YAWN) ... (1.97.1, Ali): sent to the voice as its own sound tags.
# name in the text (spaces or underscores, any case) -> the voice's tag. Tested 10 Nov 2026 with the Arabic voice Nour: laugh, yawn,
# cry, sigh and cough were each heard, and no English word was spoken.
SOUNDS = {"LAUGH": "laugh", "CHUCKLE": "chuckle", "GIGGLE": "giggle", "SIGH": "sigh", "GASP": "gasp", "CRY": "cry", "SOB": "sob",
          "SNIFFLE": "sniffle", "YAWN": "yawn", "COUGH": "cough", "CLEAR THROAT": "clear throat", "SNEEZE": "sneeze",
          "BREATHE": "breathe", "GULP": "gulp"}
_SOUND_ALIASES = {"LAUGHS": "LAUGH", "LAUGHING": "LAUGH", "SIGHS": "SIGH", "CRIES": "CRY", "CRYING": "CRY", "YAWNS": "YAWN",
                  "COUGHS": "COUGH", "GASPS": "GASP", "SOBS": "SOB", "BREATH": "BREATHE", "THROAT": "CLEAR THROAT"}
SOUND_RE = re.compile(r"\(\s*(" + "|".join(sorted((k.replace(" ", "[ _]+") for k in list(SOUNDS) + list(_SOUND_ALIASES)), key=len, reverse=True))
                      + r")\s*\)", re.IGNORECASE)


def sound_name(match_text):
    """The canonical name (LAUGH, CLEAR THROAT, ...) of a sound written like (laughs) or (clear_throat)."""
    k = re.sub(r"[\s_]+", " ", match_text.strip("() \t").upper())
    return _SOUND_ALIASES.get(k, k)


def _sound_tags(text):
    """(LAUGH) -> [laugh] in the copy sent to the voice; anything else in round brackets stays as it is."""
    return SOUND_RE.sub(lambda m: "[" + SOUNDS[sound_name(m.group(0))] + "]", text or "")


def _protect_brackets(text):
    """The voice reads anything in square (or curly) brackets as an instruction and does not say it: a line written entirely in
    brackets came back as empty audio (tested 10 Nov 2026: "[قُلْ هُوَ اللَّهُ أَحَدٌ]" empty, the same words without brackets spoken).
    So the person's own brackets become round ones in the copy sent to the voice; the instruction at the start is kept."""
    m = _TAG_START.match(text or "")
    head, rest = (m.group(0), text[m.end():]) if m else ("", text or "")
    return head + rest.replace("[", "(").replace("]", ")").replace("{", "(").replace("}", ")")


def _tts_with_retry(voice_id, text, waqf="auto", gap=None, delivery=None):
    import inworld_service
    text = _voice_text(text, waqf, gap)          # only the copy sent to the voice gets the stop form (at a real stop, see arabic_waqf); the stored text never changes
    text = _sound_tags(_protect_brackets(text))
    import urllib.error
    last, empty = "", 0
    info = {"tries": 0, "empty": 0, "fallback": "", "tried": []}
    TTS_NOTE.info = info

    def say(t):
        info["tries"] += 1
        return inworld_service.synthesize(voice_id, t, INWORLD_API_KEY, language="ar", **({"delivery": delivery} if delivery else {}))
    for wait in (0, 4, 12, 30):
        if wait:
            time.sleep(wait)
        try:
            return say(text), ""
        except inworld_service.EmptyAudio as ex:
            last, empty = str(ex), empty + 1
            info["empty"] = empty
            if empty >= 2:      # empty twice: the same answer comes for this text, waiting longer does not help (9 Nov 2026)
                break
        except urllib.error.HTTPError as ex:
            last = inworld_service._http_error_detail(ex)
            if ex.code in (400, 401, 403, 404, 422):
                break
        except Exception as ex:
            last = str(ex)
    if empty:
        for name, t in _empty_audio_texts(text):
            info["tried"].append(name)
            try:
                audio = say(t)
                info["fallback"] = name
                print(f"[tts] empty audio for a line: spoken {name} ({info['tries']} requests)")
                return audio, ""
            except inworld_service.EmptyAudio as ex:
                last = str(ex)
            except Exception as ex:
                last = str(ex)
                break
    return None, last


SILENCE_TRIM_DB = -50          # below this a voice is treated as silence at the start/end of a line
# Most a line is made louder / quieter to match the original speaker. 14 dB since 1.96.2 (was 8): a whispered AI line comes out very
# quiet, and on the Prophet Ahmed chapter 1 the whispered lines at 4:30 and 4:34 ended 4.9 and 6.1 dB under the original because the
# limit stopped them; Ali listened and chose them "as loud as the original". A boost still never pushes the peak above PEAK_CEIL_DB.
GAIN_MAX_DB = float(os.environ.get("LONGDUB_GAIN_MAX_DB", "14") or 14)
PEAK_CEIL_DB = -1.0            # a boosted line never peaks above this


def _trim_silence(raw_path, out_wav):
    """Copy of a generated line without the silence the voice adds before and
    after the words (a little is kept so nothing is clipped). Returns its
    length, or None when nothing sensible came out."""
    af = (f"silenceremove=start_periods=1:start_threshold={SILENCE_TRIM_DB}dB:start_silence=0.03,areverse,"
          f"silenceremove=start_periods=1:start_threshold={SILENCE_TRIM_DB}dB:start_silence=0.08,areverse")
    try:
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(raw_path), "-af", af, "-ac", "2", "-ar", str(SAMPLE_RATE),
                                 "-acodec", "pcm_s16le", str(out_wav)])
        d = ffmpeg_utils.get_media_duration(out_wav)
        return d if d >= 0.15 else None
    except Exception:
        return None


import voice_level
from voice_level import LEVEL_FOLLOW, LEVEL_SPREAD_DB, LEVEL_MIN_LINES, ACTIVE_BELOW_DB      # one level for each speaker (also used by the short dub)
_active_level = voice_level.active_level


def _speech_levels(path, start=None, dur=None):
    """(level_db, peak_db) of the speech in a file or a slice of it (see _active_level). (None, None) when there is no speech to measure;
    a file soundfile cannot read is measured with ffmpeg (_speech_levels_ffmpeg)."""
    try:
        import soundfile as _sf
        sr = _sf.info(str(path)).samplerate
        a = int(max(0.0, float(start or 0.0)) * sr)
        frames = int(float(dur) * sr) if dur else -1
        x, _ = _sf.read(str(path), start=a, frames=frames, dtype="float32", always_2d=True)
    except Exception:
        return _speech_levels_ffmpeg(path, start, dur)
    r = _active_level(x.mean(axis=1), sr)
    return r if r else (None, None)


def _speech_levels_ffmpeg(path, start=None, dur=None):
    """(mean_db, max_db) of the SPEECH in a file or a slice of it -- pauses are
    left out, so a line with pauses is not judged quieter than it is. Uses the
    info log level because volumedetect prints its result at that level (the
    shared helper in ffmpeg_utils asks for errors only and so never sees it).
    Returns (None, None) when there is no speech to measure."""
    cmd = ["ffmpeg", "-nostats", "-hide_banner"]
    if start is not None:
        cmd += ["-ss", f"{float(start):.3f}"]
    if dur is not None:
        cmd += ["-t", f"{float(dur):.3f}"]      # before -i: the slice is cut from the INPUT (the filter drops silence, so an output limit would read on)
    cmd += ["-i", str(path)]
    cmd += ["-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=-1:stop_duration=0.25:stop_threshold=-45dB,"
                   "volumedetect", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        m1 = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", p.stderr or "")
        m2 = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", p.stderr or "")
        if m1 and m2:
            return float(m1.group(1)), float(m2.group(1))
    except Exception:
        pass
    return None, None


def _volume_stats(path):
    """(mean_db, max_db) of a whole file, or (None, None)."""
    try:
        p = subprocess.run(["ffmpeg", "-nostats", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=300)
        m1 = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", p.stderr or "")
        m2 = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", p.stderr or "")
        if m1 and m2:
            return float(m1.group(1)), float(m2.group(1))
    except Exception:
        pass
    return None, None


FAINT_BG_MEAN_DB = -50.0     # a separated background this quiet on average is reported to the user
# what the background goes through on its way into the final video (no fixed cut: its level is set from the ORIGINAL audio beforehand)
BG_MIX_FILTER = "volume=1.0"  # local levels are measured; no global EQ or automatic gain


def _bg_final_event(job, wd, bg_mix, dub_full):
    """Log how loud the background really is in the final video, next to the original's and the voices'."""
    try:
        pauses = []
        pp = wd / "pauses.json"
        if pp.exists():
            pauses = [tuple(x) for x in json.loads(pp.read_text(encoding="utf-8"))]
        rep = bg_duck.final_level_report(bg_mix, BG_MIX_FILTER, dub_full, pauses)
        if not rep:
            return
        msg = f"background in the final video {rep['final_bg_all']} dB overall"
        if "final_bg_pauses" in rep:
            msg += f", {rep['final_bg_pauses']} dB in the pauses of the voices"
        if "final_bg_while_dub_speaks" in rep:
            msg += f", {rep['final_bg_while_dub_speaks']} dB while the dubbed voice speaks"
        if "dub_voice" in rep:
            msg += f"; dubbed voice {rep['dub_voice']} dB"
        _ev(job, "background_final", "info", msg)
    except Exception as ex:
        print(f"[longdub] final level report skipped: {ex}")


def _bg_levels_event(job, wd, bg):
    """Log how loud the original and the separated background are (overall and in the pauses of
    the voices), so 'no music' can be told apart from 'music lost in the separation'."""
    try:
        pauses = []
        pp = wd / "pauses.json"
        if pp.exists():
            pauses = [tuple(x) for x in json.loads(pp.read_text(encoding="utf-8"))]
        orig = wd / "audio.wav"
        if not orig.exists():
            return
        voc = wd / "vocals.wav"
        rep = bg_duck.level_report(orig, bg, pauses, voc if voc.exists() else None)
        if not rep:
            return
        msg = f"original {rep['orig_all']} dB, separated background {rep['bg_all']} dB overall"
        if "orig_pauses" in rep:
            msg += (f"; in the {rep['pause_sec']:g}s where nobody speaks: original {rep['orig_pauses']} dB, "
                    f"background {rep['bg_pauses']} dB")
            if "voc_pauses" in rep:
                msg += f"; separated voices track in those pauses {rep['voc_pauses']} dB"
        _ev(job, "background_levels", "info", msg)
    except Exception as ex:
        print(f"[longdub] level report skipped: {ex}")


try:      # 1.121.0: the speed a line may have before its wording is shortened (Ali: "stay with the exact pace ... rephrase the
    # line to be shorter"). 1.0 = the natural pace; TEMPO_MAX is now only the last resort when no shorter wording fits.
    FIT_TEMPO = min(1.25, max(1.0, float(os.environ.get("LONGDUB_FIT_TEMPO") or 1.0)))
except ValueError:
    FIT_TEMPO = 1.0


def _pick_tempo(actual, slot, room):
    """How fast to play a generated line of `actual` seconds.
    slot = the length the original line had; room = the time the line may
    really use (its slot plus the silence after it, never over the next line).
    1. It fits its own slot: slow it down a little to fill it if that stays in
       our "good" range, else keep it natural.
    2. It is longer than its slot but fits the silence after it: keep it
       natural and let it run on into that silence (no speeding up at all).
    3. Still too long: speed it up, but never beyond the "good" limit; if it is
       still too long the mixer has to cut its end (reported as a warning).
    Returns (tempo, at_limit)."""
    own = max(min(slot, room), 0.3)
    room = max(room, own)
    if actual <= own:
        # 1.121.0: never slowed down to fill the original's length. Ali, 12 Dec 2026: "slowing a part of continuous speech of a
        # person is very obvious and bad"; every line keeps the pace it was spoken at.
        return 1.0, False
    if actual <= room:
        return 1.0, False
    req = actual / room
    if req > TEMPO_MAX:
        return TEMPO_MAX, True
    return req, False


def _voice_gain(o_db, d_db, d_peak=None, anchor=None):
    """Gain (dB) for a generated line: see voice_level.voice_gain (this file's limits: +-GAIN_MAX_DB, peak under PEAK_CEIL_DB)."""
    return voice_level.voice_gain(o_db, d_db, d_peak, anchor, GAIN_MAX_DB, PEAK_CEIL_DB)


def _speaker_anchors(levels_by_speaker):
    return voice_level.speaker_anchors(levels_by_speaker)


def _level_voices(job, dub, rows):
    """Brings the lines of each speaker to a steady level (see voice_level). Never raises; logs what it did."""
    try:
        by_row = {r["segment_id"]: r for r in rows}
        items = []
        for sid, m in dub["lines"].items():
            r = by_row.get(sid)
            if r:
                items.append({"key": sid, "speaker": r["speaker_id"], "orig": m.get("original_mean_db"), "dub": m.get("dub_level_db"),
                              "peak": m.get("dub_peak_db")})
        gains, anchors, stats = voice_level.level_lines(items, GAIN_MAX_DB, PEAK_CEIL_DB)
        job["voice_anchor"] = {str(k): v for k, v in anchors.items()}
        for sid, g in gains.items():
            dub["lines"][sid]["gain_db"] = round(g, 1)
        try:      # 1.119.0: a shouted line that is louder than its speaker's usual level follows the original's level all the way up
            loud = []
            for it in items:
                anchor = anchors.get(str(it.get("speaker")))
                if (it.get("orig") is not None and it.get("dub") is not None and anchor is not None and it["orig"] > anchor
                        and (it["key"] in set((job.get("dub_plan") or {}).get("shout_ids") or []) or seed_acting.is_shout(by_row.get(it["key"])))):
                    g = voice_level.voice_gain(it["orig"], it["dub"], it.get("peak"), None, GAIN_MAX_DB, PEAK_CEIL_DB)
                    if g > float(dub["lines"][it["key"]].get("gain_db") or 0) + 0.05:
                        loud.append((it["key"], round(g - float(dub["lines"][it["key"]].get("gain_db") or 0), 1)))
                        dub["lines"][it["key"]]["gain_db"] = round(g, 1)
            if loud:
                _ev(job, "shout_levels", "info", f"{len(loud)} shouted line(s) follow the original's full level: "
                    + ", ".join(f"{s_} +{d_} dB" for s_, d_ in loud[:30]))
        except Exception as ex_sl:
            print(f"[longdub] shouted-line levels skipped: {ex_sl}")
        names = {s["id"]: s.get("name") for s in (job.get("speaker_list") or [])}
        if stats:
            _ev(job, "voice_levels", "info", voice_level.describe(stats, names))
        # Measuring only (no gain changes here): which lines still end up well under their target level, and what held them there --
        # the gain limit or the peak limit. Kept on the line itself and summarised in the log, so a quiet line can be traced to its cause.
        short = voice_level.shortfalls(items, None, GAIN_MAX_DB, PEAK_CEIL_DB)
        for m in dub["lines"].values():
            m.pop("level_miss_db", None)
            m.pop("level_limit", None)
        for sid, info in short.items():
            dub["lines"][sid]["level_miss_db"] = info["miss"]
            dub["lines"][sid]["level_limit"] = info["limit"]
        if short:
            def where(sid):
                r = by_row.get(sid) or {}
                t = r.get("start")
                at = f"{int(float(t) // 60)}:{int(float(t) % 60):02d}" if isinstance(t, (int, float)) else str(sid)
                return f"{at} {names.get(r.get('speaker_id')) or r.get('speaker_id') or ''}".strip()
            _ev(job, "voice_level_shortfalls", "info", voice_level.describe_shortfalls(short, {sid: where(sid) for sid in short}))
    except Exception as ex:
        print(f"[longdub] voice levelling skipped: {ex}")


def _fit_line(raw_path, out_wav, slot, room, loud_ref, start):
    """Fit one generated line into its time slot (see _pick_tempo) and match its
    loudness to the original speaker. Returns metadata for the mixer."""
    trimmed = out_wav.with_name(out_wav.stem + "_trim.wav")
    src = raw_path
    actual = _trim_silence(raw_path, trimmed)
    if actual is not None:
        src = trimmed
    else:
        actual = ffmpeg_utils.get_media_duration(raw_path)
    if actual <= 0:
        actual = max(min(slot, room), 0.3)
    tempo, warn = _pick_tempo(actual, slot, room)
    cmd = ["ffmpeg", "-y", "-i", str(src)]
    if abs(tempo - 1.0) > 0.02:
        cmd += ["-filter:a", f"atempo={tempo:.6f}"]
    cmd += ["-ac", "2", "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le", str(out_wav)]
    ffmpeg_utils.run_ffmpeg(cmd)
    try:
        trimmed.unlink()
    except Exception:
        pass
    dur = ffmpeg_utils.get_media_duration(out_wav)
    gain = 0.0
    o_mean = None
    d_mean = d_max = None
    try:
        o_mean, _o_max = _speech_levels(loud_ref, start, max(min(slot, room), 0.3))
        d_mean, d_max = _speech_levels(out_wav)
        if o_mean is not None and d_mean is not None and o_mean > -60 and d_mean > -60:
            gain = _voice_gain(o_mean, d_mean, d_max)       # the level of the speaker's other lines is taken into account later: _level_voices
    except Exception:
        gain = 0.0
        d_mean = d_max = None
    return {"dur": round(dur, 3), "tempo": round(tempo, 3), "warn": warn, "gain_db": round(gain, 1), "original_mean_db": o_mean,
            "dub_level_db": d_mean, "dub_peak_db": d_max,
            "raw": round(actual, 3), "slot": round(slot, 2), "room": round(room, 2)}


def _mix_part(input_index, allowed, delay_ms, gdb, trim):
    vol = f"volume={10 ** (gdb / 20.0):.4f}," if abs(gdb) > 0.05 else ""
    if trim:
        fade_start = max(0, allowed - 0.06)
        return (f"[{input_index}]{vol}aformat=channel_layouts=stereo,atrim=0:{allowed:.3f},"
                f"afade=t=out:st={fade_start:.3f}:d=0.06,asetpts=PTS-STARTPTS,"
                f"adelay={delay_ms}|{delay_ms},apad[a{input_index - 1}]")
    return (f"[{input_index}]{vol}aformat=channel_layouts=stereo,atrim=0:{allowed:.3f},"
            f"asetpts=PTS-STARTPTS,adelay={delay_ms}|{delay_ms},apad[a{input_index - 1}]")


def _mix_chunk(items, s0, s1, fit_dir, out_wav):
    """Mix the lines of one stretch of the timeline into an exact-length wav
    (s0..s1 are sample positions)."""
    n = s1 - s0
    t0 = s0 / float(SAMPLE_RATE)
    inputs = ["-f", "lavfi", "-t", f"{n / float(SAMPLE_RATE) + 1.0:.3f}", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo"]
    parts = []
    for idx, it in enumerate(items):
        inputs += ["-i", str(fit_dir / f"{it['seg']}.wav")]
        delay_ms = max(0, int(round((it["start"] - t0) * 1000)))
        parts.append(_mix_part(idx + 1, max(it["allowed"], 0.05), delay_ms, it["gain_db"], it["trim"]))
    ins = "".join(f"[a{i}]" for i in range(len(items)))
    parts.append(f"[0]{ins}amix=inputs={len(items) + 1}:duration=first:normalize=0,"
                 f"atrim=end_sample={n},asetpts=PTS-STARTPTS[out]")
    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y"] + inputs + ["-filter_complex", ";".join(parts), "-map", "[out]",
                                                         "-ac", "2", "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le",
                                                         str(out_wav)])


def _plan_timeline(lines, total, place=None, overlap=None):
    """Decide, for every generated line, how much of it may play and split the
    timeline into stretches that start at a line, so no line crosses a
    stretch boundary. `place` ({segment: start}, from dub_timing) moves lines a little so that none has to be cut;
    `overlap` ({segment: seconds}) is how much of a line's tail may play under the next line. Without them a line may
    run into the silence after it but never over the next line (its end is then cut -- the old behaviour, now only
    the last resort). Returns (kept_items, chunks[(items, s0, s1)], dropped)."""
    place = place or {}
    overlap = overlap or {}
    for it in lines:
        it["orig_start"] = it["start"]
        if it.get("seg") in place:
            it["start"] = float(place[it["seg"]])
    lines = sorted(lines, key=lambda x: x["start"])
    dropped = []
    for i, it in enumerate(lines):
        nxt = lines[i + 1]["start"] - 0.05 if i + 1 < len(lines) else total
        room = nxt - it["start"] + float(overlap.get(it.get("seg"), 0.0))
        it["allowed"] = min(it["dur"], room)
        it["trim"] = it["dur"] > it["allowed"] + 0.02
        if it["allowed"] <= 0.02:
            dropped.append(it)
    kept = [it for it in lines if it["allowed"] > 0.02]
    groups, cur, cur_end = [], [], 0.0
    for it in kept:
        if cur and it["start"] - cur[0]["start"] >= DUB_CHUNK_SPAN and it["start"] >= cur_end - 1e-6:
            groups.append(cur)
            cur, cur_end = [], 0.0
        cur.append(it)
        cur_end = max(cur_end, it["start"] + it["allowed"])
    if cur:
        groups.append(cur)
    total_samples = int(math.ceil(total * SAMPLE_RATE))
    chunks = []
    for k, g in enumerate(groups):
        s0 = 0 if k == 0 else int(math.floor(g[0]["start"] * SAMPLE_RATE))
        s1 = total_samples if k == len(groups) - 1 else int(math.floor(groups[k + 1][0]["start"] * SAMPLE_RATE))
        chunks.append((g, s0, s1))
    return kept, chunks, dropped


REPHRASE_ENABLED = True
REPHRASE_TRIES = 2             # at most this many shorter versions are tried (spoken) for one line
SHORTEN_MEANING_RETRIES = 1    # a shorter wording that changes the meaning is asked again this many times (told what it lost)
# Shortening a line asks Gemini 4 Argon twice (the shorter wording, then a separate meaning check). Priced at its price from
# 1 Dec 2026: measured about $0.009 per line on the Air Force One clip (30 lines), so 1 credit per line we try to shorten.
# A reserve is part of the dubbing price (per minute; the clip needed about 4 lines a minute); what is not used is given back.
SHORTEN_CREDITS_PER_LINE = 1
SHORTEN_PER_MIN = 4.0


def _shorten_reserve(cfg, duration_sec):
    """Credits kept aside in the dubbing price for shortening lines that are too long (the unused part is given back)."""
    if not REPHRASE_ENABLED:
        return 0
    rate = max(0.0, float((cfg or {}).get("shorten_per_min", SHORTEN_PER_MIN) or 0))
    return int(math.ceil(max(0.0, float(duration_sec or 0)) / 60.0 * rate)) if rate else 0


# 1.123.0: a line acted a second time (shortened to fit, or acted to a slowed-down original) is charged once more; the price
# keeps room for this share of the lines and gives back what is not used (Ali, 12 Dec 2026: "the price has to be changed also").
try:
    ACT_RETAKE_SHARE = min(1.0, max(0.0, float(os.environ.get("LONGDUB_ACT_RETAKE_SHARE") or 0.3)))
except ValueError:
    ACT_RETAKE_SHARE = 0.3
ACTING_EST_LINES_PER_MIN = 12      # lines per minute assumed in the first estimate (The Switch: 26 lines in 2:15)
ACTING_WAIT_SEC = 2 * seed_acting.CALL_TIMEOUT_SEC + 120


def _acting_estimate(duration_sec):
    """Credits for the film-like acting in the first estimate (before the lines exist): about 12 lines a minute."""
    if not seed_acting.enabled(FAL_API_KEY, GEMINI_API_KEY):
        return 0
    n_ = int(math.ceil(max(0.0, float(duration_sec or 0)) / 60.0 * ACTING_EST_LINES_PER_MIN))
    return seed_acting.line_price(n_ + int(math.ceil(n_ * ACT_RETAKE_SHARE)))


# 1.126.0: with film-like acting on every line the copied voice is only the fallback (Ali's last dubs: 4 to 8 of 67-108 lines),
# yet every speaker was copied and given the Arabic accent first (about 10 minutes and 5 credits a speaker). Now a ready-made voice
# of the same gender speaks the measuring take of each line (its length decides the shortening; nobody hears it when the line is
# acted) and a speaker is copied only when one of his lines keeps the standard voice. LONGDUB_LAZY_CLONES=0 restores the old order.
LAZY_CLONES = os.environ.get("LONGDUB_LAZY_CLONES", "1").strip().lower() not in ("0", "false", "off", "no")


def _lazy_clones(plan):
    import seed_acting
    return bool(LAZY_CLONES and int((plan or {}).get("acting") or 0) and (plan or {}).get("acting_ids", "x") is None
                and seed_acting.ready(FAL_API_KEY, GEMINI_API_KEY))


def _measure_voices(job, dub, sp_ids, rows_all, d, names):
    """1.126.0: the voice sample from the film for every speaker (editrefs, for the acting) and a ready-made voice of his gender
    for the measuring takes. Returns {speaker: voice id}, or None when no ready-made voice is there (then voices are copied
    first, as before). Never raises."""
    try:
        measure = dub.setdefault("measure", {})
        refs_ = job_dir(job["id"]) / "editrefs"
        refs_.mkdir(parents=True, exist_ok=True)
        stock_ = {}
        for spid in sp_ids:
            if not (refs_ / f"{spid}.wav").exists():
                wav, secs = _clone_sample(job, spid, rows_all, d)
                if wav is not None:
                    if secs >= 1.0:
                        shutil.copyfile(wav, refs_ / f"{spid}.wav")
                    try:
                        wav.unlink()
                    except Exception:
                        pass
            if measure.get(spid):
                continue
            g = _list_gender(job, spid) or _speaker_gender(rows_all, spid) or "male"
            if g not in stock_:
                stock_[g] = _stock_voice(g, INWORLD_API_KEY)
            if not stock_[g]:
                return None
            measure[spid] = stock_[g]["voice_id"]
        _save(job)
        _ev(job, "voices_deferred", "info", f"{len(sp_ids)} speaker(s): voice samples from the film ready; voices are copied only "
            "for speakers with a line in the standard voice (measuring takes with a ready-made voice)")
        return measure
    except Exception as ex:
        print(f"[longdub] measuring voices not set up (voices are copied first): {type(ex).__name__}: {ex}")
        return None


def _final_voices(job, dub, rows, voice_for, loud_ref, d, prepare=None):
    """1.126.0: every line that is not an acted take (refused, meaning changed, no sample...) is spoken again with its speaker's
    real voice (voice_for copies it on first use); it keeps its wording, place and fitting. Never raises."""
    try:
        need = [r for r in rows if r["segment_id"] in dub["lines"] and dub["lines"][r["segment_id"]].get("engine") != "seed"
                and not dub["lines"][r["segment_id"]].get("final_voice")]
        if need and prepare is not None:
            prepare([r["speaker_id"] for r in need])          # every voice that is needed is copied first, the accents all at once
        for k, r in enumerate(need):
            sid = r["segment_id"]
            ctx = (dub.get("ctx") or {}).get(sid)
            if not ctx:
                continue
            _mark(job, "speak", 73, f"Speaking the remaining lines in their own voice ({k + 1} of {len(need)})...")
            v = voice_for(r["speaker_id"])
            text = f"{ctx['tag']}{ctx['text']}"
            audio, err = _tts_with_retry(v, text, r.get("waqf"), ctx["gap"], job.get("delivery_mode"))
            if audio is None:
                _ev(job, "line_generation", "failed", f"{sid}: the final voice could not speak it ({err}); the measuring take stays")
                continue
            raw = d / "lines" / f"{sid}_final.mp3"
            raw.write_bytes(audio)
            old = dub["lines"][sid]
            m = _fit_line(raw, d / "fit" / f"{sid}.wav", ctx["slot"], ctx["room"], loud_ref, float(r["start"]))
            for k_ in ("start", "seg", "chars", "pace"):
                if k_ in old:
                    m[k_] = old[k_]
            m["voice_text"] = _voice_text(text, r.get("waqf"), ctx["gap"])
            m["final_voice"] = True
            dub["lines"][sid] = m
            raw.unlink(missing_ok=True)
        _save(job)
        if need:
            _ev(job, "final_voices", "ok", f"{len(need)} line(s) in the standard voice spoken with the speaker's copied voice")
    except Exception as ex:
        import traceback
        print(f"[longdub] final voices: {ex}\n{traceback.format_exc()}")


def _refund_unused_clones(job, uid, dub, sp_ids, plan, names):
    """1.126.0: the clone charge back for every speaker whose voice was never copied (all his lines were acted). Once each."""
    refund = int((plan or {}).get("clone_each") or 0)
    done = dub.setdefault("clone_refunded", {})
    back = []
    for spid in sp_ids:
        if not refund or spid in dub["voices"] or done.get(spid):
            continue
        if _remaining(job, "dub") >= refund and _refund(job, uid, refund, "dub", f"clone:{spid}"):
            done[spid] = refund
            back.append(names.get(spid) or spid)
    _save(job)
    if back:
        _ev(job, "clone_refund", "ok", f"{len(back)} voice(s) never needed copying (every line acted): {len(back) * refund} credits back "
            f"({', '.join(back)[:400]})", len(back) * refund)


def _seed_too_slow(arabic, slot):
    """1.121.0: the pace check of a film-like take (the same rule as for the standard voice, _slow_take): a take read slower than
    SLOW_TAKE_RATE letters a second that is longer than the original line is tried again."""
    def check(path):
        trimmed = Path(str(path) + ".trim.wav")
        try:
            raw = _trim_silence(Path(path), trimmed) or ffmpeg_utils.get_media_duration(path)
        finally:
            trimmed.unlink(missing_ok=True)
        return _slow_take(arabic, {"raw": raw}, max(float(slot), 0.3))
    return check


def _own_voice(job, spid, rows, work):
    """1.120.0: the speaker's own voice from the film for the film-like acting (seed_acting.own_voice_sample): the sample his
    voice copy was made from (editrefs), or, for a speaker who had too little speech for a copy, what there is of it. None when
    there is too little; then Lisan's voice of that speaker is the sample, as before. Never raises."""
    try:
        import seed_acting
        ref = job_dir(job["id"]) / "editrefs" / f"{spid}.wav"
        if not ref.exists():
            wav, _secs = _clone_sample(job, spid, rows, work)
            if wav is None:
                return None
            ref = wav
        return seed_acting.own_voice_sample(ref, work / f"own_{spid}.mp3")
    except Exception as ex:
        print(f"[longdub] own voice sample not made for {spid}: {type(ex).__name__}: {ex}")
        return None


def _start_acting(job, dub, rows, voice_for, loud_ref, d):
    """Film-like acting (1.111.0, seed_acting): one take per line, made in the background while the voices are made.
    Returns ({segment: future}, pool) -- ({}, None) when it is off for this job. Never raises."""
    plan = job.get("dub_plan") or {}
    acting = dub.setdefault("acting", {})          # segment -> "seed" or why the Inworld take was kept
    if not int(plan.get("acting") or 0) or not seed_acting.ready(FAL_API_KEY, GEMINI_API_KEY) or not Path(loud_ref).exists():
        return {}, None
    futs, work = {}, None
    try:
        work = d / "acting"
        work.mkdir(parents=True, exist_ok=True)
        tp = seed_acting.pool()
        samples = {}
        own = 0
        inputs = dub.setdefault("acting_inputs", {})       # 1.120.0: segment -> [voice sample, original line], for a take of a shortened line
        only = plan.get("acting_ids")                 # 1.119.0: None = every line; a list = only these (the shouted lines)
        for r in rows:
            sid = r["segment_id"]
            if sid in dub["lines"] or sid in dub["failed"] or sid in acting or not (r.get("arabic_text") or "").strip():
                continue
            if only is not None and sid not in only:
                continue
            spid = r.get("speaker_id")
            if spid not in samples:
                samples[spid] = _own_voice(job, spid, rows, work)
                if samples[spid]:
                    own += 1
                else:
                    samples[spid] = seed_acting.voice_sample(
                        lambda t, v=voice_for(spid): _tts_with_retry(v, t, "auto", 99.0, job.get("delivery_mode"))[0], work / f"voice_{spid}.mp3")
            perf = seed_acting.original_clip(loud_ref, r["start"], r["end"], work / f"orig_{sid}.mp3")
            if not samples[spid] or not perf:
                acting[sid] = "no sample"
                continue
            inputs[sid] = [str(samples[spid]), str(perf)]
            futs[sid] = None        # 1.125.0: the take is started once the line's final wording is known (_submit_acting)
        _ev(job, "acting_started", "info", f"{len(futs)} line(s) for the film-like acting" + (" (the shouted lines)" if only is not None else "")
            + f", {len(samples)} voice sample(s) ({own} from the speaker's own voice in the film)")
        return futs, tp
    except Exception as ex:
        print(f"[longdub] film-like acting not started: {type(ex).__name__}: {ex}")
        return futs, None


def _use_acting(job, dub, sid, fut, meta, slot, room, cap, loud_ref, d, start):
    """The checked Seed take of one line replaces its Inworld take when it fits the same room at the allowed speed; otherwise
    the Inworld take stays. Returns the metadata of the take that is used. Never raises."""
    acting = dub.setdefault("acting", {})
    try:
        res = fut.result(timeout=ACTING_WAIT_SEC)
    except Exception as ex:
        acting[sid] = f"no take ({type(ex).__name__})"
        return meta
    return _place_acting(dub, sid, res, meta, slot, room, cap, loud_ref, d, start)


def _acting_again(job, dub, r, text, meta, slot, room, cap, loud_ref, d, stretch=None, progress=None):
    """1.120.0: one more film-like take, of a SHORTER wording of the line (the line was shortened to fit its time). Before, a
    shortened line always kept the standard voice; with every line acted, that put Lisan's copied voice back in the middle of
    the speaker's own one. Uses the samples _start_acting made. Returns the metadata of the take that is used. Never raises."""
    import seed_acting
    sid = r["segment_id"]
    acting = dub.setdefault("acting", {})
    try:
        sample, perf = (dub.get("acting_inputs") or {}).get(sid) or (None, None)
        if not (sample and perf and Path(sample).exists() and Path(perf).exists()):
            acting[sid] = "line shortened"
            return meta
        if stretch and stretch > 1.02:
            # 1.123.0: no shorter wording reaches the original's length. The actor's line is played slower (same pitch) so Seed
            # gets the time the Arabic needs and does not drop words; the take is then sped back up to fit (Ali, 12 Dec 2026:
            # "as an exception, can we fastforward these lines and present it to seedaudio").
            slow_ = Path(perf).with_name(Path(perf).stem + "_slow.mp3")
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(perf), "-af",
                                     f"atempo={1.0 / min(stretch, ACT_STRETCH_MAX):.4f}", "-ac", "1", "-ar", "44100", "-b:a", "128k", str(slow_)])
            if slow_.exists():
                perf = str(slow_)
        again = dub.setdefault("acting_again", [])
        if sid not in again:
            again.append(sid)        # 1.123.0: a second acted take is charged once more (the price reserves room for it)
        res = seed_acting.take(job["id"], text, Path(sample), Path(perf), d / "acting" / f"take_{sid}_short.wav",
                               FAL_API_KEY, GEMINI_API_KEY, str(r.get("emotion") or ""), keep_last=True,
                               too_slow=_seed_too_slow(text, slot), on_try=progress)
        return _place_acting(dub, sid, res, meta, slot, room, max(cap, TEMPO_MAX), loud_ref, d, float(r["start"]))      # last resort
    except Exception as ex:
        acting[sid] = f"line shortened ({type(ex).__name__})"
        return meta


ACT_STRETCH_MAX = 1.6      # 1.123.0: the actor's line is played at most this much slower for Seed (then sped back up)
# 1.122.0: a film-like take follows the actor's timing, so Arabic that needs more time than the original line made Seed drop words
# at the end (Ali's part 2a: «مِنْ تُرَابٍ», «رَبِّي», «عَلِيُّ» missing; each of those lines needed 1.3 to 2.1 times the original's
# length). Ali, 12 Dec 2026: "adapt the shortening to be exact as seedaudio wants it ... not exceeding its length". A line whose
# natural Arabic is more than ACT_LENGTH_SLACK times the original is shortened (same meaning, checked) before it is acted.
try:
    ACT_LENGTH_SLACK = min(1.5, max(1.0, float(os.environ.get("LONGDUB_ACT_LENGTH_SLACK") or 1.1)))
except ValueError:
    ACT_LENGTH_SLACK = 1.1


def _submit_acting(job, dub, r, text, pool, d, stretch=None, tag="take"):
    """1.125.0: starts the film-like take of one line in the background (4 at a time), with its FINAL wording. Before, the takes
    were started with the first wording and a line that was shortened later was acted again while every other line waited
    (Ali's part 2a, 12 Dec 2026: 68 minutes instead of 34). stretch > 1: the actor's line is played that much slower for Seed
    (1.123.0), the take is sped back up when it is placed. Returns the future, or None."""
    import seed_acting
    sid = r["segment_id"]
    try:
        sample, perf = (dub.get("acting_inputs") or {}).get(sid) or (None, None)
        if not (sample and perf and Path(sample).exists() and Path(perf).exists()):
            dub.setdefault("acting", {})[sid] = "no sample"
            return None
        slot = float(r["end"]) - float(r["start"])
        # 1.131.0: the original line is no longer sent (seed_acting.PERFORMANCE_REF), so a slowed copy of it means nothing
        if stretch and stretch > 1.02 and seed_acting.PERFORMANCE_REF:
            slow_ = Path(perf).with_name(Path(perf).stem + f"_slow_{tag}.mp3")
            ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(perf), "-af",
                                     f"atempo={1.0 / min(stretch, ACT_STRETCH_MAX):.4f}", "-ac", "1", "-ar", "44100", "-b:a", "128k", str(slow_)])
            if slow_.exists():
                perf = str(slow_)
                dub.setdefault("acting_stretched", {})[sid] = round(min(stretch, ACT_STRETCH_MAX), 2)
                slot = slot * min(stretch, ACT_STRETCH_MAX)
        return pool.submit(seed_acting.take, job["id"], text, Path(sample), Path(perf), d / "acting" / f"{tag}_{sid}.wav",
                           FAL_API_KEY, GEMINI_API_KEY, str(r.get("emotion") or ""), keep_last=True,
                           too_slow=_seed_too_slow(text, slot))
    except Exception as ex:
        dub.setdefault("acting", {})[sid] = f"not started ({type(ex).__name__})"
        return None


try:      # 1.132.0: share of the acted lines that may fail for a technical reason before the dub is stopped (env, 0.1 - 0.9)
    ACTING_ERROR_SHARE = min(0.9, max(0.1, float(os.environ.get("LONGDUB_ACTING_ERROR_SHARE") or 0.3)))
except ValueError:
    ACTING_ERROR_SHARE = 0.3
ACTING_ERROR_MIN_LINES = 5


def _acting_service_broken(dub, sids):
    """1.132.0: "" when the film-like takes went normally; otherwise a short report for the log. A take that failed for a
    TECHNICAL reason (the service answered with an error, gave no take in time, or could not be started) counts; a take the
    service refused for its content, or that failed the word check, does not: those are about single lines. The dub is
    stopped when at least ACTING_ERROR_MIN_LINES lines and ACTING_ERROR_SHARE of the acted lines failed that way."""
    try:
        sids = [s for s in sids if s]
        if not sids:
            return ""
        acting = dub.get("acting") or {}
        bad = [str(acting.get(s) or "") for s in sids
               if str(acting.get(s) or "").startswith(("error", "no take", "not started"))]
        if len(bad) < ACTING_ERROR_MIN_LINES or len(bad) < ACTING_ERROR_SHARE * len(sids):
            return ""
        import collections
        common, k = collections.Counter(b[:100] for b in bad).most_common(1)[0]
        return f"{len(bad)} of {len(sids)} acted lines failed for a technical reason; most often ({k}x): {common}"
    except Exception:
        return ""


def _finish_acting(job, dub, rows, pend, pool, loud_ref, d):
    """1.125.0: places the finished film-like takes, line by line in order, after every line has its standard take. A take that
    is still too long is acted once more to a slowed-down original (this second take counts twice in the price), all at the
    same time; if that is too long as well, the take is sped up as the last resort (_acting_last_resort). Never raises."""
    by_id = {r["segment_id"]: r for r in rows}
    order = [r["segment_id"] for r in rows if r["segment_id"] in pend]
    m_all = len(order)

    def place(sid, fut, k, again=False):
        p_ = pend[sid]
        r = by_id[sid]
        _mark(job, "speak", 65 + int(8 * k / max(1, m_all)), f"Acting the lines like the original ({k + 1} of {m_all})...")
        meta = dub["lines"].get(sid)
        if meta is None or fut is None:
            return False
        try:
            res = fut.result(timeout=ACTING_WAIT_SEC)
        except Exception as ex:
            dub.setdefault("acting", {})[sid] = f"no take ({type(ex).__name__})"
            return False
        cap = TEMPO_MAX if (again or sid in (dub.get("acting_stretched") or {})) else p_["cap"]
        m2 = _place_acting(dub, sid, res, meta, p_["slot"], p_["room"], cap, loud_ref, d, float(r["start"]))
        if (dub.get("acting") or {}).get(sid) == "seed":
            for k_ in ("start", "seg", "chars", "pace", "voice_text"):
                if k_ in meta:
                    m2[k_] = meta[k_]
            dub["lines"][sid] = m2
            if sid in (dub.get("rephrased") or {}):
                dub["rephrased"][sid]["seed"] = True
            return False
        return str((dub.get("acting") or {}).get(sid) or "").startswith("too long")

    try:
        long_ = []
        for k, sid in enumerate(order):
            if place(sid, pend[sid].get("fut"), k):
                long_.append(sid)
        _save(job)
        import seed_acting
        if long_ and not seed_acting.PERFORMANCE_REF:
            # 1.131.0: without the original line there is no slowed original to act to; a second take would be the same request
            # again (and count twice in the price), so a take that is too long goes straight to the last resort
            for sid in long_:
                meta = _acting_last_resort(dub, sid, dub["lines"][sid], pend[sid]["slot"], pend[sid]["room"], loud_ref, d,
                                           float(by_id[sid]["start"]))
                if (dub.get("acting") or {}).get(sid) == "seed":
                    for k_ in ("start", "seg", "chars", "pace", "voice_text"):
                        if k_ in dub["lines"][sid]:
                            meta[k_] = dub["lines"][sid][k_]
                    dub["lines"][sid] = meta
            long_ = []
        if long_:          # a second take for each, all at the same time, to a slowed original
            again = {}
            for sid in long_:
                raw_ = float(((dub.get("acting_long") or {}).get(sid) or {}).get("raw") or 0)
                st_ = raw_ / max(pend[sid]["slot"], 0.3)
                again[sid] = _submit_acting(job, dub, by_id[sid], pend[sid]["text"], pool, d, stretch=st_, tag="again")
                if again[sid] is not None:
                    dub.setdefault("acting_again", []).append(sid)
            for k, sid in enumerate(long_):
                if place(sid, again.get(sid), k, again=True):
                    meta = _acting_last_resort(dub, sid, dub["lines"][sid], pend[sid]["slot"], pend[sid]["room"], loud_ref, d,
                                               float(by_id[sid]["start"]))
                    if (dub.get("acting") or {}).get(sid) == "seed":
                        for k_ in ("start", "seg", "chars", "pace", "voice_text"):
                            if k_ in dub["lines"][sid]:
                                meta[k_] = dub["lines"][sid][k_]
                        dub["lines"][sid] = meta
        _save(job)
    except Exception as ex:
        import traceback
        print(f"[longdub] film-like takes not placed: {ex}\n{traceback.format_exc()}")


def _again_progress(job, i, n):
    """1.124.0: a second acted take can need several tries of about half a minute; the progress names the try, so the bar's text
    moves while the line is worked on (Ali, 12 Dec 2026: "update the progress bar often")."""
    def show(k, of):
        _mark(job, "speak", 10 + int(55 * i / max(1, n)), f"Acting the line again ({i + 1} of {n} · try {k}/{of})...")
        _save(job)
    return show


def _place_acting(dub, sid, res, meta, slot, room, cap, loud_ref, d, start):
    """Puts a finished Seed take in place of the line's standard take when it fits (see _use_acting). A take that is too long is
    kept (dub["acting_long"]) for _acting_last_resort. Never raises."""
    acting = dub.setdefault("acting", {})
    keep_file = False
    try:
        import resource_meter
        resource_meter.add_api_usd(float(res.get("usd") or 0))
    except Exception:
        pass
    if not res.get("ok"):
        acting[sid] = f"{res.get('status')}: {res.get('detail') or ''}"[:120]
        return meta
    try:
        out = d / "fit" / f"{sid}.acting.wav"
        m2 = _fit_line(Path(res["path"]), out, slot, room, loud_ref, start)
        if m2["dur"] > room + 0.02 or m2["tempo"] > cap + 0.02:
            acting[sid] = f"too long ({m2['raw']:.1f}s for {room:.1f}s)"
            dub.setdefault("acting_long", {})[sid] = {"raw": float(m2.get("raw") or 0), "path": str(res.get("path") or ""),
                                                      "kept": bool(res.get("kept")), "detail": str(res.get("detail") or "")}
            keep_file = True
            out.unlink(missing_ok=True)
            return meta
        os.replace(out, d / "fit" / f"{sid}.wav")
        m2["voice_text"] = meta.get("voice_text")
        m2["engine"] = "seed"
        acting[sid] = "seed"
        (dub.setdefault("acting_long", {})).pop(sid, None)
        if res.get("kept"):          # 1.121.0: every try had a wrong letter or a slow pace; the last one is used and named
            dub.setdefault("acting_kept", {})[sid] = {"t": round(float(start), 1), "why": str(res.get("status") or ""),
                                                      "detail": str(res.get("detail") or "")[:160]}
        else:
            (dub.setdefault("acting_kept", {})).pop(sid, None)
        return m2
    except Exception as ex:
        acting[sid] = f"not used ({type(ex).__name__})"
        return meta
    finally:
        if not keep_file:
            try:
                Path(res.get("path") or "").unlink(missing_ok=True)
            except Exception:
                pass


def _acting_last_resort(dub, sid, meta, slot, room, loud_ref, d, start):
    """1.121.0: no shorter wording was found for a film-like take that is too long: it is used anyway, sped up to TEMPO_MAX (as
    the standard voice would be), rather than switching this line to the copied voice. Never raises."""
    long_ = (dub.get("acting_long") or {}).get(sid) or {}
    p_ = long_.get("path")
    if not p_ or not Path(p_).exists():
        return meta
    res = {"ok": True, "path": p_, "kept": long_.get("kept"), "status": "words" if long_.get("kept") else "ok",
           "detail": long_.get("detail") or "", "usd": 0.0}
    return _place_acting(dub, sid, res, meta, slot, room, TEMPO_MAX, loud_ref, d, start)


def _acting_refund(job, uid, dub):
    """Gives back the film-like acting of every line that kept its Inworld take (refused, failed word check, too long, or
    shortened later). Once."""
    plan = job.get("dub_plan") or {}
    reserve = int(plan.get("acting") or 0)
    if not reserve or dub.get("acting_settled"):
        return
    per = max(0, int(plan.get("acting_per_line") or 1))
    later = set((dub.get("nocut") or {}).get("rephrased") or []) | {s for s, v in (dub.get("rephrased") or {}).items()
                                                                     if not (isinstance(v, dict) and v.get("seed"))}
    acted = [s for s, v in (dub.get("acting") or {}).items() if v == "seed" and s not in later and s in dub.get("lines", {})]
    twice = [s for s in (dub.get("acting_again") or []) if s in acted]           # 1.123.0: acted a second time
    used = min(reserve, (len(acted) + len(twice)) * per)
    back = reserve - used
    reasons = {}
    for s, v in (dub.get("acting") or {}).items():
        if v != "seed":
            k = str(v).split(":")[0].split(" (")[0]
            reasons[k] = reasons.get(k, 0) + 1
    why = ", ".join(f"{k} {n}" for k, n in sorted(reasons.items()))
    if back <= 0:
        dub["acting_settled"] = True
        _ev(job, "acting_done", "ok", f"{len(acted)} line(s) acted like the original; the whole reserve of {reserve} credits was used")
        return
    if _remaining(job, "dub") >= back and _refund(job, uid, back, "dub", "acting_unused"):
        dub["acting_settled"] = True
        dub["acting_refund"] = back
        _ev(job, "acting_done", "ok", f"{len(acted)} line(s) acted like the original, {len(twice)} of them twice ({used} credits); {back} of {reserve} credits back"
            + (f"; kept the standard voice: {why}" if why else ""), back)
    else:
        _ev(job, "acting_done", "failed", f"{back} credits not yet confirmed; retried on the next run")


def _shorten_refund(job, uid, dub):
    """Gives back the part of the shortening reserve that was not used (1 credit per line we tried to shorten). Once."""
    plan = job.get("dub_plan") or {}
    reserve = int(plan.get("shorten") or 0)
    if not reserve or dub.get("shorten_settled"):
        return
    used = min(reserve, len(dub.get("shorten_asked") or []) * SHORTEN_CREDITS_PER_LINE)
    back = reserve - used
    if back <= 0:
        dub["shorten_settled"] = True
        _ev(job, "shorten_cost", "ok", f"{len(dub.get('shorten_asked') or [])} line(s) sent for shortening: the whole reserve of {reserve} credits was used")
        return
    if _remaining(job, "dub") >= back and _refund(job, uid, back, "dub", "shorten_unused"):
        dub["shorten_settled"] = True
        dub["shorten_refund"] = back
        _ev(job, "shorten_refund", "ok", f"{len(dub.get('shorten_asked') or [])} line(s) sent for shortening ({used} credits): {back} of {reserve} credits back", back)
    else:
        _ev(job, "shorten_refund", "failed", f"{back} credits not yet confirmed; retried on the next run")
try:      # a line with fewer Arabic letters than this is never rewritten shorter (env LONGDUB_REPHRASE_MIN_LETTERS, 8 - 40)
    REPHRASE_MIN_LETTERS = min(40, max(8, int(float(os.environ.get("LONGDUB_REPHRASE_MIN_LETTERS") or 14))))
except Exception:
    REPHRASE_MIN_LETTERS = 14
# Very short lines keep their emotion and their full meaning: their audio is played at the tempo limit at most
# (a slightly cut end is better than a different sentence). Rewriting them halved their words (11 -> 5 letters).


# 1.118.0: a take read unnaturally slowly never becomes a line without a fight. Measured on Ali's film (10 Dec 2026): normal takes
# run at 8 to 10 Arabic letters a second, the slow ones at 4 to 6 (seg_81: 11 letters in 2.83 s), and the dub then reworded the
# line shorter or fast-forwarded it to make up for the voice. A take is "slow" when it is under SLOW_TAKE_RATE AND longer than
# the original line (a slow original has a long slot: there a slow Arabic is right). It is then spoken again with a plainer
# instruction (see the callers' ladders); the fastest take is used, and a line that stays slow is reported, never hidden.
SLOW_TAKE_RATE = 7.0          # Arabic letters a second, pauses included
SLOW_TAKE_MIN_LETTERS = 8     # shorter lines (a shouted name) cannot be judged by their rate
SLOW_TAKES = os.environ.get("LONGDUB_SLOW_TAKES", "1").strip().lower() not in ("0", "false", "off", "no")


def _take_rate(arabic, meta):
    raw = float((meta or {}).get("raw") or 0)
    return (_ar_letters(arabic) / raw) if raw > 0 else 0.0


def _slow_take(arabic, meta, slot):
    """True when this take is read too slowly to be used as it is (see SLOW_TAKE_RATE)."""
    try:
        rate = _take_rate(arabic, meta)
        return bool(SLOW_TAKES and _ar_letters(arabic) >= SLOW_TAKE_MIN_LETTERS and 0 < rate < SLOW_TAKE_RATE
                    and float(meta.get("raw") or 0) > float(slot) * 1.05)
    except Exception:
        return False


def _retake_slow(job, r, voice_id, tag, ladder, meta, raw, fit_wav, slot, room, loud_ref, start, gap, delivery_mode=None):
    """Speaks a slow take again with each instruction of the ladder [(name, tag)] until one is not slow; the fastest take stays in
    raw / fit_wav. Returns (meta, the tag of the take that is used). meta["slow_take"] says what happened; meta["slow"] is set
    when every take was slow. Never raises: any trouble keeps the take there was."""
    sid, arabic = r["segment_id"], r["arabic_text"].strip()
    first = _take_rate(arabic, meta)
    best, best_tag, used, tried = meta, tag, "first take", []
    try:
        for name, t in ladder:
            audio, _err = _tts_with_retry(voice_id, f"{t}{arabic}", r.get("waqf"), gap, delivery_mode)
            if audio is None:
                tried.append(f"{name}: not spoken")
                continue
            raw2, fit2 = raw.with_name(raw.stem + ".again" + raw.suffix), fit_wav.with_name(fit_wav.stem + ".again.wav")
            raw2.write_bytes(audio)
            m2 = _fit_line(raw2, fit2, slot, room, loud_ref, start)
            tried.append(f"{name}: {_take_rate(arabic, m2):.1f}")
            if float(m2.get("raw") or 9e9) < float(best.get("raw") or 9e9):
                os.replace(raw2, raw)
                os.replace(fit2, fit_wav)
                best, best_tag, used = m2, t, name
            else:
                for p in (raw2, fit2):
                    try:
                        p.unlink()
                    except Exception:
                        pass
            if not _slow_take(arabic, best, slot):
                break
    except Exception as ex:
        print(f"[longdub] slow-take retake of {sid} stopped: {type(ex).__name__}: {ex}")
    still = _slow_take(arabic, best, slot)
    best["slow_take"] = {"first": round(first, 1), "rate": round(_take_rate(arabic, best), 1), "used": used, "tried": tried}
    if still:
        best["slow"] = True
    try:
        _ev(job, "slow_take", "failed" if still else "ok",
            f"{sid} at {float(r['start']):.1f}s: {_ar_letters(arabic)} letters read at {first:.1f} a second (too slow, {float(meta.get('raw') or 0):.2f}s for a "
            f"{float(slot):.2f}s line); spoken again -> " + "; ".join(tried) + f". Used: {used}" + (" -- STILL SLOW" if still else ""))
    except Exception:
        pass
    return best, best_tag


def _ar_letters(text):
    """Arabic letters of a text (no spaces, no tashkeel marks) -- a good measure of how long it takes to say."""
    return len(re.sub(r"[\s\u064B-\u065F\u0670\u0640]", "", text or ""))


def _rephrase_gender(job, r, rows_all=None):
    """Keep the reviewed line as the reference, including during a second rewrite."""
    rows = rows_all if rows_all is not None else read_segments(job)
    rows = rows or [r]
    reviewed = next((x for x in rows if x.get("segment_id") == r["segment_id"]), r)
    context = _gender_args(job, rows, [reviewed]) or {}
    line = context.get("lines", {}).get(r["segment_id"], {})
    context["reviewed_arabic_text"] = reviewed.get("arabic_text") or r["arabic_text"]
    if gender_context.clean(reviewed.get("addressee")):
        line["reviewed_addressee"] = gender_context.clean(reviewed["addressee"])
    context.setdefault("lines", {})[r["segment_id"]] = line
    return context


def _shorten_context(rows, sid, before=2, after=1):
    """The lines around one line (speaker, original, Arabic) for the shortening and its meaning check."""
    rows = rows or []
    ids = [x.get("segment_id") for x in rows]
    if sid not in ids:
        return None
    i = ids.index(sid)
    pick = lambda x: {"speaker": str(x.get("speaker") or ""), "english": str(x.get("text") or "")[:300],
                      "arabic": str(x.get("arabic_text") or "")[:300]}
    return {"before": [pick(x) for x in rows[max(0, i - before):i]], "after": [pick(x) for x in rows[i + 1:i + 1 + after]]}


def _rephrase_to_fit(job, r, tag, meta, slot, room, voice_id, loud_ref, d, cap=None, gap=None, min_letters=None, rows_all=None, target=None):
    """A line that is still too long after using the silence after it and the
    "good" stretch would have its end cut. Instead, ask for a SHORTER version of
    the same sentence (same meaning), speak that, and use it if it is shorter.
    Up to REPHRASE_TRIES tries. Returns (meta, new_text) -- new_text is None when
    nothing better was found (the original line and meta stay). cap = the speed-up this speaker's delivery allows (default TEMPO_MAX)."""
    import gemini_service
    import arabic_rewrite_guard
    cap = min(TEMPO_MAX, cap or TEMPO_MAX)
    sid = r["segment_id"]
    gender = _rephrase_gender(job, r, rows_all)
    context = gender.get("lines", {}).get(sid, {})
    reviewed = gender["reviewed_arabic_text"]
    # Preserve the legacy no-context request for old callers with no gender evidence.
    gender_kw = {"gender": gender} if (gender.get("speakers") or context.get("reviewed_addressee")
                 or context.get("addressee_is") or arabic_rewrite_guard.address_gender(reviewed)) else {}
    cur_text = r["arabic_text"].strip()
    best_meta, best_text, best_out = meta, None, None
    src_kw = {"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}
    ctx = _shorten_context(rows_all if rows_all is not None else read_segments(job), sid)
    rejected = []           # shorter wordings the meaning check turned down: the next ask is told what they lost
    attempt = 0
    meaning_asks = 0
    while attempt < REPHRASE_TRIES:
        attempt += 1
        letters = _ar_letters(cur_text)
        actual = float(best_meta.get("raw") or 0)
        if letters < (min_letters or REPHRASE_MIN_LETTERS) or actual <= 0:
            break
        # speech time we are aiming for, so that at the "good" limit it fits the room with a little to spare;
        # 1.122.0: target = the original line's own length (the film-like take follows the actor's timing)
        target_raw = (target * (0.97 if attempt == 1 else 0.88)) if target else room * cap * (0.92 if attempt == 1 else 0.82)
        ratio = target_raw / actual
        if ratio >= 0.97:
            break
        max_letters = max(3, int(letters * ratio))
        asked = job.setdefault("dub", {}).setdefault("shorten_asked", [])
        if sid not in asked:
            asked.append(sid)   # this line costs a shortening (SHORTEN_CREDITS_PER_LINE): counted once, however often it is asked
        new = None
        for ask in range(2):        # the AI service sometimes answers with nothing: ask once more
            try:
                new = gemini_service.shorten_arabic_line(job["id"], r.get("text") or "", cur_text, max_letters, GEMINI_API_KEY, **gender_kw, **src_kw,
                                                         context=ctx, rejected=rejected)
            except Exception as ex:
                print(f"[longdub] rephrase call failed for {sid}: {ex}")
            if new:
                break
            time.sleep(2)
        if not new:
            _ev(job, "line_rephrase", "failed", f"{sid}: the AI service gave no usable answer (try {attempt})")
            break
        if _ar_letters(new) >= letters * 0.95:
            _ev(job, "line_rephrase", "failed", f"{sid}: the new text was not shorter (try {attempt})")
            break
        if needs_tashkeel(new):
            try:
                got = gemini_service.add_tashkeel_lines(job["id"], [{"segment_id": sid, "arabic_text": new}], GEMINI_API_KEY)
                if got:
                    new = merge_tashkeel(new, got.get(sid, ""))
            except Exception as ex:
                print(f"[longdub] tashkeel for a rephrased line failed: {ex}")
        conflict = arabic_rewrite_guard.conflict(reviewed, new, context.get("speaker_gender"),
                                                    context.get("addressee_is") or context.get("reviewed_addressee"))
        if conflict:
            _ev(job, "line_rephrase", "failed", f"{sid}: shorter wording rejected ({conflict}); keeping the reviewed wording")
            break
        # the meaning comes first: a separate reader compares the shorter wording with the reviewed line; if it lost anything,
        # it is not used (and not spoken). One more ask is told what was lost; after that the line keeps its longer wording.
        verdict = None
        try:
            verdict = gemini_service.check_shortened_arabic(job["id"], r.get("text") or "", reviewed, new, GEMINI_API_KEY, **src_kw, context=ctx)
        except Exception as ex:
            print(f"[longdub] meaning check failed for {sid}: {ex}")
        if not verdict or not verdict.get("same"):
            lost = (verdict or {}).get("lost") or "the meaning check gave no answer"
            _ev(job, "line_rephrase", "failed", f"{sid}: shorter wording rejected, it does not say the same ({lost}): {new}")
            rejected.append({"text": new, "lost": lost})
            if verdict is None or meaning_asks >= SHORTEN_MEANING_RETRIES:
                break
            meaning_asks += 1
            attempt -= 1          # a wording that was not spoken does not use up a try
            continue
        audio, err = _tts_with_retry(voice_id, f"{tag}{new}", r.get("waqf"), gap, job.get("delivery_mode"))
        if audio is None:
            _ev(job, "line_rephrase", "failed", f"{sid}: the voice service did not speak the shorter version: {err}")
            break
        raw2 = d / "lines" / f"{sid}_rp{attempt}.mp3"
        raw2.write_bytes(audio)
        out2 = d / "fit" / f"{sid}_rp{attempt}.wav"
        m2 = _fit_line(raw2, out2, slot, room, loud_ref, float(r["start"]))
        m2["voice_text"] = _voice_text(f"{tag}{new}", r.get("waqf"), gap)
        try:
            raw2.unlink()
        except Exception:
            pass
        if (m2["dur"] < best_meta["dur"] - 0.05 or m2["tempo"] < best_meta["tempo"] - 0.03       # shorter, or as long but played less fast
                or (target and float(m2.get("raw") or 0) < float(best_meta.get("raw") or 0) - 0.05)):
            best_meta, best_text, best_out = m2, new, out2
            cur_text = new
            if m2["dur"] <= room + 0.02 and m2["tempo"] <= cap + 0.02 and (not target or float(m2.get("raw") or 0) <= target * ACT_LENGTH_SLACK):
                break
        else:
            break
    if best_text is not None:
        os.replace(best_out, d / "fit" / f"{sid}.wav")
    for f in (d / "fit").glob(f"{sid}_rp*.wav"):
        try:
            f.unlink()
        except Exception:
            pass
    return best_meta, best_text


def _speed_up_fit(d, sid, meta, factor):
    """Play an already fitted line `factor` times faster (the last resort before a line would be cut). Updates meta."""
    f = d / "fit" / f"{sid}.wav"
    tmp = d / "fit" / f"{sid}_sp.wav"
    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(f), "-filter:a", f"atempo={factor:.6f}", "-ac", "2", "-ar", str(SAMPLE_RATE),
                             "-acodec", "pcm_s16le", str(tmp)])
    new_dur = ffmpeg_utils.get_media_duration(tmp)
    if new_dur <= 0 or new_dur >= float(meta["dur"]) - 0.03:
        try:
            tmp.unlink()
        except Exception:
            pass
        return None
    os.replace(tmp, f)
    meta["tempo"] = round(float(meta.get("tempo") or 1.0) * factor, 3)
    meta["dur"] = round(new_dur, 3)
    meta["warn"] = True
    return meta["dur"]


def _no_cut_pass(job, dub, rows, total, voice_for, loud_ref, d, paces):
    """No generated line may be cut short. Lines that would overrun the next line are first moved a little (they use
    the silence before and after them), then reworded shorter (even short lines), then played a little faster than
    the usual limit, and only then is more movement or a short overlap allowed (see dub_timing). Returns
    {"place": {segment: start}, "overlap": {segment: seconds}} for _plan_timeline."""
    import inworld_service
    by_seg = {r["segment_id"]: r for r in rows}
    items = [{"seg": sid, "start": float(m["start"]), "dur": float(m["dur"])} for sid, m in dub["lines"].items() if sid in by_seg]
    nc = dub.setdefault("nocut", {"rephrased": [], "sped": []})

    def reduce_cb(stage, sid, target):
        m = dub["lines"].get(sid)
        r = by_seg.get(sid)
        if not m or not r:
            return None
        try:
            if stage == "speed":
                cur = float(m.get("tempo") or 1.0)
                f = min(float(m["dur"]) / max(target, 0.2), TEMPO_HARD / max(cur, 1.0))
                if f < 1.04:
                    return None
                got = _speed_up_fit(d, sid, m, f)
                if got is not None and sid not in nc["sped"]:
                    nc["sped"].append(sid)
                return got
            if stage == "rephrase" and REPHRASE_ENABLED:
                i = [x["segment_id"] for x in rows].index(sid)
                prev = (dub.get("rephrased") or {}).get(sid)
                cur_text = (prev or {}).get("after") or r["arabic_text"]
                rr = dict(r)
                rr["arabic_text"] = cur_text
                tag = (dub.get("tags") or {}).get(sid, inworld_service.row_tag(r))        # (1.118.0: the instruction a slow take was retaken with)
                gap_ = (float(rows[i + 1]["start"]) - float(r["end"])) if i + 1 < len(rows) else 99.0
                slot = max(float(r["end"]) - float(r["start"]), 0.5)
                cap_ = min(TEMPO_MAX, delivery.tempo_cap(paces.get(sid, "unknown")))
                meta2, new_text = _rephrase_to_fit(job, rr, tag, dict(m), slot, max(target, 0.3), voice_for(r["speaker_id"]), loud_ref, d,
                                                   cap=cap_, gap=gap_, min_letters=NOCUT_MIN_LETTERS, rows_all=rows)
                if new_text is None:
                    return None
                meta2.update({"start": float(r["start"]), "seg": sid, "chars": len(f"{tag}{new_text}"), "pace": paces.get(sid, "unknown")})
                dub["lines"][sid] = meta2
                dub.setdefault("rephrased", {})[sid] = {"t": round(float(r["start"]), 1), "before": (prev or {}).get("before") or r["arabic_text"].strip(),
                                                        "after": new_text, "fits": meta2["dur"] <= target + 0.02}
                _ev(job, "line_rephrased", "ok", f"{sid} at {r['start']:.1f}s (to avoid cutting it): {_ar_letters(cur_text)} -> {_ar_letters(new_text)} letters, "
                                                 f"length {meta2['dur']:.2f}s, wanted {target:.2f}s")
                if sid not in nc["rephrased"]:
                    nc["rephrased"].append(sid)
                return meta2["dur"]
        except Exception as ex:
            print(f"[longdub] no-cut step {stage} for {sid} failed: {ex}")
        return None

    plan = dub_timing.make_plan(items, total, reduce_cb)
    # the lines may have become shorter: put the final lengths back on the metas used for the mix
    for sid, m in dub["lines"].items():
        if sid in plan["durs"]:
            m["dur"] = round(float(plan["durs"][sid]), 3)
    dub["place"] = {k: round(v, 3) for k, v in plan["starts"].items()}
    dub["overlap"] = {k: round(v, 3) for k, v in plan["overlap"].items()}
    steps = []
    if plan["moved"]:
        steps.append(f"{plan['moved']} line(s) moved by up to {plan['max_move']} s")
    if plan["rephrased"]:
        steps.append(f"{len(plan['rephrased'])} reworded shorter")
    if plan["sped"]:
        steps.append(f"{len(plan['sped'])} played faster than usual (up to {TEMPO_HARD}x)")
    if plan["widened"]:
        steps.append("the allowed movement was widened")
    if plan["overlapped"]:
        steps.append(f"{len(plan['overlapped'])} line end(s) overlap the next line by up to {dub_timing.MAX_OVERLAP} s")
    if plan["drifted"]:
        steps.append(f"a run of lines without a pause was moved by up to {dub_timing.DRIFT_LAG} s")
    _ev(job, "no_cut_plan", "ok" if plan["ok"] else "partial",
        ("; ".join(steps) if steps else "every line fits its place, nothing had to be changed")
        + ("" if plan["ok"] else "; some lines still did not fit and may be cut at the very end of the video"))
    return plan


@_metered("longdub_dub", lambda job, *a, **k: job["id"], after=_log_resource)
def _save_tracks(job, dub_full, bg_mix, react, total):
    """Optional separate tracks, made from the same pieces as the final file: the dubbed voices alone, and the
    background sound (+ laughter / applause) alone, at the levels they have in the final mix. Returns
    {"voices": {size}, "effects": {size}} for what was made. Never raises past the caller's try/except."""
    jid = job["id"]
    out = {}
    tmp_v = OUTPUT_DIR / f"{jid}_voices_tmp.m4a"
    ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(dub_full), "-vn", "-c:a", "aac", "-b:a", "192k", str(tmp_v)])
    if tmp_v.exists() and tmp_v.stat().st_size > 1000:
        os.replace(tmp_v, OUTPUT_DIR / f"{jid}{TRACK_KINDS['voices']}")
        out["voices"] = {"size": (OUTPUT_DIR / f"{jid}{TRACK_KINDS['voices']}").stat().st_size}
    layers = [p for p in (bg_mix, react) if p is not None]
    if not layers:
        silence_ = OUTPUT_DIR / f"{jid}_effects_tmp.m4a"
        ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo",
                                "-t", str(total), "-c:a", "aac", "-b:a", "192k", str(silence_)])
        os.replace(silence_, OUTPUT_DIR / f"{jid}{TRACK_KINDS['effects']}")
        out["effects"] = {"size": (OUTPUT_DIR / f"{jid}{TRACK_KINDS['effects']}").stat().st_size}
    if layers:
        tmp_e = OUTPUT_DIR / f"{jid}_effects_tmp.m4a"
        cmd = ["ffmpeg", "-y"]
        for p in layers:
            cmd += ["-i", str(p)]
        parts = []
        labels = []
        k = 0
        if bg_mix is not None:
            parts.append(f"[{k}:a]{BG_MIX_FILTER}[b]")
            labels.append("[b]")
            k += 1
        if react is not None:
            parts.append(f"[{k}:a]volume=1.0[r]")
            labels.append("[r]")
        if len(labels) == 1:
            fc = ";".join(parts) + f";{labels[0]}alimiter=limit=0.97:level=disabled[out]"
        else:
            fc = ";".join(parts) + ";" + "".join(labels) + "amix=inputs=%d:duration=longest:normalize=0[m];[m]alimiter=limit=0.97:level=disabled[out]" % len(labels)
        cmd += ["-filter_complex", fc, "-map", "[out]", "-t", f"{float(total):.3f}", "-c:a", "aac", "-b:a", "192k", str(tmp_e)]
        ffmpeg_utils.run_ffmpeg(cmd)
        if tmp_e.exists() and tmp_e.stat().st_size > 1000:
            os.replace(tmp_e, OUTPUT_DIR / f"{jid}{TRACK_KINDS['effects']}")
            out["effects"] = {"size": (OUTPUT_DIR / f"{jid}{TRACK_KINDS['effects']}").stat().st_size}
    return out


def _run_dubbing(job):
    """confirmed -> per-speaker temporary voice clones -> Arabic speech line by
    line -> fit to timing -> mix in stretches -> join with the background ->
    ONE final file. Checkpointed: a restart continues where it stopped (clones
    already made are reused, never re-made, never double-charged)."""
    wd = _wd(job)
    uid = job["uid"]
    try:
        resumed = job.get("status") == "dubbing"
        job["status"] = "dubbing"
        dub = job.setdefault("dub", {})
        dub.setdefault("voices", {})
        dub.setdefault("fallback", {})
        dub.setdefault("lines", {})
        dub.setdefault("failed", [])
        dub.setdefault("started", _now())
        if resumed:
            dub["resumed"] = True
        _save(job)
        _ev(job, "dubbing_started", "info", "resumed from checkpoint" if resumed else "first run")
        plan = job["dub_plan"]
        if not INWORLD_API_KEY:
            _fail(job, "Voice generation is temporarily unavailable. Please try again later", "dub")
            return
        d = wd / "dub"
        for sub in ("", "lines", "fit", "mix"):
            (d / sub if sub else d).mkdir(parents=True, exist_ok=True)
        rows_all = read_segments(job)
        names = {sp["id"]: sp["name"] for sp in job.get("speaker_list", [])}
        rows = sorted([r for r in rows_all if (r.get("arabic_text") or "").strip()], key=lambda r: r["start"])
        total = float(job["analysis"]["audio_duration"])
        import inworld_service

        # 1. temporary voice per speaker ---------------------------------
        sp_ids = [s for s in plan["speakers"]]
        def _make_voice(spid, min_secs):
            """Copy one speaker's voice from at least `min_secs` of their clear speech."""
            wav, secs = _clone_sample(job, spid, rows_all, d)
            vid, err = (None, f"not enough clear speech to copy this voice ({secs:.1f}s, at least {min_secs:g}s needed)")
            if wav is not None and secs >= min_secs:
                refs_ = job_dir(job["id"]) / "editrefs"
                refs_.mkdir(exist_ok=True)
                shutil.copyfile(wav, refs_ / f"{spid}.wav")
                vid, err = _clone_with_retry(f"lisan-tmp-{job['id'][:8]}-{spid}", wav, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
            if wav is not None:
                try:
                    wav.unlink()
                except Exception:
                    pass
            if vid:
                dub["voices"][spid] = vid
                dub["fallback"].pop(spid, None)
                job.setdefault("voices_pending_delete", []).append(vid)
                _save(job)
                _ev(job, "voice_cloned", "ok", f"{names.get(spid)}: reference {secs:.1f}s, voice labelled '{inworld_service.CLONE_SAMPLE_LANGUAGE if languages.get(job.get('source_language')).code == 'en' else languages.get(job.get('source_language')).whisper_code}'")
            else:
                dub["fallback"][spid] = ""     # resolved below once the others are done
                _save(job)
                _ev(job, "voice_cloned", "failed", f"{names.get(spid)}: {err}")

        def _localize(stage_pct):
          if inworld_service.LOCALIZE_ENABLED and dub["voices"]:
            done_loc = dub.setdefault("localized", {})
            todo = [s for s in sp_ids if s in dub["voices"] and s not in done_loc]
            if todo:
                _mark(job, "clone" if stage_pct < 50 else "speak", stage_pct, "Giving the voices a native Arabic accent...")
                t0 = time.time()
                results = inworld_service.localize_many({s: dub["voices"][s] for s in todo}, INWORLD_API_KEY,
                                                        inworld_service.gemini_chooser(job["id"]))
                for spid in todo:
                    res = results.get(spid) or {"ok": False, "error": "no answer"}
                    done_loc[spid] = "ok" if res.get("ok") else "failed"
                    _ev(job, "voice_localized", "ok" if res.get("ok") else "failed",
                        (f"{names.get(spid)}: candidate {res.get('picked', 0) + 1} of {res.get('candidates')} approved "
                         f"(listening scores {res.get('scores') or 'none'}) {res.get('note') or ''}, {time.time() - t0:.0f}s, answer {res.get('answer')}") if res.get("ok")
                        else f"{names.get(spid)}: {res.get('error')} (the plain copied voice is used)")
                _save(job)
        lazy_ = _lazy_clones(plan)        # 1.126.0: every line is acted, so voices are copied only for the lines that need one
        busiest = None
        if lazy_:
            _mark(job, "clone", 5, "Preparing the voices...")
            measure_ = _measure_voices(job, dub, sp_ids, rows_all, d, names)
            if measure_ is None:
                lazy_ = False
        if not lazy_:
            for i, spid in enumerate(sp_ids):
                if spid in dub["voices"] or spid in dub["fallback"]:
                    continue
                _mark(job, "clone", 3 + int(7 * i / max(1, len(sp_ids))), f"Copying the voice of {names.get(spid, spid)}...")
                _make_voice(spid, CLONE_MIN_REFERENCE_S)
            if not dub["voices"]:
                # Nobody had enough speech for the normal minimum (a very short video):
                # there is no better voice to borrow, so copy each speaker from what they have.
                for spid in [s for s in sp_ids if s in dub["fallback"] and not dub["fallback"][s]]:
                    _mark(job, "clone", 9, f"Copying the voice of {names.get(spid, spid)}...")
                    _make_voice(spid, 0.5)
            # Optional (INWORLD_LOCALIZE=1): give each copied voice a native Arabic
            # accent. All speakers are done at the same time; a voice that cannot be
            # localized simply keeps sounding as it is. Checkpointed, so a restart
            # never asks (and pays) twice.
            _localize(10)
            good = [s for s in sp_ids if s in dub["voices"]]
            if not good:
                _fail(job, "We couldn't copy the speakers' voices from this video", "dub")
                return
            # A speaker whose voice couldn't be copied (or had too little clear
            # speech to copy well) borrows a copied voice - the busiest speaker of
            # the same gender when there is one - and its clone charge is refunded.
            busiest = max(good, key=lambda s: sum(1 for r in rows if r.get("speaker_id") == s))
            for spid in [s for s in sp_ids if s in dub["fallback"] and not dub["fallback"][s]]:
                donor = _pick_donor(spid, good, rows, job)
                want = _list_gender(job, spid) or _speaker_gender(rows, spid)
                stock = None
                if want and (_list_gender(job, donor) or _speaker_gender(rows, donor)) != want:
                    stock = _stock_voice(want, INWORLD_API_KEY)       # no copied voice of this gender: one of ours, never the other gender
                dub["fallback"][spid] = stock["voice_id"] if stock else dub["voices"][donor]
                refund = int(plan["clone_each"])
                if refund and _remaining(job, "dub") >= refund:
                    if _refund(job, uid, refund, "dub", f"clone:{spid}"):
                        _ev(job, "clone_refund", "ok", f"{names.get(spid)}: {refund} credits back", refund)
                    else:
                        _ev(job, "clone_refund", "failed", f"{names.get(spid)}: the refund was not confirmed and will be retried")
                job.setdefault("warnings", []).append(
                    f"The voice of {names.get(spid)} could not be copied, so " + ("one of our ready-made voices" if stock else f"{names.get(donor)}'s voice")
                    + " was used for those lines.")
                _ev(job, "voice_borrowed", "ok", f"{names.get(spid)} ({want or 'gender unknown'}): " + (f"stock voice {stock.get('name')}" if stock else f"voice of {names.get(donor)}"))
                _save(job)

        def voice_for(spid):
            if lazy_ and spid not in dub["voices"] and spid not in dub["fallback"]:
                if dub.get("final_phase"):          # after the acting: a line spoken now is heard, so it gets the real voice
                    _ensure_voices([spid])
                    if spid in dub["voices"] or spid in dub["fallback"]:
                        return dub["voices"].get(spid) or dub["fallback"].get(spid)
                return (dub.get("measure") or {}).get(spid)
            return dub["voices"].get(spid) or dub["fallback"].get(spid) or dub["voices"][busiest]

        def _ensure_voices(spids):
            """1.126.0: copies the voices of these speakers when they are first needed (a line in the standard voice), gives them
            the Arabic accent all at once, or lends another copied voice (or a ready-made one) when there is too little speech."""
            todo_ = [s for s in dict.fromkeys(spids) if s not in dub["voices"] and not dub["fallback"].get(s)]
            for k_, spid in enumerate(todo_):
                _mark(job, "speak", 73, f"Copying the voice of {names.get(spid, spid)} ({k_ + 1} of {len(todo_)})...")
                _make_voice(spid, CLONE_MIN_REFERENCE_S)
            if todo_:
                _localize(74)
            for spid in todo_:
                _borrow_if_needed(spid)
            _save(job)

        def _borrow_if_needed(spid):
            if spid not in dub["voices"]:
                good_ = [s for s in sp_ids if s in dub["voices"]]
                want = _list_gender(job, spid) or _speaker_gender(rows, spid)
                donor = _pick_donor(spid, good_, rows, job) if good_ else None
                stock = None
                if donor is None or (want and (_list_gender(job, donor) or _speaker_gender(rows, donor)) != want):
                    stock = _stock_voice(want or "male", INWORLD_API_KEY)
                dub["fallback"][spid] = (stock or {}).get("voice_id") or (dub["voices"][donor] if donor else (dub.get("measure") or {}).get(spid))
                _ev(job, "voice_borrowed", "ok", f"{names.get(spid)} ({want or 'gender unknown'}): "
                    + (f"stock voice {(stock or {}).get('name')}" if stock or not donor else f"voice of {names.get(donor)}"))

        # 2. speak every line, fit it to its slot ----------------------------
        loud_ref = wd / "vocals_mono.wav"
        if not loud_ref.exists():
            loud_ref = wd / "audio.wav"
        n = len(rows)
        paces_ = _row_paces(rows, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))          # how fast each speaker really speaks (measured): a slow one is not fast-forwarded
        acting_futs, acting_pool = _start_acting(job, dub, rows, voice_for, loud_ref, d)      # film-like acting (1.111.0), in the background
        act_pend_ = {}          # 1.125.0: segment -> the take running in the background and what is needed to place it
        shout_ids_ = set((job.get("dub_plan") or {}).get("shout_ids") or [])
        if shout_ids_:
            _ev(job, "shout_lines", "info", f"{len(shout_ids_)} line(s) are shouted in the original (pitch, style or acting note): "
                + ", ".join(pitch_check._clock(float(r_["start"])) for r_ in rows if r_["segment_id"] in shout_ids_)[:900])
        for i, r in enumerate(rows):
            sid = r["segment_id"]
            if sid in dub["lines"] or sid in dub["failed"]:
                continue
            _mark(job, "speak", 10 + int(55 * i / max(1, n)), f"Generating the Arabic voice (line {i + 1} of {n})...")
            tag = inworld_service.row_tag(r)
            if sid in shout_ids_:          # 1.119.1: the standard voice is told to shout too (it is what stays when the film-like take is refused)
                tag = inworld_service.with_shout(tag)
                dub.setdefault("tags", {})[sid] = tag
            text = f"{tag}{r['arabic_text'].strip()}"
            gap_ = (float(rows[i + 1]["start"]) - float(r["end"])) if i + 1 < n else 99.0       # silence after the line: a long one is a real stop
            audio, err = _tts_with_retry(voice_for(r["speaker_id"]), text, r.get("waqf"), gap_, job.get("delivery_mode"))
            if audio is None:
                dub["failed"].append(sid)
                _ev(job, "line_generation", "failed", f"{sid} ({len(text)} chars): {err}")
                _save(job)
                continue
            raw = d / "lines" / f"{sid}.mp3"
            raw.write_bytes(audio)
            slot = max(float(r["end"]) - float(r["start"]), 0.5)
            nxt = float(rows[i + 1]["start"]) - 0.05 if i + 1 < n else total
            if PICTURE_CUT_ROOM:
                picture_cut = image_unit.next_cut_after(r, _picture_cuts(job))
                if picture_cut is not None and picture_cut - float(r["start"]) >= 0.3:
                    nxt = min(nxt, picture_cut)
            room = max(nxt - float(r["start"]), 0.05)
            meta = _fit_line(raw, d / "fit" / f"{sid}.wav", slot, room, loud_ref, float(r["start"]))
            if _slow_take(r["arabic_text"], meta, slot) and not inworld_service.wants_slow(r):       # 1.118.0: read too slowly -> spoken again, plainer
                plain_ = inworld_service.plain_tag(r.get("emotion"))
                ladder_ = [(n_, t_) for n_, t_ in (("feeling only, no acting note", plain_), ("no instruction at all", "")) if t_ != tag] or [("the same again", tag)]
                if len(ladder_) == 2 and ladder_[0][1] == ladder_[1][1]:
                    ladder_ = ladder_[1:]
                meta, tag = _retake_slow(job, r, voice_for(r["speaker_id"]), tag, ladder_, meta, raw, d / "fit" / f"{sid}.wav", slot, room, loud_ref,
                                         float(r["start"]), gap_, job.get("delivery_mode"))
                dub.setdefault("tags", {})[sid] = tag          # the rewording passes speak with the instruction that worked
                text = f"{tag}{r['arabic_text'].strip()}"
            meta["voice_text"] = _voice_text(text, r.get("waqf"), gap_)
            new_text = None
            pace_ = paces_.get(sid, "unknown")
            cap_ = min(TEMPO_MAX, delivery.tempo_cap(pace_), FIT_TEMPO)      # 1.121.0: natural pace; longer -> shorter wording
            meta["pace"] = pace_
            # too long for its room, or fast-forwarded more than this speaker's delivery allows: the wording is shortened first
            act_long_ = (sid in acting_futs and float(meta.get("raw") or 0) > slot * ACT_LENGTH_SLACK)      # 1.122.0
            if REPHRASE_ENABLED and (meta["dur"] > room + 0.02 or meta["tempo"] > cap_ + 0.02 or act_long_) and _ar_letters(r["arabic_text"]) >= REPHRASE_MIN_LETTERS:
                _mark(job, "speak", 10 + int(55 * i / max(1, n)), f"Shortening a line to fit (line {i + 1} of {n})...")
                meta, new_text = _rephrase_to_fit(job, r, tag, meta, slot, room, voice_for(r["speaker_id"]), loud_ref, d, cap=cap_, gap=gap_, rows_all=rows,
                                                  target=slot if act_long_ else None)
                meta["pace"] = pace_
            still_long_ = act_long_ and float(meta.get("raw") or 0) > slot * ACT_LENGTH_SLACK
            if sid in acting_futs and acting_pool is not None:
                # 1.125.0: the take starts now, with the final wording, and runs while the next lines are spoken; a wording
                # that still needs more time than the actor's line is acted to a slowed-down original (1.123.0)
                acting_futs.pop(sid, None)
                act_pend_[sid] = {"slot": slot, "room": room, "cap": cap_, "text": new_text or r["arabic_text"],
                                  "fut": _submit_acting(job, dub, r, new_text or r["arabic_text"], acting_pool, d,
                                                        stretch=(float(meta.get("raw") or 0) / max(slot, 0.3)) if still_long_ else None)}
            meta.update({"start": float(r["start"]), "seg": sid, "chars": len(text) if new_text is None else len(f"{tag}{new_text}")})
            if new_text is not None:
                fits = meta["dur"] <= room + 0.02
                dub.setdefault("rephrased", {})[sid] = {"t": round(float(r["start"]), 1), "before": r["arabic_text"].strip(),
                                                        "after": new_text, "fits": fits}
                if (dub.get("acting") or {}).get(sid) == "seed":
                    dub["rephrased"][sid]["seed"] = True      # 1.120.0: the shorter wording was acted too (it counts as acted)
                _ev(job, "line_rephrased", "ok" if fits else "partial",
                    f"{sid} at {r['start']:.1f}s: {_ar_letters(r['arabic_text'])} -> {_ar_letters(new_text)} letters, "
                    f"length {meta['dur']:.2f}s for {room:.2f}s of room")
            dub["lines"][sid] = meta
            dub.setdefault("ctx", {})[sid] = {"slot": slot, "room": room, "tag": tag, "gap": gap_,
                                               "text": new_text or r["arabic_text"].strip()}      # 1.126.0: for _final_voices
            try:
                raw.unlink()
            except Exception:
                pass
            if len(dub["lines"]) % 10 == 0:
                _save(job)
            time.sleep(0.15)
        if acting_pool is not None:
            if act_pend_:
                _finish_acting(job, dub, rows, act_pend_, acting_pool, loud_ref, d)
            acting_pool.shutdown(wait=False, cancel_futures=True)
            broken_ = _acting_service_broken(dub, list(act_pend_ or {}))
            if broken_:
                # 1.132.0: the acting service failed on many lines: stop instead of finishing the film with the standard voices
                # (Ali, 18 Dec 2026: 42 of 63 lines were refused for a technical reason and the dub was delivered anyway).
                # _fail gives the dubbing credits back and returns the project to the review with all its lines.
                _ev(job, "acting_service_failed", "failed", broken_)
                _fail(job, "The voice service had a technical problem with many lines, so the dubbing was stopped instead of "
                           "being finished with other voices. Please try again later", "dub")
                return
        if lazy_:
            # 1.126.0: the lines that kept the standard voice are spoken again with their speaker's own copied voice (copied
            # now, only for those speakers); every speaker who was never copied gets his clone charge back
            dub["final_phase"] = True
            _save(job)
            _final_voices(job, dub, rows, voice_for, loud_ref, d, prepare=_ensure_voices)
            _refund_unused_clones(job, uid, dub, sp_ids, plan, names)
        _save(job)
        failed = list(dub["failed"])
        if n and len(failed) / float(n) > MAX_FAILED_LINE_SHARE:
            _ev(job, "speech_generation", "failed", f"{len(failed)} of {n} lines failed")
            _fail(job, "Too many lines could not be generated. Please try again", "dub")
            return
        if not dub["lines"]:
            _fail(job, "We couldn't generate any of the lines. Please try again", "dub")
            return
        by_seg = {r["segment_id"]: r for r in rows}
        try:
            _no_cut_pass(job, dub, rows, total, voice_for, loud_ref, d, paces_)
        except Exception as ex_nc:
            import traceback
            print(f"[longdub] no-cut pass failed (the plain timeline is used): {ex_nc}\n{traceback.format_exc()}")
            _ev(job, "no_cut_plan", "failed", f"{type(ex_nc).__name__}: {ex_nc}"[:300])
            dub.pop("place", None)
            dub.pop("overlap", None)
        _save(job)
        _level_voices(job, dub, rows)
        try:      # 1.118.0: what the slow-take guard did, in one line; lines that stayed slow are named to the customer
            _st = [(s_, m_) for s_, m_ in dub["lines"].items() if m_.get("slow_take")]
            if _st:
                _left = sorted(float(m_.get("start") or 0) for _s, m_ in _st if m_.get("slow"))
                _ev(job, "slow_takes", "ok" if not _left else "partial",
                    f"{len(_st)} line(s) were first read too slowly and spoken again; {len(_st) - len(_left)} now at a normal pace, {len(_left)} still slow"
                    + (": at " + ", ".join(pitch_check._clock(t_) for t_ in _left[:20]) if _left else ""))
                if _left:
                    job.setdefault("warnings", []).append(
                        f"{len(_left)} line(s) are still read slowly after several tries (at " + ", ".join(pitch_check._clock(t_) for t_ in _left[:8])
                        + ("…" if len(_left) > 8 else "") + "). You can dub them again on the correction page.")
        except Exception as ex_st:
            print(f"[longdub] slow-take summary skipped: {ex_st}")
        try:      # 1.121.0: which voice every line got (Ali, 12 Dec 2026: "is this fallback to Inworld?" could not be answered)
            if dub.get("acting"):
                _rows = []
                for r_ in rows:
                    s_ = r_["segment_id"]
                    if s_ not in dub["lines"]:
                        continue
                    v_ = (dub.get("acting") or {}).get(s_)
                    if v_ is None:
                        continue
                    k_ = (dub.get("acting_kept") or {}).get(s_)
                    _rows.append(f"{pitch_check._clock(float(r_['start']))} {s_}: "
                                 + ("own voice" + (f" (acted to the original {(dub.get('acting_stretched') or {})[s_]}x slower, then sped up)"
                                                    if s_ in (dub.get("acting_stretched") or {}) else "")
                                    + (f" (kept after every try: {k_['why']} {k_['detail']})" if k_ else "") if v_ == "seed"
                                    else f"STANDARD voice ({v_})"))
                _std = sum(1 for x_ in _rows if "STANDARD" in x_)
                for i_ in range(0, len(_rows), 25):
                    _ev(job, "line_voices", "ok" if not _std else "partial",
                        (f"{len(_rows) - _std} own voice, {_std} standard voice | " if i_ == 0 else "") + " | ".join(_rows[i_:i_ + 25])[:1800])
            _kept = sorted(float(k_.get("t") or 0) for s_, k_ in (dub.get("acting_kept") or {}).items()
                           if (dub.get("acting") or {}).get(s_) == "seed")
            if _kept:
                job.setdefault("warnings", []).append(
                    f"{len(_kept)} line(s) may have a wrong or missing letter or a slower pace (at " + ", ".join(pitch_check._clock(t_) for t_ in _kept[:8])
                    + ("…" if len(_kept) > 8 else "") + "). Please listen to them; you can dub them again on the correction page.")
        except Exception as ex_lv:
            print(f"[longdub] line voice report skipped: {ex_lv}")
        _ev(job, "speech_generation", "ok" if not failed else "partial",
            f"{len(dub['lines'])} of {n} lines generated, {len(failed)} failed")
        try:     # how tight every line was (server log): letters, natural speech time, slot, room, speed-up
            fm = []
            for r in rows:
                m_ = dub["lines"].get(r["segment_id"])
                if not m_:
                    continue
                txt_ = (dub.get("rephrased") or {}).get(r["segment_id"], {}).get("after") or r["arabic_text"]
                fm.append(f"{r['segment_id']}@{float(r['start']):.1f}:{_ar_letters(txt_)}L raw{m_.get('raw', 0):.1f}s "
                          f"slot{m_.get('slot', 0):.1f}s room{m_.get('room', 0):.1f}s x{m_.get('tempo', 1):.2f} {m_.get('pace', '?')} "
                          f"[{str(r.get('emotion') or 'neutral').replace(' ', '')}]")
            print(f"[longdub] {job['id']} fit_map (tempo limit x{TEMPO_MAX:.2f}): " + " | ".join(fm[:60]))
        except Exception:
            pass
        reph = dub.get("rephrased") or {}
        if reph and not dub.get("rephrase_refund"):
            # The price was worked out on the longer text: give back the whole credits the shorter text saved.
            saved = sum(max(0, len(v["before"]) - len(v["after"])) for v in reph.values())
            rback = saved // max(1, int(plan["cpc"]))
            if rback and _remaining(job, "dub") >= rback:
                if _refund(job, uid, rback, "dub", "rephrase"):
                    dub["rephrase_refund"] = rback
                    _ev(job, "rephrase_refund", "ok", f"{len(reph)} lines rephrased shorter, {saved} characters saved: {rback} credits back", rback)
                else:
                    _ev(job, "rephrase_refund", "failed", "the refund was not confirmed and will be retried")
            _save(job)
        _shorten_refund(job, uid, dub)
        _acting_refund(job, uid, dub)
        _save(job)
        if failed:
            # Pro-rata refund for the characters of lines that were not generated.
            fchars = sum(len(inworld_service.row_tag(by_seg[s])) + len(by_seg[s]["arabic_text"].strip())
                         for s in failed)
            back = int(math.ceil(fchars / float(max(1, plan["cpc"]))))
            if back and _remaining(job, "dub") >= back and not dub.get("line_refund"):
                if _refund(job, uid, back, "dub", "line_refund"):
                    dub["line_refund"] = back
                    _ev(job, "line_refund", "ok", f"{len(failed)} lines left silent: {back} credits back", back)
                else:
                    _ev(job, "line_refund", "failed", "the refund was not confirmed and will be retried")
            job.setdefault("warnings", []).append(
                f"{len(failed)} line(s) could not be generated and were left silent; the price of those lines was refunded.")
            _save(job)

        # 3. timeline: fit into gaps, mix in stretches ------------------------
        _mark(job, "mix", 74, "Placing the lines on the timeline...")
        items = [dict(m) for m in dub["lines"].values()]
        for it in items:
            it["end"] = float(by_seg[it["seg"]]["end"])
        kept, chunks, dropped = _plan_timeline(items, total, dub.get("place"), dub.get("overlap"))
        if PICTURE_CUT_ROOM:
            # The fitting room above only asks for a line to end before the next shot cut; the planner can still move a
            # line later. Count the lines that end up playing across a cut and say so -- nothing is trimmed or moved here.
            try:
                cuts = _picture_cuts(job)
                crossing = []
                for it in kept:
                    row = by_seg.get(it["seg"])
                    c = image_unit.next_cut_after(row, cuts) if row else None
                    if c is not None and it["start"] < c < it["start"] + it["allowed"] - 0.05:
                        crossing.append(it["seg"])
                if crossing:
                    _ev(job, "picture_cut_crossing", "info", f"{len(crossing)} lines play across a shot cut: " + ", ".join(str(x) for x in crossing[:8]))
            except Exception as ex:
                print(f"[longdub] cut crossing report skipped: {type(ex).__name__}")
        if dropped:
            _ev(job, "timeline", "partial", f"{len(dropped)} lines had no room and were left out")
            job.setdefault("warnings", []).append(f"{len(dropped)} line(s) had no room before the next line and were left out.")
        if not chunks:
            _fail(job, "The dubbed lines don't fit inside the video's timeline. Try shortening the Arabic text", "dub")
            return
        mix_dir = d / "mix"
        mixed = []
        clean_slot = _Slot(job)
        clean_stats = {"cleaned": 0, "kept": 0, "reasons": [], "loss": [], "floor": []}
        for k, (g, s0, s1) in enumerate(chunks):
            out = mix_dir / f"c{k:03d}.wav"
            _mark(job, "mix", 75 + int(10 * k / len(chunks)), f"Mixing (part {k + 1} of {len(chunks)})...")
            if not out.exists():
                raw_mix = mix_dir / f"c{k:03d}.raw.wav"
                _mix_chunk(g, s0, s1, d / "fit", raw_mix)
                # Isolate the voice from any noise before it is joined to the background.
                _mark(job, "mix", 75 + int(10 * k / len(chunks)), f"Cleaning the voice (part {k + 1} of {len(chunks)})...")
                clean_slot.take()
                try:
                    res = voice_clean.clean_voice(raw_mix, out, mix_dir, SAMPLE_RATE)
                finally:
                    clean_slot.drop()
                try:
                    raw_mix.unlink()
                except Exception:
                    pass
                if res.get("cleaned"):
                    clean_stats["cleaned"] += 1
                    if res.get("loss_db") is not None:
                        clean_stats["loss"].append(res["loss_db"])
                    if res.get("floor_db") is not None:
                        clean_stats["floor"].append(res["floor_db"])
                else:
                    clean_stats["kept"] += 1
                    if res.get("reason") and res["reason"] not in clean_stats["reasons"]:
                        clean_stats["reasons"].append(res["reason"])
            mixed.append(out)
            time.sleep(0.05)
        if voice_clean.ENABLED and (clean_stats["cleaned"] or clean_stats["kept"]):
            _ev(job, "voice_clean", "ok" if not clean_stats["kept"] else "partial",
                f"{clean_stats['cleaned']} of {len(chunks)} parts cleaned"
                + (f"; noise floor before cleaning {min(clean_stats['floor']):.0f} to {max(clean_stats['floor']):.0f} dB" if clean_stats["floor"] else "")
                + (f"; {clean_stats['kept']} kept as they were: {'; '.join(clean_stats['reasons'])[:400]}" if clean_stats["kept"] else ""))
        dub_full = d / "dub_full.wav"
        _concat_wavs(mixed, dub_full)
        got = ffmpeg_utils.get_media_duration(dub_full)
        if abs(got - total) > 0.25:
            raise Exception(f"dubbed track length {got:.2f}s does not match the video ({total:.2f}s)")
        # Tone match (tone_match.py): the dubbed voices get the tonal colour of the original recording (a gentle, limited match of the
        # speech spectrum; no delay, no length change). Before the room sound, so the room is added to the matched voice. Never fails the dub.
        try:
            import tone_match
            if tone_match.ENABLED:
                _mark(job, "mix", 85, "Matching the tone of the voices to the original...")
                _tone_out = d / "dub_full_tone.wav"
                _tm = tone_match.run(wd / "vocals_mono.wav", dub_full, _tone_out, kept)
                if _tm.get("applied") and _tone_out.exists() and _tone_out.stat().st_size > 1000:
                    os.replace(_tone_out, dub_full)
                _ev(job, "tone_match", "ok" if _tm.get("applied") else "info", str(_tm.get("why") or "")[:560])
        except Exception as ex_tm:
            print(f"[longdub] tone match skipped: {ex_tm}")
            _ev(job, "tone_match", "info", f"skipped ({ex_tm})"[:300])
        # Room sound: every dubbed line gets the room it was spoken in (measured phrase by phrase from the original's
        # separated voices, grouped into rooms, one reverb per room). Never fails the dub: on any problem the dry voice stays.
        try:
            import room_acoustics
            if room_acoustics.ENABLED:
                _mark(job, "mix", 86, "Adding the room sound...")
                _rl = [{"sid": str(it.get("seg") or ""), "t0": float(it["start"]),
                        "t1": float(it["start"]) + float(it["allowed"]) + 0.1,
                        "orig_mid": (float(it.get("orig_start", it["start"])) + float(it["end"])) / 2.0} for it in kept]
                _room_out = d / "dub_full_room.wav"
                _pref = job.get("room_pref") if job.get("room_pref") in ROOM_CHOICES else "auto"
                _room_set = {"mode": "off" if _pref == "off" else "auto", "require_ok": True, "trim_db": ROOM_CHOICES[_pref] or 0.0,
                             "thin_ok": ROOM_FALLBACK, "scene_fallback": ROOM_FALLBACK}      # a thinly measured or unmeasurable room is helped by the scene check (never without it)
                try:     # what kind of place is each stretch? (one Gemini call, cached; only ever limits the measurement)
                    import scene_context
                    if scene_context.ENABLED and _pref != "off":
                        _sc = scene_context.scenes_for_job(job["id"], wd, rows_all, GEMINI_API_KEY,
                                                           video_path=(wd / "preview.mp4") if job.get("has_video") else None, duration=total, **({"source_language": languages.get(job.get("source_language")).code} if languages.get(job.get("source_language")).code != "en" else {}))
                        if _sc is not None:
                            _room_set["scenes"] = _sc["scenes"]
                            _ev(job, "scene_context", "ok" if _sc["scenes"] else "info", str(_sc["summary"])[:600])
                except Exception as ex_sc:
                    print(f"[longdub] scene check skipped: {ex_sc}")
                if _pref == "off":
                    _rr = {"applied": False, "why": "no room sound added (you chose None): the Arabic voice stays dry"}
                else:
                    _rr = room_acoustics.apply_to_file(job["id"], dub_full, _room_out, _room_set, d, lines=_rl,
                                                       vocals=wd / "vocals_mono.wav", spans_file=wd / "speech_spans.json", mp3=False)
                if _rr.get("applied") and _room_out.exists() and _room_out.stat().st_size > 1000:
                    os.replace(_room_out, dub_full)
                _ev(job, "room_sound", "ok" if _rr.get("applied") else "info",
                    (f"[your choice: {_pref}] " if _pref != "auto" else "") + str(_rr.get("why") or "")[:560])
                _lr = _room_lines_text(_rl, _rr.get("line_rooms") or {})
                if _lr:
                    _ev(job, "room_lines", "info", _lr)      # which stretch of the original got which room (1.96.1)
        except Exception as ex:
            print(f"[longdub] room sound skipped: {ex}")
            _ev(job, "room_sound", "info", f"skipped ({ex})"[:300])
        _ev(job, "mix", "ok", f"{len(kept)} lines in {len(chunks)} parts; {sum(1 for x in kept if x['trim'])} trimmed, "
                              f"{sum(1 for x in kept if x['warn'])} at the speed limit")
        # A plain report of the lines the user may want to look at next time.
        cut = sorted(round(x["start"], 1) for x in kept if x["trim"])
        fast = sorted(round(x["start"], 1) for x in kept if not x["trim"] and float(x.get("tempo") or 1.0) >= 1.2)
        dub["timing"] = {"n_cut": len(cut), "cut": cut[:30], "n_fast": len(fast), "fast": fast[:30]}
        if cut:
            _ev(job, "line_cut", "partial", f"{len(cut)} line(s) could not be fitted without cutting their end, at {cut[:12]}")
        if cut or fast:
            _ev(job, "timing_report", "partial",
                f"cut short at {cut[:12]}; sped up to 1.2x or more at {fast[:12]}")
        # The same, line by line (what was asked, what was played, how much later or earlier than the original). Report only.
        try:
            import timing_log
            _t_sum, _t_status, _t_rows = timing_log.report(kept, dub.get("rephrased") or {})
            _ev(job, "timing_summary", _t_status, _t_sum)
            for _t_row in _t_rows:
                _ev(job, "timing_lines", "info", _t_row)
        except Exception as ex_t:
            print(f"[longdub] timing report skipped: {ex_t}")

        # 3b. optional lip-sync ---------------------------------------------------
        lip_video = None
        lip_summary = None
        lip_secs = 0.0
        if (job.get("lipsync") or {}).get("wanted") and job.get("has_video") and (job.get("dub_plan") or {}).get("lipsync"):
            _mark(job, "lipsync", 86, "Lip-syncing the picture...")
            _save(job)
            lip_t0 = time.time()
            try:
                lip_video = _run_lipsync(job, dub_full, kept, total, d)
            except Exception as ex:
                import traceback
                print(f"[longdub] lip-sync failed for {job['id']}: {ex}\n{traceback.format_exc()}")
                _ev(job, "lipsync", "failed", f"{type(ex).__name__}: {ex}"[:600])
                lip_video = None
                _refund_all_lipsync(job, str(ex)[:120])
            lip_secs = time.time() - lip_t0
            st_lip = job["dub"].get("lip", {})
            lip_summary = {"clips": len((job["dub_plan"]["lipsync"]).get("clips") or []),
                           "synced": sum(1 for v in st_lip.values() if v.get("state") == "done") if lip_video else 0,
                           "refunded": sum(int(v.get("refunded") or 0) for v in st_lip.values())}

        # 4. one final file ---------------------------------------------------
        _mark(job, "finish", 88 if lip_video is None else 96, "Building your final file...")
        video_out = bool(job.get("has_video"))
        final_name = f"{job['id']}_final_dubbed_video.mp4" if video_out else f"{job['id']}_final_dubbed.mp3"
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        tmp_final = OUTPUT_DIR / f"{job['id']}_finalizing{Path(final_name).suffix}"
        src = wd / f"src{job['ext']}"
        vsrc = lip_video if lip_video is not None else src      # picture: lip-synced or original
        bg = wd / "background.wav"
        bg_info = None
        if video_out or bg.exists():      # audio files have a background only when they were separated
            an_ = job.get("analysis") or {}
            failed_parts = len(an_.get("bg_failed") or [])
            parts_total = len(an_.get("pieces") or [])
            if not bg.exists():
                bg_info = {"state": "missing", "failed_parts": failed_parts, "parts": parts_total}
            else:
                b_mean, b_max = _volume_stats(bg)
                if b_max is None or b_max < -60:
                    bg_info = {"state": "silent", "failed_parts": failed_parts, "parts": parts_total}
                elif failed_parts:
                    bg_info = {"state": "partial", "failed_parts": failed_parts, "parts": parts_total}
                elif b_mean is not None and b_mean < FAINT_BG_MEAN_DB:
                    bg_info = {"state": "faint", "failed_parts": 0, "parts": parts_total}
                else:
                    bg_info = {"state": "mixed", "failed_parts": 0, "parts": parts_total}
                if b_max is not None:
                    bg_info["mean_db"], bg_info["max_db"] = round(b_mean, 1), round(b_max, 1)
            if bg.exists():
                _bg_levels_event(job, wd, bg)
            _ev(job, "background_mix", "ok" if bg_info["state"] == "mixed" else "failed",
                f"{bg_info['state']}; background track mean {bg_info.get('mean_db')} dB, peak {bg_info.get('max_db')} dB; "
                f"{bg_info['failed_parts']} of {bg_info['parts']} parts had no separated background")
            if not video_out and bg_info["state"] == "silent" and not bg_info["failed_parts"]:
                bg_info = None      # a recording with only voices has no background: nothing is missing, nothing to report
        bg_mix = bg
        bed_level_ = None
        if bg.exists():
            spans_ = dub_background.speech_spans(wd / "speech_spans.json", rows_all)
            fee_ = max(0, int((_job_pricing(job) or {}).get("music_fill_credits", 10)))
            limit_ = int(job.get("music_budget") or 0)
            def allow_fill():
                balance = Hooks.get_credits(uid)
                return (int(job["paid"].get("music_fill", 0)) + fee_ <= limit_
                        and balance is not None and balance >= fee_)
            def charge_fill(a_, b_):
                if fee_ and not _debit_ok(_charge(job, f"music_fill:{a_:.3f}:{b_:.3f}", uid, fee_, "long_dub_music_fill")):
                    raise RuntimeError("Music repair payment could not be verified")
                _sync_paid(job)
                _save(job)
            repaired_ = dub_background.checkpointed_prepare(job, _save, job.get('music_expected_repairs', 0), bg, wd / "vocals_mono.wav", dub_full, wd, "dubbing_bg", spans_,
                key=FAL_API_KEY if job.get("music_pref") != "silence" else "",
                gemini_key=GEMINI_API_KEY, allow=allow_fill, on_filled=charge_fill, preserve_music=job.get("music_pref") != "silence",
                strict=False,      # a music hole that cannot be rebuilt stays silent and the dub goes on; only rebuilt holes are charged
                original=(wd / "audio.wav") if (wd / "audio.wav").exists() else None)
            bg_mix = repaired_["path"]
            job["background_levels"] = repaired_["measurements"]
            _mf_ = repaired_["music_fill"]
            _why_ = "".join(f" | {k}: {_mf_[k]}" for k in ("pause_note", "bed_note") if _mf_.get(k))
            if _mf_.get("incomplete") or _mf_.get("unavailable"):
                _ev(job, "background_music_fill", "info", "some music sections could not be rebuilt and stay silent while people speak: " + str(_mf_.get("reason") or "")[:400] + _why_[:600])
            else:
                _ev(job, "background_music_fill", "ok", _mf_["reason"] + (" | original in pauses: " + str(_mf_["original_in_pauses"]) if _mf_.get("original_in_pauses") else "")
                    + (" | steady background: " + str(_mf_["steady_bed"]) if _mf_.get("steady_bed") else "") + _why_[:600])
        # Laughter, applause and cheers: the separator files them under "voices", so the separated background
        # has none. They are cut out of the separated voices outside the spoken words and laid back as their own layer.
        react = None
        if bg.exists():         # the reaction layer is cut from the separated voices, so it needs a separation
            try:
                sp_file = wd / "speech_spans.json"
                if not bg_duck.REACT_ENABLED:
                    pass
                elif not sp_file.exists():
                    _ev(job, "reactions", "info", "not used: no speech map for this job")
                else:
                    spans_ = dub_background.speech_spans(sp_file, rows_all)
                    # a part whose separation failed has the original sound (music included) as its "voices":
                    # nothing in it may be taken for a reaction
                    for i_ in (job.get("analysis") or {}).get("bg_failed") or []:
                        try:
                            spans_.append((float(job["analysis"]["pieces"][i_][0]), float(job["analysis"]["pieces"][i_][1])))
                        except Exception:
                            pass
                    try:     # lines the user timed by ear (the AI heard nothing there) are speech too: no word of theirs may come back as a "reaction"
                        _un = unheard_ids(job, rows)
                        for r_ in rows:
                            if r_.get("segment_id") in _un:
                                spans_.append((float(r_["start"]), float(r_["end"])))
                        if _un:
                            _ev(job, "hand_timed_lines", "info", f"{len(_un)} lines the AI did not hear are treated as speech like all others")
                    except Exception as ex_:
                        print(f"[longdub] hand-timed lines not added to the speech map: {ex_}")
                    rinfo_ = bg_duck.build_reaction_layer(wd / "vocals_mono.wav", spans_, dub_full, wd / "reactions.wav",
                                                      min_level_db=(bed_level_ + 8.0) if bed_level_ is not None else None)
                    if rinfo_["ok"]:
                        react = wd / "reactions.wav"
                    _ev(job, "reactions", "ok" if rinfo_["ok"] else "info", rinfo_["reason"])
            except Exception as ex:
                print(f"[longdub] reaction layer skipped: {ex}")
                react = None
        use_bg = bg.exists()
        if use_bg:
            _bg_final_event(job, wd, bg_mix, dub_full)
        if not use_bg and react is None:
            # nothing to lay under the dubbed voice
            if video_out:
                ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(vsrc), "-i", str(dub_full), "-map", "0:v:0", "-map", "1:a:0",
                                         "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"] + _mux_length(vsrc) + [str(tmp_final)])
            else:
                ffmpeg_utils.run_ffmpeg(["ffmpeg", "-y", "-i", str(dub_full), "-codec:a", "libmp3lame", "-q:a", "2", str(tmp_final)])
        else:
            # dubbed voice + (background) + (reactions): the same mix for a video and an audio file
            ins = ([vsrc] if video_out else []) + [dub_full] + ([bg_mix] if use_bg else []) + ([react] if react is not None else [])
            o = 1 if video_out else 0
            parts_ = [f"[{o}:a]volume=1.0[d]"]
            labels_ = ["[d]"]
            k_ = o + 1
            if use_bg:
                parts_.append(f"[{k_}:a]{BG_MIX_FILTER}[b]")
                labels_.append("[b]")
                k_ += 1
            if react is not None:
                parts_.append(f"[{k_}:a]volume=1.0[r]")
                labels_.append("[r]")
            fc = ";".join(parts_) + ";" + "".join(labels_) + f"amix=inputs={len(labels_)}:duration=first:normalize=0[m];[m]alimiter=limit=0.97:level=disabled[out]"
            cmd_ = ["ffmpeg", "-y"]
            for f_ in ins:
                cmd_ += ["-i", str(f_)]
            cmd_ += ["-filter_complex", fc]
            if video_out:
                cmd_ += ["-map", "0:v:0", "-map", "[out]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"] + _mux_length(vsrc) + [str(tmp_final)]
            else:
                cmd_ += ["-map", "[out]", "-codec:a", "libmp3lame", "-q:a", "2", str(tmp_final)]
            ffmpeg_utils.run_ffmpeg(cmd_)
        if not tmp_final.exists() or tmp_final.stat().st_size < 1000:
            raise Exception("the final file was not produced")
        wm_on = False
        label_on = False
        try:
            # Only a video gets the free-tier logo and the customer's EU "AI modified" label (ai_label.py); the audio
            # file gets only the hidden AI note, and the separate tracks get nothing. One pass: watermark.finish_video.
            wm_on = bool(Hooks.watermark(job.get("uid")))
            want_logo = wm_on and video_out
            want_label = (Hooks.ai_label(job.get("uid")) or "") if video_out else ""
            if want_logo:
                _mark(job, "finish", 97, "Adding the free-version watermark...")
            elif want_label:
                _mark(job, "finish", 97, "Adding the AI label...")
            import watermark as _wmk
            _wr = _wmk.finish_video(tmp_final, logo=want_logo, label=want_label)
            if want_logo or want_label or not _wr["ok"]:
                _ev(job, "watermark", "ok" if _wr["ok"] else "failed", _wr["reason"])
            if not _wr["ok"]:
                print(f"[watermark] FAILED for long dub {job['id']}: {_wr['reason']} -- delivered without")
                if want_logo:
                    wm_on = False
            label_on = bool(_wr["label"])
        except Exception as _wex:
            print(f"[watermark] error for long dub {job['id']}: {_wex}")
            wm_on = False
        os.replace(tmp_final, OUTPUT_DIR / final_name)
        size = (OUTPUT_DIR / final_name).stat().st_size
        _ev(job, "output_saved", "ok", f"{final_name} {size // 1024} KB")
        tracks_info = None
        if True:  # Always retain the exact effects layer for inexpensive corrections.
            try:
                tracks_info = _save_tracks(job, dub_full, bg_mix if use_bg else None, react, total)
                if not job.get("want_tracks"):
                    (OUTPUT_DIR / f"{job['id']}{TRACK_KINDS['voices']}").unlink(missing_ok=True)
                    tracks_info.pop("voices", None)
                _ev(job, "tracks", "ok", ", ".join(f"{k} {v['size'] // 1024} KB" for k, v in tracks_info.items()) or "nothing to save")
            except Exception as ex_t:
                print(f"[longdub] separate tracks skipped for {job['id']}: {ex_t}")
                _ev(job, "tracks", "failed", f"{type(ex_t).__name__}: {ex_t}"[:300])
                for nm_ in [f"{job['id']}{s_}" for s_ in TRACK_KINDS.values()] + [f"{job['id']}_voices_tmp.m4a", f"{job['id']}_effects_tmp.m4a"]:
                    try:
                        (OUTPUT_DIR / nm_).unlink()
                    except Exception:
                        pass
                tracks_info = None

        # Retain the provider IDs and measured references for repeated corrections.
        job["edit_assets"] = True
        job["original_voice_levels"] = {sid_: meta_.get("original_mean_db") for sid_, meta_ in dub["lines"].items()}
        job["original_voice_envelope"] = dub_audio.profile(loud_ref, wd / "original_levels.pcm")
        # Working media can now be removed; references and the background remain.
        elapsed = _now() - dub.get("started", _now())
        job["result"] = {"kind": "video" if video_out else "audio", "file": final_name, "size": size,
                         "duration": round(total, 1), "lines": len(dub["lines"]), "failed_lines": len(failed),
                         "finished": _now()}
        if bg.exists():
            job["result"]["background_report"] = repaired_["music_fill"]
        if lip_summary is not None:
            job["result"]["lipsync"] = lip_summary
        if wm_on:
            job["result"]["watermark"] = True
        if label_on:
            job["result"]["ai_label"] = True
        if tracks_info:
            job["result"]["tracks"] = tracks_info
        if bg_info and bg_info["state"] != "mixed":
            job["result"]["background"] = {"state": bg_info["state"], "failed_parts": bg_info["failed_parts"], "parts": bg_info["parts"]}
        if dub.get("timing") and (dub["timing"]["n_cut"] or dub["timing"]["n_fast"]):
            job["result"]["timing"] = dub["timing"]
        if dub.get("rephrased"):
            job["result"]["rephrased"] = sorted(dub["rephrased"].values(), key=lambda v: v["t"])[:40]
            job["result"]["n_rephrased"] = len(dub["rephrased"])
            if dub.get("rephrase_refund"):
                job["result"]["rephrase_refund"] = dub["rephrase_refund"]
        job["status"] = "done"
        _mark(job, "done", 100, "Your dubbed file is ready.")
        _save(job)
        for sub in ("dub",):
            shutil.rmtree(wd / sub, ignore_errors=True)
        # (pauses.json, speech_spans.json and turns.json are tiny and are kept: a "Redo" of this project needs them)
        for f in ("audio.wav", "background.wav", "background_lifted.wav", "background_restored.wav", "background_restored_lifted.wav", "background_ducked.wav", "dubbing_bg_muted.wav", "dubbing_bg_repaired.wav", "dubbing_bg_ambience.wav", "dubbing_bg_levelref.wav", "dubbing_bg_matched.wav", "dubbing_bg_bgref.wav", "dubbing_bg_final_bg.wav", "price_music_muted.wav", "vocals_mono.wav", "reactions.wav", f"src{job['ext']}", "preview.mp4", "preview.m4a"):
            try:
                (wd / f).unlink()
            except Exception:
                pass
        _ev(job, "dubbing_done", "ok", f"{elapsed:.0f}s" + (" (resumed run)" if dub.get("resumed") else ""))
        if not dub.get("resumed"):
            _record_speed("dubbing", total, max(elapsed - lip_secs - DUB_BASE_SEC, 0.1 * total))
        note = ""
        if failed or dropped:
            note = "\n\nNote: some lines could not be dubbed and were left out of the video."
            if failed:
                note += " The price of the lines that could not be generated was refunded."
        if dub.get("rephrased"):
            note += (f"\n\n{len(dub['rephrased'])} Arabic line(s) were too long for their time, so they were "
                     "rephrased shorter with the same meaning. You can see what changed on the download page."
                     + (f" The credits saved on the shorter text ({dub['rephrase_refund']}) were refunded." if dub.get("rephrase_refund") else ""))
        if bg_info and bg_info["state"] != "mixed":
            note += ("\n\nNote: the original background sound (music, ambience) could not be separated "
                     + (f"for the whole {'video' if video_out else 'recording'}" if bg_info["state"] in ("missing", "silent") else
                        f"for {bg_info['failed_parts']} of {bg_info['parts']} parts of the {'video' if video_out else 'recording'}")
                     + ", so it is missing from the dubbed file there.")
        if lip_summary is not None:
            note += (f"\n\nLip-sync: {lip_summary['synced']} of {lip_summary['clips']} parts of the video were lip-synced."
                     + (f" The price of the parts that could not be lip-synced ({lip_summary['refunded']} credits) was refunded."
                        if lip_summary["refunded"] else ""))
        if not Hooks.wants_ready_email(uid):
            _ev(job, "email_sent", "ok", "finished email not sent: the customer switched these emails off on the Account page")
        else:
            ok = Hooks.send_email(uid, "Your dubbed video is ready",
                                  f"Hi,\n\nYour dubbed {'video' if video_out else 'audio'} \"{job['filename']}\" is ready.\n"
                                  "Download it from https://lisanai.org/dub-long (or your Account page).\n"
                                  f"Cloned voices remain available for corrections for {voice_admin.retention_days(DATA_DIR)} days after last use. "
                                  f"It stays available for your plan's storage period.{note}\n\n"
                                  f"{READY_EMAIL_FOOT}\n\n-- Lisan AI")
            _ev(job, "email_sent", "ok" if ok else "failed", "finished email" + ("" if ok else f": {Hooks.email_error() or 'unknown reason'}"))
    except Exception as ex:
        import traceback
        print(f"[longdub] dubbing failed for {job['id']}: {ex}\n{traceback.format_exc()}")
        _ev(job, "dubbing_failed", "failed", f"{type(ex).__name__}: {ex}"[:600])
        _fail(job, "We couldn't finish dubbing this video. Please try again", "dub")


# ------------------------------------------------------ housekeeping

# Unfinished jobs nobody came back to are removed so they never pile up on
# the disk. (Finished results are handled by the app's normal retention.)
# 1.128.0: an estimate is kept 3 days (was 1): a customer who goes to buy credits and comes back the next day still finds it.
STALE_HOURS = {"uploading": 24, "estimated": 72, "failed": 24, "cancelled": 24,
               "done": 24 * 35}
# A project being reviewed ("editing") is handled separately in sweep_stale: after PARK_HOURS without
# activity its video is taken off the server and only the text stays; after PROJECT_KEEP_DAYS it is removed.


def sweep_stale(park_hours=None):
    """park_hours: park an idle project after this many hours instead of the
    normal PARK_HOURS -- used by disk_guard when the volume is nearly full."""
    now = _now()
    _park_after = PARK_HOURS if not park_hours else min(PARK_HOURS, float(park_hours))
    removed = 0
    if not LONG_DIR.exists():
        return 0
    for d in list(LONG_DIR.iterdir()):
        if not d.is_dir():
            continue
        job = load_job(d.name)
        if not job:
            # A folder with no readable state: only remove when old.
            try:
                if now - d.stat().st_mtime > 24 * 3600:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except Exception:
                pass
            continue
        if job.get("status") == "editing" and job["id"] not in _RUNNING:
            owner_id = job.get('restore_for_edits') or job['id']
            with _lock_for(owner_id):
                import longdub_edits
                owner = load_job(owner_id) or job
                if longdub_edits.active(owner):
                    continue
                idle = now - job.get("updated", now)
                try:
                    if has_media(job):
                        if idle > _park_after * 3600:
                            park_job(job, f"idle for over {_park_after:g} hours")
                        continue
                    if job.get("reattach") and idle > 24 * 3600:
                        _cancel_reattach(job)
                        _save(job)
                        continue
                    if idle > PROJECT_KEEP_DAYS * 86400:
                        _ev(job, "removed_by_housekeeping", "ok", f"saved project not opened for over {PROJECT_KEEP_DAYS:g} days")
                        _delete_pending_voices(job)
                        with _LOCK:
                            _JOBS.pop(job["id"], None)
                        shutil.rmtree(d, ignore_errors=True)
                        removed += 1
                except Exception as ex:
                    print(f"[longdub] housekeeping of {job.get('id')} skipped: {ex}")
            continue
        hours = STALE_HOURS.get(job.get("status"))
        with _lock_for(job['id']):
            import longdub_edits
            if longdub_edits.active(job):
                continue
            if hours and job["id"] not in _RUNNING and now - job.get("updated", now) > hours * 3600:
                _ev(job, "removed_by_housekeeping", "ok", f"status={job.get('status')} idle for over {hours} hours")
                _delete_pending_voices(job)
                with _LOCK:
                    _JOBS.pop(job["id"], None)
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    return removed


TEMP_VOICE_PREFIX = "lisan-tmp-"      # the name every long-dub temporary copied voice gets (see _make_voice)
ORPHAN_SWEEP_EVERY = 24 * 3600
ORPHAN_SWEEP_MAX = 50                 # at most this many deletions per run
_orphan_sweep_at = [0.0]


def sweep_orphan_voices(force=False):
    """Delete temporary copied voices at Inworld that NO project on disk can use any more.

    A voice is named lisan-tmp-<first 8 characters of the project id>-<speaker>. When the project folder is gone
    (deleted, expired, a restart that lost its record) nothing can ever delete that voice by its project, so it
    stays and counts against the account's voice slots. A voice whose project folder still exists is never touched
    here: the project's own cleanup (and its configured correction window) owns it. If the list of voices or of
    projects cannot be read completely, nothing is deleted. Runs at most once a day."""
    if not INWORLD_API_KEY or not LONG_DIR.is_dir():
        return 0
    now = time.time()
    if not force and now - _orphan_sweep_at[0] < ORPHAN_SWEEP_EVERY:
        return 0
    import inworld_service
    try:
        known = {d.name[:8] for d in LONG_DIR.iterdir() if d.is_dir()}
    except OSError:
        return 0
    listed = inworld_service.list_voices_with_prefix(INWORLD_API_KEY, TEMP_VOICE_PREFIX)
    if listed is None:
        return 0
    _orphan_sweep_at[0] = now
    deleted = 0
    orphans = 0
    for vid, name in listed:
        match = re.match(r"lisan-tmp-([0-9a-f]{8})-", name)
        if not match or match.group(1) in known:
            continue
        orphans += 1
        if deleted >= ORPHAN_SWEEP_MAX:
            break
        res = inworld_service.delete_voice(vid, INWORLD_API_KEY)
        if res.get("ok") or "404" in str(res.get("error", "")):
            deleted += 1
        else:
            print(f"[longdub] could not delete the leftover voice {name}: {res.get('error')}")
    if deleted:
        print(f"[longdub] deleted {deleted} leftover temporary voice(s) with no project")
    # One line per run (at most once a day) so the log shows the check really ran, even when there was nothing to delete.
    print(f"[longdub] leftover-voice check: {len(listed)} temporary voice(s) at the provider, {orphans} with no project, {deleted} deleted")
    return deleted


def start_housekeeping():
    def _loop():
        import keep_awake
        while True:
            keep_awake.sleep(3600)        # the voice sweeps go online: not while the site is quiet
            try:
                sweep_stale()
                sweep_voices()
                sweep_orphan_voices()
            except Exception as ex:
                print(f"[longdub] sweep error: {ex}")
    threading.Thread(target=_loop, daemon=True).start()


def _delete_project_assets(project):
    """Delete inactive project data, retaining a durable retry record for provider failures.

    The caller holds this project's lock and has checked ownership/activity. Until
    disk cleanup succeeds the minimal record retains its owner, so deletion can be
    retried without losing references to undeleted assets or provider voice IDs.
    """
    jid, uid = project["id"], project.get("uid")
    directory = job_dir(jid)
    if not _valid_id(jid) or directory.resolve().parent != LONG_DIR.resolve():
        raise RuntimeError("The project directory is outside the project folder.")
    pending = list(project.get("voices_pending_delete") or [])
    try:
        _delete_pending_voices(project)
    except Exception as ex:
        project["voices_pending_delete"] = pending
        print(f"[longdub] project voice deletion will be retried for {jid}: {ex}")
    pending = list(project.get("voices_pending_delete") or [])
    checkpoint = {"id": jid, "uid": uid, "status": "account_cleanup",
                  "voices_pending_delete": pending, "created": project.get("created", _now())}
    # Invalidate stale requests and save pending IDs before removing any assets.
    project.clear()
    project.update(checkpoint)
    _save(project)
    with _LOCK:
        _JOBS[jid] = project
    suffixes = ("_final_dubbed_video.mp4", "_final_dubbed.mp3", "_final_corrections.m4a",
                "_voices_tmp.m4a", "_effects_tmp.m4a") + tuple(TRACK_KINDS.values())
    for suffix in suffixes:
        (OUTPUT_DIR / (jid + suffix)).unlink(missing_ok=True)
    try:        # the off-site backup copies of this project's files go too (nothing to do when R2 is not set up)
        import r2_backup
        for suffix in suffixes:
            r2_backup.delete_final_output(jid + suffix)
    except Exception as ex:
        print(f"[longdub] backup copies of {jid} could not be removed now (the age limit removes them later): {ex}")
    for path in list(directory.iterdir()):
        if path.name == "job.json":
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    if pending:
        project["uid"] = None
        project["status"] = "provider_cleanup"
        _save(project)
    else:
        shutil.rmtree(directory)
        with _LOCK:
            _JOBS.pop(jid, None)


def delete_account_jobs(uid):
    """Delete owned inactive long projects before the account/login is removed."""
    from contextlib import ExitStack
    busy = {"payment_pending", "accepted", "analyzing", "confirmed", "dubbing"}
    with account_lock(uid):
        projects = list_jobs_for_uid(uid)
        with ExitStack() as held:
            for project in sorted(projects, key=lambda item: item["id"]):
                held.enter_context(_lock_for(project["id"]))
            # Check all projects before deleting anything from any of them.
            for project in projects:
                if project.get("uid") != uid or not _valid_id(project["id"]):
                    raise RuntimeError("The account's project ownership could not be verified.")
                if project["id"] in _RUNNING or project.get("status") in busy:
                    raise ValueError("Wait for your running long dubbing or correction jobs to finish before deleting your account.")
                if job_dir(project["id"]).resolve().parent != LONG_DIR.resolve():
                    raise RuntimeError("The account's project directory is outside the project folder.")
            for project in projects:
                _delete_project_assets(project)
    return len(projects)


def switch_source_language(job, source_language):
    """Resume the same paid analysis after an explicit language choice."""
    code = languages.get(source_language).code
    if not languages.is_supported(source_language):
        return False, ("Choose a supported original language.", 400)
    with _LOCK:
        if job["id"] in _RUNNING:
            return False, ("Please wait a moment for the analysis to pause, then try again.", 409)
    with _lock_for(job["id"]):
        if job.get("status") != "language_mismatch":
            return False, ("The language can only be changed while this analysis is paused for review.", 409)
        wd = _wd(job)
        for p in (wd / "asr").glob("*.json"):
            p.unlink()
        job.setdefault("analysis", {})["asr_done"] = []
        job["source_language"] = code
        job.pop("language_mismatch", None)
        job["status"] = "accepted"
        _save(job)
        _ev(job, "language_set", "ok", code)
        start_worker(job["id"])
    return True, None
