import languages, language_prompts, source_jobs
from fastapi.staticfiles import StaticFiles
import asyncio
import json
from user_errors import customer_message, customer_payload
import os
import secrets
import shutil
import threading
import urllib.request
from supabase_keys import sb_auth
import uuid
import audio_enhance
import voice_clean
import bg_duck
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, UploadFile, File, Form, Request, Response
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, field_validator
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from config import (BASE_DIR, DATA_DIR, UPLOAD_DIR, OUTPUT_DIR,
                    GEMINI_API_KEY, ELEVENLABS_API_KEY, INWORLD_API_KEY, HF_TOKEN, APP_PASSWORD, ADMIN_PASSWORD,
                    RESEND_API_KEY, CONTACT_TO_EMAIL, APP_VERSION, SENTRY_DSN, FAL_API_KEY, LOCAL_DEV,
                    LIPSYNC_ENABLED, LIPSYNC_TEST_MODE, DASHSCOPE_API_KEY, DASHSCOPE_WORKSPACE_ID, DASHSCOPE_REGION, TOPVIEW_API_KEY,
                    SITE_GATE_PASSWORD, lipsync_res, lipsync_rate, lipsync_rates, LIPSYNC_REF_IMAGES_ENABLED, LONGDUB_ALL_TIERS)
import app_state
from app_state import jobs_progress, usage_bucket
from models import Segment
import whisper_service
import gemini_service
import eleven_service
import inworld_service
import ffmpeg_utils
import lipsync_service
import longdub_service
import image_unit
from config import PICTURE_FLAT_CREDITS, PICTURE_CREDITS_PER_MIN
import subs_align
import subs_export
import publish_pack
import watermark
import ai_label
import short_trace
import onboarding
import r2_backup
import business_metrics
import alibaba_cost
import topview_cost
import disk_guard
import railway_monitor
import resource_meter
import assistant_service
import landing_look
import cost_per_minute
import service_usage_monitor
import site_gate
import pricing_cache
import dub_review
import dub_audio
import dub_background
import fal_usage
import longdub_edits
import emotion_review
import acting_direction
import seed_acting
import short_design
import lipsync_only
import email_prefs
from media_paths import resolve_job_audio, find_job_video, job_background_audio
from shortdub_paths import line_audio_path, begin_operation, finish_operation, operation_active
from shortdub_billing import studio_quote, debit_confirmed
import net_meter
net_meter.install()                # counts what the server sends out, and to whom (Railway bills every GB sent)
import keep_awake
# the server may sleep when nobody uses it (Railway "Serverless"), never while a job runs or waits for its turn
keep_awake.add_busy_check(lambda: whisper_service._transcribe_queue.running() + whisper_service._transcribe_queue.waiting_count() > 0)
keep_awake.add_busy_check(lambda: len(longdub_service._RUNNING) > 0)
keep_awake.start()

# Sentry: reports unhandled exceptions from the live server automatically.
# Wrapped in try/except so a missing package or bad DSN never takes the app
# down -- monitoring is a nice-to-have, not something that should be able to
# break dubbing jobs.
#
# disabled_integrations turns off sentry-sdk's auto-enabled Hugging Face Hub
# integration. This app only uses huggingface_hub for HF_TOKEN-gated model
# downloads (pyannote diarization) -- never InferenceClient.chat_completion,
# which is what that integration patches. The pinned huggingface-hub==0.21.4
# in requirements.txt predates that method existing at all, so with the
# integration left on, sentry_sdk.init() raised
# "AttributeError: type object 'InferenceClient' has no attribute
# 'chat_completion'" on every single startup and Sentry never initialized --
# confirmed by reproducing it locally against the exact pinned versions.
# SENTRY_INITIALIZED tracks whether sentry_sdk.init() actually SUCCEEDED,
# not just whether SENTRY_DSN is set -- the admin Health panel checks this
# flag rather than the DSN string, since this exact init call has silently
# failed before (see the huggingface_hub AttributeError above) while the
# DSN itself stayed configured the whole time, which a DSN-presence check
# would have missed entirely.
SENTRY_INITIALIZED = False
try:
    if SENTRY_DSN:
        import sentry_sdk
        from sentry_sdk.integrations.huggingface_hub import HuggingfaceHubIntegration
        # Sentry attaches the local variables of every frame to an error. Its built-in filter only hides names such
        # as "password"; the admin login keeps the typed code in a variable called "code", so a mistyped admin code
        # showed up in plain text in an error report. These names are now hidden too.
        try:
            from sentry_sdk.scrubber import EventScrubber, DEFAULT_DENYLIST
            _scrubber = EventScrubber(denylist=list(DEFAULT_DENYLIST) + ["code", "admin_code", "token", "pin", "otp", "secret", "api_key", "authorization", "cookie"], recursive=True)
        except Exception:
            _scrubber = None
        def _sentry_before_send(event, hint):
            # A customer closing the tab or losing signal in the middle of an upload is normal, not a bug.
            # Starlette reports it as ClientDisconnect (sometimes wrapped in an ExceptionGroup); drop those.
            try:
                exc = (hint or {}).get("exc_info", (None, None, None))[1]
                stack = [exc]
                while stack:
                    e = stack.pop()
                    if e is None:
                        continue
                    if type(e).__name__ == "ClientDisconnect":
                        return None
                    stack.extend(getattr(e, "exceptions", None) or [])
            except Exception:
                pass
            return event
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            before_send=_sentry_before_send,
            traces_sample_rate=0.1,
            send_default_pii=False,
            disabled_integrations=[HuggingfaceHubIntegration()],
            **({"event_scrubber": _scrubber} if _scrubber is not None else {}),
        )
        SENTRY_INITIALIZED = True
except Exception as _sentry_ex:
    print(f"[sentry] init skipped: {_sentry_ex}")

app = FastAPI()


@app.exception_handler(Exception)
async def _unhandled_error(request, exc):
    """Anything nobody caught: the detail goes to the server log, the customer gets a plain sentence
    (instead of a bare "Internal Server Error" page that the app cannot read)."""
    import traceback as _tb
    print(f"[error] unhandled in {request.method} {request.url.path}: {type(exc).__name__}: {exc}\n{_tb.format_exc()}")
    if request.url.path.startswith("/v1/"):
        import api_errors as _ae
        return JSONResponse(_ae.error_body("internal_error", "unavailable"), status_code=500)
    return JSONResponse({"error": "Something went wrong on our side. Please try again in a moment."}, status_code=500)


@app.get("/help")
def public_help():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "help.html"))

@app.get("/help.html")
def public_help_html():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "help.html"))


import os
if os.path.exists("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/privacy")
@app.get("/privacy.html")
def read_privacy():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy.html"))

@app.get("/imprint")
@app.get("/impressum")
@app.get("/imprint.html")
def read_imprint():
    """Imprint (Impressum, § 5 DDG): who runs Lisan AI and how to reach us (1.102.3)."""
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "imprint.html"))

@app.get("/terms")
@app.get("/terms.html")
def read_terms():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "terms.html"))

VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi")
GEMINI_TEXT_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-flash-latest"]      # the same list as config.GEMINI_MODELS

# ==================== ALL MODELS ====================

# Security review (2026-09-30): job ids come from the browser and end up inside
# file names and glob patterns ("{job_id}*"). A value like "*" or "a?" used to
# match OTHER users' files. Real ids are uuid4 strings, so only plain
# letters/digits/_/- are accepted anywhere an id is read from a request.
import re as _re_sec
_JOB_ID_RE = _re_sec.compile(r"[A-Za-z0-9_-]{20,100}")   # real ids are 36-char uuid4s; short values like "a" would prefix-match many files
_SAFE_TOKEN_RE = _re_sec.compile(r"[A-Za-z0-9_-]{8,200}")


def _bad_segment_id(v) -> bool:
    v = str(v or "")
    return (not v) or len(v) > 200 or any(c in v for c in ("/", "\\", "\x00")) or ".." in v


class _JobIdModel(BaseModel):
    @field_validator("job_id", check_fields=False)
    @classmethod
    def _job_id_ok(cls, v):
        if v and not _JOB_ID_RE.fullmatch(str(v)):
            raise ValueError("bad job id")
        return v

    @field_validator("segment_id", check_fields=False)
    @classmethod
    def _segment_id_ok(cls, v):
        if _bad_segment_id(v):
            raise ValueError("bad segment id")
        return v


class LoginRequest(BaseModel):
    password: str = ""

class AuthRequest(BaseModel):
    access_token: str = ""
    refresh_token: str = ""
    tips: Optional[bool] = None      # 1.108.0: ticked "Send me tips for getting started" on the login page (onboarding.py)
    lang: str = ""

class AnalyzeRequest(_JobIdModel):
    job_id: str
    segments: List[Segment]

class CloneRequest(_JobIdModel):
    job_id: str
    segments: List[Segment]
    speakers_to_clone: List[str] = []

class VoiceUpdateRequest(BaseModel):
    name: str = ""
    description: str = ""

class VoiceLibrarySearchRequest(BaseModel):
    language: List[str] = []
    accent: str = ""
    gender: str = ""
    age: str = ""
    category: str = ""
    high_quality: bool = False
    search: str = ""
    voice_type: str = ""
    page_size: int = 6
    page_token: str = ""

class VoiceLibraryAddRequest(BaseModel):
    public_owner_id: str
    voice_id: str
    new_name: str = "Voice"

class TranslateRequest(_JobIdModel):
    source_language: str = "en"
    @field_validator("source_language")
    @classmethod
    def _source_ok(cls, value):
        return source_jobs.validate(value)
    job_id: str = ""
    segments: List[Segment]
    speaker_genders: Dict[str, str] = {}     # only what the person chose for a speaker (certain)
    heard_genders: Dict[str, dict] = {}      # what an earlier translation already heard (not listened to again)
    context: List[dict] = []                 # every line of the project: segment_id, start, end, speaker, text (so "you" can be understood)

class EmotionRequest(_JobIdModel):
    source_language: str = "en"
    @field_validator("source_language")
    @classmethod
    def _source_ok(cls, value):
        return source_jobs.validate(value)
    job_id: str
    segments: List[Segment]

class GenerateRequest(_JobIdModel):
    job_id: str = ""
    accepted_credits: Optional[int] = None
    segments: List[Segment]
    elevenlabs_api_key: str = ""
    gemini_api_key: str = ""
    # Server-set (not trusted from the client) right before generate_worker
    # runs -- see /api/generate. Not the "elevenlabs vs gemini" job-wide
    # mode selector (tts_provider, unchanged); this is which engine created
    # each SPEAKER's already-cloned voice_id, since that never changes for
    # a voice once it's cloned even if the admin panel's Voice Engine
    # switch changes later. speaker_voice_engines is keyed exactly like
    # speaker_voices; default_voice_engine covers default_voice_id.
    inworld_api_key: str = ""
    speaker_voice_engines: Dict[str, str] = {}
    default_voice_engine: str = "elevenlabs"
    tts_provider: str = "elevenlabs"
    gemini_voice: str = "Kore"
    default_voice_id: str = ""
    speaker_voices: Dict[str, str] = {}
    tempo_mode: str = "excellent"
    duration_mode: str = "exact"
    overlap_allowed: dict = {}
    dead_space_allowed: dict = {}
    total_duration: float = 0.0
    cloned_voice_ids: List[str] = []
    enhance_background: bool = True

class RegenerateLineRequest(_JobIdModel):
    job_id: str = ""
    operation_id: Optional[str] = None
    accepted_credits: Optional[int] = None
    segment: Segment
    segments: List[Segment] = []
    elevenlabs_api_key: str = ""
    # Server-set right before eleven_service.regenerate_line runs -- see
    # /api/regenerate_line. Which engine created THIS voice_id (see
    # GenerateRequest.speaker_voice_engines' comment for why this can't
    # just be "whatever the admin panel currently says").
    inworld_api_key: str = ""
    voice_engine: str = "elevenlabs"
    voice_id: str = ""
    tempo_mode: str = "excellent"
    duration_mode: str = "exact"
    overlap_allowed: dict = {}
    dead_space_allowed: dict = {}
    offsets: Dict[str, float] = {}   # timeline offsets the user confirmed; kept when only one line is rebuilt
    total_duration: float = 0.0

class RemixRequest(_JobIdModel):
    job_id: str = ""
    segments: List[Segment] = []
    offsets: Dict[str, float] = {}
    gains: Dict[str, float] = {}
    total_duration: float = 0.0
    duration_mode: str = "exact"
    overlap_allowed: dict = {}
    dead_space_allowed: dict = {}
    room: dict = {}      # Step 5.5 "Room sound": {"mode": "auto"|"off"|"manual", "rt60": s, "wet_db": dB}

class MergeRequest(_JobIdModel):
    job_id: str
    enhance_background: bool = True
    keep_music: bool = True
    accepted_credits: int = -1
    speech_removal_revision: str = ""

class LipSyncRequest(_JobIdModel):
    job_id: str
    provider: str = "wan3"
    model: str = "lipsync-2"
    sync_key: str = ""
    resolution: str = ""        # "480P" / "720P" / "1080P"; empty = 720P
    operation_id: Optional[str] = None

class TashkeelItem(_JobIdModel):
    segment_id: str
    arabic_text: str

class TashkeelRequest(BaseModel):
    items: List[TashkeelItem]

class ContactRequest(BaseModel):
    name: str = ""
    email: str
    message: str
    hp: str = ""  # honeypot -- real visitors never see or fill this field

# ==================== AUTH ====================

_sessions = set()
_valid_tokens = {}
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")

# ---- Durable backing store for login sessions ----
# _sessions/_valid_tokens above are the fast path (checked on every request,
# no network call), but they're plain in-memory Python state -- a Railway
# restart (which happens on every deploy) wipes them, which used to log out
# every logged-in user immediately, even though their login was still good.
# Needs one new Supabase table (run once in the SQL editor):
#   CREATE TABLE IF NOT EXISTS app_sessions (
#     token text PRIMARY KEY,
#     sb_access_token text,
#     created_at timestamptz DEFAULT now()
#   );
# From 30 October 2026 Supabase no longer gives a new table API access by itself: this grant is part of creating it
# (without it the server gets "permission denied"). Only service_role, because only this server reads and writes it.
#   GRANT SELECT, INSERT, UPDATE, DELETE ON public.app_sessions TO service_role;
# Written to (best-effort, background thread) whenever a session is created;
# read from only as a fallback when the in-memory set doesn't recognize a
# cookie -- normally that means "this process restarted since you logged
# in", not "this cookie is invalid". A hit repopulates the in-memory caches
# so the rest of that process's requests for this cookie stay fast again.
# Requires SUPABASE_SERVICE_KEY (same one already used for credits/consent);
# silently a no-op without it, same as _record_voice_consent below.
def _stripe_fail(ex, where=""):
    """Stripe failed: the real reason goes to the log, the customer gets a plain sentence (Stripe's own
    customer-safe text, e.g. "Your card was declined.", is kept when it has one)."""
    print(f"[stripe] {where} failed: {type(ex).__name__}: {ex}")
    msg = getattr(ex, "user_message", None)
    return JSONResponse({"error": msg or "We couldn't complete that with our payment provider. Please try again, or contact support if it keeps happening."}, status_code=502)


_PRIVATE_PROGRESS_KEYS = ("error_trace", "background_path", "generation_id", "provider_video")


def _public_progress(d):
    """A job's progress as the browser may see it: no server paths, tracebacks or provider task ids."""
    if not isinstance(d, dict):
        return d
    out = {k: v for k, v in d.items() if k not in _PRIVATE_PROGRESS_KEYS}
    r = out.get("result")
    if isinstance(r, dict) and ("output_folder" in r or "final_file" in r):
        out["result"] = {k: v for k, v in r.items() if k not in ("output_folder", "final_file")}
    return customer_payload(out)


def _http_err_detail(ex):
    """str(ex), plus the response body when it's an HTTPError -- Supabase's
    JSON body says WHY a 403/400 happened (e.g. "permission denied for table
    ...", code 42501), which the bare "HTTP Error 403: Forbidden" hides."""
    try:
        body = getattr(ex, "read", None)
        if callable(body):
            return f"{ex} | body: {body().decode('utf-8', 'replace')[:300]}"
    except Exception:
        pass
    return str(ex)


def _persist_session(token, sb_access_token):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY or not token:
        return

    def _run():
        import urllib.request as _ur
        body = json.dumps({
            "token": token,
            "sb_access_token": sb_access_token or None,
        }).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/app_sessions",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="POST")
        try:
            _ur.urlopen(req, timeout=10)
        except Exception as ex:
            print(f"[session] could not persist session: {_http_err_detail(ex)}")

    threading.Thread(target=_run, daemon=True).start()


def _restore_session_from_db(token) -> bool:
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY or not token:
        return False
    if not _SAFE_TOKEN_RE.fullmatch(str(token)):
        return False
    try:
        url = f"{SUPABASE_URL}/rest/v1/app_sessions?token=eq.{token}&select=sb_access_token"
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_SERVICE_KEY,
            **sb_auth(SUPABASE_SERVICE_KEY),
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
    except Exception as ex:
        print(f"[session] could not restore session: {_http_err_detail(ex)}")
        return False
    if not rows:
        return False
    _sessions.add(token)
    sb_access_token = rows[0].get("sb_access_token")
    if sb_access_token:
        _valid_tokens[token] = sb_access_token
    return True


def _verify_supabase_token(access_token: str) -> bool:
    if not SUPABASE_URL or not access_token:
        return False
    if access_token in _valid_tokens:
        return True
    try:
        url = f"{SUPABASE_URL}/auth/v1/user"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {access_token}",
            "apikey": SUPABASE_ANON_KEY
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status == 200:
                _valid_tokens[access_token] = True
                return True
    except Exception:
        pass
    return False


def _is_logged_in(request: Request) -> bool:
    cookie = request.cookies.get("session", "")
    if not cookie:
        return False
    if cookie not in _sessions and not _restore_session_from_db(cookie):
        return False
    sb_token = _valid_tokens.get(cookie, "")
    if sb_token:
        # A session that was created by a real (Supabase) login stands or falls with that login. It must NOT fall
        # back to the shared-password rule below when the login has expired: that turned an expired customer
        # session into a logged-in session with no account (shown as "Guest", credits -1) that was never charged.
        return _verify_supabase_token(sb_token)
    if APP_PASSWORD:
        return True       # a session made with the shared password (no Supabase account behind it)
    return False

# --- Site-wide "private testing" gate (Sept 2026) ---
# Separate from APP_PASSWORD (the shared *login*) and from ADMIN_PASSWORD
# (the admin panel's own login) -- this one gates being able to reach ANY
# page at all, including the public landing page and /login itself, so a
# stranger who finds the URL while the product is still being tested sees
# nothing until they enter this password. The real password only ever
# lives in Railway's SITE_GATE_PASSWORD env var (never in the DB, never
# sent to a browser) -- leave that unset and this whole gate is a no-op,
# restoring today's fully-public behavior with no code change needed
# either way. Whether the gate is actually ENFORCED right now is a
# separate on/off switch, saved in pricing_config and flippable from the
# admin panel (Ali's request, Sept 2026: a way to instantly shut it off
# without a trip to Railway, while keeping the password saved for next
# time). See _site_gate_active below.
SITE_GATE_COOKIE = "site_gate_ok"
GATE_EXEMPT_PATHS = frozenset(["/gate", "/api/site-gate", "/api/stripe/webhook"])

# Cache the admin toggle briefly instead of hitting Supabase on literally
# every request this server handles (this check runs in AuthMiddleware,
# ahead of every page, asset and API call) -- 20 seconds is fast enough
# that flipping the admin switch takes effect almost immediately, without
# adding a DB round-trip to the site's hot path.
SITE_GATE_CACHE_TTL_SEC = 20

def _read_site_gate_flag():
    """The saved gate switch: True/False, or None when nothing is saved yet. RAISES when the database cannot be read
    (unlike _get_pricing_config, which answers with built-in defaults, and those defaults say "gate on")."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/pricing_config?id=eq.singleton&select=site_gate_enabled&order=updated_at.desc&limit=1"
    req = urllib.request.Request(url, headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
    with urllib.request.urlopen(req, timeout=5) as r:
        rows = json.load(r)
    if isinstance(rows, list) and rows:
        v = rows[0].get("site_gate_enabled")
        return None if v is None else bool(v)
    return None

# Keeps the last value it read (also on disk, so a restart or a database hiccup never re-closes a gate that was
# switched off). See site_gate.py.
_gate_switch = site_gate.GateSwitch(_read_site_gate_flag, DATA_DIR / "site_gate_state.json",
                                    ttl=SITE_GATE_CACHE_TTL_SEC)

def _site_gate_active() -> bool:
    """Whether the gate should block requests right now. Requires BOTH the
    Railway env var (the actual password) to be set AND the admin panel's
    toggle to be on -- defaults to on (True) so setting the env var alone
    reproduces the original always-on behavior until someone visits the
    admin panel and changes it. A failed read of the toggle keeps the last
    known value (never the default)."""
    if not SITE_GATE_PASSWORD:
        return False
    return _gate_switch.enabled()

# --- Independent on/off switches for the automatic usage-alert emails
# (Sept 2026) ---
# service_usage_monitor.py (ElevenLabs quota) and railway_monitor.py
# (Railway memory) each email CONTACT_TO_EMAIL via Resend when usage runs
# high. Ali's request: stop these -- they were burning through his free
# Resend account's send quota on top of the real contact-form/expiry-notice
# emails -- and control each one separately, not as one combined switch.
# This only gates the EMAIL step in each module; the underlying polling
# and the admin dashboard's live numbers (Health tab) are completely
# unaffected either way, so turning either off doesn't lose any
# visibility, it just stops that one inbox notification.
#
# No local cache here (unlike _site_gate_active above) -- these are only
# ever checked right before actually sending an alert email, which happens
# at most once per ~20-minute poll cycle in each monitor, never on a
# request's hot path, so a fresh Supabase read every time is fine and
# means flipping either in admin takes effect on that monitor's very next
# poll, not after some cache delay.
def _inworld_slot_limit() -> int:
    """Admin-set custom-voice slot limit for the Inworld plan (used by
    service_usage_monitor). Falls back to 100 (Inworld On-Demand)."""
    try:
        return max(1, int(_get_pricing_config().get("inworldSlotLimit") or 100))
    except Exception:
        return 100


def _eleven_alerts_enabled() -> bool:
    try:
        return bool(_get_pricing_config().get("elevenAlertsEnabled", True))
    except Exception:
        return True  # fail OPEN, not closed -- a Supabase hiccup should never silently swallow a real "you're about to run out" warning

def _disk_alerts_enabled() -> bool:
    try:
        return bool(_get_pricing_config().get("diskAlertsEnabled", True))
    except Exception:
        return True  # fail OPEN -- same reasoning as the two above

def _railway_alerts_enabled() -> bool:
    try:
        return bool(_get_pricing_config().get("railwayAlertsEnabled", True))
    except Exception:
        return True  # fail OPEN, not closed -- same reasoning as above

def _site_gate_token() -> str:
    # Derived from the password rather than storing it verbatim in the
    # cookie. Also means changing SITE_GATE_PASSWORD in Railway harmlessly
    # signs out everyone already past the gate (their old cookie no longer
    # matches), with no extra code needed to "revoke" old gate cookies.
    import hashlib
    return hashlib.sha256(f"site-gate:{SITE_GATE_PASSWORD}".encode()).hexdigest()

def _site_gate_ok(request: Request) -> bool:
    if not _site_gate_active():
        return True  # gate disabled (env var unset, or admin switched it off)
    cookie = request.cookies.get(SITE_GATE_COOKIE, "")
    return bool(cookie) and _safe_eq(cookie, _site_gate_token())

PUBLIC_PATHS = frozenset([
    "/", "/pricing", "/login", "/unsubscribe", "/robots.txt", "/sitemap.xml", "/auth/callback", "/help", "/privacy", "/privacy.html", "/terms", "/terms.html", "/imprint", "/impressum", "/imprint.html", "/debug-keys", "/api/login",
    "/api/auth/session", "/api/auth/check", "/api/me", "/api/stripe/webhook",
    "/api/maintenance", "/api/limits", "/api/billing/packs", "/api/billing/checkout", "/api/billing/subscribe", "/api/billing/portal", "/api/billing/cancel", "/api/contact", "/api/assistant", "/api/assistant/credits",
    "/api/account/delete", "/api/cost_per_minute"
, "/help.html", "/admin", "/api-docs", "/manifest.webmanifest"])

# Security review (2026-09-30): upload endpoints used to accept a body of ANY
# size -- FastAPI spools the whole multipart body to disk before the route
# runs, so the size check inside the route came after the damage (a 4 GB
# upload on a 5 GB Railway volume would fill it for everybody). The check
# here uses the Content-Length header, which every browser sends for a
# FormData upload, and refuses before a single byte is read.
_UPLOAD_PATH_CAPS_MB = {
    "/api/transcribe": 305,            # MAX_TRIM_UPLOAD_MB (300) + form fields
    "/api/attach_media": 305,
    "/api/upload_custom_voice": 12,    # route allows 10 MB
    "/api/lipsync/reference-images": 70,
}
_SMALL_BODY_CAP_MB = 20                # every other non-upload API call
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000",
}


def _path_has_route(request) -> bool:
    """True when the request path matches a route (or mount) the app really
    serves, for any HTTP method. Used so logged-out visitors get the login
    redirect only on real pages and a plain 404 on made-up paths."""
    try:
        from starlette.routing import Match
        scope = request.scope
        for _r in request.app.router.routes:
            _m, _ = _r.matches(scope)
            if _m in (Match.FULL, Match.PARTIAL):
                return True
    except Exception:
        return True   # never block a real page because of a lookup error
    return False


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method in ("POST", "PUT", "PATCH") and path.startswith("/api/") and path not in GATE_EXEMPT_PATHS:
            cap_mb = _UPLOAD_PATH_CAPS_MB.get(path)
            if cap_mb is None and "/chunk" not in path:
                cap_mb = _SMALL_BODY_CAP_MB
            if cap_mb is not None:
                try:
                    clen = int(request.headers.get("content-length") or -1)
                except ValueError:
                    clen = -1
                if clen > cap_mb * 1024 * 1024:
                    return JSONResponse({"error": "That file is too large."}, status_code=413)
                if clen < 0 and path in _UPLOAD_PATH_CAPS_MB:
                    return JSONResponse({"error": "Upload not accepted (missing size)."}, status_code=411)
        resp = await self._dispatch_inner(request, call_next)
        try:
            for _k, _v in _SECURITY_HEADERS.items():
                if _k == "Strict-Transport-Security" and request.headers.get("x-forwarded-proto", request.url.scheme) != "https":
                    continue
                resp.headers.setdefault(_k, _v)
        except Exception:
            pass
        return resp

    async def _dispatch_inner(self, request: Request, call_next):
        path = request.url.path
        # /gate and /api/site-gate must ALWAYS be reachable no matter what,
        # bypassing every check below -- not just the gate check itself.
        # Bug fixed here (Ali reported the URL bouncing between /login and
        # /gate): /gate used to only skip the SITE GATE check, but then
        # fell through to the old "are you logged in" check further down,
        # which isn't satisfied either -- so it redirected to /login,
        # which then wasn't gate-exempt, which redirected back to /gate,
        # forever. Returning immediately here means these two paths never
        # touch the login check at all.
        if path in GATE_EXEMPT_PATHS:
            return await call_next(request)
        # Hidden files and folders (.git, .svn, .env, .DS_Store ...) never
        # exist on this site -- answer a plain 404 straight away, before the
        # gate or the login redirect, so scanners probing for them don't get
        # a 200 "redirect to login" page that looks like a hit. /.well-known/
        # is the one legitimate dot-path (certificates, security.txt).
        if any(_seg.startswith(".") for _seg in path.split("/")[1:]) and not path.startswith("/.well-known/"):
            return PlainTextResponse("Not found", status_code=404)
        # The site-wide testing gate runs next and applies to EVERY other
        # path, including ones PUBLIC_PATHS and the /api/admin/ bypass below
        # would otherwise let straight through -- that's the whole point
        # while the gate is active (see _site_gate_active above).
        if not _site_gate_ok(request):
            if path.startswith("/v1/"):
                return JSONResponse(api_errors.error_body("service_unavailable", "unavailable"), status_code=503)
            if path.startswith("/api/"):
                return JSONResponse({"error": "Lisan AI isn't open to the public yet. Please enter your access code."}, status_code=401)
            import urllib.parse
            next_q = urllib.parse.quote(path, safe="")
            return HTMLResponse(f'<script>window.location.href="/gate?next={next_q}";</script>', status_code=200)
        if path in PUBLIC_PATHS or path.startswith("/api/auth/") or path.startswith("/api/admin/"):
            return await call_next(request)
        if path == "/guides" or path.startswith("/guides/"):        # the public guides (guides.py)
            return await call_next(request)
        if path.startswith("/v1/"):
            return await call_next(request)          # public API: api_v1 checks the key itself, never the browser login
        if not path.startswith("/api/") and path.endswith((".css", ".js", ".svg", ".woff2", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".mp4", ".webm")):
            return await call_next(request)
        if not _is_logged_in(request):
            if path.startswith("/api/"):
                return JSONResponse({"error": "Not logged in"}, status_code=401)
            if not _path_has_route(request):
                # Not one of our pages at all (a scanner probing for files):
                # a real 404, not the "go to login" page with a 200.
                return PlainTextResponse("Not found", status_code=404)
            return HTMLResponse('<script>window.location.href="/login";</script>', status_code=200)
        if request.method == "POST" and path in ("/api/transcribe", "/api/attach_media"):
            # Disk guard: say "try again shortly" up front, before the user waits
            # through an upload that could not be saved (and before any charge).
            try:
                _clen = max(0, int(request.headers.get("content-length") or 0))
            except ValueError:
                _clen = 0
            _ok, _ = await asyncio.to_thread(disk_guard.check, _clen, disk_guard.WORK_SHORT_GB, _is_final_output)
            if not _ok:
                return JSONResponse({"error": disk_guard.REFUSAL_MESSAGE, "capacity": True}, status_code=503)
        return await call_next(request)

app.add_middleware(AuthMiddleware)

# Local test copy only (run_local.bat): an orange strip on every HTML page, so a
# local window can never be mistaken for the real site -- it talks to the LIVE database.
if LOCAL_DEV:
    class _LocalBannerMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            resp = await call_next(request)
            if request.url.path.startswith("/api/") or not resp.headers.get("content-type", "").startswith("text/html"):
                return resp
            body = b"".join([c async for c in resp.body_iterator])
            strip = (b'<div style="position:fixed;left:0;right:0;bottom:0;z-index:2147483647;background:#f59e0b;'
                     b'color:#111;font:700 12px system-ui,sans-serif;text-align:center;padding:4px;pointer-events:none">'
                     b'LOCAL TEST COPY - connected to the LIVE database</div>')
            i = body.rfind(b"</body>")
            if i != -1:
                body = body[:i] + strip + body[i:]
            new = Response(content=body, status_code=resp.status_code)
            new.raw_headers = [(k, v) for k, v in resp.raw_headers if k.lower() != b"content-length"] + [(b"content-length", str(len(body)).encode())]
            return new
    app.add_middleware(_LocalBannerMiddleware)

# --- Simple in-memory brute-force guard for password-based login endpoints.
# Resets on process restart and is per-instance (fine for a single Railway
# worker); it isn't meant to be a full WAF, just to stop unthrottled password
# guessing against /api/login and /api/admin/login. ---
_login_fails: Dict[str, List[float]] = {}
LOGIN_MAX_ATTEMPTS = 8
LOGIN_WINDOW_SEC = 300  # 5 minutes

# --- Same idea, for the public /api/contact form: stop it being used to
# mass-spam CONTACT_TO_EMAIL. ---
_contact_attempts: Dict[str, List[float]] = {}
CONTACT_MAX_ATTEMPTS = 5
CONTACT_WINDOW_SEC = 3600  # 1 hour

def _safe_eq(a, b) -> bool:
    """Constant-time string compare that never raises. hmac.compare_digest
    throws TypeError ("comparing strings with non-ASCII characters is not
    supported") when either side has a non-ASCII character -- e.g. an
    Arabic-keyboard slip typed into a password box -- which turned a wrong
    password into a 500 error. Comparing the UTF-8 bytes avoids that."""
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def _login_rate_limited(request: Request) -> bool:
    """True if this client has too many recent failed attempts."""
    ip = _client_ip(request)
    now = time.time()
    attempts = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
    _login_fails[ip] = attempts
    return len(attempts) >= LOGIN_MAX_ATTEMPTS

def _record_login_fail(request: Request):
    ip = _client_ip(request)
    _login_fails.setdefault(ip, []).append(time.time())

# --- Same sliding-window idea, generalized for the endpoints that cost
# either heavy server compute (transcribe/generate/merge -- already
# credit-gated, but nothing stopped a script from calling them faster than
# any real user ever would) or a real Gemini/ElevenLabs API charge per call
# with no credit check at all (translate/tashkeel/detect_emotions/clone/
# lipsync/regenerate_line). Keyed per logged-in user (falling back to IP
# for a session with no Supabase uid, e.g. the shared APP_PASSWORD login)
# rather than per IP, since every one of these endpoints already requires
# being logged in and uid is a far more reliable identity than an IP that
# a shared office/VPN can collide on. Limits are deliberately generous --
# this is meant to stop scripted abuse, not to get in the way of someone
# actively iterating on a real dubbing job. Resets on process restart and
# is per-instance, same tradeoff as the login/contact guards above.
_rate_buckets: Dict[str, Dict[str, List[float]]] = {}
HEAVY_RATE_MAX = 30          # /api/transcribe, /api/generate, /api/merge_video
HEAVY_RATE_WINDOW_SEC = 600  # 10 minutes
LIGHT_RATE_MAX = 60          # /api/translate, /api/tashkeel, /api/detect_emotions,
LIGHT_RATE_WINDOW_SEC = 600  # /api/clone, /api/lipsync, /api/regenerate_line
_RATE_LIMIT_MSG = "Too many requests. Please slow down and try again in a few minutes."

def _rate_key(request: Request) -> str:
    uid = _current_uid(request)
    return f"uid:{uid}" if uid else f"ip:{_client_ip(request)}"

def _rate_limited(request: Request, bucket: str, max_attempts: int, window_sec: int) -> bool:
    """True if this caller is already over the limit for `bucket` (caller
    should return a 429 in that case). Otherwise records this call and
    returns False."""
    key = _rate_key(request)
    now = time.time()
    store = _rate_buckets.setdefault(bucket, {})
    attempts = [t for t in store.get(key, []) if now - t < window_sec]
    if len(attempts) >= max_attempts:
        store[key] = attempts
        return True
    attempts.append(now)
    store[key] = attempts
    return False

# ==================== DEBUG ====================
_user_info_cache = {}
@app.get("/api/user/info")
def user_info(request: Request):
    import hashlib
    cookie = request.cookies.get("session", "")
    user_id = _current_uid(request)
    if not user_id:
        if cookie and (_valid_tokens.get(cookie) or _sessions.get(cookie)):
            return JSONResponse({"error": "Your account is temporarily unavailable. Please retry."}, status_code=503)
        return {"name": "Guest", "credits": None, "is_guest": True, "lipsync_enabled": LIPSYNC_ENABLED}
    try:
        cached = _user_info_cache.get(user_id, {})
        email = _email_for_uid(user_id) or ""
        display_name = cached.get("name") or (email.split("@")[0] if email else "User")
        
        # Read credits securely via service key (bypasses RLS issues). A
        # None here means no profile row exists yet for this user -- this
        # fallback shows the admin-configured starting balance (freeCredits)
        # instead of a hardcoded number, though the real balance a new user
        # ends up with is whatever Supabase grants when it creates their
        # profile row (outside this codebase) -- keep the two in sync by
        # eye if you change freeCredits in the admin panel.
        credits = get_credits(user_id)
        # None means unavailable; never invent a balance when the database cannot answer.
            
        subscription_status = "none"
        # The profile is read with the SERVER key, not the user's own token:
        # Supabase now refuses the user's token on public.profiles ("permission
        # denied for table profiles", code 42501 -- seen in the logs), which
        # made display names fall back to the e-mail prefix and every
        # subscriber look unsubscribed. user_id was already verified from the
        # token above, so reading this one user's row server-side is safe.
        try:
            if SUPABASE_SERVICE_KEY:
                dn_req = urllib.request.Request(
                    f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{user_id}&select=display_name",
                    headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
                with urllib.request.urlopen(dn_req, timeout=10) as dn_r:
                    dn_rows = json.load(dn_r)
                if dn_rows and dn_rows[0].get("display_name"):
                    display_name = dn_rows[0]["display_name"]
        except Exception as ex:
            print("[user_info] display_name read failed:", _http_err_detail(ex))
        # The user-token read above can miss subscription_status (row-level or
        # column-level permissions for the user's own token), which made an
        # active subscriber look "not subscribed". The uid is already verified
        # from the token, so read just this one column with the service key.
        sub_prof = _read_subscription_profile(user_id) if SUPABASE_SERVICE_KEY else {}
        if sub_prof:
            subscription_status = sub_prof.get("subscription_status") or "none"

        result = {"name": display_name, "uid": user_id, "credits": credits, "is_guest": False, "lipsync_enabled": LIPSYNC_ENABLED,
                  "subscription_status": subscription_status, "watermark": bool(_wm_needed(user_id)),
                  # Identifies THIS login (a new login always gets a new session cookie) without revealing the cookie;
                  # the page uses it to start every new login with an empty notification list.
                  "login_id": hashlib.sha256(("lisan-login:" + cookie).encode("utf-8")).hexdigest()[:16] if cookie else ""}
        if subscription_status == "active":
            # Which plan, when it renews/ends, and whether it's been cancelled
            # (still active until the paid period ends) -- for the Account
            # page and the Buy box.
            plan_key = sub_prof.get("subscription_plan_key") or ""
            try:
                plan = _get_subscription_plan(plan_key)
                result["subscription_plan_key"] = plan.get("key") or plan_key
                result["subscription_plan_name"] = plan.get("name") or ""
                result["subscription_plan_credits"] = plan.get("credits") or 0
            except Exception:
                result["subscription_plan_key"] = plan_key
            result["subscription_current_period_end"] = sub_prof.get("subscription_current_period_end") or None
            result["subscription_cancel_at_period_end"] = bool(sub_prof.get("subscription_cancel_at_period_end"))
            pending_key = sub_prof.get("subscription_pending_plan_key") or ""
            if pending_key:
                result["subscription_pending_plan_key"] = pending_key
                try:
                    result["subscription_pending_plan_name"] = _get_subscription_plan(pending_key).get("name") or ""
                except Exception:
                    result["subscription_pending_plan_name"] = ""
        _user_info_cache[user_id] = {"name": display_name}
        return result
    except Exception:
        return JSONResponse({"error": "Your account is temporarily unavailable. Please retry."}, status_code=503)

def _cookie_secure(request: Request) -> bool:
    """Secure cookies only over https (Railway terminates TLS and tells us
    via X-Forwarded-Proto); local http development keeps working."""
    try:
        return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    except Exception:
        return False


def _forget_session(tok: str):
    """Really ends a login: drops it from memory AND from the app_sessions
    table, so a copied cookie stops working (before, logout only asked the
    browser to delete its copy, and the server kept honouring the old one
    for up to 7 days)."""
    if not tok:
        return
    _sessions.discard(tok)
    _valid_tokens.pop(tok, None)
    _session_users.pop(tok, None)
    if not (SUPABASE_URL and SUPABASE_SERVICE_KEY and _SAFE_TOKEN_RE.fullmatch(str(tok))):
        return

    def _run():
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rest/v1/app_sessions?token=eq.{tok}",
                headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY),
                         "Prefer": "return=minimal"},
                method="DELETE")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as ex:
            print(f"[session] could not delete session row: {ex}")

    threading.Thread(target=_run, daemon=True).start()


@app.post("/api/logout")
def logout(request: Request, response: Response):
    _forget_session(request.cookies.get("session", ""))
    response.delete_cookie("session")
    return {"ok": True}




@app.get("/debug-keys")
def debug_keys(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {
        "SUPABASE_URL": SUPABASE_URL[:25] + "..." if SUPABASE_URL else "EMPTY",
        "SUPABASE_ANON_KEY": SUPABASE_ANON_KEY[:25] + "..." if SUPABASE_ANON_KEY else "EMPTY",
        "APP_PASSWORD": "SET" if APP_PASSWORD else "EMPTY",
        "GEMINI_API_KEY": "SET" if GEMINI_API_KEY else "EMPTY",
        "ELEVENLABS_API_KEY": "SET" if ELEVENLABS_API_KEY else "EMPTY",
        "HF_TOKEN": "SET" if HF_TOKEN else "EMPTY",
    }

# ==================== AUTH ROUTES ====================

@app.post("/api/auth/session")
def auth_session(req: AuthRequest, response: Response, request: Request):
    if _verify_supabase_token(req.access_token):
        tok = secrets.token_hex(32)
        _sessions.add(tok)
        _valid_tokens[tok] = req.access_token
        _persist_session(tok, req.access_token)
        response.set_cookie("session", tok, httponly=True, max_age=86400 * 7, samesite="lax", secure=_cookie_secure(request))
        if req.tips is True:
            threading.Thread(target=_onboarding_opt_in, args=(req.access_token, req.lang), daemon=True).start()
        return {"ok": True}
    return JSONResponse({"error": "Your session has expired. Please log in again."}, status_code=401)


@app.get("/api/auth/check")
def auth_check(request: Request):
    if _is_logged_in(request):
        return {"ok": True}
    return JSONResponse({"error": "Not logged in"}, status_code=401)


_me_cache = {}   # session cookie -> (display name, expires at); only to spare Supabase a call per landing-page visit

@app.get("/api/me")
def api_me(request: Request):
    """Public: who is signed in right now? The landing page uses it to show the person's name instead of the login links.
    Returns {"signed_in": false} for a visitor, {"signed_in": true, "name": "..."} otherwise (name may be empty for a
    shared-password session, which has no account behind it). Nothing else about the account is exposed."""
    hdr = {"Cache-Control": "no-store"}
    if not _is_logged_in(request):
        return JSONResponse({"signed_in": False}, headers=hdr)
    cookie = request.cookies.get("session", "")
    hit = _me_cache.get(cookie)
    if hit and hit[1] > time.time():
        return JSONResponse({"signed_in": True, "name": hit[0]}, headers=hdr)
    name = ""
    sb_token = _valid_tokens.get(cookie, "")
    if sb_token and SUPABASE_URL:
        try:
            req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/user", headers={
                "Authorization": f"Bearer {sb_token}", "apikey": SUPABASE_ANON_KEY})
            with urllib.request.urlopen(req, timeout=10) as r:
                u = json.load(r)
            uid = u.get("id", "")
            email = u.get("email") or ""
            name = email.split("@")[0] if email else ""
            if uid and SUPABASE_SERVICE_KEY:
                try:
                    dn_req = urllib.request.Request(
                        f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=display_name",
                        headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
                    with urllib.request.urlopen(dn_req, timeout=10) as dn_r:
                        rows = json.load(dn_r)
                    if rows and rows[0].get("display_name"):
                        name = rows[0]["display_name"]
                except Exception:
                    pass
        except Exception:
            name = ""
    name = str(name or "").strip()[:60]
    if len(_me_cache) > 2000:
        _me_cache.clear()
    _me_cache[cookie] = (name, time.time() + 300)
    return JSONResponse({"signed_in": True, "name": name}, headers=hdr)


@app.post("/api/login")
def login_legacy(req: LoginRequest, response: Response, request: Request):
    if _login_rate_limited(request):
        return JSONResponse({"error": "Too many attempts. Try again in a few minutes."}, status_code=429)
    if APP_PASSWORD and _safe_eq(req.password, APP_PASSWORD):
        tok = secrets.token_hex(32)
        _sessions.add(tok)
        _persist_session(tok, None)
        response.set_cookie("session", tok, httponly=True, max_age=86400 * 7, samesite="lax", secure=_cookie_secure(request))
        return {"ok": True}
    _record_login_fail(request)
    return {"ok": False}


@app.post("/api/site-gate")
def site_gate_submit(req: LoginRequest, response: Response, request: Request):
    if _login_rate_limited(request):
        return JSONResponse({"error": "Too many attempts. Try again in a few minutes."}, status_code=429)
    if SITE_GATE_PASSWORD and _safe_eq(req.password, SITE_GATE_PASSWORD):
        response.set_cookie(SITE_GATE_COOKIE, _site_gate_token(), httponly=True, max_age=86400 * 30, samesite="lax", secure=_cookie_secure(request))
        return {"ok": True}
    _record_login_fail(request)
    return {"ok": False}


@app.get("/gate")
def site_gate_page(next: str = "/"):
    # Deliberately self-contained (no external CSS/JS/images) -- this page
    # itself must always be reachable even when everything else is gated,
    # so it can't depend on any other route (e.g. /logo.png) also being
    # exempted.
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    import json as _json
    # Leads with a plain "under construction" message for the vast majority
    # of visitors (random people who found the URL, not testers) -- Ali's
    # request (Sept 2026). The access-code field still works exactly the
    # same underneath, just styled as a small, secondary detail rather than
    # the headline, so it doesn't read as "this is a private beta with a
    # login" to someone who isn't a tester.
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lisan AI</title>
<style>
body{{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px}}
.box{{background:#1e293b;border-radius:16px;padding:36px 32px;max-width:380px;width:100%;box-shadow:0 10px 40px rgba(0,0,0,.4);text-align:center}}
.icon{{font-size:34px;margin-bottom:6px}}
h1{{font-size:20px;margin:0 0 10px}}
p{{font-size:14px;color:#94a3b8;margin:0;line-height:1.5}}
.divider{{border:none;border-top:1px solid #334155;margin:26px 0 16px}}
.code-toggle{{font-size:12px;color:#64748b;background:none;border:none;cursor:pointer;padding:0;text-decoration:underline}}
.code-form{{display:none;margin-top:14px;text-align:left}}
.code-form.open{{display:block}}
input{{width:100%;padding:9px 11px;border-radius:8px;border:1.5px solid #334155;background:#0f172a;color:#fff;font-size:13px;box-sizing:border-box}}
button[type="submit"]{{width:100%;margin-top:10px;padding:9px;border:none;border-radius:8px;background:#4f46e5;color:#fff;font-weight:600;cursor:pointer;font-size:13px}}
#err{{color:#f87171;font-size:12px;margin-top:8px;min-height:14px}}
</style></head><body>
<div class="box">
<div class="icon">ðŸš§</div>
<h1>Under Construction</h1>
<p>Lisan AI is being tested right now and will be available soon. Thanks for checking back!</p>
<hr class="divider">
<button type="button" class="code-toggle" id="codeToggle">Have an access code?</button>
<form id="f" class="code-form">
<input type="password" id="pw" placeholder="Access code" autocomplete="off">
<button type="submit">Continue</button>
<div id="err"></div>
</form>
</div>
<script>
document.getElementById('codeToggle').addEventListener('click', function () {{
  var f = document.getElementById('f');
  f.classList.toggle('open');
  if (f.classList.contains('open')) document.getElementById('pw').focus();
}});
document.getElementById('f').addEventListener('submit', async function (e) {{
  e.preventDefault();
  var err = document.getElementById('err');
  err.textContent = '';
  try {{
    var res = await fetch('/api/site-gate', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{password: document.getElementById('pw').value}})
    }});
    var data = await res.json();
    if (data.ok) {{ window.location.href = {_json.dumps(safe_next)}; }}
    else {{ err.textContent = res.status === 429 ? (data.error || 'Too many attempts.') : 'Wrong code.'; }}
  }} catch (e2) {{ err.textContent = 'Something went wrong. Try again.'; }}
}});
</script>
</body></html>""")


@app.get("/login")
def login_page():
    html = (BASE_DIR / "login.html").read_text(encoding="utf-8")
    inject = f'<script>window.__SUPABASE_URL="{SUPABASE_URL}";window.__SUPABASE_KEY="{SUPABASE_ANON_KEY}";</script>'
    html = html.replace("</head>", inject + "</head>")
    return HTMLResponse(html)


@app.get("/auth/callback")
def auth_callback():
    html = (BASE_DIR / "auth_callback.html").read_text(encoding="utf-8")
    inject = f'<script>window.__SUPABASE_URL="{SUPABASE_URL}";window.__SUPABASE_KEY="{SUPABASE_ANON_KEY}";</script>'
    html = html.replace("</head>", inject + "</head>")
    return HTMLResponse(html)

# ==================== CREDITS, BILLING & AUTO-CLEANUP ====================
import math
import time as _time
try:
    import stripe
except Exception:
    stripe = None

SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

# ---- Credit packs: ONE default list + ONE keying helper, shared by every ----
# endpoint that returns packs (get_packs() for checkout, billing_packs_dynamic()
# for the landing page / buy modal, and _get_pricing_config()'s defaults).
# Each pack carries its own explicit "key" (e.g. "starter") set by admin.html â€”
# that key is what the public site and Stripe checkout use to identify the
# pack. Older packs saved before this field existed have no "key" yet; for
# those only, _pack_dict_key() derives one from the name the same way the
# old code always did, so nothing on the live site changes until you re-save
# that pack in admin (at which point its real key gets stored permanently).
DEFAULT_PACKS = [
    {"key": "starter",  "name": "Starter",  "credits": 1500,  "price_usd": 15.0,  "bonus_pct": 0,  "stripe_link": ""},
    {"key": "standard", "name": "Standard", "credits": 4000,  "price_usd": 35.0,  "bonus_pct": 14, "stripe_link": ""},
    {"key": "pro",      "name": "Pro",      "credits": 10000, "price_usd": 75.0,  "bonus_pct": 33, "stripe_link": ""},
    {"key": "business", "name": "Studio",   "credits": 25000, "price_usd": 150.0, "bonus_pct": 66, "stripe_link": ""},
]

# ---- Monthly subscription TIERS (2026-09, voice-cloning business model) ---
# Voice cloning is becoming subscription-only and slot-limited (Ali's
# request), so the single flat "Pro Monthly" plan (subscriptionName/
# subscriptionCredits/subscriptionPriceUsd below) is being generalized into
# several tiers, same array pattern as DEFAULT_PACKS above. "voice_slots" is
# a PERSISTENT cap -- how many named cloned voices a subscriber may have
# saved at once (see the new user_voices table), NOT a monthly-resetting
# counter. To get a new clone once full, the user deletes an existing saved
# voice to free a slot, or upgrades to a tier with more slots. This is
# separate from -- and in addition to -- the real ElevenLabs account-wide
# voice-cloning quota (service_usage_monitor's clone_ops_used/limit), which
# is still checked at clone time so this per-tier cap can never promise more
# than ElevenLabs' pool can actually deliver.
#
# These started as DRAFT numbers built off the old single plan ($29/mo, 4000
# credits) as the middle "Pro" tier, with a cheaper "Starter" and a pricier
# "Studio" bracketing it -- tune live in admin as needed.
# /api/billing/subscribe accepts an OPTIONAL plan_key naming one of these
# tiers (see _get_subscription_plan) -- both the public /pricing page
# (pricing.html's renderSubs()) and the in-app Buy modal (app.js's
# openBuyModal()) render one tile per tier here and pass its key on
# subscribe, so this array is what real subscribe clicks actually use as of
# 2026-09-27. The old flat subscriptionName/subscriptionCredits/
# subscriptionPriceUsd fields (admin's former "Monthly Subscription" card,
# removed from the UI but the fields themselves are kept, unmanaged, as
# hidden inputs) now ONLY matter as _get_subscription_plan's fallback for a
# profile with no subscription_plan_key at all -- i.e. someone who
# subscribed before tiers existed. Never touched by either page above.
DEFAULT_SUBSCRIPTION_PLANS = [
    {"key": "starter_monthly", "name": "Starter", "price_usd": 19.0, "credits_per_month": 2000,  "voice_slots": 1, "clones_per_month": 2,  "storage_gb": 0.2},
    {"key": "pro_monthly",     "name": "Pro",      "price_usd": 29.0, "credits_per_month": 4000,  "voice_slots": 3, "clones_per_month": 5,  "storage_gb": 0.3},
    {"key": "studio_monthly",  "name": "Studio",   "price_usd": 59.0, "credits_per_month": 10000, "voice_slots": 8, "clones_per_month": 15, "storage_gb": 0.6},
]

# ---- Storage per tier (2026-09) --------------------------------------------
# Finished dubbed files (mp3 / mp4 / lip-synced mp4) count toward each user's storage. Every monthly tier has a
# fixed number of GB ("storage_gb" on the tier, editable in admin); a pay-once buyer (no active subscription) gets
# PAYONCE_STORAGE_GB. When the storage is full the user must delete finished files (Account page) before anything new
# can be saved: see _storage_block() and the routes that call it.
PLAN_STORAGE_GB_DEFAULT = {"starter_monthly": 0.2, "pro_monthly": 0.3, "studio_monthly": 0.6}
STORAGE_FALLBACK_GB = 0.2          # a tier that has no storage number at all (an old custom tier)
try:
    PAYONCE_STORAGE_GB = float(os.environ.get("PAYONCE_STORAGE_GB", "0.1"))
except Exception:
    PAYONCE_STORAGE_GB = 0.1
_GB = 1024 ** 3


def _plan_storage_gb(plan):
    """GB of finished-file storage of one tier dict (admin value, else the built-in default for that key)."""
    try:
        v = (plan or {}).get("storage_gb")
        if v not in (None, ""):
            v = float(v)
            if v > 0:
                return v
    except (TypeError, ValueError):
        pass
    return PLAN_STORAGE_GB_DEFAULT.get(str((plan or {}).get("key") or "").strip().lower(), STORAGE_FALLBACK_GB)

def _pack_dict_key(p):
    """The dict key a pack shows up under publicly. Prefers the pack's own
    explicit 'key' field; only derives one from the name (old behavior) when
    a pack was saved before 'key' existed."""
    explicit = str(p.get("key") or "").strip().lower()
    if explicit:
        return explicit
    name = (p.get("name") or "").strip()
    if not name:
        return ""
    key = name.lower().split()[0]
    if key in ("studio", "business"):
        key = "business"
    return key

def _keyed_packs(packs_array):
    """Maps the admin's pack array into the {key: {...}} structure the buy
    modal and landing page expect."""
    keyed = {}
    for p in packs_array:
        if not isinstance(p, dict):
            continue
        key = _pack_dict_key(p)
        if not key:
            continue
        keyed[key] = {
            "name": p.get("name", "") or key.capitalize(),
            "credits": int(p.get("credits", 0) or 0),
            "amount_usd": float(p.get("price_usd", 0) or 0),
            "bonus_pct": int(p.get("bonus_pct", 0) or 0),
            "stripe_link": p.get("stripe_link", "") or ""
        }
    return keyed

def get_packs():
    """Returns credit packs keyed by each pack's own key (see _keyed_packs).
    Reads from pricing_config table â€” admin panel is the single source of truth."""
    cfg = _get_pricing_config()
    packs_array = cfg.get("packs") or DEFAULT_PACKS
    return _keyed_packs(packs_array)


_session_users = {}   # our cookie token -> supabase user id
_job_charges = {}     # job_id -> {"credits_charged": n, "balance_after": m}
_abandoned_jobs = set()
_job_started = {}     # job_id -> timestamp

def _current_uid(request: Request):
    # A request that api_v1 already authenticated with an API key acts as that key's account; the same website
    # route code (plan gate, balance, storage, charging) then runs unchanged. Only api_v1 sets this value.
    _ap = getattr(request.state, "api_principal", None)
    if isinstance(_ap, dict) and _ap.get("uid"):
        return _ap["uid"]
    cookie = request.cookies.get("session", "")
    if not cookie:
        return None
    if _session_users.get(cookie):
        return _session_users[cookie]
    if cookie not in _valid_tokens and cookie not in _sessions:
        # Cold in-memory cache (server restarted since login) -- most
        # callers reach here only after AuthMiddleware's _is_logged_in
        # already restored this cookie, but a couple of endpoints (e.g.
        # /api/billing/checkout) are in PUBLIC_PATHS and call _current_uid
        # directly without going through that middleware first, so this
        # needs to be able to self-restore too.
        _restore_session_from_db(cookie)
    sb_token = _valid_tokens.get(cookie, "")
    if not sb_token or not SUPABASE_URL:
        return None
    try:
        req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/user", headers={
            "Authorization": f"Bearer {sb_token}", "apikey": SUPABASE_ANON_KEY})
        with urllib.request.urlopen(req, timeout=10) as r:
            uid = json.load(r).get("id")
        if uid:
            _session_users[cookie] = uid
        return uid
    except Exception:
        return None


def _billing_pause_response():
    from credit_billing import ready, UNAVAILABLE
    if not ready(_sb_rpc):
        return JSONResponse({"error": UNAVAILABLE}, status_code=503)
    return None


def _short_clone_settle(uid, debit_id, outcome, refund_due):
    from credit_billing import settle_clone
    return settle_clone(_sb_rpc, DATA_DIR, uid, debit_id, outcome, refund_due)


def _credit_recovery():
    from credit_billing import reconcile_clones
    while True:
        try:
            reconcile_clones(_sb_rpc, DATA_DIR)
        except Exception:
            print("[credits] settlement recovery will retry later")
        keep_awake.sleep(60)          # offline while the site is quiet (keep_awake.py)


def _paid_uid(request: Request):
    """(uid, None) for a caller that has a real account, otherwise (None, ready 4xx/5xx response).
    Every step that costs credits (and real money at the AI providers) goes through this: a session without an
    account -- the shared-password login, or a login the server cannot verify -- is never let through to run it for free."""
    uid = _current_uid(request)
    if uid:
        paused = _billing_pause_response()
        return (None, paused) if paused is not None else (uid, None)
    cookie = request.cookies.get("session", "")
    if cookie and _valid_tokens.get(cookie):
        # there is an account login but the lookup failed just now (network, Supabase hiccup): nothing was charged
        return None, JSONResponse({"error": "We couldn't check your account just now. Please try again in a moment."}, status_code=503)
    return None, JSONResponse({"error": "Please log in with your account to continue."}, status_code=401)


# ---- job ownership for the short (Steps 1-7) flow -------------------------------
# Every short-flow job is a uuid4 that only its creator ever sees, but nothing
# used to CHECK that the caller is that creator. _job_guard is the one check
# every job-scoped route now runs: the id must look like a real id (no glob
# characters), and if we know who owns it (in memory from the upload, else from
# credit_spends) it must be the caller. A job nobody is recorded against yet
# (e.g. very first seconds after a server restart) is let through -- the id is
# a 122-bit random value, so it can't be guessed.
_job_owner: Dict[str, str] = {}
_job_owner_lookup: Dict[str, tuple] = {}


def _register_job_owner(job_id: str, uid):
    if job_id and uid:
        _job_owner[job_id] = str(uid)


def _job_guard(request: Request, job_id, allow_empty: bool = True):
    """None when the caller may use this job; otherwise a ready 4xx response."""
    if not job_id:
        if allow_empty:
            return None
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _JOB_ID_RE.fullmatch(str(job_id)):
        return JSONResponse({"error": "not found"}, status_code=404)
    uid = _current_uid(request)
    owner = _job_owner.get(job_id)
    if owner is None:
        now = time.time()
        cached = _job_owner_lookup.get(job_id)
        if cached and now - cached[1] < 120:
            owner = cached[0]
        else:
            owner = _uid_for_job(job_id)
            if len(_job_owner_lookup) > 4000:
                _job_owner_lookup.clear()
            _job_owner_lookup[job_id] = (owner, now)
    if owner and str(owner) != str(uid or ""):
        return JSONResponse({"error": "not found"}, status_code=404)
    return None


def _sb_rpc(function: str, args: dict, strict=False):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        if strict:
            raise RuntimeError('The credit service is unavailable.')
        return None
    body = json.dumps(args).encode("utf-8")
    req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/rpc/{function}", data=body, headers={
        "Content-Type": "application/json",
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except Exception:
        if strict:
            raise
        return None


def set_credits(uid, new_amount):
    """Updates user's credits in profiles table."""
    from credit_billing import number
    try:
        new_amount = number(new_amount, "Credit balance", zero=True, integer=True)
    except ValueError:
        return False
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    body = json.dumps({"credits": int(new_amount)}).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal"
    }
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="PATCH")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[credits] set_credits error: {ex}")
        return False

def get_credits(uid: str):
    """Returns the user's total SPENDABLE balance: the permanent `credits`
    column (signup bonus, admin grants, one-time pack purchases -- never
    expires) PLUS `subscription_credits` (this billing cycle's subscription
    allowance -- forfeited and replaced at each renewal, Ali's 2026-09-27
    "use it or lose it" decision, see _grant_subscription_credits). Every
    existing balance check in this file (bal = get_credits(uid); if bal <
    cost: reject) keeps working unchanged, since it only ever needed the
    combined total. subscription_credits is treated as 0 -- never as
    "unknown" -- when the column doesn't exist yet (migration not run) or
    is null, so this is safe to call before that migration has been run.

    Callers that need to read/modify ONLY the permanent bucket (admin's
    manual grant/deduct/set -- see admin_adjust_credits) must use
    _get_permanent_credits below instead, never this function, or they'll
    silently double-count a user's subscription credits into the permanent
    bucket."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=credits,subscription_credits", headers={
            "apikey": SUPABASE_SERVICE_KEY,
        })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        if not rows:
            return None
        row = rows[0]
        return int(row.get("credits") or 0) + int(row.get("subscription_credits") or 0)
    except Exception as e:
        print(f"[credits] get_credits ERROR for {uid}: {e}")
        return None


def _get_permanent_credits(uid):
    """Reads ONLY the permanent, non-expiring `credits` column -- for
    callers that must read-modify-write that bucket specifically (admin's
    manual grant/deduct/set), never the combined spendable total
    get_credits returns. Returns None (not 0) on failure, same convention
    as get_credits."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=credits", headers={
            "apikey": SUPABASE_SERVICE_KEY,
        })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return rows[0]["credits"] if rows else None
    except Exception as e:
        print(f"[credits] _get_permanent_credits ERROR for {uid}: {e}")
        return None


def deduct_credits(uid, amount, action="deduction", job_id=None, generated_seconds=None, operation_id=None):
    """Atomic full debit and history receipt. False=insufficient; None=unconfirmed.

    An explicit operation_id makes a replay safe across process restarts.
    Without one, a fresh user action gets an ID retained for transport retries.
    Missing migration pauses billing; the old split debit is never used.
    """
    from credit_billing import debit
    return debit(_sb_rpc, uid, amount, action, job_id, generated_seconds, operation_id)

def _fulfill_order(uid: str, session_id: str, credits: int):
    """Atomically record a paid pack and grant it once; failure remains retriable."""
    from credit_billing import fulfill
    try:
        return fulfill(_sb_rpc, uid, session_id, credits)
    except ValueError:
        return None

def _watch_and_deduct(job_id, uid, kind):
    """Waits for the job to finish, then charges real credits."""

    def _run():
        while True:
            if kind == "transcribe":
                j = jobs_progress.get(job_id)
                if j is None:
                    return  # job abandoned/removed
                st = j.get("status")
                result = {}
            else:
                g = jobs_progress.get(f"generate_{job_id}")
                if g is None:
                    return
                st = g.get("status")
                result = g.get("result") or {}

            if st in ("done", "error"):
                break

            _time.sleep(2)

        if st != "done" or not uid:
            return

        if job_id in _abandoned_jobs:
            return  # user switched videos â€” never charge for abandoned work

        cfg = _get_pricing_config()
        if kind == "transcribe":
            amount = int(cfg.get("transcribeCredits", 3))
        else:
            b = usage_bucket(job_id)
            eleven_chars = int(b.get("eleven_chars", 0) or 0)
            inworld_chars = int(b.get("inworld_chars", 0) or 0)
            # Fallback for anything that only ever wrote a combined total and
            # never split it into the two per-engine bucket keys (e.g.
            # tts_service.py's separate Gemini-inline generate path, which
            # still lumps everything into eleven_chars regardless of engine
            # -- unaffected by the Inworld swap, out of scope for that
            # change). If both per-engine counters are empty but the job's
            # own result reports a nonzero total, trust that total under
            # ElevenLabs' rate rather than silently charging 0.
            if eleven_chars == 0 and inworld_chars == 0:
                reported_total = int(result.get("eleven_credits_used", 0) or 0)
                if reported_total > 0:
                    eleven_chars = reported_total

            # Gemini 3.6 Flash prices for today (shortdub_billing.gemini_usd; before 1.83.9 the old 2.5 Flash prices)
            import shortdub_billing as _sdb
            gemini_usd = _sdb.gemini_usd(int(b.get("gemini_in", 0)), int(b.get("gemini_out", 0)),
                                         int(b.get("gemini_thoughts", 0)), b.get("audio_sec", 0) or 0)

            eleven_rate = int(cfg.get("charsPerCredit", 60)) or 60
            inworld_rate = int(cfg.get("inworldCharsPerCredit", 60)) or 60

            # Each engine's characters are ceil'd against its OWN rate
            # separately (rather than combining both into one rate) since a
            # single job can mix ElevenLabs and Inworld speakers -- each
            # voice keeps using whichever engine actually created it (see
            # _voice_engines_for_ids), so this is the only way to charge
            # each engine's own real, admin-configured cost.
            amount = (
                (math.ceil(eleven_chars / eleven_rate) if eleven_chars else 0)
                + (math.ceil(inworld_chars / inworld_rate) if inworld_chars else 0)
                + max(1, math.ceil(round(gemini_usd * _gemini_cpc(cfg.get("geminiCreditsPerCent")) / 0.01, 6)))
            )

        # Duration (seconds) of the actual dubbed audio produced by this job â€”
        # only meaningful for "generate" (merge/transcribe don't produce new
        # generated audio). Recorded to credit_spends for the admin dashboard's
        # generated-minutes tracking.
        gen_seconds = result.get("final_duration") if kind == "generate" else None
        new_balance = deduct_credits(uid, amount, kind, job_id, gen_seconds)

        if not debit_confirmed(new_balance):
            _job_charges[job_id] = {"credits_charged": 0, "payment_pending": new_balance is None}
            return

        _job_charges[job_id] = {
            "credits_charged": amount,
            "balance_after": new_balance,
        }

    threading.Thread(target=_run, daemon=True).start()


# ---------- Stripe ----------

def _public_origin(request: Request) -> str:
    """Base URL used to build Stripe's success/cancel/return URLs.
    Behind Railway's proxy the app itself only sees plain http, so
    request.base_url came back as "http://lisanai.org" and customers were
    sent back from Stripe to an http:// address (seen in a real test
    checkout, 2026-09-28). Every real host is https, so force that; only a
    local development host (localhost / 127.0.0.1) keeps the scheme it was
    reached with. The host part is still taken from the request, so the
    lisanai.org domain and the Railway domain each get their own correct
    address."""
    base = str(request.base_url).rstrip("/")
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(base)
        host = (parts.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"):
            return base
        return "https://" + parts.netloc
    except Exception:
        return base


@app.post("/api/billing/checkout")
def billing_checkout(payload: dict, request: Request):
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required to buy credits."}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    pack_key = payload.get("pack", "")
    pack = get_packs().get(pack_key)
    if not pack:
        return JSONResponse({"error": "Unknown pack."}, status_code=400)
    stripe.api_key = STRIPE_SECRET_KEY
    origin = _public_origin(request)
    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            client_reference_id=uid,
            metadata={"pack": pack_key, "credits": str(pack["credits"]), "uid": uid},
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "product_data": {"name": f"Lisan AI {pack.get('name') or pack_key.capitalize()} Pack - {pack['credits']} credits"},
                    "unit_amount": int(round(pack["amount_usd"] * 100)),
                },
                "quantity": 1,
            }],
            # A real numbered invoice (PDF) for each credit pack, not just a
            # bare receipt. The invoice.paid webhook ignores it: it has no
            # subscription id, so no credits are granted from it twice.
            invoice_creation={"enabled": True},
            success_url=origin + "/app#credits-purchased",
            cancel_url=origin + "/app",
        )
    except Exception as e:
        return _stripe_fail(e, "billing")
    return {"url": session.url}


def _get_subscription_plan(plan_key):
    """Looks up one tier by key from pricing_config's subscriptionPlans
    array (admin's "Subscription Tiers" table). Falls back to the single
    legacy plan -- subscriptionName/subscriptionCredits/subscriptionPriceUsd
    -- whenever plan_key is empty, unrecognized, or the array itself is
    empty (nothing saved in admin yet), so every existing call site that
    doesn't pass a plan_key (an old cached frontend, a subscribe link with
    no query string) keeps working exactly as before this function existed.
    The fallback's key is "pro_monthly" -- same key as the draft tier of the
    same name/price already in DEFAULT_SUBSCRIPTION_PLANS -- so a profile
    stamped via this path is still identifiable as that tier later.

    clones_per_month (2026-09-27) is a SEPARATE cap from voice_slots: slots
    are how many named voices a subscriber can keep saved at once (frees up
    on delete), while clones_per_month is how many NEW clone operations
    that tier allows per billing cycle, regardless of deletions -- mirrors
    ElevenLabs' own account-wide clone_ops quota (see _authorize_new_clones)
    but scoped per user/tier instead of shared across everyone. Left blank
    or 0 in admin means "no separate cap" (None here) -- unlimited except
    for the slot cap and the real ElevenLabs quota, i.e. exactly today's
    behavior -- so this field is additive/inert until Ali actually sets a
    number for a tier, same as voice_slots was when tiers were first added."""
    cfg = _get_pricing_config()
    plans = cfg.get("subscriptionPlans") or []
    if plan_key:
        for p in plans:
            if str(p.get("key") or "").strip().lower() == str(plan_key).strip().lower():
                raw_clones = p.get("clones_per_month")
                clones_per_month = None
                if raw_clones not in (None, ""):
                    try:
                        clones_per_month = int(raw_clones) or None
                    except (TypeError, ValueError):
                        clones_per_month = None
                # Inworld has no clone-count limit (unlike ElevenLabs' shared
                # monthly voice add/edit quota), so while Inworld is the
                # active engine the per-tier monthly clone cap is switched
                # off everywhere -- the clone gate, the Account page's clone
                # counter -- without touching the numbers saved in admin.
                # Switching the admin Voice Engine back to ElevenLabs brings
                # them back automatically.
                if _active_voice_engine() == "inworld":
                    clones_per_month = None
                return {
                    "key": p.get("key"),
                    "name": p.get("name") or "Pro",
                    "credits": int(p.get("credits_per_month") or 0),
                    "price_usd": float(p.get("price_usd") or 0),
                    "voice_slots": int(p.get("voice_slots") or 0),
                    "clones_per_month": clones_per_month,
                    "storage_gb": _plan_storage_gb(p),
                }
    return {
        "key": "pro_monthly",
        "name": cfg.get("subscriptionName") or "Pro Monthly",
        "credits": int(cfg.get("subscriptionCredits") or 4000),
        "price_usd": float(cfg.get("subscriptionPriceUsd") or 29.0),
        "voice_slots": 0,
        "clones_per_month": None,
        "storage_gb": _plan_storage_gb({"key": "pro_monthly"}),
    }


@app.post("/api/billing/subscribe")
def billing_subscribe(request: Request, plan_key: str = ""):
    """Monthly subscription checkout (Ali's request, 2026-09-26; generalized
    to multiple tiers 2026-09-27). Uses inline price_data with recurring
    set, same as billing_checkout's inline price_data, so it never needs a
    Product/Price pre-created in the Stripe dashboard. plan_key is an
    OPTIONAL query param (?plan_key=starter_monthly) -- see
    _get_subscription_plan's docstring for why omitting it (as every
    existing caller still does today) is safe and falls back to the single
    legacy plan. subscription_data.metadata carries uid AND plan_key so
    customer.subscription.* / invoice.paid webhook events (which never see
    our uid directly, only Stripe's own ids) can still be tied back to a
    user and their tier immediately, in addition to the
    stripe_subscription_id / subscription_plan_key we store on profiles
    once checkout.session.completed fires below."""
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required to subscribe."}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    # A second checkout would create a SECOND, parallel subscription (double
    # billing). Existing subscribers change tier from the Buy box, and
    # cancel/renew from the Account page.
    if _subscription_active(uid):
        return JSONResponse({"error": "You already have an active subscription. Open the Buy menu in the app to change your plan, or the Account page to cancel or renew it."}, status_code=409)
    plan = _get_subscription_plan(plan_key)
    plan_name = plan["name"]
    plan_credits = plan["credits"]
    plan_price = plan["price_usd"]
    _pause = _subscription_credit_pause()
    if _pause is not None:
        return _pause
    stripe.api_key = STRIPE_SECRET_KEY
    origin = _public_origin(request)
    try:
        session = stripe.checkout.Session.create(
            mode="subscription",
            client_reference_id=uid,
            metadata={"uid": uid, "credits": str(plan_credits), "plan_key": plan["key"]},
            subscription_data={"metadata": {"uid": uid, "credits": str(plan_credits), "plan_key": plan["key"]}},
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "recurring": {"interval": "month"},
                    "product_data": {"name": f"Lisan AI {plan_name} - {plan_credits} credits/month"},
                    "unit_amount": int(round(plan_price * 100)),
                },
                "quantity": 1,
            }],
            success_url=origin + "/app#subscription-active",
            cancel_url=origin + "/app",
        )
    except Exception as e:
        return _stripe_fail(e, "billing")
    return {"url": session.url}


@app.post("/api/billing/portal")
def billing_portal(request: Request):
    """Opens Stripe's own hosted Billing Portal so a subscriber can update
    their card or cancel -- required so cancelling is genuinely easy (not
    just 'email us'), which matters both for user trust and, given Lisan
    AI's EU customers, EU distance-selling rules on recurring subscriptions.
    We never build our own cancel/payment-method UI; Stripe's portal handles
    that entirely off our servers."""
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=stripe_customer_id",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        customer_id = rows[0].get("stripe_customer_id") if rows else None
    except Exception:
        customer_id = None
    if not customer_id:
        return JSONResponse({"error": "No active subscription found for this account."}, status_code=404)
    stripe.api_key = STRIPE_SECRET_KEY
    origin = _public_origin(request)
    try:
        portal = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=origin + "/account",
        )
    except Exception as e:
        return _stripe_fail(e, "billing")
    return {"url": portal.url}


@app.post("/api/billing/cancel")
def billing_cancel(request: Request):
    """Same Stripe-hosted Billing Portal as /api/billing/portal above, but
    deep-linked straight to the portal's built-in "cancel this subscription"
    flow (Stripe's documented flow_data[type]=subscription_cancel) instead
    of the general account-management screen -- Ali asked for an explicit
    Cancel button on the account page, separate from "Manage Subscription".
    Still entirely Stripe's own hosted flow: we never implement cancellation
    logic ourselves, same reasoning as /api/billing/portal (EU
    distance-selling rules want an easy, unambiguous cancel path)."""
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=stripe_customer_id,stripe_subscription_id",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        customer_id = rows[0].get("stripe_customer_id") if rows else None
        subscription_id = rows[0].get("stripe_subscription_id") if rows else None
    except Exception:
        customer_id = None
        subscription_id = None
    if not customer_id or not subscription_id:
        return JSONResponse({"error": "No active subscription found for this account."}, status_code=404)
    stripe.api_key = STRIPE_SECRET_KEY
    origin = _public_origin(request)
    # Ask Stripe first: a subscription that is ALREADY cancelled (e.g. from
    # the Stripe dashboard, or an earlier click here) can't be cancelled
    # again -- Stripe's portal answers with an error ("already set to be
    # canceled at period end"). Sync our profile with the real state and
    # tell the page instead, so it can show when the plan ends.
    try:
        sub = stripe.Subscription.retrieve(subscription_id)
        synced = _sync_subscription_to_profile(uid, sub)
        if synced["status"] == "none":
            return JSONResponse({"error": "This subscription has already ended."}, status_code=404)
        if synced["cancel_at_period_end"]:
            return {"already_canceling": True, "ends_at": synced["period_end"] or sub.get("cancel_at")}
    except Exception as e:
        return _stripe_fail(e, "billing")
    try:
        portal = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=origin + "/account#subscription",
            flow_data={
                "type": "subscription_cancel",
                "subscription_cancel": {"subscription": subscription_id},
                "after_completion": {
                    "type": "redirect",
                    "redirect": {"return_url": origin + "/account#subscription"},
                },
            },
        )
    except Exception as e:
        return _stripe_fail(e, "billing")
    return {"url": portal.url}


def _profile_subscription_id(uid):
    """profiles.stripe_subscription_id for one user ("" when none/unreadable)."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return ""
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=stripe_subscription_id",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return (rows[0].get("stripe_subscription_id") if rows else "") or ""
    except Exception:
        return ""


@app.post("/api/billing/resume")
def billing_resume(request: Request):
    """Undoes a pending cancellation ("Renew" on the Account page): the
    subscription was set to end at the end of the paid period, this sets it
    to keep renewing again. No charge happens now -- it just stops the
    scheduled end. Only works while the subscription is still active (before
    the period end); afterwards the user subscribes again from the Buy box."""
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    subscription_id = _profile_subscription_id(uid)
    if not subscription_id:
        return JSONResponse({"error": "No active subscription found for this account."}, status_code=404)
    stripe.api_key = STRIPE_SECRET_KEY
    try:
        sub = stripe.Subscription.retrieve(subscription_id)
        if (sub.get("status") or "") in ("canceled", "incomplete_expired"):
            _sync_subscription_to_profile(uid, sub)
            return JSONResponse({"error": "This subscription has already ended. Please subscribe again."}, status_code=409)
        if sub.get("cancel_at_period_end"):
            sub = stripe.Subscription.modify(subscription_id, cancel_at_period_end=False)
        elif sub.get("cancel_at"):
            # Cancelled with a specific end date instead of "at period end"
            # -- not something this button can safely undo.
            return JSONResponse({"error": "Please use Manage Subscription to renew this subscription."}, status_code=409)
        synced = _sync_subscription_to_profile(uid, sub)
    except Exception as e:
        return _stripe_fail(e, "billing")
    return {"ok": True, "status": synced["status"], "cancel_at_period_end": synced["cancel_at_period_end"]}


@app.post("/api/billing/refresh_subscription")
def billing_refresh_subscription(request: Request):
    """Re-reads this user's subscription from Stripe and stores its current
    status / renewal date / cancelled flag on the profile. The Account page
    calls it on load, so it is right even if a webhook was late or missed
    (e.g. cancelling from the Stripe dashboard, or returning from the Stripe
    portal before its webhook arrived). No-op for users with no subscription."""
    if not stripe or not STRIPE_SECRET_KEY:
        return {"ok": False}
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    subscription_id = _profile_subscription_id(uid)
    if not subscription_id:
        return {"ok": True, "subscription": False}
    stripe.api_key = STRIPE_SECRET_KEY
    try:
        sub = stripe.Subscription.retrieve(subscription_id)
        synced = _sync_subscription_to_profile(uid, sub)
    except Exception as e:
        print("[subscription] refresh failed:", e)
        return {"ok": False}
    return {"ok": True, "subscription": True, "status": synced["status"], "cancel_at_period_end": synced["cancel_at_period_end"]}


def _plan_by_key_strict(plan_key):
    """The configured tier whose key equals plan_key, or None. Unlike
    _get_subscription_plan this never falls back to another plan."""
    plan = _get_subscription_plan(plan_key)
    if plan_key and str(plan.get("key") or "").strip().lower() == str(plan_key).strip().lower():
        return plan
    return None


def _stripe_monthly_price_data(product_id, plan):
    return {
        "currency": "usd",
        "product": product_id,
        "recurring": {"interval": "month"},
        "unit_amount": int(round(float(plan["price_usd"]) * 100)),
    }


@app.post("/api/billing/change_plan")
def billing_change_plan(request: Request, plan_key: str = ""):
    """Switch an existing subscriber to another tier (Buy box).

    UPGRADE (target costs more than what they pay now): starts immediately.
    Stripe charges the prorated difference for the rest of the period right
    away; their subscription credits are set to the new tier's full monthly
    amount (same "set, not add" rule as every renewal). The profile's plan
    key is switched BEFORE the Stripe call so the invoice.paid webhook for
    that charge already grants the NEW tier's credits; it is switched back if
    Stripe refuses (e.g. card declined). The credit grant is also done here
    when the invoice is already paid -- idempotent per invoice id, so the
    webhook arriving too can never double-grant.

    DOWNGRADE (cheaper or equal price): scheduled for the next renewal. The
    Stripe price changes now with no proration (so the next invoice is the
    lower price), while the tier/credits on the profile stay as they are and
    switch when the renewal invoice is paid (see invoice.paid). Choosing the
    current tier again while a downgrade is pending cancels the schedule.

    Refused while the subscription is cancelled (renew it first) and while a
    downgrade is already scheduled (undo it first) -- one change at a time
    keeps the proration maths unambiguous."""
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    target = _plan_by_key_strict(plan_key)
    if not target:
        return JSONResponse({"error": "That plan doesn't exist."}, status_code=400)
    prof = _read_subscription_profile(uid)
    if (prof.get("subscription_status") or "") != "active":
        return JSONResponse({"error": "You don't have an active subscription to change."}, status_code=409)
    if prof.get("subscription_cancel_at_period_end"):
        return JSONResponse({"error": "Your subscription is cancelled. Renew it from your Account page before changing plans."}, status_code=409)
    subscription_id = _profile_subscription_id(uid)
    if not subscription_id:
        return JSONResponse({"error": "No active subscription found for this account."}, status_code=404)
    current = _get_subscription_plan(prof.get("subscription_plan_key") or "")
    pending_key = (prof.get("subscription_pending_plan_key") or "").strip()
    target_is_current = str(target["key"]).lower() == str(current["key"]).lower()

    _pause = _subscription_credit_pause()
    if _pause is not None:
        return _pause
    stripe.api_key = STRIPE_SECRET_KEY
    try:
        sub = stripe.Subscription.retrieve(subscription_id)
        if (sub.get("status") or "") != "active":
            return JSONResponse({"error": "Your subscription isn't active right now."}, status_code=409)
        if sub.get("cancel_at_period_end") or sub.get("cancel_at"):
            _sync_subscription_to_profile(uid, sub)
            return JSONResponse({"error": "Your subscription is cancelled. Renew it from your Account page before changing plans."}, status_code=409)
        items = (sub.get("items") or {}).get("data") or []
        if len(items) != 1:
            return JSONResponse({"error": "This subscription can't be changed automatically. Please contact support."}, status_code=409)
        item = items[0]
        current_cents = int(((item.get("price") or {}).get("unit_amount")) or 0)
        target_cents = int(round(float(target["price_usd"]) * 100))

        # --- undo a scheduled downgrade ("keep my current plan")
        if pending_key:
            if not target_is_current:
                return JSONResponse({"error": "A plan change is already scheduled for your next renewal. Choose your current plan to cancel it first."}, status_code=409)
            product = stripe.Product.create(name=f"Lisan AI {current['name']} - {current['credits']} credits/month")
            stripe.Subscription.modify(
                subscription_id,
                items=[{"id": item["id"], "price_data": _stripe_monthly_price_data(product["id"], current)}],
                proration_behavior="none",
            )
            _set_subscription_pending_plan(uid, None)
            return {"ok": True, "mode": "reverted", "plan": current["name"]}

        if target_is_current:
            return JSONResponse({"error": "You're already on this plan."}, status_code=409)

        product = stripe.Product.create(name=f"Lisan AI {target['name']} - {target['credits']} credits/month")

        # --- upgrade: now, prorated difference charged immediately
        if target_cents > current_cents:
            _set_subscription_plan_key(uid, target["key"])
            try:
                updated = stripe.Subscription.modify(
                    subscription_id,
                    items=[{"id": item["id"], "price_data": _stripe_monthly_price_data(product["id"], target)}],
                    proration_behavior="always_invoice",
                    payment_behavior="error_if_incomplete",
                    metadata={"uid": uid, "credits": str(target["credits"]), "plan_key": target["key"]},
                )
            except Exception:
                _set_subscription_plan_key(uid, current["key"])
                raise
            granted = None
            try:
                inv_id = _as_id(updated.get("latest_invoice"))
                if inv_id:
                    inv = stripe.Invoice.retrieve(inv_id)
                    if (inv.get("status") or "") == "paid":
                        period_start, period_end = _invoice_billing_period(inv)
                        granted = _grant_subscription_credits(uid, inv_id, int(target["credits"]), period_start, period_end)
            except Exception as ex:
                print("[subscription] upgrade credit grant deferred to webhook:", ex)
            _sync_subscription_to_profile(uid, updated)
            print("[subscription] upgraded uid=", uid, "to", target["key"], "grant=", granted)
            _pending = _subscription_grant_response(granted)
            if _pending is not None:
                return _pending
            return {"ok": True, "mode": "upgraded", "plan": target["name"], "credits": int(target["credits"])}

        # --- downgrade (or same price): at the next renewal.
        # Record the schedule FIRST and refuse if it can't be stored (column
        # not migrated): otherwise Stripe would bill the lower price at
        # renewal while the profile kept granting the higher tier's credits.
        if not _set_subscription_pending_plan(uid, target["key"]):
            return JSONResponse({"error": "We can't schedule a plan change right now. Please try again later."}, status_code=503)
        try:
            stripe.Subscription.modify(
                subscription_id,
                items=[{"id": item["id"], "price_data": _stripe_monthly_price_data(product["id"], target)}],
                proration_behavior="none",
            )
        except Exception:
            _set_subscription_pending_plan(uid, None)
            raise
        print("[subscription] downgrade scheduled uid=", uid, "to", target["key"])
        return {"ok": True, "mode": "scheduled", "plan": target["name"],
                "effective": prof.get("subscription_current_period_end") or None}
    except Exception as e:
        return _stripe_fail(e, "billing")


@app.post("/api/account/delete")
def delete_account(request: Request, response: Response):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Login required."}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    if text_voice.busy_for(uid):
        return JSONResponse({"error": "Your Text to voice project is still being worked on. Please wait until it has finished, then try again."}, status_code=409)
    with longdub_service.account_lock(uid):
        try:
            longdub_service.delete_account_jobs(uid)
            text_voice.delete_all_for(uid)
            try:
                feedback.forget(uid)
            except Exception as _fb_ex:
                print(f"[feedback] could not remove the answer of a deleted account: {_fb_ex}")
            ai_label.forget(uid)
            onboarding.forget(uid)
            email_prefs.forget(uid)
            short_trace.forget(uid)
        except ValueError as ex:
            return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
        except Exception:
            return JSONResponse({"error": "Your project cleanup could not finish. Your account has not been deleted. Please try again later."}, status_code=503)
        return _delete_account_run(request, response, uid)


def _delete_account_run(request: Request, response: Response, uid):
    """Permanently deletes the caller's account -- irreversible, as warned
    on the account page's confirmation dialog before this is ever called.
    In order:
      1. Cancel any active Stripe subscription immediately (not at period
         end -- once the account is gone there's nothing left to bill for).
      2. Delete this user's finished job output files from disk (same
         suffixes /api/my_jobs already tracks).
      3. Explicitly delete the profiles row via PostgREST -- done even
         though Supabase's recommended profiles-table setup has an
         ON DELETE CASCADE FK to auth.users, so this doesn't silently
         no-op if that FK was never actually added.
      4. Delete the Supabase Auth user itself via the GoTrue Admin API
         (DELETE /auth/v1/admin/users/{id}).
      5. Clear the session cookie, same as /api/logout.
    credit_spends/credit_orders/subscription_invoices rows are intentionally
    left alone -- they're financial/audit records, not account data, and
    privacy.html already tells users that deleting their account removes
    "stored account data", not transaction history. Every step is
    best-effort logged and continues past a single failure except the auth
    delete itself, so a partial failure never leaves the account half-open
    with no way for the user to know."""
    sb_hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}

    # 1) Cancel any active Stripe subscription immediately.
    if stripe and STRIPE_SECRET_KEY:
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=stripe_subscription_id",
                headers=sb_hdrs)
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.load(r)
            sub_id = rows[0].get("stripe_subscription_id") if rows else None
            if sub_id:
                stripe.api_key = STRIPE_SECRET_KEY
                stripe.Subscription.delete(sub_id)
        except Exception as e:
            print(f"[delete-account] subscription cancel failed for {uid}: {e}")

    # 2) Delete this user's finished job output files from disk.
    try:
        url = f"{SUPABASE_URL}/rest/v1/credit_spends?uid=eq.{uid}&select=job_id&limit=1000"
        req = urllib.request.Request(url, headers=sb_hdrs)
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r) or []
        job_ids = {row.get("job_id") for row in rows if row.get("job_id")}
        for job_id in job_ids:
            if "/" in job_id or "\\" in job_id or ".." in job_id:
                continue
            for suffix in _MY_JOB_FILE_SUFFIXES.values():
                p = OUTPUT_DIR / f"{job_id}{suffix}"
                try:
                    if p.exists():
                        p.unlink()
                except Exception:
                    pass
                _drop_backup_copy(f"{job_id}{suffix}")
    except Exception as e:
        print(f"[delete-account] file cleanup failed for {uid}: {e}")

    # 3) Explicitly delete the profiles row.
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}",
            headers={**sb_hdrs, "Prefer": "return=minimal"},
            method="DELETE")
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"[delete-account] profile row delete failed for {uid}: {e}")

    # 4) Delete the Supabase Auth user itself. If this fails, the account
    # data above is already gone but the login isn't -- tell the user
    # plainly instead of reporting success on a half-finished deletion.
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/auth/v1/admin/users/{uid}",
            headers=sb_hdrs,
            method="DELETE")
        with urllib.request.urlopen(req, timeout=10) as r:
            pass
    except Exception as e:
        print(f"[delete-account] auth user delete failed for {uid}: {e}")
        return JSONResponse({"error": "Your data was cleared, but we couldn't fully remove your login. Please contact support to finish closing your account."}, status_code=502)

    # 5) Clear the session cookie, same as /api/logout.
    response.delete_cookie("session")
    return {"ok": True}


@app.get("/api/billing/sync")
def billing_sync(request: Request):
    if not stripe or not STRIPE_SECRET_KEY:
        return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    stripe.api_key = STRIPE_SECRET_KEY
    added = 0
    review = []          # earlier purchases from before the current credit ledger (see below)
    try:
        sessions = stripe.checkout.Session.list(limit=100)
        for s in sessions.data:
            if s.get("client_reference_id") != uid:
                continue
            # Subscription-mode sessions are reconciled by the invoice.paid
            # webhook (_grant_subscription_credits), never here -- this
            # one-time _fulfill_order path would otherwise also match a
            # subscription checkout (its metadata carries "credits" too, for
            # the webhook's benefit) and hand out an extra one-time lump on
            # top of the correct recurring grant.
            if s.get("mode") == "subscription":
                continue
            if s.get("payment_status") == "paid":
                credits = int((s.get("metadata") or {}).get("credits", 0))
                res = _fulfill_order(uid, s.get("id", ""), credits)
                if res == "needs-review":
                    # A purchase recorded by the old credit system, before the current ledger: it is never granted again
                    # automatically (the old system may already have granted it). It is listed for the admin under Billing
                    # health -> "Earlier packs needing review". It is no reason to stop this check or to show the customer
                    # an error: before, every check (also on opening "Buy credits") ended here, even right after a new
                    # purchase had been credited correctly.
                    review.append(s.get("id", ""))
                    continue
                if res is None:
                    return JSONResponse({"error": "Your credit purchase is still pending. Please try again later."}, status_code=503)
                if type(res) is int:
                    added += credits
    except Exception as e:
        print(f"[billing-sync] failed: {e}")
        return JSONResponse({"error": "We couldn't check your payments right now. Please try again shortly."}, status_code=502)
    profile = _read_subscription_profile(uid)
    if profile is None:
        return JSONResponse({"error": "Your subscription could not be checked. Please try again later."}, status_code=503)
    sid = profile.get("stripe_subscription_id")
    if sid:
        try:
            invoices = stripe.Invoice.list(subscription=sid, status="paid", limit=1)
            for invoice in invoices.data:
                if _invoice_subscription_id(invoice) != sid:
                    return JSONResponse({"error": "This invoice needs review before delivering credits."}, status_code=503)
                key = profile.get("subscription_plan_key") or ""
                pending_key = profile.get("subscription_pending_plan_key") or ""
                if pending_key and invoice.get("billing_reason") == "subscription_cycle":
                    key = pending_key
                start, end = _invoice_billing_period(invoice)
                granted = _grant_subscription_credits(uid, invoice.get("id") or "", _get_subscription_plan(key)["credits"], start, end)
                paused = _subscription_grant_response(granted)
                if paused is not None:
                    return paused
                if key == pending_key and pending_key:
                    if not _set_subscription_plan_key(uid, key) or not _set_subscription_pending_plan(uid, None):
                        return JSONResponse({"error": "The subscription plan update is pending. Please retry later."}, status_code=503)
        except Exception:
            return JSONResponse({"error": "Subscription credit delivery is pending. Please try again later."}, status_code=503)
    if review:
        print(f"[billing-sync] {uid}: {len(review)} earlier purchase(s) need review (Billing health): {', '.join(review)[:400]}")
    return {"added_sessions_credits": added, **({"needs_review": len(review)} if review else {})}

def _as_id(v):
    """Stripe fields are either an id string or an expanded object."""
    if isinstance(v, dict):
        return v.get("id") or ""
    return v or ""

def _invoice_subscription_id(invoice):
    """The subscription an invoice belongs to.

    Older Stripe API versions put it at invoice.subscription; API versions
    from 2025-03-31 (basil) removed that field and moved it to
    invoice.parent.subscription_details.subscription (and, per line item, to
    line.parent.subscription_item_details.subscription). The account's
    webhook endpoint decides which shape arrives, so accept all of them.
    """
    sid = _as_id(invoice.get("subscription"))
    if sid:
        return sid
    parent = invoice.get("parent") or {}
    sid = _as_id((parent.get("subscription_details") or {}).get("subscription"))
    if sid:
        return sid
    for line in ((invoice.get("lines") or {}).get("data") or []):
        lparent = line.get("parent") or {}
        sid = _as_id((lparent.get("subscription_item_details") or {}).get("subscription"))
        if sid:
            return sid
        sid = _as_id(line.get("subscription"))
        if sid:
            return sid
    return ""

def _invoice_billing_period(invoice):
    """Use service periods on subscription lines, never the invoice accrual dates."""
    from credit_actions import period_value
    sid = _invoice_subscription_id(invoice)
    found = set()
    lines = invoice.get("lines") or {}
    if lines.get("has_more"):
        raise ValueError("The full invoice must be checked before delivering credits.")
    for line in lines.get("data") or []:
        parent = line.get("parent") or {}
        details = parent.get("subscription_item_details") or {}
        line_sid = _as_id(line.get("subscription") or details.get("subscription"))
        if not (line.get("type") == "subscription" or details or (sid and line_sid == sid)):
            continue
        if line_sid and sid and line_sid != sid:
            continue
        amount = line.get("amount")
        if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0):
            continue
        period = line.get("period") or {}
        start, end = period_value(period.get("start")), period_value(period.get("end"))
        found.add((start, end))
    if len(found) != 1:
        raise ValueError("The invoice billing period needs review before delivering credits.")
    return next(iter(found))


def _subscription_credit_pause():
    from credit_actions import subscription_ready
    if not subscription_ready(_sb_rpc):
        return JSONResponse({"error": "Subscription credit delivery is temporarily paused. Please try again later."}, status_code=503)
    return None


def _subscription_grant_response(result):
    if not isinstance(result, dict) or result.get("status") != "done":
        status = (result or {}).get("status") if isinstance(result, dict) else ""
        message = ("This subscription invoice needs review. No allowance was replaced. Please contact support."
                   if status in ("mismatch", "stale", "legacy_review") else
                   "Subscription credit delivery is temporarily paused. Please retry later.")
        return JSONResponse({"error": message}, status_code=409 if status in ("mismatch", "stale") else 503)
    return None


def _subscription_period_end(sub):
    """Current period end (unix ts) of a Subscription object.

    Removed from the Subscription itself in API 2025-03-31 (basil); it now
    lives on each subscription item. Prefer the old field, else the latest
    item period end.
    """
    ts = sub.get("current_period_end")
    if ts:
        return ts
    try:
        best = 0
        for item in ((sub.get("items") or {}).get("data") or []):
            best = max(best, int(item.get("current_period_end") or 0))
        return best or None
    except Exception:
        return None

@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    try:
        print("[stripe-webhook] received request")
        if not stripe or not STRIPE_WEBHOOK_SECRET:
            print("[stripe-webhook] NOT CONFIGURED: stripe=", bool(stripe), "secret=", bool(STRIPE_WEBHOOK_SECRET))
            return JSONResponse({"error": "Payments are temporarily unavailable. Please try again later."}, status_code=503)
        raw = await request.body()
        sig = request.headers.get("stripe-signature", "")
        if not sig:
            print("[stripe-webhook] missing stripe-signature header")
            return JSONResponse({"error": "missing signature"}, status_code=400)
        try:
            event = stripe.Webhook.construct_event(raw, sig, STRIPE_WEBHOOK_SECRET)
        except Exception as e:
            print("[stripe-webhook] SIGNATURE FAILED:", str(e))
            return JSONResponse({"error": "bad signature"}, status_code=400)
        etype = event.get("type")
        print("[stripe-webhook] event type:", etype)
        if etype == "checkout.session.completed":
            session = event["data"]["object"]
            uid = session.get("client_reference_id") or (session.get("metadata") or {}).get("uid")
            if session.get("mode") == "subscription":
                # Just record the subscription + customer id here -- credits
                # are granted by invoice.paid below (fires for this first
                # invoice too, not just renewals), never here, so a
                # subscription checkout never double-grants.
                sub_id = session.get("subscription") or ""
                cust_id = session.get("customer") or ""
                plan_key = (session.get("metadata") or {}).get("plan_key") or ""
                print("[stripe-webhook] subscription checkout uid=", uid, "sub=", sub_id, "customer=", cust_id, "plan_key=", plan_key)
                if uid and sub_id:
                    _set_subscription_fields(
                        uid,
                        subscription_status="active",
                        stripe_subscription_id=sub_id,
                        stripe_customer_id=cust_id,
                    )
                    if plan_key:
                        _set_subscription_plan_key(uid, plan_key)
                    _set_subscription_pending_plan(uid, None)
            else:
                credits = int((session.get("metadata") or {}).get("credits", 0))
                print("[stripe-webhook] uid=", uid, "credits=", credits)
                if session.get("payment_status") == "unpaid":
                    print("[stripe-webhook] session not paid yet, not granting credits:", session.get("id"))
                    credits = 0
                if uid and credits:
                    print("[stripe-webhook] SUPABASE_SERVICE_KEY present:", bool(SUPABASE_SERVICE_KEY))
                    res = _fulfill_order(uid, session.get("id", ""), credits)
                    print("[stripe] fulfill result:", res)
                    if res is None or res == "needs-review":
                        return JSONResponse({"error": "Credit delivery is pending. Please retry later."}, status_code=503)
        elif etype == "invoice.paid":
            # Fires for the subscription's very first charge AND every
            # monthly renewal -- the one place credits actually get granted
            # for a subscription, idempotent per invoice id (see
            # _grant_subscription_credits), so a webhook retry never
            # double-grants a period's credits.
            invoice = event["data"]["object"]
            sub_id = _invoice_subscription_id(invoice)
            invoice_id = invoice.get("id") or ""
            uid = _uid_for_subscription(sub_id) if sub_id else None
            plan_key = ""
            recovered_sub = None
            if not uid and sub_id:
                # Stripe doesn't guarantee checkout.session.completed (which
                # is what normally stores stripe_subscription_id on the
                # profile) arrives before this invoice.paid for the very
                # first charge -- if the profile lookup above came up empty
                # because of that race, fall back to the uid we stamped
                # directly onto the Subscription's own metadata at creation
                # (see /api/billing/subscribe's subscription_data.metadata),
                # and self-heal the profile fields while we're at it so the
                # normal lookup path works for every event after this one.
                try:
                    stripe.api_key = STRIPE_SECRET_KEY
                    sub_obj = stripe.Subscription.retrieve(sub_id)
                    uid = (sub_obj.get("metadata") or {}).get("uid")
                    plan_key = (sub_obj.get("metadata") or {}).get("plan_key") or ""
                    if uid:
                        recovered_sub = sub_obj
                except Exception as e:
                    print("[stripe-webhook] subscription metadata fallback failed:", e)
            print("[stripe-webhook] invoice.paid sub=", sub_id, "uid=", uid, "plan_key=", plan_key)
            if uid:
                # Normal path (uid found via the profile lookup, not the
                # Stripe-metadata fallback above): plan_key is still "" here,
                # so read the tier we stamped on the profile at checkout --
                # this is what makes every RENEWAL grant the right tier's
                # credits, not just the first invoice. Falls back to the
                # legacy flat plan automatically if the column isn't there
                # yet or the profile has no plan_key (pre-existing
                # subscriber from before tiers existed).
                # A scheduled downgrade takes effect on the first RENEWAL
                # invoice after it was requested (Stripe already switched the
                # price for that invoice; the credits and the tier on the
                # profile switch here, at the same moment).
                pending_key = ""
                if invoice.get("billing_reason") == "subscription_cycle":
                    pending_key = (_read_subscription_profile(uid) or {}).get("subscription_pending_plan_key") or ""
                    if pending_key:
                        plan_key = pending_key
                if not plan_key:
                    plan_key = _get_profile_plan_key(uid)
                credits = _get_subscription_plan(plan_key)["credits"]
                try:
                    period_start, period_end = _invoice_billing_period(invoice)
                except ValueError:
                    return JSONResponse({"error": "The invoice billing period needs review before delivering credits."}, status_code=503)
                res = _grant_subscription_credits(uid, invoice_id, credits, period_start, period_end)
                pending = _subscription_grant_response(res)
                if pending is not None:
                    return pending
                if recovered_sub is not None:
                    if not _set_subscription_fields(uid, subscription_status="active", stripe_subscription_id=sub_id,
                                                    stripe_customer_id=recovered_sub.get("customer") or ""):
                        return JSONResponse({"error": "The subscription account update is pending. Please retry later."}, status_code=503)
                    if plan_key and not _set_subscription_plan_key(uid, plan_key):
                        return JSONResponse({"error": "The subscription plan update is pending. Please retry later."}, status_code=503)
                if pending_key:
                    if not _set_subscription_plan_key(uid, pending_key) or not _set_subscription_pending_plan(uid, None):
                        return JSONResponse({"error": "The subscription plan update is pending. Please retry later."}, status_code=503)
                print("[stripe-webhook] subscription credit grant confirmed")
            elif sub_id:
                return JSONResponse({"error": "This subscription account could not be checked. Credit delivery is pending."}, status_code=503)
        elif etype in ("customer.subscription.updated", "customer.subscription.created"):
            sub = event["data"]["object"]
            sub_id = sub.get("id") or ""
            uid = _uid_for_subscription(sub_id) if sub_id else None
            if not uid:
                # This event's payload IS the Subscription object, so the
                # metadata fallback (see invoice.paid above) needs no extra
                # API call here -- it's right there on `sub`.
                uid = (sub.get("metadata") or {}).get("uid")
            status = sub.get("status") or "active"
            period_end_ts = _subscription_period_end(sub)
            print("[stripe-webhook] subscription updated sub=", sub_id, "uid=", uid, "status=", status)
            if uid:
                # Also records "cancelled, ends on <date>" (cancel_at_period_end)
                # so the Account page can say so instead of "you're subscribed".
                _sync_subscription_to_profile(uid, sub)
        elif etype == "customer.subscription.deleted":
            sub = event["data"]["object"]
            sub_id = sub.get("id") or ""
            uid = _uid_for_subscription(sub_id) if sub_id else None
            print("[stripe-webhook] subscription canceled sub=", sub_id, "uid=", uid)
            if uid:
                _set_subscription_fields(uid, subscription_status="none")
                _set_subscription_cancel_flag(uid, False)
                _set_subscription_pending_plan(uid, None)
        return {"ok": True}
    except Exception as e:
        print("[stripe-webhook] UNEXPECTED ERROR:", str(e))
        import traceback
        traceback.print_exc()
        return JSONResponse({"error": "error"}, status_code=500)

# ---------- Auto-cleanup of old job files ----------
# Two retention tiers now, not one:
#  - Everything in UPLOAD_DIR (the original upload, Demucs stems, etc.) and
#    every intermediate file in OUTPUT_DIR (per-line TTS clips, mix drafts,
#    lipsync working files...) is still purged after CLEANUP_RETENTION_HOURS,
#    same as always.
#  - The finished result of a job -- the files a user would actually want to
#    come back and download later, matched by the job-scoped filenames below
#    -- is kept for CLEANUP_FINAL_OUTPUT_DAYS instead, so it survives long
#    enough to show up on the Account page (see /api/my_jobs).
#  - CLEANUP_FINAL_OUTPUT_DAYS only applies to a job owned by a user whose
#    profiles.subscription_status is 'active' (see the monthly-subscription
#    billing further down). Everyone else's finished output gets only
#    PAYONCE_OUTPUT_HOURS -- Ali's call (2026-09-26): pay-once credit-pack
#    buyers shouldn't cost us a full 30 days of Cloudflare storage for a
#    video they made once and left. See _final_output_cutoff().
# Update privacy.html and terms.html if any of these numbers change -- all
# three make a stated retention-time commitment to users.
CLEANUP_RETENTION_HOURS = 6
CLEANUP_FINAL_OUTPUT_DAYS = 30
PAYONCE_OUTPUT_HOURS = 48
CLEANUP_INTERVAL_MIN = 15
# How long with no new transcription job before the cleanup loop drops the
# OS's cached copy of the Whisper/pyannote model weight files (see
# whisper_service.flush_model_file_cache). This is the actual multi-GB
# memory plateau fix -- per-job file cleanup above only ever covered the
# much smaller uploaded/intermediate audio files, not the model files
# themselves. Long enough that normal back-to-back usage during an active
# session never pays the cold-reload cost; short enough that a genuinely
# idle server (nobody using the site) isn't billed for gigabytes of RAM it
# isn't using. Raise this if jobs sometimes arrive minutes apart and a slow
# first-job-after-a-gap turns out to matter more than the memory cost.
MODEL_CACHE_IDLE_MINUTES = 20
# How many days before the 30-day auto-delete to email the owner a
# heads-up. Requires the `expiry_notices` table (see the SQL note above
# _check_expiring_outputs below) and RESEND_API_KEY to actually be set --
# both fail silently (no email sent, nothing crashes) if missing.
CLEANUP_WARNING_DAYS = 3
# Only re-scan for jobs entering the warning window this often -- a 3-day
# warning doesn't need 15-minute precision, and this keeps the extra
# Supabase/Resend calls rare.
EXPIRY_CHECK_INTERVAL_HOURS = 6

# Suffixes that mark a file in OUTPUT_DIR as a job's *finished* output rather
# than an intermediate working file. Keep this in sync with the filenames
# written in main.py (merge_video), eleven_service.py, tts_service.py and
# lipsync_service.py. Also what r2_backup.py treats as "back this up".
_FINAL_OUTPUT_SUFFIXES = ("_final_dubbed.mp3", "_final_dubbed_video.mp4", "_final_lipsync.mp4",
                          "_final_voices.m4a", "_final_effects.m4a", "_final_corrections.m4a")      # the last two: the optional separate tracks of a long dub


def _is_final_output(path):
    return path.parent == OUTPUT_DIR and path.name.endswith(_FINAL_OUTPUT_SUFFIXES)


# ---------- "Your file expires soon" email ----------
# Needs one new Supabase table (run once in the SQL editor):
#   CREATE TABLE IF NOT EXISTS expiry_notices (
#     job_id text PRIMARY KEY,
#     uid uuid,
#     notified_at timestamptz DEFAULT now()
#   );
# From 30 October 2026 Supabase no longer gives a new table API access by itself: this grant is part of creating it
# (without it the server gets "permission denied"). Only service_role, because only this server reads and writes it.
#   GRANT SELECT, INSERT, UPDATE, DELETE ON public.expiry_notices TO service_role;
# This is what makes the "only email once per job" de-dup survive a
# Railway restart -- an in-memory set would re-send every warning after
# every redeploy.

def _job_id_from_output_path(path):
    for suffix in _FINAL_OUTPUT_SUFFIXES:
        if path.name.endswith(suffix):
            return path.name[: -len(suffix)]
    return None


def _uid_for_job(job_id):
    """Same source of truth as account ownership (_job_belongs_to_uid) --
    credit_spends already records uid+job_id for every generate/merge."""
    if not job_id or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    import urllib.parse as _up
    url = f"{SUPABASE_URL}/rest/v1/credit_spends?job_id=eq.{_up.quote(job_id)}&select=uid&limit=1"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return rows[0].get("uid") if rows else None
    except Exception:
        return None


def _subscription_active(uid):
    """True only if this user currently has an active monthly subscription
    (see the Stripe subscription billing section below) -- controls which
    retention window their finished outputs get (CLEANUP_FINAL_OUTPUT_DAYS
    vs PAYONCE_OUTPUT_HOURS). Fails closed (False) on any error/missing
    config, same reasoning as _already_notified: better to under-retain a
    file than silently treat everyone as a paying subscriber."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=subscription_status"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return bool(rows) and rows[0].get("subscription_status") == "active"
    except Exception:
        return False


def _final_output_cutoff(path, now, sub_cache):
    """The mtime cutoff below which a *finished* output file (see
    _is_final_output) gets deleted: CLEANUP_FINAL_OUTPUT_DAYS ago for a job
    owned by an active subscriber, PAYONCE_OUTPUT_HOURS ago for everyone
    else (no owner found at all -- e.g. a guest/free job -- is treated as
    pay-once too, the cheaper/shorter side, not the free 30-day tier).
    sub_cache is a plain dict the caller reuses across one cleanup sweep so
    the same uid's subscription status is only looked up once even if they
    have several finished files sitting in OUTPUT_DIR."""
    payonce_cutoff = now - PAYONCE_OUTPUT_HOURS * 3600
    job_id = _job_id_from_output_path(path)
    if not job_id:
        return payonce_cutoff
    uid = _uid_for_job(job_id)
    if not uid:
        return payonce_cutoff
    if uid not in sub_cache:
        sub_cache[uid] = _subscription_active(uid)
    return (now - CLEANUP_FINAL_OUTPUT_DAYS * 86400) if sub_cache[uid] else payonce_cutoff


# ---------- watermark for the free tier ----------
# Somebody who has only used the free starting credits (no subscription, no credit pack and no subscription invoice
# ever) gets the semi-transparent Lisan AI logo on the videos they make -- see watermark.py. A video is marked once,
# when it is made (merge, lip-sync, long dub). Audio files and sound are never marked. Anything that is not clearly "free" (the lookup failed, a payment exists,
# a test account listed in WATERMARK_EXEMPT_UIDS) is never marked. Switch off for everybody: WATERMARK_FREE=0.
_wm_cache = {}                 # uid -> (is_free, valid_until)
_WM_FREE_TTL = 300             # seconds a "free" answer is kept (so a first purchase shows up quickly)
_WM_PAID_TTL = 3600


def _wm_rows(path):
    """Rows of a Supabase read, or None when the read failed (so "no rows" and "could not look" are never mixed up)."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(f"{SUPABASE_URL}/rest/v1/{path}", headers=hdrs)
        with _ur.urlopen(req, timeout=8) as r:
            rows = json.load(r)
        return rows if isinstance(rows, list) else None
    except Exception as ex:
        print(f"[watermark] could not read {path.split('?')[0]}: {ex}")
        return None


def _is_free_user(uid):
    """True only when it is certain that this account has never paid. False when unsure."""
    uid = str(uid or "").strip()
    if not _re_sec.fullmatch(r"[0-9A-Fa-f-]{8,64}", uid):
        return False
    now = _time.time()
    hit = _wm_cache.get(uid)
    if hit and hit[1] > now:
        return hit[0]
    prof = _wm_rows(f"profiles?id=eq.{uid}&select=subscription_status")
    if prof is None:
        return False
    free = True
    if prof and prof[0].get("subscription_status") == "active":
        free = False
    if free:
        for tbl in ("credit_orders", "subscription_invoices"):
            rows = _wm_rows(f"{tbl}?uid=eq.{uid}&select=*&limit=1")
            if rows is None:
                return False            # could not look: not cached, not marked
            if rows:
                free = False
                break
    _wm_cache[uid] = (free, now + (_WM_FREE_TTL if free else _WM_PAID_TTL))
    return free


def _wm_needed(uid):
    """Do this user's files carry the watermark?"""
    try:
        if not watermark.ENABLED or not uid or watermark.exempt(uid):
            return False
        return _is_free_user(uid)
    except Exception as ex:
        print(f"[watermark] check failed: {ex}")
        return False


def _uid_for_subscription(stripe_subscription_id):
    """Maps a Stripe subscription id back to our uid, via the
    stripe_subscription_id we store on profiles when the subscription is
    created (see /api/billing/subscribe's webhook handling below). Used by
    the invoice.paid / customer.subscription.* webhook events, which only
    ever give us Stripe's own ids, never our uid directly."""
    if not stripe_subscription_id or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    import urllib.parse as _up
    url = (f"{SUPABASE_URL}/rest/v1/profiles?stripe_subscription_id=eq."
           f"{_up.quote(stripe_subscription_id)}&select=id&limit=1")
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return rows[0].get("id") if rows else None
    except Exception:
        return None


def _set_subscription_fields(uid, **fields):
    """PATCHes any subset of profiles.subscription_status /
    stripe_subscription_id / stripe_customer_id /
    subscription_current_period_end for this uid. Same PATCH-profiles
    pattern as set_credits() above."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY or not fields:
        return False
    import urllib.request as _ur
    body = json.dumps(fields).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="PATCH")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _set_subscription_fields error: {ex}")
        return False


def _set_subscription_plan_key(uid, plan_key):
    """Best-effort PATCH of just profiles.subscription_plan_key -- kept
    deliberately SEPARATE from _set_subscription_fields() above, not merged
    into one call, because PostgREST rejects an entire PATCH if any key in
    its JSON body doesn't match a real column. Bundling this new field into
    the main call would mean a subscriber's subscription_status /
    stripe_subscription_id / stripe_customer_id silently fail to save too,
    on every checkout, until the `ALTER TABLE profiles ADD COLUMN
    subscription_plan_key text;` migration has actually been run -- keeping
    it isolated means the core activation always succeeds regardless of
    migration timing; only the tier tagging (and therefore which credit
    amount later renewals grant -- see _get_profile_plan_key) waits on it."""
    if not uid or not plan_key or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    body = json.dumps({"subscription_plan_key": plan_key}).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="PATCH")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _set_subscription_plan_key error (has the profiles.subscription_plan_key migration been run yet?): {ex}")
        return False


def _set_subscription_cancel_flag(uid, flag):
    """Best-effort PATCH of just profiles.subscription_cancel_at_period_end
    ("cancelled, but still active until the paid period ends"). Its own
    call, same reasoning as _set_subscription_plan_key: PostgREST rejects a
    whole PATCH if one key isn't a real column, so this new column must
    never be bundled into the core status update. Needs:
      alter table profiles add column if not exists
        subscription_cancel_at_period_end boolean not null default false;"""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    body = json.dumps({"subscription_cancel_at_period_end": bool(flag)}).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="PATCH")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _set_subscription_cancel_flag error (has the profiles.subscription_cancel_at_period_end migration been run yet?): {_http_err_detail(ex)}")
        return False


def _set_subscription_pending_plan(uid, plan_key):
    """Best-effort PATCH of profiles.subscription_pending_plan_key -- the
    tier a subscriber has scheduled to switch DOWN to at their next renewal
    (None clears it). Separate call for the same reason as the cancel flag
    above. Needs:
      alter table profiles add column if not exists subscription_pending_plan_key text;"""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    body = json.dumps({"subscription_pending_plan_key": plan_key or None}).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="PATCH")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _set_subscription_pending_plan error (has the profiles.subscription_pending_plan_key migration been run yet?): {_http_err_detail(ex)}")
        return False


def _sync_subscription_to_profile(uid, sub):
    """Copies a Stripe Subscription object's status, period end and
    "cancelled at period end" flag onto the user's profile. Used by the
    customer.subscription.* webhooks and by the Account page's refresh, so
    both always agree. Returns what it stored."""
    status = sub.get("status") or "active"
    if status in ("canceled", "incomplete_expired"):
        status = "none"
    period_end_ts = _subscription_period_end(sub)
    fields = {"subscription_status": status}
    if period_end_ts:
        fields["subscription_current_period_end"] = _time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", _time.gmtime(period_end_ts))
    _set_subscription_fields(uid, **fields)
    cancel = status != "none" and (bool(sub.get("cancel_at_period_end")) or bool(sub.get("cancel_at")))
    _set_subscription_cancel_flag(uid, cancel)
    return {"status": status, "cancel_at_period_end": cancel, "period_end": period_end_ts}


def _read_subscription_profile(uid):
    """Service-key read of this user's subscription columns for /api/user/info.
    Tries the full column list and falls back to fewer columns if a newer
    column hasn't been migrated yet (PostgREST answers 400 for an unknown
    column), so the core status is always readable."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return {}
    import urllib.request as _ur
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    for cols in (
        "subscription_status,subscription_plan_key,subscription_current_period_end,subscription_cancel_at_period_end,subscription_pending_plan_key",
        "subscription_status,subscription_plan_key,subscription_current_period_end,subscription_cancel_at_period_end",
        "subscription_status,subscription_plan_key,subscription_current_period_end",
        "subscription_status",
    ):
        try:
            req = _ur.Request(f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select={cols}", headers=hdrs)
            with _ur.urlopen(req, timeout=10) as r:
                rows = json.load(r)
            return rows[0] if rows else {}
        except Exception as ex:
            print(f"[subscription] profile read ({cols}) failed: {_http_err_detail(ex)}")
    return {}


def _get_profile_plan_key(uid):
    """Reads profiles.subscription_plan_key for one user -- lets invoice.paid
    grant the correct tier's credits on every RENEWAL, not just the first
    checkout (where the plan_key is already in hand from Stripe metadata).
    Returns "" on any failure, including the column not existing yet, which
    makes _get_subscription_plan("") fall back to the single legacy plan --
    i.e. exactly today's behavior -- so this is safe to call before the
    migration has been run."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return ""
    import urllib.request as _ur
    try:
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=subscription_plan_key",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return (rows[0].get("subscription_plan_key") or "") if rows else ""
    except Exception:
        return ""


# ---- Per-tier monthly clone allowance (profiles.subscription_clones_used) ----
# Needs the `profiles.subscription_clones_used` migration (SQL given to Ali
# alongside subscription_plan_key). Separate counter from voice_slots -- see
# _get_subscription_plan's docstring for why. Reset once per billing period
# by _grant_subscription_credits, incremented after each successful clone by
# /api/clone and /api/upload_custom_voice, and checked by
# _authorize_new_clones below.

def _get_profile_clones_used(uid):
    """Reads profiles.subscription_clones_used -- how many NEW voice clones
    this user has created so far in their CURRENT billing period. Returns
    None -- NOT 0 -- on any failure, including the column not existing yet
    (migration not run), so _authorize_new_clones can fail closed on
    'couldn't verify' rather than silently treating an unreachable column as
    a fresh, empty allowance."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    try:
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=subscription_clones_used",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        if not rows:
            return None
        val = rows[0].get("subscription_clones_used")
        return int(val) if val is not None else 0
    except Exception as ex:
        print(f"[voice-library] _get_profile_clones_used error (has the profiles.subscription_clones_used migration been run?): {ex}")
        return None


def _increment_clone_usage(uid, n):
    """Best-effort: adds n to profiles.subscription_clones_used right after
    n new voices actually finish cloning successfully. Read-then-write, not
    an atomic RPC like credits -- fine here since this is a soft monthly cap
    (not a payment-critical balance) and a single user's own clone requests
    are effectively serialized in practice; worst case under a rare race is
    undercounting by one clone, never an overspend of real money. Isolated
    from every other profile write, same reasoning as
    _set_subscription_plan_key: a missing column here must never break the
    clone itself (which already succeeded on ElevenLabs' side by the time
    this runs), only the monthly-cap bookkeeping."""
    if not uid or not n or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    try:
        current = _get_profile_clones_used(uid) or 0
        body = json.dumps({"subscription_clones_used": current + int(n)}).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="PATCH",
        )
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[voice-library] _increment_clone_usage error (has the profiles.subscription_clones_used migration been run?): {ex}")
        return False


def _reset_subscription_clone_usage(uid):
    """Best-effort PATCH resetting profiles.subscription_clones_used back to
    0 -- called from _grant_subscription_credits exactly once per NEW
    billing period (never on an idempotent 'already-fulfilled' replay), so
    each period's cloning allowance starts fresh, same billing-period
    boundary that grants that period's credits. Isolated call, same
    reasoning as _set_subscription_plan_key: if the column doesn't exist yet
    this must never break credit granting itself."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    try:
        body = json.dumps({"subscription_clones_used": 0}).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="PATCH",
        )
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _reset_subscription_clone_usage error (has the profiles.subscription_clones_used migration been run?): {ex}")
        return False


# ---- Voice library (user_voices) -- persisted, named cloned voices ----
# Needs the `user_voices` table (SQL given to Ali alongside
# profiles.subscription_plan_key / pricing_config.subscription_plans).
# See _authorize_new_clones' docstring for the overall gating design.

def _count_user_voices(uid):
    """Row count of uid's saved voices. Returns None -- NOT 0 -- on any
    failure, including user_voices not existing yet (migration not run),
    so callers can tell "confirmed zero saved voices" apart from "couldn't
    check" and fail closed on the latter rather than silently treating an
    unreachable table as an empty one."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    try:
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/user_voices?uid=eq.{uid}&select=id",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return len(rows)
    except Exception as ex:
        print(f"[voice-library] _count_user_voices error (has the user_voices migration been run?): {ex}")
        return None


def _save_user_voice(uid, elevenlabs_voice_id, name, description="", source_job_id=""):
    """Inserts one row into user_voices -- called right after a clone/
    upload actually succeeds on ElevenLabs' side. Best-effort: if this
    INSERT fails, the voice still exists and the user still got it for
    this session, so the clone itself must not be reported as failed --
    but it's logged loudly since a failure here means that voice is an
    orphan: not counted against the slot cap, not protected from
    cleanup_cloned_voices' sweep, and not reusable later. Rare in practice
    (same Supabase call pattern used everywhere else in this file)."""
    if not uid or not elevenlabs_voice_id or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    body = json.dumps({
        "uid": uid,
        "elevenlabs_voice_id": elevenlabs_voice_id,
        "name": (name or "Untitled voice")[:200],
        "description": (description or "")[:2000],
        "source_job_id": source_job_id or None,
    }).encode("utf-8")
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY,
        **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    try:
        req = _ur.Request(f"{SUPABASE_URL}/rest/v1/user_voices", data=body, headers=hdrs, method="POST")
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 201, 204)
    except Exception as ex:
        print(f"[voice-library] _save_user_voice FAILED for uid={uid} voice={elevenlabs_voice_id} -- orphaned (not slot-counted, not cleanup-protected): {ex}")
        return False


def _voice_engines_for_ids(voice_ids: list) -> dict:
    """Looks up which engine (elevenlabs/inworld) created each of these
    saved voice_ids, via user_voices.voice_engine. Missing rows, a NULL
    voice_engine column, or the column not existing at all (migration not
    run yet) all fail soft to an empty dict here -- every caller treats a
    missing entry as "elevenlabs" (the only engine that existed before this
    feature), so a pre-existing saved voice keeps working exactly as
    before no matter what state the migration is in."""
    result = {}
    ids = [v for v in set(voice_ids or []) if v]
    # Inworld's own stock voices (the Step 4 library when the admin switch is on Inworld) are not in user_voices:
    # they belong to Inworld by what they are, whatever the switch says today.
    for vid in list(ids):
        if inworld_service.is_library_voice(vid, INWORLD_API_KEY):
            result[vid] = "inworld"
            ids.remove(vid)
    if not ids or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return result
    import urllib.request as _ur
    try:
        ids_csv = ",".join(ids)
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/user_voices?elevenlabs_voice_id=in.({ids_csv})&select=elevenlabs_voice_id,voice_engine",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        for row in rows:
            result[row.get("elevenlabs_voice_id")] = row.get("voice_engine") or "elevenlabs"
    except Exception as ex:
        print(f"[voice-engine] _voice_engines_for_ids lookup failed (has the user_voices.voice_engine migration been run?): {ex}")
    return result


def _tag_voice_engine(elevenlabs_voice_id: str, engine: str):
    """Isolated PATCH -- separate call so a missing user_voices.voice_engine
    column (migration not run yet) can never block the INSERT in
    _save_user_voice that actually saves the voice itself. Best-effort;
    failing here just means this one voice falls back to the safe
    "elevenlabs" default at lookup time (_voice_engines_for_ids above)
    until the migration is run and it's re-tagged. Only called for
    engine == "inworld" -- "elevenlabs" is already the fallback default, so
    tagging it explicitly would just be an extra write for no behavior
    change."""
    if not elevenlabs_voice_id or engine not in ("elevenlabs", "inworld") or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return
    import urllib.request as _ur
    try:
        body = json.dumps({"voice_engine": engine}).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/user_voices?elevenlabs_voice_id=eq.{elevenlabs_voice_id}",
            data=body,
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY),
                     "Content-Type": "application/json", "Prefer": "return=minimal"},
            method="PATCH",
        )
        with _ur.urlopen(req, timeout=10) as r:
            r.read()
    except Exception as ex:
        print(f"[voice-engine] _tag_voice_engine failed for {elevenlabs_voice_id} (has the user_voices.voice_engine migration been run?): {ex}")


def _active_voice_engine() -> str:
    """Which engine NEW clones use right now, per the admin panel's
    Settings tab "Voice Engine" switch -- defaults to "elevenlabs"
    (unchanged behavior) until Ali switches it. Never affects
    ALREADY-cloned voices; see _voice_engines_for_ids for how those keep
    using whichever engine actually created them regardless of this
    setting."""
    engine = str(_get_pricing_config().get("voiceEngine") or "elevenlabs").strip().lower()
    return engine if engine in ("elevenlabs", "inworld") else "elevenlabs"


def _all_saved_voice_ids():
    """Every ElevenLabs voice_id saved in ANY user's library right now --
    used to protect saved voices from cleanup_cloned_voices()'s
    account-wide sweep (see /api/cleanup_voices), since the ElevenLabs
    account itself is shared across every user of this app, not scoped per
    user. Raises on failure rather than returning [] -- the caller must
    treat "couldn't verify" as "assume everything needs protecting" (fail
    closed), never as "nothing needs protecting", since the latter would
    let a transient Supabase hiccup permanently delete a paying user's
    saved voice."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise RuntimeError("Supabase not configured")
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/user_voices?select=elevenlabs_voice_id",
        headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
    with urllib.request.urlopen(req, timeout=10) as r:
        rows = json.load(r)
    return [row.get("elevenlabs_voice_id") for row in rows if row.get("elevenlabs_voice_id")]


def _authorize_new_clones(uid, num_new, engine="elevenlabs"):
    """Central gate for creating NEW cloned voices -- shared by /api/clone
    (can create several at once, one per speaker) and
    /api/upload_custom_voice (always exactly one). Voice cloning is
    subscription-only (Ali's 2026-09-27 decision: the account's own
    cloning quota is a shared, limited resource that can no longer be
    offered unmetered to every free/pay-once user).

    Returns (True, plan_dict) if the request may proceed, or
    (False, error_message) if it must be rejected -- callers return
    error_message as a 402 JSON error WITHOUT spending any ElevenLabs
    quota or credits.

    Fails CLOSED on every uncertainty (no active subscription, can't count
    existing saved voices, can't reach the real ElevenLabs quota) -- the
    entire point of this gate is to stop over-promising a shared resource,
    so an unknown state must block a clone, never silently allow it.

    `engine` -- which engine will actually create this clone (from the
    caller's own _active_voice_engine() call, resolved BEFORE calling this
    gate). Only used to decide whether the ElevenLabs account-wide quota
    check below applies at all: it's ElevenLabs' own shared quota, so it
    has nothing to do with a clone that's actually going to be created via
    Inworld. Before this parameter existed the check ran unconditionally,
    so once ElevenLabs' shared quota was exhausted it also blocked
    Inworld cloning even though Inworld hadn't used any of that quota --
    caught 2026-09-27 while Ali was testing Inworld cloning right after
    ElevenLabs' shared limit was hit."""
    if not uid:
        return False, "Please log in to clone or upload a voice."
    if not _subscription_active(uid):
        return False, "Voice cloning is a subscription feature now. Subscribe to unlock your own saved voice slots."
    plan = _get_subscription_plan(_get_profile_plan_key(uid))
    slots = int(plan.get("voice_slots") or 0)
    used = _count_user_voices(uid)
    if used is None:
        return False, "Couldn't verify your saved-voice count right now -- please try again shortly."
    if used + num_new > slots:
        remaining = max(0, slots - used)
        return False, (
            f"You have {used} of {slots} saved voice slot{'s' if slots != 1 else ''} used ({remaining} free). "
            f"Delete a saved voice to free a slot, or upgrade your plan, before cloning {num_new} more."
        )
    # Per-tier monthly clone allowance -- separate from the slot cap above.
    # None means the tier has no separate cap set in admin (see
    # _get_subscription_plan's docstring); only enforced once Ali actually
    # sets a number for a tier, so this is inert until then.
    clone_limit = plan.get("clones_per_month")
    if clone_limit is not None:
        clones_used = _get_profile_clones_used(uid)
        if clones_used is None:
            return False, "Couldn't verify your monthly cloning usage right now -- please try again shortly."
        if clones_used + num_new > clone_limit:
            remaining = max(0, clone_limit - clones_used)
            return False, (
                f"You've used {clones_used} of {clone_limit} voice clone{'s' if clone_limit != 1 else ''} allowed this billing period "
                f"({remaining} left). This resets on your next billing date, or upgrade your plan for more."
            )
    # Real ElevenLabs account-wide quota, shared across ALL users -- can
    # still block this even when the user's own slot cap has room. This
    # reads the cached poll (service_usage_monitor), refreshed every ~20
    # minutes, not a live call -- see that module's docstring; good enough
    # for "are we basically out", not meant to be exact to the unit.
    # Only applies when ElevenLabs is actually the engine about to create
    # this clone -- Inworld cloning never touches ElevenLabs' quota at
    # all, so this must not block it (see this function's docstring).
    if engine == "elevenlabs":
        eleven = service_usage_monitor.get_eleven_cached()
        if eleven.get("ok"):
            used_ops = eleven.get("clone_ops_used")
            limit_ops = eleven.get("clone_ops_limit")
            if used_ops is not None and limit_ops:
                if (limit_ops - used_ops) < num_new:
                    return False, "Voice cloning is temporarily unavailable due to high demand. Please try again later, or choose a studio voice for this speaker in Step 4."
    return True, plan


def _grant_subscription_credits(uid, invoice_id, credits, period_start=None, period_end=None):
    """Only a confirmed new subscription receipt can replace the allowance.

    Missing SQL/periods, old receipts and identity conflicts never use the
    former read/PATCH/permanent-credit fallback. SQL owns grant/history/reset.
    """
    from credit_actions import ActionProblem, subscription_grant
    try:
        return subscription_grant(_sb_rpc, uid, invoice_id, credits, period_start, period_end)
    except (ActionProblem, ValueError, TypeError):
        return None


def _set_subscription_credits(uid, amount):
    """Best-effort PATCH setting profiles.subscription_credits to EXACTLY
    `amount` -- called once per NEW billing period from
    _grant_subscription_credits, right after that same idempotency check.
    This OVERWRITES (never adds to) whatever was left from the previous
    cycle -- Ali's 2026-09-27 "use it or lose it" decision for subscription
    credits specifically. One-time pack purchases and admin grants are a
    separate, permanent bucket (`credits`, via add_credits/set_credits)
    and are never touched by this. Isolated call: if the column doesn't
    exist yet (migration not run), this fails and returns False -- the
    caller then falls back to the old add-to-permanent-credits behavior,
    so a failure here must never raise or silently drop a cycle's grant."""
    from credit_billing import number
    try:
        amount = number(amount, "Credit balance", zero=True, integer=True)
    except ValueError:
        return False
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    try:
        body = json.dumps({"subscription_credits": amount}).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="PATCH",
        )
        with _ur.urlopen(req, timeout=10) as r:
            return r.status in (200, 204)
    except Exception as ex:
        print(f"[subscription] _set_subscription_credits error (has the profiles.subscription_credits migration been run?): {ex}")
        return False


def _email_for_uid(uid):
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=email"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r)
        return (rows[0].get("email") or "").strip() or None if rows else None
    except Exception:
        return None


def _already_notified(job_id):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return True  # can't check -- fail toward not spamming, not over-sending
    import urllib.request as _ur
    import urllib.parse as _up
    url = f"{SUPABASE_URL}/rest/v1/expiry_notices?job_id=eq.{_up.quote(job_id)}&select=job_id&limit=1"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            return bool(json.load(r))
    except Exception:
        return True


def _mark_notified(job_id, uid):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return
    import urllib.request as _ur
    body = json.dumps({"job_id": job_id, "uid": uid}).encode("utf-8")
    req = _ur.Request(
        f"{SUPABASE_URL}/rest/v1/expiry_notices",
        data=body,
        headers={
            "apikey": SUPABASE_SERVICE_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=minimal,resolution=merge-duplicates",
        },
        method="POST")
    try:
        _ur.urlopen(req, timeout=10)
    except Exception as ex:
        print(f"[expiry-notice] could not record notice for {job_id}: {ex}")


# ---------- Voice-cloning consent audit trail ----------
# Needs one new Supabase table (run once in the SQL editor):
#   CREATE TABLE IF NOT EXISTS consent_records (
#     id bigserial PRIMARY KEY,
#     job_id text,
#     uid uuid,
#     ip text,
#     consent_text text,
#     created_at timestamptz DEFAULT now()
#   );
# From 30 October 2026 Supabase no longer gives a new table API access by itself: this grant is part of creating it
# (without it the server gets "permission denied"). Only service_role, because only this server reads and writes it.
#   GRANT SELECT, INSERT, UPDATE, DELETE ON public.consent_records TO service_role;
#   GRANT USAGE, SELECT ON SEQUENCE public.consent_records_id_seq TO service_role;   -- the id counter (bigserial) needs its own grant
# Enforcement itself already happened by the time this runs (/api/transcribe
# rejects the upload outright if voice_consent wasn't sent) -- this is only
# the paper trail of who certified what, for if it's ever needed later. Runs
# in a background thread so a slow/down Supabase never delays the user's
# upload, and silently does nothing if Supabase isn't configured.
_VOICE_CONSENT_TEXT = (
    "I hereby certify that I have all necessary rights or consents to "
    "upload and translate this audio/video, which could result in the "
    "cloning of the associated voices."
)


def _record_voice_consent(job_id, uid, request):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return
    client_ip = request.client.host if request and request.client else None

    def _run():
        import urllib.request as _ur
        body = json.dumps({
            "job_id": job_id,
            "uid": uid,
            "ip": client_ip,
            "consent_text": _VOICE_CONSENT_TEXT,
        }).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/consent_records",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="POST")
        try:
            _ur.urlopen(req, timeout=10)
        except Exception as ex:
            print(f"[voice-consent] could not record consent for {job_id}: {ex}")

    threading.Thread(target=_run, daemon=True).start()


def _resend_quota_header(response):
    """Best-effort read of Resend's x-resend-monthly-quota response header
    (a running count of emails sent this month) -- the only usage signal
    Resend exposes at all; see service_usage_monitor.py's module docstring
    for why there's no endpoint to actually poll for remaining quota."""
    try:
        val = response.headers.get("x-resend-monthly-quota")
        return int(val) if val is not None else None
    except Exception:
        return None


def _send_expiry_email(to_email, days_left):
    """Same Resend HTTP API call as /api/contact -- same 'from' domain,
    same Cloudflare-safe User-Agent. Silently does nothing if RESEND_API_KEY
    isn't set (matches /api/contact's own fallback behavior)."""
    if not RESEND_API_KEY or not to_email:
        return False
    plural = "s" if days_left != 1 else ""
    subject = f"Your Lisan AI file will be deleted in {days_left} day{plural}"
    body_text = (
        "Hi,\n\n"
        f"Your dubbed audio/video on Lisan AI is scheduled to be automatically "
        f"deleted in about {days_left} day{plural}, as part of our 30-day storage policy.\n\n"
        "If you'd like to keep it, download it now from your account page:\n"
        "https://lisanai.org/account\n\n"
        "After that, this file cannot be recovered.\n\n"
        "-- Lisan AI"
    )
    payload = json.dumps({
        "from": "Lisan AI <noreply@lisanai.org>",
        "to": [to_email],
        "subject": subject,
        "text": body_text,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "LisanAI-Backend/1.0 (+https://lisanai.org)",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            try:
                service_usage_monitor.record_resend_usage(_resend_quota_header(r))
            except Exception:
                pass
            return r.status in (200, 201)
    except Exception as ex:
        print(f"[expiry-notice] Resend send failed: {ex}")
        return False


def _check_expiring_outputs():
    """Emails a job's owner once when their finished output enters the
    CLEANUP_WARNING_DAYS window before CLEANUP_FINAL_OUTPUT_DAYS auto-delete.
    De-duped via the expiry_notices table (see the SQL note above), so this
    is safe to call repeatedly -- a job already recorded there is skipped.

    Only applies to active subscribers (the 30-day retention tier) -- a
    pay-once job is only ever kept PAYONCE_OUTPUT_HOURS (see
    _final_output_cutoff), far shorter than this 3-day-out warning window
    could ever fire meaningfully, and this email's copy explicitly says
    "30-day storage policy", which would be wrong for that user. No
    equivalent warning is sent for the short pay-once window in this first
    pass -- flagged to Ali as a known gap, not an oversight."""
    try:
        now = _time.time()
        warn_after_days = CLEANUP_FINAL_OUTPUT_DAYS - CLEANUP_WARNING_DAYS
        for p in OUTPUT_DIR.glob("*"):
            if not p.is_file() or not _is_final_output(p):
                continue
            age_days = (now - p.stat().st_mtime) / 86400
            if age_days < warn_after_days:
                continue
            job_id = _job_id_from_output_path(p)
            if not job_id or _already_notified(job_id):
                continue
            uid = _uid_for_job(job_id)
            if not uid or not _subscription_active(uid):
                continue
            email = _email_for_uid(uid)
            if not email:
                continue
            days_left = max(1, round(CLEANUP_FINAL_OUTPUT_DAYS - age_days))
            if _send_expiry_email(email, days_left):
                _mark_notified(job_id, uid)
    except Exception as e:
        print("[expiry-notice] error:", e)


_last_expiry_check = 0.0

# When the server has been quiet this long, hand freed memory back to the system once (garbage collection plus
# malloc_trim) and log how much real program memory that released. One trim per quiet period.
IDLE_TRIM_MINUTES = 5
_idle_trim_for = [None]


def _idle_memory_trim():
    """True when a trim ran. Skipped while any transcription or long-dub worker is running, and after the first trim
    of a quiet period. The log line (before -> after) shows whether the memory held after a job was really free."""
    last = app_state.last_job_activity
    if _idle_trim_for[0] == last or (_time.time() - last) / 60 < IDLE_TRIM_MINUTES:
        return False
    try:
        if whisper_service._transcribe_queue.running() > 0 or longdub_service._RUNNING:
            return False
    except Exception:
        return False
    _idle_trim_for[0] = last
    import gc
    before = resource_meter.read_mem()[1]
    gc.collect()
    whisper_service._trim_memory()
    after = resource_meter.read_mem()[1]
    if before is not None and after is not None:
        print(f"[memory] idle trim: real program memory {before * 1024:.0f} MB -> {after * 1024:.0f} MB")
    else:
        print("[memory] idle trim done (memory figures unavailable)")
    return True


_last_r2_purge = [0.0]       # when the old-backup-copy sweep last ran (see _cleanup_worker)


def _cleanup_worker():
    global _last_expiry_check
    # First database backup about 2 minutes after start-up (then once a day, checked every sweep).
    _time.sleep(120)
    try:
        r2_backup.backup_db_tables(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    except Exception as e:
        print("[db-backup] first run error:", e)
    try:
        import voice_numbers
        r2_backup.backup_register_files([voice_numbers.FILE, feedback.FILE] + list(UPLOAD_DIR.glob("*_source_language.json")))
    except Exception as e:
        print("[register-backup] first run error:", e)
    while True:
        keep_awake.sleep(CLEANUP_INTERVAL_MIN * 60)      # backups and clean-up go online: they wait while the site is quiet
        try:
            r2_backup.backup_final_outputs(OUTPUT_DIR, _is_final_output)
        except Exception as e:
            print("[r2-backup] sweep error:", e)
        try:
            r2_backup.backup_db_tables(SUPABASE_URL, SUPABASE_SERVICE_KEY)
        except Exception as e:
            print("[db-backup] sweep error:", e)
        try:
            import voice_numbers
            r2_backup.backup_register_files([voice_numbers.FILE, feedback.FILE] + list(UPLOAD_DIR.glob("*_source_language.json")))
        except Exception as e:
            print("[register-backup] sweep error:", e)
        try:
            now = _time.time()
            short_cutoff = now - CLEANUP_RETENTION_HOURS * 3600
            # One Supabase lookup per distinct uid per sweep, not per file --
            # see _final_output_cutoff().
            sub_cache = {}
            removed = 0
            for d in (UPLOAD_DIR, OUTPUT_DIR):
                for p in d.glob("*"):
                    try:
                        if not p.is_file():
                            continue
                        # Durable lip-sync intents have no approved expiry yet.
                        if p.name.endswith("_lipsync_active.json"):
                            continue
                        if _is_final_output(p):
                            cutoff = _final_output_cutoff(p, now, sub_cache)
                        else:
                            cutoff = short_cutoff
                        if p.stat().st_mtime < cutoff:
                            p.unlink()
                            removed += 1
                            if _is_final_output(p):
                                # the off-site backup copy goes with the file, so R2 follows the same 30-day / 48-hour rule
                                r2_backup.delete_final_output(p.name)
                    except Exception:
                        pass
            try:
                from shortdub_operations import maintain_receipts
                maintain_receipts(OUTPUT_DIR, UPLOAD_DIR)
                from lipsync_operations import maintain_requests
                maintain_requests(OUTPUT_DIR)
                freed_dirs = disk_guard.remove_stale_dirs((UPLOAD_DIR, OUTPUT_DIR), short_cutoff)
                if freed_dirs:
                    print(f"[cleanup] removed old working folders, freed {freed_dirs / 1048576:.0f} MB")
            except Exception as _dg_ex:
                print("[cleanup] folder sweep error:", _dg_ex)
            for jid in list(_job_started.keys()):
                if _job_started[jid] < short_cutoff:
                    jobs_progress.pop(jid, None)
                    # /api/emotions, /api/generate, and /api/lipsync each track
                    # their own progress under a differently-prefixed key (not
                    # the plain job_id the line above already pops), so those
                    # were silently accumulating forever -- one dict entry per
                    # job ever run since the process last restarted, no matter
                    # how old. This is what was behind idle RAM slowly
                    # climbing over the process's lifetime even with nobody
                    # using the site (see mem_diag's "anon" figure). Same fix
                    # for USAGE/_job_charges/_abandoned_jobs below -- all three
                    # are keyed by job_id and had the identical never-purged
                    # bug.
                    jobs_progress.pop(f"emotions_{jid}", None)
                    jobs_progress.pop(f"generate_{jid}", None)
                    jobs_progress.pop(f"lipsync_{jid}", None)
                    app_state.USAGE.pop(jid, None)
                    _job_charges.pop(jid, None)
                    _abandoned_jobs.discard(jid)
                    _job_started.pop(jid, None)
            if removed:
                print(f"[cleanup] removed {removed} old file(s)")
        except Exception as e:
            print("[cleanup] error:", e)

        try:
            # safety net behind the per-file deletion above: any backup copy older than 31 days goes, checked every 6 hours
            if _time.time() - _last_r2_purge[0] >= 6 * 3600:
                _last_r2_purge[0] = _time.time()
                r2_backup.purge_old_final_outputs()
        except Exception as e:
            print("[r2-backup] old-copy sweep error:", e)

        try:
            _idle_memory_trim()
        except Exception as e:
            print("[cleanup] idle memory trim error:", e)

        try:
            idle_minutes = (_time.time() - app_state.last_job_activity) / 60
            if idle_minutes >= MODEL_CACHE_IDLE_MINUTES:
                whisper_service.flush_model_file_cache()
        except Exception as e:
            print("[cleanup] model-cache flush error:", e)

        if _time.time() - _last_expiry_check > EXPIRY_CHECK_INTERVAL_HOURS * 3600:
            _last_expiry_check = _time.time()
            _check_expiring_outputs()


threading.Thread(target=_cleanup_worker, daemon=True).start()
railway_monitor.start()
resource_meter.start()
service_usage_monitor.start()
disk_guard.start(_is_final_output)

# ==================== GEMINI HELPER ====================

def _gemini_text(prompt: str):
    last = ""
    for m in GEMINI_TEXT_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={GEMINI_API_KEY}"
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"}
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            resource_meter.add_api_usd(resource_meter.gemini_usd(data))      # its price goes onto the job being measured
            txt = data["candidates"][0]["content"]["parts"][0]["text"]
            if txt:
                return txt
            last = "empty response"
        except Exception as e:
            last = str(e)
    raise Exception(last or "Translation AI call failed")

# ==================== STATIC FILES ====================

@app.get("/")
def landing(request: Request):
    # If a GA4 Measurement ID is set in the admin panel, inject Google's
    # own standard gtag.js snippet directly into <head> server-side, on
    # the raw HTML -- not via a client-side fetch-then-inject like the
    # first version of this did. Google's own automated "tag not detected"
    # checker (and most bot/crawler-based checks) reads the page source
    # without waiting for an extra async round-trip, so a tag that only
    # appears after a follow-up JS fetch can look "not installed" even
    # though it works for real visitors. Injecting it straight into the
    # HTML response matches exactly what Google's install instructions
    # ask for ("put this code after <head> in every page") and is
    # reliably detectable.
    html = (BASE_DIR / "landing.html").read_text(encoding="utf-8")
    import re as _re
    _cfg = _get_pricing_config()
    # Which design of the home page is shown (admin panel > Home Page Design). ?look=classic or ?look=studio
    # shows the other design for one visit without changing the setting, to compare them.
    html = landing_look.apply_look(html, landing_look.choose_look(_cfg.get("landingStyle"), request.query_params.get("look")))
    ga_id = (_cfg.get("gaMeasurementId") or "").strip()
    # Only accept a well-formed GA4 ID (e.g. "G-NBWB2VYYE4") -- this value
    # gets embedded directly into raw HTML/JS below with no escaping, so
    # validating the shape here (rather than trusting whatever is in the
    # DB) is what keeps that safe.
    if not LOCAL_DEV and _re.fullmatch(r"G-[A-Za-z0-9]{4,20}", ga_id):
        snippet = (
            "<!-- Google tag (gtag.js) -->\n"
            f'<script async src="https://www.googletagmanager.com/gtag/js?id={ga_id}"></script>\n'
            "<script>\n"
            "  window.dataLayer = window.dataLayer || [];\n"
            "  function gtag(){dataLayer.push(arguments);}\n"
            "  gtag('js', new Date());\n"
            f"  gtag('config', '{ga_id}');\n"
            "</script>\n"
        )
        html = html.replace("<head>", "<head>\n" + snippet, 1)
    # no-cache (see _NO_CACHE_HEADERS below, which this predates in the file
    # but not in spirit) -- this route already re-reads landing.html and
    # pricing_config fresh on every request, but without this header nothing
    # stops a browser from serving an already-open tab's cached copy of the
    # page instead of re-requesting it, so an admin-panel change (like the
    # subscription plan name) can look like it never took effect even though
    # the server-side data is correct. Same class of bug _NO_CACHE_HEADERS
    # was added for on app.js/index.html/styles.css; this route just never
    # got it.
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def _plans_for_public_display(plans):
    """Copy of the subscription tiers for the public pricing page and the
    in-app Buy modal. While Inworld is the active voice engine (no clone-
    count limit -- see _get_subscription_plan) every tier's clones_per_month
    is blanked, so neither page advertises a monthly clone allowance that
    isn't enforced. The stored admin values are never modified; on
    ElevenLabs the list is returned unchanged."""
    out = []
    for p in plans:
        if not isinstance(p, dict):
            out.append(p)
            continue
        q = dict(p, storage_gb=_plan_storage_gb(p))
        if _active_voice_engine() == "inworld":
            q["clones_per_month"] = None
        out.append(q)
    return out


@app.get("/pricing")
def pricing_page():
    """Dedicated pricing page (task #62, 2026-09-27) -- lists every
    subscription tier and one-time credit pack as a clickable card, reading
    live from /api/billing/packs (which already exposes both packs and the
    new subscriptionPlans array -- see that route's docstring). Public
    (see PUBLIC_PATHS below) so logged-out visitors can browse pricing
    before creating an account; clicking a card while logged out sends
    them to /login instead of attempting checkout. Same GA4-injection +
    no-cache treatment as landing() above, for the same reasons."""
    html = (BASE_DIR / "pricing.html").read_text(encoding="utf-8")
    import re as _re
    ga_id = (_get_pricing_config().get("gaMeasurementId") or "").strip()
    if not LOCAL_DEV and _re.fullmatch(r"G-[A-Za-z0-9]{4,20}", ga_id):
        snippet = (
            "<!-- Google tag (gtag.js) -->\n"
            f'<script async src="https://www.googletagmanager.com/gtag/js?id={ga_id}"></script>\n'
            "<script>\n"
            "  window.dataLayer = window.dataLayer || [];\n"
            "  function gtag(){dataLayer.push(arguments);}\n"
            "  gtag('js', new Date());\n"
            f"  gtag('config', '{ga_id}');\n"
            "</script>\n"
        )
        html = html.replace("<head>", "<head>\n" + snippet, 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


# "no-cache" (despite the name) still lets the browser cache these -- it
# just makes it revalidate with the server first every time (a cheap
# conditional GET against the Last-Modified/ETag FileResponse already sets,
# 304 if unchanged) instead of silently reusing whatever copy it has for
# some heuristic length of time. Without this, a deploy that changes
# app.js/index.html/styles.css can go unnoticed by an already-open browser
# tab or a "hard refresh"-less reload, which cost real debugging time more
# than once (the Step 7 visibility investigation in particular).
_NO_CACHE_HEADERS = {"Cache-Control": "no-cache"}

@app.get("/app")
def home(design: str = ""):
    # Same server-side injection pattern as landing()/pricing_page() above
    # (this route used to just be a static FileResponse, but that can't set
    # a class on <body> before the page paints) -- reads the admin-set
    # uiStyle and, only when it's "new", adds class="ui-new" to <body> so
    # styles.css's body.ui-new block applies with zero flash of the classic
    # style first. index.html's <body> tag has no attributes of its own
    # (confirmed before writing this), so this exact-string replace is safe.
    html = (BASE_DIR / "index.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    # 1.113.0: the new design of the short dub (admin switch; ?design=new / ?design=old to look at either one)
    html = short_design.apply(html, short_design.use_new(design))
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


@app.get("/short_new.js")
def short_new_js():
    """The new design of the short dub (1.113.0), drawn on top of index.html + app.js."""
    return FileResponse(BASE_DIR / "short_new.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/short_new.css")
def short_new_css():
    return FileResponse(BASE_DIR / "short_new.css", media_type="text/css", headers=_NO_CACHE_HEADERS)

@app.get("/admin_voice_controls.js")
def admin_voice_controls_js():
    return FileResponse(BASE_DIR / "admin_voice_controls.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/mode_switch.js")
def mode_switch_js():
    """The Short dub | Long dub | From text switch shown under the top bar of the app, Long dub and Text to voice."""
    return FileResponse(BASE_DIR / "mode_switch.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/short_trace.js")
def short_trace_js():
    """Where people stop in the short dub (see short_trace.py)."""
    return FileResponse(BASE_DIR / "short_trace.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


class TraceBody(BaseModel):
    events: list = []


@app.post("/api/trace")
def trace_post(body: TraceBody, request: Request):
    """Notes from the short dub page: steps reached, messages shown, leaving (short_trace.py). Logged-in accounts only."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "trace", 60, 60):
        return JSONResponse({"error": "Too many requests."}, status_code=429)
    return {"kept": short_trace.add(uid, body.events if isinstance(body.events, list) else [])}


@app.get("/api/admin/trace")
def admin_trace(request: Request, uid: str = ""):
    """All short dub notes of one account, for the Activity tab's "show" link."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"events": short_trace.events(uid)}


@app.get("/background_review.js")
def background_review_js():
    return FileResponse(BASE_DIR / "background_review.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/app.js")
def app_js():
    return FileResponse(BASE_DIR / "app.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)

@app.get("/source_language.js")
def source_language_script():
    return FileResponse(BASE_DIR / "source_language.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)

@app.get("/api/source-languages")
def source_languages():
    return {"languages": [{"code": item.code, "en": languages.names(item.code), "ar": languages.names(item.code, "ar"), "beta": item.beta} for item in languages.supported()]}

@app.get("/dialogs.js")
def dialogs_js():
    return FileResponse(BASE_DIR / "dialogs.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)

@app.get("/site.js")
def site_js():
    return FileResponse(BASE_DIR / "site.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)

@app.get("/site.css")
def site_css():
    """The shared stylesheet of Login, Pricing, Help, Terms and Privacy. With Studio chosen as the home page design (admin panel),
    site_studio.css is added after it, so those pages change look together with the home page. Any problem reading the setting
    or the extra file gives the normal stylesheet."""
    try:
        base = (BASE_DIR / "site.css").read_text(encoding="utf-8")
        look = landing_look.choose_look((_get_pricing_config() or {}).get("landingStyle"))
        if look == "studio":
            css = landing_look.site_css_for(look, base, (BASE_DIR / "site_studio.css").read_text(encoding="utf-8"))
            return Response(css, media_type="text/css", headers=_NO_CACHE_HEADERS)
    except Exception as ex:
        print(f"[site.css] studio design not applied: {ex}")
    return FileResponse(BASE_DIR / "site.css", media_type="text/css", headers=_NO_CACHE_HEADERS)

@app.get("/chat.js")
def chat_js():
    return FileResponse(BASE_DIR / "chat.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)

@app.get("/styles.css")
def styles():
    return FileResponse(BASE_DIR / "styles.css", media_type="text/css", headers=_NO_CACHE_HEADERS)

@app.get("/logo.png")
def logo():
    return FileResponse(BASE_DIR / "logo.png", media_type="image/png")


# Lisan AI as a computer app (an installable web app, 1.87.0). pwa.js adds the manifest and the service worker only on a
# computer-sized screen with a mouse; the service worker keeps no copies (every page comes from the server) and only shows a
# short note when there is no internet. The manifest is public: the browser fetches it before anyone is logged in.
@app.get("/manifest.webmanifest")
def pwa_manifest():
    return FileResponse(BASE_DIR / "manifest.webmanifest", media_type="application/manifest+json", headers=_NO_CACHE_HEADERS)


@app.get("/sw.js")
def pwa_service_worker():
    return FileResponse(BASE_DIR / "sw.js", media_type="application/javascript", headers={**_NO_CACHE_HEADERS, "Service-Worker-Allowed": "/"})


@app.get("/pwa.js")
def pwa_script():
    return FileResponse(BASE_DIR / "pwa.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/feedback.js")
def feedback_script():
    """The feedback question after a finished download, and invite links (see feedback.py)."""
    return FileResponse(BASE_DIR / "feedback.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/app_icon_192.png")
def pwa_icon_192():
    return FileResponse(BASE_DIR / "app_icon_192.png", media_type="image/png")


@app.get("/app_icon_512.png")
def pwa_icon_512():
    return FileResponse(BASE_DIR / "app_icon_512.png", media_type="image/png")

def privacy_page():
    return FileResponse(BASE_DIR / "privacy.html")


def terms_page():
    return FileResponse(BASE_DIR / "terms.html")


def privacy_page():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy.html"))

def terms_page():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "terms.html"))

def help_page():
    return FileResponse(BASE_DIR / "help.html", media_type="text/html")

@app.get("/api/progress/enhance/{job_id}")
def enhance_progress(job_id: str, request: Request):
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    return audio_enhance.get_progress(job_id)

# ==================== API ROUTES ====================

# Upload duration gates for Step 1. Two ranges, chosen by the "generate
# lip-sync too" checkbox in the upload form: lip-sync goes straight to Wan
# 3.0's own native single-call limits (no chunking/merging -- Ali decided
# against that approach since a chunk boundary isn't guaranteed to land on
# a silence gap), so a job that wants lip-sync must already fit inside that
# window at upload time. A job that doesn't want lip-sync uses the wider
# range instead -- unchanged from what the app already enforced (the
# frontend has capped uploads at 60s for a while; see MAX_DURATION_SEC in
# app.js). Both share the same 4-second floor: below that there usually
# isn't enough clean audio for voice cloning to have a chance, or for Wan
# 3.0 to accept the clip at all.
LIPSYNC_MIN_SEC = 4
LIPSYNC_MAX_SEC = 15
NO_LIPSYNC_MIN_SEC = 4
# Lowered from 60 to 30 (Sept 2026, same OOM investigation as the
# concurrency cap above): a real 49-second/82MB test upload alone pushed
# this container to 7.5 of its 7.6GB limit even with the concurrency fix in
# place (most of that was the one-time Whisper/pyannote model-load spike,
# not the clip itself, but the part that DOES scale with the clip -- audio
# decode buffers, Demucs vocal separation, Whisper's own attention buffers
# -- still matters at the margin). Ali's choice: cut the safety margin
# clips can eat into by half.
NO_LIPSYNC_MAX_SEC = 30
# No file-size cap existed here at all before this (only duration was
# checked) -- app.js's own client-side check quietly allowed up to 400MB,
# unenforced server-side, so a direct POST to this endpoint could bypass it
# entirely. 50MB pairs naturally with the 30s duration cap above: Ali's
# daughter's real test clip was 82MB for 49 seconds (~13-14Mbps, ordinary
# smartphone 1080p) -- at that same bitrate a 30-second clip lands right
# around 50MB, so this isn't an arbitrary number, it's sized to match real
# phone-video bitrates at the new duration cap.
MAX_UPLOAD_MB = 50
# Bigger ceiling that applies ONLY when the upload comes with a chosen
# section (trim_start/trim_end -- the "choose the part to dub" box in
# Step 1). The server cuts that 15/30-second section out with ffmpeg right
# after the upload lands and deletes the original, so the memory-heavy
# steps (Whisper, Demucs, cloning) still only ever see a short clip. The
# 50MB cap above exists to bound THAT processing, not the disk write.
# 300MB covers roughly a 5-minute phone video or a longer, lower-bitrate one.
MAX_TRIM_UPLOAD_MB = 300
# One section cut at a time: a re-encode of a 1080p/4K source can take a few
# hundred MB of RAM, and this container also hosts Whisper/Demucs.
_trim_lock = threading.Semaphore(1)


def _cut_upload_section(src: Path, job_id: str, start: float, duration: float):
    """Blocking (run it in a worker thread). Replaces the uploaded original
    with just the chosen section, named {job_id}.mp4 (video) or
    {job_id}.wav (audio-only) so everything downstream treats it like any
    normal short upload. The original file is deleted. Returns the new
    path; raises on failure after cleaning up the temp output."""
    is_vid = src.suffix.lower() in VIDEO_EXTS
    final_ext = ".mp4" if is_vid else ".wav"
    tmp = UPLOAD_DIR / f"{job_id}_trimtmp{final_ext}"
    final = UPLOAD_DIR / f"{job_id}{final_ext}"
    try:
        with _trim_lock:
            ffmpeg_utils.trim_media(src, tmp, start, duration, is_vid)
        if not tmp.exists() or tmp.stat().st_size < 1024:
            raise Exception("ffmpeg produced no output")
        try: src.unlink()
        except Exception: pass
        tmp.replace(final)
        return final
    except Exception:
        try: tmp.unlink()
        except Exception: pass
        raise


# Below this, cloning is still allowed (see the 4s floor above) but the
# result may not sound convincing -- ElevenLabs' own guidance is that ~30s
# of clean audio is where they've seen consistently good clones. This only
# drives a non-blocking warning shown to the user, not a rejection.
CLONE_QUALITY_WARN_SEC = 30


@app.post("/api/transcribe")
async def transcribe(request: Request, file: UploadFile = File(...), speaker_count: int = Form(0), hf_token: str = Form(""), voice_consent: str = Form(""), lipsync: str = Form("false"), trim_start: float = Form(-1.0), trim_end: float = Form(-1.0), source_language: str = Form("en")):
    try:
        source_language = source_jobs.validate(source_language)
    except ValueError as ex:
        return JSONResponse({"error": str(ex)}, status_code=400)
    if _rate_limited(request, "transcribe", HEAVY_RATE_MAX, HEAVY_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    # The client already blocks the button until the voice-rights checkbox is
    # checked (Step 1), but that's JS and can't be trusted -- anyone posting
    # directly to this endpoint bypasses it, so this is the enforcement that
    # actually matters. Same reasoning as the duration cap a few lines below.
    if voice_consent.strip().lower() not in ("true", "1", "yes", "on"):
        return JSONResponse({"error": "You must certify you have the necessary rights or consents for the voices in this file before uploading."}, status_code=400)
    uid, _no_acct = _paid_uid(request)
    if _no_acct is not None:
        return _no_acct
    bal = get_credits(uid)
    transcribe_cost = int(_get_pricing_config().get("transcribeCredits", 3))
    if bal is not None and bal < transcribe_cost:
        return JSONResponse({"error": customer_message(f"Insufficient credits ({bal} left). Transcription costs {transcribe_cost} credits. Click your credits at the top of the page to buy credits.")}, status_code=402)
    job_id = str(uuid.uuid4())
    _job_started[job_id] = _time.time()
    _register_job_owner(job_id, uid)
    ext = Path(file.filename or "audio.mp4").suffix.lower() or ".mp4"
    dest = UPLOAD_DIR / f"{job_id}{ext}"
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    # Server-side file-size cap (Sept 2026 OOM investigation). app.js's own
    # client-side check (MAX_UPLOAD_BYTES) allowed up to 400MB, but that's
    # JavaScript and can't be trusted -- exactly like the duration check
    # below, anyone posting directly to this endpoint bypassed it entirely
    # until now. See MAX_UPLOAD_MB's own comment above for why 50MB.
    trim_requested = trim_start >= 0 and trim_end > trim_start
    size_cap_mb = MAX_TRIM_UPLOAD_MB if trim_requested else MAX_UPLOAD_MB
    size_mb = dest.stat().st_size / (1024 * 1024)
    if size_mb > size_cap_mb:
        try: dest.unlink()
        except Exception: pass
        _job_started.pop(job_id, None)
        return JSONResponse({"error": customer_message(f"This file is {round(size_mb, 1)} MB. The limit is {size_cap_mb} MB â€” please compress it or cut it shorter first.")}, status_code=413)
    lipsync_wanted = lipsync.strip().lower() in ("true", "1", "yes", "on")
    if trim_requested:
        # The user picked a section of a longer (or larger) file. Cut it out
        # now, in a worker thread so the event loop keeps serving everyone
        # else, and let the normal duration checks below run on the SLICE.
        _cut_max = LIPSYNC_MAX_SEC if lipsync_wanted else NO_LIPSYNC_MAX_SEC
        _cut_len = trim_end - trim_start
        if _cut_len > _cut_max + 0.05:
            try: dest.unlink()
            except Exception: pass
            _job_started.pop(job_id, None)
            return JSONResponse({"error": customer_message(f"The chosen section is {round(_cut_len)} seconds long. The limit is {_cut_max} seconds.")}, status_code=413)
        try:
            _src_dur = ffmpeg_utils.get_media_duration(dest)
        except Exception:
            _src_dur = None
        if _src_dur is not None:
            if trim_start >= _src_dur - 0.5:
                try: dest.unlink()
                except Exception: pass
                _job_started.pop(job_id, None)
                return JSONResponse({"error": "The chosen start time is past the end of this file. Please choose the section again."}, status_code=400)
            _cut_len = min(_cut_len, _src_dur - trim_start)
        try:
            dest = await asyncio.to_thread(_cut_upload_section, dest, job_id, trim_start, _cut_len)
        except Exception as _cut_ex:
            print(f"[transcribe] section cut failed: {str(_cut_ex)[-400:]}")
            for _p in UPLOAD_DIR.glob(f"{job_id}*"):
                try: _p.unlink()
                except Exception: pass
            _job_started.pop(job_id, None)
            return JSONResponse({"error": "Couldn't cut that section out of the file. Please try a different section, or convert the file to MP4 first."}, status_code=400)
        ext = dest.suffix.lower()
    # Server-side duration cap. The client already blocks out-of-range
    # clips in its own UI, but that check runs in JavaScript and can't be
    # trusted -- anyone posting directly to this endpoint bypasses it
    # entirely, so this is the enforcement that actually matters. Which
    # range applies depends on whether this upload wants lip-sync (see the
    # LIPSYNC_MIN_SEC block above) -- a real duration probe decides, not a
    # client-supplied flag alone, since a wrong duration here means either
    # blocking a valid upload or letting through one that will only fail
    # later, after the user has already waited through transcription.
    min_sec = LIPSYNC_MIN_SEC if lipsync_wanted else NO_LIPSYNC_MIN_SEC
    max_sec = LIPSYNC_MAX_SEC if lipsync_wanted else NO_LIPSYNC_MAX_SEC
    dur = None
    try:
        dur = ffmpeg_utils.get_media_duration(dest)
    except Exception as _dur_ex:
        print(f"[transcribe] duration probe failed, allowing upload through: {_dur_ex}")
    # A section we just cut can read a few hundredths of a second off its
    # nominal length (AAC frame padding), so a section the user legitimately
    # picked at exactly the limit must not bounce off it.
    _tol = 0.5 if trim_requested else 0.0
    if dur is not None:
        if dur < min_sec - _tol:
            try: dest.unlink()
            except Exception: pass
            _job_started.pop(job_id, None)
            return JSONResponse({"error": customer_message(f"This clip is only {round(dur, 1)} seconds long. The minimum is {min_sec} seconds.")}, status_code=413)
        if dur > max_sec + _tol:
            try: dest.unlink()
            except Exception: pass
            _job_started.pop(job_id, None)
            limit_desc = "For a lip-synced clip, the" if lipsync_wanted else "The"
            return JSONResponse({"error": customer_message(f"This clip is {round(dur)} seconds long. {limit_desc} limit is {max_sec} seconds â€” please trim it first.")}, status_code=413)
    jobs_progress[job_id] = {"status": "processing", "percent": 0,
                             "status_text": "Upload done, starting transcription...",
                             "is_video": ext in VIDEO_EXTS}
    source_jobs.set_language(UPLOAD_DIR, job_id, source_language)
    threading.Thread(target=whisper_service.transcribe_worker,
                     args=(job_id, str(dest), HF_TOKEN, speaker_count, lipsync_wanted), kwargs={"source_language": source_language}, daemon=True).start()
    _watch_and_deduct(job_id, uid, "transcribe")
    _record_voice_consent(job_id, uid, request)
    return {"job_id": job_id}

@app.post("/api/transcribe/{job_id}/source-language")
def short_switch_language(job_id: str, body: dict, request: Request):
    guard = _job_guard(request, job_id, allow_empty=False)
    if guard:
        return guard
    try:
        code = source_jobs.validate(body.get("source_language"))
    except ValueError as ex:
        return JSONResponse({"error": str(ex)}, status_code=400)
    with source_jobs._LOCK:
        if jobs_progress.get(job_id, {}).get("status") != "language_mismatch":
            return JSONResponse({"error": "This transcription is not paused for a language choice."}, status_code=409)
        prepared = source_jobs.retry(UPLOAD_DIR, job_id)
        if not prepared:
            return JSONResponse({"error": "The upload is no longer available. Please upload the video again."}, status_code=410)
        source_jobs.set_language(UPLOAD_DIR, job_id, code)
        jobs_progress[job_id].update(status="processing", source_language=code, language_mismatch=None)
        threading.Thread(target=whisper_service.transcribe_worker,
                         args=(job_id, prepared["input_path"], HF_TOKEN, prepared.get("speaker_count"), prepared.get("lipsync_wanted", False)),
                         kwargs={"source_language": code, "prepared": prepared}, daemon=True).start()
    return {"job_id": job_id, "source_language": code}


@app.post("/api/attach_media")
async def attach_media(request: Request, file: UploadFile = File(...), source_language: str = Form("en")):
    """Upload media file for an existing project without transcribing."""
    try:
        source_language = source_jobs.validate(source_language)
    except ValueError as ex:
        return JSONResponse({"error": str(ex)}, status_code=400)
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)

    job_id = str(uuid.uuid4())
    _job_started[job_id] = _time.time()
    _register_job_owner(job_id, uid)
    source_jobs.set_language(UPLOAD_DIR, job_id, source_language)
    ext = Path(file.filename or "audio.mp4").suffix.lower() or ".mp4"
    dest = UPLOAD_DIR / f"{job_id}{ext}"

    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)

    # Same size/duration enforcement as /api/transcribe (Sept 2026 OOM
    # investigation) -- this route runs the identical Demucs vocal-
    # separation step below, so it's exactly as capable of triggering the
    # same memory spike, and had none of these checks at all before now.
    # No lipsync flag exists on this endpoint, so it's held to the plain
    # (non-lipsync) NO_LIPSYNC_MIN_SEC/NO_LIPSYNC_MAX_SEC range -- the only
    # duration policy this endpoint can apply without that information.
    size_mb = dest.stat().st_size / (1024 * 1024)
    if size_mb > MAX_UPLOAD_MB:
        try: dest.unlink()
        except Exception: pass
        _job_started.pop(job_id, None)
        return JSONResponse({"error": customer_message(f"This file is {round(size_mb, 1)} MB. The limit is {MAX_UPLOAD_MB} MB â€” please trim or compress it first.")}, status_code=413)
    try:
        dur = ffmpeg_utils.get_media_duration(dest)
    except Exception as _dur_ex:
        dur = None
        print(f"[attach_media] duration probe failed, allowing upload through: {_dur_ex}")
    if dur is not None:
        if dur < NO_LIPSYNC_MIN_SEC:
            try: dest.unlink()
            except Exception: pass
            _job_started.pop(job_id, None)
            return JSONResponse({"error": customer_message(f"This clip is only {round(dur, 1)} seconds long. The minimum is {NO_LIPSYNC_MIN_SEC} seconds.")}, status_code=413)
        if dur > NO_LIPSYNC_MAX_SEC:
            try: dest.unlink()
            except Exception: pass
            _job_started.pop(job_id, None)
            return JSONResponse({"error": customer_message(f"This clip is {round(dur)} seconds long. The limit is {NO_LIPSYNC_MAX_SEC} seconds â€” please trim it first.")}, status_code=413)

    is_video = ext in VIDEO_EXTS
    if is_video:
        # Same vocal/background separation the normal upload path (transcribe_worker)
        # does for video, so job_background_audio() can find a background track for
        # this job_id later (e.g. when the user merges). Without this, media attached
        # here would merge with vocals only, no background music.
        try:
            extracted_audio = UPLOAD_DIR / f"{job_id}_audio.wav"
            ffmpeg_utils.extract_audio_from_video(str(dest), str(extracted_audio))
            ffmpeg_utils.separate_vocals(str(extracted_audio), str(UPLOAD_DIR / f"{job_id}_separated"))
        except Exception:
            pass  # no background track will be found later; merge falls back to vocals-only

    jobs_progress[job_id] = {
        "status": "ready",
        "percent": 100,
        "status_text": "Media attached",
        "is_video": is_video
    }

    return {
        "job_id": job_id,
        "is_video": is_video,
        "duration": 0
    }


@app.post("/api/abandon/{job_id}")
def abandon_job(job_id: str, request: Request):
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    _abandoned_jobs.add(job_id)
    jobs_progress.pop(job_id, None)
    try:
        for d in (UPLOAD_DIR, OUTPUT_DIR):
            for p in list(d.glob(f"{job_id}.*")) + list(d.glob(f"{job_id}_*")):
                if p.is_file():
                    p.unlink()
    except Exception:
        pass
    try:
        from shortdub_operations import clear_receipts
        clear_receipts(OUTPUT_DIR, job_id)
    except OSError:
        pass
    return {"ok": True}

# Must be registered BEFORE the generic "/api/progress/{job_id}" route
# just below -- FastAPI/Starlette matches routes in registration order,
# so without this ordering a request to "/api/progress/generate" would
# match {job_id}="generate" on the generic route first and always look up
# the wrong (nonexistent) "generate" key, returning not_found forever.
# (This was the actual cause of the frozen Generate progress bar.)
@app.get("/api/progress/generate")
def generate_progress(request: Request, job_id: str = ""):
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    progress = jobs_progress.get(f"generate_{job_id}", {"status": "not_found"})
    if progress.get("status") == "done" and operation_active(job_id):
        return {"status": "processing", "percent": 99, "status_text": "Completing your audio"}
    return _public_progress(progress)


def _merge_say(job_id, percent, text, status="processing"):
    """What the merge is doing right now, for the progress bar on the Merge button (best effort, never raises)."""
    try:
        jobs_progress[f"merge_{job_id}"] = {"status": status, "percent": int(max(0, min(100, percent))), "status_text": text}
    except Exception:
        pass


@app.get("/api/progress/merge")
def merge_progress(request: Request, job_id: str = ""):
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    return _public_progress(jobs_progress.get(f"merge_{job_id}", {"status": "not_found"}))

@app.get("/api/job_status")
def job_status(request: Request, job_id: str = ""):
    """For the main page when it restores a saved session: is the original media of
    this job still on the server, and was its Arabic audio already generated?"""
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    return {"media": resolve_job_audio(job_id) is not None,
            "generated": (OUTPUT_DIR / f"{job_id}_final_dubbed.mp3").exists()}

@app.get("/api/progress/{job_id}")
def progress(job_id: str, request: Request):
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    data = dict(jobs_progress.get(job_id, {"status": "not_found"}))
    data["source_language"] = source_jobs.language(UPLOAD_DIR, job_id)
    return _public_progress(data)

@app.get("/api/source/{job_id}")
def source(job_id: str, request: Request):
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    p = resolve_job_audio(job_id)
    if p is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p)

def _library_voices():
    """The voice list of Step 4 and Auto-Assign. It follows the admin "Voice Engine" switch: on Inworld the stock
    voices of Inworld are listed (Arabic ones first); on the other engine, or when Inworld cannot be reached at all
    (not even a saved copy), the original list is used, so Step 4 is never empty.
    Every voice carries a permanent `number` (voice_numbers.py): "Male voice 17" always means the same voice."""
    engine, got = "elevenlabs", None
    if _active_voice_engine() == "inworld":
        got = inworld_service.fetch_library(INWORLD_API_KEY)
        if got.get("voices"):
            engine = "inworld"
        else:
            print("[voices] the Inworld voice list is unavailable; using the other list for now")
    if engine != "inworld":
        got = eleven_service.fetch_voices(ELEVENLABS_API_KEY)
    voices = got.get("voices") if isinstance(got, dict) else None
    if not voices:
        return got
    rows = [dict(v) for v in voices]
    if engine == "elevenlabs":
        # the original numbering was the position in the list sorted by voice id: a new register starts from exactly that
        rows.sort(key=lambda v: (str(v.get("voice_id", "")).lower(), str(v.get("voice_id", "")).swapcase()))
    import voice_numbers
    voice_numbers.assign(engine, rows)
    # shown in this order: the voices made for Arabic first, otherwise by number (a number never changes, the order may)
    rows.sort(key=lambda v: (v.get("arabic") is False, v.get("number") or 0))
    for i, v in enumerate(rows):
        v["order"] = i
    return dict(got, voices=rows)
_library_voices.cache_key = lambda: _active_voice_engine()        # the Auto-Assign cache must not outlive a switch of engine

@app.post("/api/voices")
def voices(payload: dict = {}):
    return _library_voices()

@app.get("/api/voices/preview/{voice_id}")
def voice_preview(voice_id: str, request: Request):
    """A short sample of one stock voice (Inworld library only). The first play makes the sample (one short
    sentence), every later play - by anyone - is served from disk."""
    if not inworld_service.is_library_voice(voice_id, INWORLD_API_KEY):
        return JSONResponse({"error": "not found"}, status_code=404)
    path = inworld_service.preview_path(voice_id)
    if not (path.is_file() and path.stat().st_size > 0):
        if _rate_limited(request, "voice_preview", 20, 600):
            return JSONResponse({"error": _RATE_LIMIT_MSG}, status_code=429)
        try:
            path = inworld_service.make_preview(voice_id, INWORLD_API_KEY)
        except Exception as ex:
            print(f"[voices] preview of {voice_id} failed: {ex}")
            return JSONResponse({"error": "This preview is not available right now."}, status_code=503)
    return FileResponse(path, media_type="audio/mpeg")

@app.post("/api/voice_library/search")
def voice_library_search(req: VoiceLibrarySearchRequest):
    """Search ElevenLabs' full Voice Library (not just your own account) â€”
    filterable by language, accent, gender, age, and studio/professional
    quality. Pure search: never adds anything to your account, never touches
    your voice add/edit quota."""
    return eleven_service.search_voice_library(
        ELEVENLABS_API_KEY,
        language=req.language or None,
        accent=req.accent or None,
        gender=req.gender or None,
        age=req.age or None,
        category=req.category or None,
        high_quality=req.high_quality or None,
        search=req.search or None,
        voice_type=req.voice_type or None,
        page_size=req.page_size or 6,
        next_page_token=req.page_token or None,
    )

@app.post("/api/voice_library/add")
def voice_library_add(req: VoiceLibraryAddRequest):
    """One-time import of a Voice Library voice into your account. Whether this
    counts against your monthly voice add/edit quota is not documented by
    ElevenLabs â€” check your subscription page's counter after your first use."""
    return eleven_service.add_shared_voice(ELEVENLABS_API_KEY, req.public_owner_id, req.voice_id, req.new_name)

# Auto-Assign: pick library voices by the speaker's age, pitch and tone (see voice_match.py).
import voice_match_routes
voice_match_routes.register(app, job_guard=_job_guard, rate_limited=_rate_limited, rate_message=_RATE_LIMIT_MSG,
                            resolve_audio=resolve_job_audio, fetch_voices=_library_voices,
                            gemini_key=lambda: GEMINI_API_KEY)

@app.post("/api/analyze_speakers")
def analyze_speakers(req: AnalyzeRequest, request: Request):
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    if resolve_job_audio(req.job_id) is None:
        return {"error": "Audio file not found. Please transcribe again."}
    analysis = []
    for speaker in sorted(set(s.speaker for s in req.segments if (s.text or "").strip())):
        segs = [s for s in req.segments if s.speaker == speaker]
        total = round(sum(max(0, s.end - s.start) for s in segs), 1)
        analysis.append({"speaker": speaker, "total_time": total, "num_segments": len(segs),
                         "status": "good" if total >= 10 else ("warning" if total >= 1 else "bad"),
                         "message": f"{total}s available"})
    return {"analysis": analysis}

@app.post("/api/clone")
def clone(req: CloneRequest, request: Request):
    from credit_billing import credit_amount, clone_refund_amount
    import uuid as _u
    if _rate_limited(request, "clone", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    uid, _no_acct = _paid_uid(request)
    if _no_acct is not None:
        return _no_acct
    # Count exactly the non-empty speakers the engine will try to clone.
    speakers_requested = sorted(set(s.speaker for s in req.segments if (s.text or "").strip()))
    if req.speakers_to_clone:
        speakers_requested = [s for s in speakers_requested if s in req.speakers_to_clone]
    if not speakers_requested:
        return JSONResponse({"error": "Choose at least one speaker with speech to clone."}, status_code=400)
    engine = _active_voice_engine()
    ok, plan_or_error = _authorize_new_clones(uid, len(speakers_requested), engine=engine)
    if not ok:
        return JSONResponse({"error": customer_message(plan_or_error)}, status_code=402)
    cfg = _get_pricing_config()
    try:
        clone_cost = credit_amount(cfg.get("inworldCloneCredits" if engine == "inworld" else "cloneCredits", 5))
    except ValueError:
        return JSONResponse({"error": "The cloning price is unavailable. Please try again later."}, status_code=503)
    debit_id = str(_u.uuid4())
    balance = deduct_credits(uid, clone_cost, "clone", req.job_id, operation_id=debit_id)
    if not debit_confirmed(balance):
        if balance is None:
            _short_clone_settle(uid, debit_id, "cancelled", clone_cost)
        message = "Not enough credits to clone these voices." if balance is False else "We couldn't confirm the payment. No voices were cloned; please try again later."
        return JSONResponse({"error": message, "operation_id": debit_id}, status_code=402 if balance is False else 503)
    try:
        if engine == "inworld":
            result = inworld_service.clone_voices(req.job_id, req.segments, INWORLD_API_KEY, req.speakers_to_clone)
        else:
            result = eleven_service.clone_voices(req.job_id, req.segments, ELEVENLABS_API_KEY, req.speakers_to_clone)
    except Exception:
        result = {"error": "The voices could not be cloned. Please try again later.", "cloned_voices": {}}
    if not isinstance(result, dict):
        result = {"error": "The voices could not be cloned. Please try again later.", "cloned_voices": {}}
    voices = result.get("cloned_voices")
    voices = voices if isinstance(voices, dict) else {}
    delivered = {speaker: voices[speaker] for speaker in speakers_requested
                 if isinstance(voices.get(speaker), str) and voices[speaker].strip()
                 and not voices[speaker].startswith("ERROR")}
    try:      # 1.120.0: the voices copied from THIS video (not uploaded ones), for the film-like acting's own-voice sample
        import seed_acting
        seed_acting.remember_film_voices(OUTPUT_DIR, req.job_id, delivered)
    except Exception:
        pass
    for speaker, voice_id in delivered.items():
        _save_user_voice(uid, voice_id, speaker, "", req.job_id)
        if engine == "inworld":
            _tag_voice_engine(voice_id, engine)
    if delivered:
        _increment_clone_usage(uid, len(delivered))
    failed = len(speakers_requested) - len(delivered)
    refund_due = clone_refund_amount(clone_cost, failed, len(speakers_requested))
    outcome = "failed" if not delivered else "partial" if failed else "delivered"
    settled = _short_clone_settle(uid, debit_id, outcome, refund_due)
    refunded = refund_due if settled is not None else 0
    result.update(credits_charged=clone_cost-refunded, credits_refunded=refunded,
                  refund_pending=refund_due-refunded, operation_id=debit_id)
    result["cloned_voices"] = {speaker: delivered.get(speaker) or (voices[speaker] if isinstance(voices.get(speaker), str) and voices[speaker].startswith("ERROR") else "ERROR: This voice could not be cloned.")
                               for speaker in speakers_requested}
    if not delivered:
        result["status"] = "error"
        result["error"] = (f"The voices could not be cloned. We refunded {refunded} credits." if refunded else
                           "The voices could not be cloned. Your refund is pending and will be retried automatically.")
    else:
        result["status"] = "success"
        result.pop("error", None)
        warnings = result.get("warnings") if isinstance(result.get("warnings"), list) else []
        result["warnings"] = warnings + [f"This request cost {clone_cost-refunded} credits; {refunded} credits refunded."]
    if refund_due and settled is None:
        result["notice"] = "Your refund is pending; it will be retried automatically."
        if delivered:
            result["warnings"].append(result["notice"])
    return customer_payload(result)

@app.get("/api/my_voices")
def my_voices(request: Request):
    """This user's saved voice library, plus their plan's slot cap -- used
    by the Account page's Voices tab (task #61) and, later, the dubbing
    flow's voice picker so a saved voice can be reused across projects."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    plan = _get_subscription_plan(_get_profile_plan_key(uid))
    voices = []
    if SUPABASE_URL and SUPABASE_SERVICE_KEY:
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rest/v1/user_voices?uid=eq.{uid}&select=id,elevenlabs_voice_id,name,description,created_at&order=created_at.desc",
                headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
            with urllib.request.urlopen(req, timeout=10) as r:
                voices = json.load(r)
        except Exception as ex:
            print(f"[voice-library] /api/my_voices list error (has the user_voices migration been run?): {ex}")
    clone_limit = plan.get("clones_per_month")
    clones_used = _get_profile_clones_used(uid) if clone_limit is not None else None
    return {
        "voices": voices,
        "voice_slots_used": len(voices),
        "voice_slots_total": int(plan.get("voice_slots") or 0),
        "plan_name": plan.get("name"),
        "subscription_active": _subscription_active(uid),
        # None (not 0) when the tier has no separate monthly clone cap set in
        # admin, or the count couldn't be read -- lets the frontend hide this
        # line entirely instead of showing a misleading "0 of None".
        "clones_used_this_period": clones_used if clone_limit is not None else None,
        "clones_limit_this_period": clone_limit,
    }

@app.patch("/api/my_voices/{voice_row_id}")
def update_my_voice(voice_row_id: str, req: VoiceUpdateRequest, request: Request):
    """Renames/describes one saved voice -- purely a label change, doesn't
    touch ElevenLabs or the slot count at all."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    if not _SAFE_TOKEN_RE.fullmatch(str(voice_row_id)):
        return JSONResponse({"error": "We couldn't find that voice."}, status_code=404)
    name = (req.name or "").strip()[:200] or "Untitled voice"
    description = (req.description or "").strip()[:2000]
    body = json.dumps({"name": name, "description": description}).encode("utf-8")
    # Scoped to uid=eq.{uid} as well as id -- a user can never rename/
    # describe another user's saved voice even by guessing a row id.
    url = f"{SUPABASE_URL}/rest/v1/user_voices?id=eq.{voice_row_id}&uid=eq.{uid}"
    hdrs = {
        "apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY),
        "Content-Type": "application/json", "Prefer": "return=minimal",
    }
    try:
        r = urllib.request.Request(url, data=body, headers=hdrs, method="PATCH")
        with urllib.request.urlopen(r, timeout=10) as resp:
            ok = resp.status in (200, 204)
    except Exception as ex:
        print(f"[voice-library] rename failed: {ex}")
        return JSONResponse({"error": "We couldn't rename that voice. Please try again."}, status_code=502)
    return {"ok": ok, "name": name, "description": description}

@app.delete("/api/my_voices/{voice_row_id}")
def delete_my_voice(voice_row_id: str, request: Request):
    """Deletes one saved voice -- frees its slot immediately (the DB row is
    what the slot cap counts, see _count_user_voices), then best-effort
    deletes the underlying ElevenLabs voice too. If that second step fails,
    the slot is still freed correctly; the orphaned ElevenLabs voice is no
    longer protected (see _all_saved_voice_ids) and gets swept up by the
    next /api/cleanup_voices pass instead."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    if not _SAFE_TOKEN_RE.fullmatch(str(voice_row_id)):
        return JSONResponse({"error": "We couldn't find that voice."}, status_code=404)
    try:
        lookup = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/user_voices?id=eq.{voice_row_id}&uid=eq.{uid}&select=elevenlabs_voice_id,voice_engine",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(lookup, timeout=10) as r:
            rows = json.load(r)
    except Exception:
        # Falls back to the pre-voice_engine query shape -- covers the case
        # where user_voices.voice_engine hasn't been migrated in yet, so
        # deleting a saved voice never breaks just because that column is
        # missing. Every row from before this feature existed has no engine
        # tag anyway, which safely defaults to "elevenlabs" below.
        try:
            lookup = urllib.request.Request(
                f"{SUPABASE_URL}/rest/v1/user_voices?id=eq.{voice_row_id}&uid=eq.{uid}&select=elevenlabs_voice_id",
                headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
            with urllib.request.urlopen(lookup, timeout=10) as r:
                rows = json.load(r)
        except Exception as ex:
            print(f"[voice-library] delete lookup failed: {ex}")
            return JSONResponse({"error": "We couldn't delete that voice. Please try again."}, status_code=502)
    if not rows:
        return JSONResponse({"error": "We couldn't find that voice."}, status_code=404)
    eleven_voice_id = rows[0].get("elevenlabs_voice_id")
    voice_engine = rows[0].get("voice_engine") or "elevenlabs"
    try:
        delreq = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/user_voices?id=eq.{voice_row_id}&uid=eq.{uid}",
            headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY), "Prefer": "return=minimal"},
            method="DELETE")
        with urllib.request.urlopen(delreq, timeout=10) as r:
            r.read()
    except Exception as ex:
        print(f"[voice-library] delete failed: {ex}")
        return JSONResponse({"error": "We couldn't delete that voice. Please try again."}, status_code=502)
    if eleven_voice_id:
        try:
            if voice_engine == "inworld":
                inworld_service.delete_voice(eleven_voice_id, INWORLD_API_KEY)
            else:
                eleven_service.delete_voice(eleven_voice_id, ELEVENLABS_API_KEY)
        except Exception as ex:
            print(f"[voice-library] delete_voice best-effort failed for {eleven_voice_id}: {ex}")
    return {"ok": True}

@app.post("/api/translate")
@resource_meter.metered("shortdub_translate", lambda req, *a, **k: getattr(req, "job_id", ""))
def translate(req: TranslateRequest, request: Request):
    if _rate_limited(request, "translate", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, req.job_id)
    if _g:
        return _g
    if jobs_progress.get(req.job_id, {}).get("status") == "language_mismatch":
        return JSONResponse({"error": "Choose the original language before translating."}, status_code=409)
    gender, genders = None, None
    try:
        gender, genders = _short_gender_context(req)
    except Exception as ex:
        print(f"[translate] gender context skipped: {type(ex).__name__}: {ex}")
    code = source_jobs.language(UPLOAD_DIR, req.job_id) if req.job_id else req.source_language
    if code == "en":
        result = gemini_service.translate_segments(req.job_id, req.segments, GEMINI_API_KEY, gender=gender)
    else:
        result = gemini_service.translate_segments(req.job_id, req.segments, GEMINI_API_KEY, gender=gender, source_language=code)
    if gender and isinstance(result, dict) and result.get("status") == "success":
        result["speaker_genders"] = genders          # the page keeps what was heard for the speakers the person did not choose
    return result


def _short_gender_context(req):
    """(what the translator needs about gender, {speaker: {gender, source, uncertain}}). The person's choice first, then what an
    earlier call heard, then a listening check of the video's audio for the others (see gender_context.py)."""
    import tempfile
    import gender_context
    rows = []
    for c in (req.context or [])[:3000]:
        try:
            rows.append({"segment_id": str(c["segment_id"]), "start": float(c.get("start") or 0), "end": float(c.get("end") or 0),
                         "speaker": str(c.get("speaker") or "Speaker 1"), "text": str(c.get("text") or "")[:600]})
        except Exception:
            continue
    if not rows:
        rows = [{"segment_id": s.segment_id, "start": s.start, "end": s.end, "speaker": s.speaker, "text": s.text} for s in req.segments]
    genders = {}
    for name, g in (req.speaker_genders or {}).items():
        if gender_context.clean(g):
            genders[str(name)] = {"gender": gender_context.clean(g), "source": "chosen", "uncertain": False}
    for name, x in (req.heard_genders or {}).items():
        if str(name) not in genders and isinstance(x, dict) and gender_context.clean(x.get("gender")):
            genders[str(name)] = {"gender": gender_context.clean(x["gender"]), "source": "heard", "uncertain": bool(x.get("uncertain"))}
    missing = {r["speaker"] for r in rows} - set(genders)
    if missing and GEMINI_API_KEY:
        src = resolve_job_audio(req.job_id) if req.job_id else None
        with tempfile.TemporaryDirectory() as work:
            found = gender_context.detect_genders(req.job_id, src, [r for r in rows if r["speaker"] in missing], {}, work=work, key=GEMINI_API_KEY)
        genders.update(found)
    for r in rows:
        genders.setdefault(r["speaker"], {"gender": "", "source": "", "uncertain": True})
    roles = {}
    if GEMINI_API_KEY:        # what the words of the dialogue show (names, titles, he/she, jobs) beats a voice guess
        genders, roles = gender_context.combine_people(genders, gender_context.read_transcript_people(req.job_id, rows, GEMINI_API_KEY, **({"source_language": source_jobs.language(UPLOAD_DIR, req.job_id)} if req.job_id else {"source_language": req.source_language})))
    ids = [s.segment_id for s in req.segments]
    code = source_jobs.language(UPLOAD_DIR, req.job_id) if req.job_id else req.source_language
    if code != "en":
        return language_prompts.gender_context(rows, ids, genders, code, roles=roles), genders
    return ({"speakers": gender_context.speaker_table(genders, roles), "lines": gender_context.build_context(rows, ids, genders, roles)}, genders)

@app.post("/api/detect_emotions")
def detect_emotions(req: EmotionRequest, request: Request):
    if _rate_limited(request, "detect_emotions", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    audio = resolve_job_audio(req.job_id)
    if audio is None:
        return {"error": "We couldn't find the audio for this project. Please upload it again."}
    jobs_progress[f"emotions_{req.job_id}"] = {"status": "processing", "percent": 0,
                                               "current": 0, "total": len(req.segments)}
    threading.Thread(target=gemini_service.detect_emotions_worker,
                     args=(req.job_id, str(audio), GEMINI_API_KEY, req.segments), daemon=True).start()
    return {"status": "started"}

@app.get("/api/progress/emotions/{job_id}")
def emotions_progress(job_id: str, request: Request):
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    return _public_progress(jobs_progress.get(f"emotions_{job_id}", {"status": "not_found"}))

@app.post("/api/tashkeel")
@resource_meter.metered("shortdub_tashkeel", lambda req, *a, **k: (req.items[0].job_id if getattr(req, "items", None) and getattr(req.items[0], "job_id", None) else ""))
def tashkeel(req: TashkeelRequest, request: Request):
    if _rate_limited(request, "tashkeel", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    if not req.items:
        return {"error": "Nothing to process."}
    prompt = ("You are an Arabic diacritization (tashkeel) engine.\n"
              "Add full, correct Arabic tashkeel (harakat) to each text below.\n"
              "STRICT RULES:\n- Do NOT translate.\n- Do NOT change, add, remove, or reorder any words.\n"
              "- Keep punctuation exactly as is.\n"
              "- On a command that starts with a plain alif (ا), put kasra on the alif (اِدْفَعْ, اِذْهَبْ), or damma when the third letter takes damma (اُكْتُبْ, اُخْرُجْ); never fatha. A verb that says I and starts with أ (أَدْفَعُ) keeps its fatha.\n"
              '- Return ONLY valid JSON array: [{"segment_id": "...", "arabic_text": "..."}]\n'
              "Texts:\n" + json.dumps([i.dict() for i in req.items], ensure_ascii=False, indent=1))
    txt = _gemini_text(prompt).strip()
    if txt.startswith("```"):
        txt = txt.split("\n", 1)[1] if "\n" in txt else txt[3:]
    if txt.endswith("```"):
        txt = txt[:-3]
    items = json.loads(txt.strip())
    return {"items": items}

def _resolve_short_voices(req):
    voice_ids = list(req.speaker_voices.values()) + ([req.default_voice_id] if req.default_voice_id else [])
    engines = _voice_engines_for_ids(voice_ids)
    req.speaker_voice_engines = {spk: engines.get(vid, "elevenlabs") for spk, vid in req.speaker_voices.items() if vid}
    req.default_voice_engine = engines.get(req.default_voice_id, "elevenlabs") if req.default_voice_id else "elevenlabs"


def _short_quote(req, regenerate=False):
    cfg = _get_pricing_config()
    characters = {"elevenlabs": 0, "inworld": 0}
    if regenerate:
        req.voice_engine = _voice_engines_for_ids([req.voice_id]).get(req.voice_id, "elevenlabs")
        rows = [(req.segment, req.voice_engine, req.voice_id)]
    else:
        if req.tts_provider == "gemini":
            raise ValueError("A fixed quote is available for studio voices only.")
        _resolve_short_voices(req)
        rows = [(s, req.speaker_voice_engines.get(s.speaker, "elevenlabs") if req.speaker_voices.get(s.speaker, "").strip() else req.default_voice_engine,
                 req.speaker_voices.get(s.speaker, "").strip() or req.default_voice_id.strip()) for s in req.segments]
    seen = set()
    for segment, engine, voice_id in rows:
        if segment.segment_id in seen:
            raise ValueError("Each line must have a different identifier. Please reload your project.")
        seen.add(segment.segment_id)
        if not segment.arabic_text.strip():
            continue
        if not voice_id.strip():
            raise ValueError("Choose a voice for every translated speaker before generating audio.")
        engine = "inworld" if engine == "inworld" else "elevenlabs"
        prompt = (inworld_service.segment_tag(segment.emotion, getattr(segment, "acting", "")) + segment.arabic_text if engine == "inworld"
                  else eleven_service._emotion_tags(segment.emotion) + " " + segment.arabic_text)
        characters[engine] += len(prompt)
    if not sum(characters.values()):
        raise ValueError("Fill at least one Arabic translation.")
    # Regeneration buys only this line's new voice. Analysis is settled with
    # a full dub; it must not be rebilled with every line or subsequent dub.
    quote = studio_quote(characters, {} if regenerate else usage_bucket(req.job_id), cfg)
    # Film-like acting (1.111.0, seed_acting): every line while the admin switch is on, or the one line of "Improve the acting".
    # At most this much; the lines that keep their standard voice are not charged (a full dub) -- see _run_short_generate.
    import seed_acting
    import config as _config
    fal_key, gem_key = _config.FAL_API_KEY, _config.GEMINI_API_KEY
    acting_lines = 0
    if seed_acting.ready(fal_key, gem_key):
        if regenerate:
            acting_lines = 1 if (getattr(req, "better_acting", False) or seed_acting.enabled(fal_key, gem_key)) and req.segment.arabic_text.strip() else 0
        elif seed_acting.enabled(fal_key, gem_key):
            acting_lines = sum(1 for s_ in req.segments if s_.arabic_text.strip())
    quote["acting"] = seed_acting.line_price(acting_lines)
    quote["acting_per_line"] = seed_acting.settings()["per_line"]
    quote["credits"] += quote["acting"]
    quote["required_balance"] = max(quote["credits"], int(cfg.get("minReserve", 20))) if not regenerate else quote["credits"]
    return quote


def _quote_response(req, request, regenerate=False):
    guard = _job_guard(request, req.job_id, allow_empty=False)
    if guard is not None:
        return guard
    uid, error = _paid_uid(request)
    if error is not None:
        return error
    try:
        quote = _short_quote(req, regenerate)
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=400)
    return {key: value for key, value in quote.items() if key != "ai_snapshot"}


@app.post("/api/generate/quote")
def generate_quote(req: GenerateRequest, request: Request):
    return _quote_response(req, request)


@app.post("/api/regenerate_line/quote")
def regenerate_quote(req: RegenerateLineRequest, request: Request):
    return _quote_response(req, request, regenerate=True)


def _check_short_payment(req, uid, quote):
    if req.accepted_credits != quote["credits"]:
        return JSONResponse({"error": "Please check and confirm the current price before starting. The price may have changed."}, status_code=409)
    balance = get_credits(uid)
    if balance is None:
        return JSONResponse({"error": "Your credit balance could not be checked. Please try again shortly."}, status_code=503)
    if balance < quote["required_balance"]:
        return JSONResponse({"error": f"You need {quote['required_balance']} credits to start (you have {balance}). This action costs {quote['credits']} credits. Click your credits at the top of the page to top up."}, status_code=402)
    return None


def _run_short_generate(req, uid, quote):
    try:
        eleven_service.generate_worker(req)
        progress = jobs_progress.get(f"generate_{req.job_id}") or {}
        if progress.get("status") != "done" or req.job_id in _abandoned_jobs:
            return
        if quote is None:  # Legacy API-only Gemini TTS mode keeps its existing variable pricing.
            _watch_and_deduct(req.job_id, uid, "generate")
            charged = _job_charges.get(req.job_id, {}).get("credits_charged")
            if charged is not None:
                progress["result"] = dict(progress.get("result") or {}, credits_charged=charged)
            return
        result = progress.get("result") or {}
        if quote.get("acting"):       # film-like acting: only the lines that really got it are charged
            used = min(int(quote["acting"]), int(result.get("acting_used") or 0) * int(quote.get("acting_per_line") or 1))
            quote = dict(quote, credits=quote["credits"] - int(quote["acting"]) + used)
        balance = deduct_credits(uid, quote["credits"], "generate", req.job_id, result.get("final_duration"))
        if not debit_confirmed(balance):
            progress.update(status="error", error="Audio was generated, but payment could not be confirmed. Please contact support before retrying.")
            return
        usage_bucket(req.job_id)["shortdub_ai_settled"] = quote["ai_snapshot"]
        _job_charges[req.job_id] = {"credits_charged": quote["credits"], "balance_after": get_credits(uid) if balance is True else balance}
        progress["result"] = dict(result, credits_charged=quote["credits"])
    except Exception:
        jobs_progress[f"generate_{req.job_id}"] = {"status": "error", "error": "Audio generation could not be completed. Please contact support before retrying."}
    finally:
        finish_operation(req.job_id)


def _short_edit(job_id, operation):
    if not begin_operation(job_id):
        return JSONResponse({"error": "This project is already processing audio. Please wait for it to finish."}, status_code=409)
    try:
        return operation()
    finally:
        finish_operation(job_id)


@app.post("/api/generate")
def generate(req: GenerateRequest, request: Request):
    if _rate_limited(request, "generate", HEAVY_RATE_MAX, HEAVY_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    uid, _no_acct = _paid_uid(request)
    if _no_acct is not None:
        return _no_acct
    quote = None
    if req.tts_provider != "gemini":
        try:
            quote = _short_quote(req)
        except ValueError as ex:
            return JSONResponse({"error": customer_message(str(ex))}, status_code=400)
        payment_error = _check_short_payment(req, uid, quote)
        if payment_error is not None:
            return payment_error
    if quote is None:
        bal = get_credits(uid)
        if bal is None:
            return JSONResponse({"error": "Your credit balance could not be checked. Please try again shortly."}, status_code=503)
        min_reserve = int(_get_pricing_config().get("minReserve", 20))
        if bal < min_reserve:
            return JSONResponse({"error": customer_message(f"You need at least {min_reserve} credits to start generating audio (you have {bal}). Click your credits at the top of the page to top up.")}, status_code=402)
    _blk = _storage_block(uid, 0)
    if _blk is not None:
        return _blk          # storage full: delete finished files first (nothing is charged)
    req.elevenlabs_api_key = ELEVENLABS_API_KEY
    req.gemini_api_key = GEMINI_API_KEY
    req.inworld_api_key = INWORLD_API_KEY
    # Resolve which engine created each speaker's already-cloned voice_id
    # (never trust req.speaker_voice_engines from the client -- it isn't
    # even a field the frontend sends yet). This is intentionally NOT
    # "whatever the admin panel's Voice Engine switch currently says" --
    # see GenerateRequest.speaker_voice_engines' comment for why.
    if quote is None:
        _resolve_short_voices(req)
    req.acting = bool(quote and quote.get("acting"))         # film-like acting: decided here, never by the page
    # Keyed by job_id (not a single shared "generate" slot) so two jobs
    # running at the same time â€” two users, or two tabs â€” never overwrite
    # each other's progress/result, and credits never get charged against
    # the wrong job's character count.
    if not begin_operation(req.job_id):
        return JSONResponse({"error": "This project is already processing audio. Please wait for it to finish."}, status_code=409)
    jobs_progress[f"generate_{req.job_id}"] = {"status": "processing", "percent": 0, "result": None, "error": None}
    try:
        threading.Thread(target=_run_short_generate, args=(req, uid, quote), daemon=True).start()
    except Exception:
        finish_operation(req.job_id)
        raise
    return {"status": "started"}


@app.post("/api/regenerate_line")
def regenerate_line(req: RegenerateLineRequest, request: Request):
    if _rate_limited(request, "regenerate_line", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    guard = _job_guard(request, req.job_id, allow_empty=False)
    if guard is not None:
        return guard
    uid, error = _paid_uid(request)
    if error is not None:
        return error
    from shortdub_operations import RequestProblem, operation_path, run as run_request
    from shortdub_paths import line_audio_path
    try:
        operation_path(OUTPUT_DIR, req.job_id, getattr(req, "operation_id", None))
    except RequestProblem as ex:
        return JSONResponse(ex.payload, status_code=ex.status)
    def prepare():
        try:
            quote = _short_quote(req, regenerate=True)
        except ValueError as ex:
            raise RequestProblem(customer_message(str(ex)), 400, operation_complete=True) from None
        payment_error = _check_short_payment(req, uid, quote)
        if payment_error is not None:
            payload = json.loads(payment_error.body) if hasattr(payment_error, "body") else payment_error.content
            raise RequestProblem(payload["error"], payment_error.status_code, operation_complete=True)
        req.acting = bool(quote.get("acting"))       # film-like acting: decided here, never by the page
        return quote["credits"]
    req.acting = False
    def generate_take():
        req.elevenlabs_api_key = ELEVENLABS_API_KEY
        req.inworld_api_key = INWORLD_API_KEY
        return customer_payload(eleven_service.regenerate_line(req))
    def run():
        try:
            result = run_request(OUTPUT_DIR, req, uid, prepare,
                lambda amount, operation_id: deduct_credits(uid, amount, "regenerate", req.job_id, operation_id=operation_id),
                generate_take, lambda operation_id, outcome, amount: _short_clone_settle(uid, operation_id, outcome, amount),
                _sb_rpc, lambda: [line_audio_path(OUTPUT_DIR, req.job_id, req.segment.segment_id, "raw", ".mp3"),
                                 line_audio_path(OUTPUT_DIR, req.job_id, req.segment.segment_id, "stretched", ".wav"),
                                 OUTPUT_DIR / f"{req.job_id}_final_dubbed.mp3"])
            if result.get("status") == "success":
                _job_charges[req.job_id] = {"credits_charged": result["credits_charged"], "balance_after": result["balance_after"]}
            return result
        except RequestProblem as ex:
            return JSONResponse(ex.payload, status_code=ex.status)
        except (OSError, ValueError, TypeError):
            return JSONResponse({"error": "This request could not be saved safely. Please contact support before retrying."}, status_code=503)
    return _short_edit(req.job_id, run)

@app.post("/api/restretch_line")
def restretch_line(req: RegenerateLineRequest, request: Request):
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    # Pure editing action for the Step 5.5 Time Stretch dropdown: re-warps the
    # line's already-generated audio to its current setting, no TTS call and
    # no ElevenLabs key needed.
    return _short_edit(req.job_id, lambda: eleven_service.restretch_line(req))

@app.post("/api/remix_audio")
def remix_audio(req: RemixRequest, request: Request):
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    return _short_edit(req.job_id, lambda: eleven_service.remix_with_offsets(req))

@app.get("/api/room_profile")
def room_profile(job_id: str, request: Request):
    """How reverberant the ORIGINAL recording is (measured once, cached), and the room setting currently in use."""
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    try:
        import room_acoustics
        prof = room_acoustics.profile_for_job(job_id, OUTPUT_DIR)
        return {"profile": prof, "settings": eleven_service.ROOM_SETTINGS.get(job_id) or {"mode": "auto"},
                "last": eleven_service.ROOM_LAST.get(job_id), "enabled": bool(room_acoustics.ENABLED)}
    except Exception as ex:
        return JSONResponse({"error": "Room sound is not available for this job.", "detail": customer_message(str(ex)[:160])}, status_code=200)

def _merge_video_run(req: MergeRequest, request: Request, price):
    if _rate_limited(request, "merge_video", HEAVY_RATE_MAX, HEAVY_RATE_WINDOW_SEC):
        return JSONResponse({"error": _RATE_LIMIT_MSG}, status_code=429)
    _g = _job_guard(request, req.job_id, allow_empty=False)
    if _g:
        return _g
    uid, _no_acct = _paid_uid(request)
    if _no_acct is not None:
        return _no_acct
    bal = get_credits(uid)
    merge_cost = max(0, int(price.get("merge", max(1, int(_get_pricing_config().get("mergeCredits", 1))))))
    if price["max_total"] and bal is None:
        return JSONResponse({"error": "We could not verify your balance. Nothing was charged."}, status_code=503)
    if price["max_total"] and bal < price["max_total"]:
        plural = "s" if merge_cost != 1 else ""
        return JSONResponse({"error": f"Insufficient credits (merge costs {merge_cost} credit{plural}). Click your credits at the top of the page to buy credits."}, status_code=402)
    _sv = find_job_video(req.job_id)
    _blk = _storage_block(uid, _sv.stat().st_size if _sv is not None else 0, OUTPUT_DIR / f"{req.job_id}_final_dubbed_video.mp4")
    if _blk is not None:
        return _blk          # before anything is charged
    # Charge after a successful merge, along with successful music repairs.
    _merge_say(req.job_id, 3, "Preparing your dubbed audio...")
    video = find_job_video(req.job_id)
    # Job-scoped filename -- see the comment on CLEANUP_RETENTION_HOURS below
    # for why this used to be a single shared filename for every job on the
    # server (a real bug: two jobs finishing near each other would silently
    # overwrite each other's file) and why it now includes the job_id.
    dub = OUTPUT_DIR / f"{req.job_id}_final_dubbed.mp3"
    if video is None or not dub.exists():
        return {"error": "We couldn't find your video or dubbed audio. Please generate the dub first, then merge."}

    bg = job_background_audio(req.job_id)
    published_final = OUTPUT_DIR / f"{req.job_id}_final_dubbed_video.mp4"
    final = OUTPUT_DIR / f"merge_pending_{req.job_id}.mp4"

    # Isolate the dubbed voice from noise before it goes back into the video.
    # Never fails the merge: on any problem the original dubbed audio is used.
    # (Off by default: set CLEAN_VOICE=1 to switch it on.)
    clean_dub = OUTPUT_DIR / f"merge_clean_{req.job_id}.wav"
    if voice_clean.ENABLED:
        try:
            _vc = voice_clean.clean_voice(dub, clean_dub, OUTPUT_DIR, copy_on_keep=False)
            print(f"[voice-clean] {req.job_id}: cleaned={_vc['cleaned']} loss={_vc['loss_db']} floor={_vc.get('floor_db')} denoised={_vc.get('denoised')} {_vc['reason']}")
            if _vc["cleaned"] and clean_dub.exists() and clean_dub.stat().st_size > 1000:
                dub = clean_dub
        except Exception as _vc_ex:
            print(f"[voice-clean] {req.job_id}: skipped ({_vc_ex})")

    music_incomplete = False
    background_report = None
    if bg is not None:
        # Optionally enhance the separated background
        _merge_say(req.job_id, 8, "Preparing the background sound...")
        bg_to_use = bg
        if req.enhance_background:
            enhanced_bg = OUTPUT_DIR / f"{req.job_id}_bg_enhanced.wav"
            audio_enhance.enhance_background(req.job_id, str(bg), str(enhanced_bg))
            if enhanced_bg.exists() and enhanced_bg.stat().st_size > 0:
                bg_to_use = enhanced_bg
        # The separated background keeps a faint metallic copy of the original
        # voices; lower its voice range while the original speakers talk.
        # A steady background sound that the separator filed under "voices" (crowd, machine hum, traffic ...)
        # is rebuilt from the pauses between the speakers when it is clearly missing (never fails the merge).
        fee = price["music_each"]
        def allow_music():
            balance = get_credits(uid)
            return balance is not None and balance >= merge_cost + fee and price["music_charged"] + fee <= price["music_max"]
        def charge_music(a, b):
            if fee and not debit_confirmed(deduct_credits(uid, fee, "short_dub_music_fill", req.job_id)):
                raise RuntimeError("Music repair payment could not be verified")
            price["music_charged"] += fee
        def music_progress(done, total):
            _merge_say(req.job_id, 20 + 60 * done / max(1, total),
                       f"Rebuilding the background music under the speech: part {done + 1} of {total}. This takes about a minute per part...")
        spans = _short_speech_spans(req.job_id, bg)
        keep_music = bool(req.keep_music and price.get("music_kept", True))  # False: the quote said it cannot be restored
        _merge_say(req.job_id, 14, "Removing the original voices from the background sound...")
        # strict=False: a music hole that cannot be rebuilt stays silent instead of failing the whole merge. Only the
        # holes that were really rebuilt are charged (charge_music runs once per rebuilt hole).
        _bp = dub_background.prepare(bg_to_use, bg.parent / "vocals.wav", dub, OUTPUT_DIR,
            f"merge_{req.job_id}", spans, key=FAL_API_KEY if keep_music else "",
            gemini_key=GEMINI_API_KEY, allow=allow_music, on_filled=charge_music, preserve_music=keep_music,
            strict=False, progress=music_progress, log=lambda t: print(f"[merge-music] {req.job_id}: {t}"),
            original=video if Path(str(video)).exists() else None)
        background_report = _bp.get("music_fill")
        music_incomplete = bool((background_report or {}).get("incomplete"))
        bg_to_use = _bp["path"]
        _merge_say(req.job_id, 82, "Mixing the dubbed voice with the background...")
        # Use the same original phrase mask for reactions, so no original dialogue is reintroduced there.
        map_ = OUTPUT_DIR / f"{req.job_id}_merge_speech.json"
        map_.write_text(json.dumps(spans), encoding="utf-8")
        _rx = bg_duck.prepare_reactions(bg.parent / "vocals.wav", map_, dub, OUTPUT_DIR, f"merge_{req.job_id}")
        map_.unlink(missing_ok=True)
        mixed = OUTPUT_DIR / f"merge_mixed_{req.job_id}.wav"
        ffmpeg_utils.mix_two_audio(dub, bg_to_use, mixed, extra_audio=_rx["path"])
        _merge_say(req.job_id, 90, "Building the final video...")
        ffmpeg_utils.mux_audio_into_video(video, mixed, final)
        for _tmp in [mixed] + list(_bp["temps"]) + list(_rx["temps"]):
            try:
                _tmp.unlink()
            except Exception:
                pass
    else:
        ffmpeg_utils.mux_audio_into_video(video, dub, final)
    try:
        clean_dub.unlink()
    except Exception:
        pass
    # free-tier logo, the customer's EU "AI modified" label (ai_label.py) and the hidden AI note, in one pass
    _wm_logo, _wm_label = _wm_needed(uid), ai_label.get(uid)
    _wr = watermark.finish_video(final, logo=_wm_logo, label=_wm_label)
    marked = bool(_wr["logo"])
    if _wm_logo or _wm_label or not _wr["ok"]:
        print(f"[watermark] merge {req.job_id}: {'ok' if _wr['ok'] else 'FAILED, delivered without'} ({_wr['reason']})")

    if merge_cost and not debit_confirmed(deduct_credits(uid, merge_cost, "merge", req.job_id)):
        final.unlink(missing_ok=True)
        raise RuntimeError("The merge payment could not be confirmed. Please contact support.")
    price["merge_charged"] = merge_cost
    os.replace(final, published_final)
    return {"status": "success", "has_background": bg is not None, "enhanced": req.enhance_background,
            "watermarked": marked, "credits_charged": merge_cost + price["music_charged"],
            "music_kept": bool(price.get("music_kept", True)), "music_incomplete": music_incomplete, "background_report": background_report}

# Optional reference photos for Step 7 -- uploaded separately from the
# /api/lipsync call itself (this just saves them to disk under the job's
# id), then picked up by lipsync_service.job_reference_images() when the
# job actually runs. Kept as its own small endpoint rather than folded into
# LipSyncRequest so the JSON POST that actually starts the job stays simple.
LIPSYNC_REF_IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
LIPSYNC_REF_IMAGE_MAX = 5
LIPSYNC_REF_IMAGE_MAX_BYTES = 20 * 1024 * 1024

@app.post("/api/lipsync/reference-images")
async def lipsync_reference_images(request: Request, job_id: str = Form(...), files: List[UploadFile] = File(...)):
    if not LIPSYNC_REF_IMAGES_ENABLED:
        return JSONResponse({"error": "Reference photos are not available at the moment."}, status_code=410)
    if not LIPSYNC_ENABLED:
        return JSONResponse({"error": "Lip-sync is temporarily unavailable. Please check back soon."}, status_code=503)
    if _rate_limited(request, "lipsync", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    if find_job_video(job_id) is None:
        return JSONResponse({"error": "We couldn't find that project."}, status_code=404)

    # Replace, not append -- re-picking files in the UI shouldn't keep
    # piling old photos onto the new set.
    for old in OUTPUT_DIR.glob(f"lipsync_ref_{job_id}_*"):
        try: old.unlink()
        except Exception: pass

    saved = 0
    for f in files[:LIPSYNC_REF_IMAGE_MAX]:
        ext = LIPSYNC_REF_IMAGE_TYPES.get((f.content_type or "").lower())
        if not ext:
            continue
        data = await f.read()
        if not data or len(data) > LIPSYNC_REF_IMAGE_MAX_BYTES:
            continue
        (OUTPUT_DIR / f"lipsync_ref_{job_id}_{saved}{ext}").write_bytes(data)
        saved += 1
    if saved == 0:
        return JSONResponse({"error": "No valid photos were saved -- use JPG, PNG, or WebP, under 20MB each."}, status_code=400)
    return {"status": "ok", "count": saved}

@app.post("/api/lipsync")
def lipsync(req: LipSyncRequest, request: Request):
    guard = _job_guard(request, req.job_id, allow_empty=False)
    if guard is not None:
        return guard
    if not LIPSYNC_ENABLED:
        return JSONResponse({"error": "Lip-sync is temporarily unavailable. Please check back soon."}, status_code=503)
    if _rate_limited(request, "lipsync", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, error = _paid_uid(request)
    if error is not None:
        return error
    from shortdub_operations import RequestProblem
    from lipsync_operations import paths, work, run as run_intent
    try:
        paths(OUTPUT_DIR, req.job_id, getattr(req, "operation_id", None))
    except RequestProblem as ex:
        return JSONResponse(ex.payload, status_code=ex.status)
    def execute():
        try:
            video = find_job_video(req.job_id)
            if video is None:
                raise RequestProblem("We couldn't find your original video. Please upload it again.", 404, operation_complete=True)
            resolution = lipsync_res(req.resolution)
            watermark = _wm_needed(uid)
            label = ai_label.get(uid)
            photos = sorted(OUTPUT_DIR.glob(f"lipsync_ref_{req.job_id}_*")) if LIPSYNC_REF_IMAGES_ENABLED else []
            fingerprint = work(req, resolution, [video, OUTPUT_DIR / f"{req.job_id}_final_dubbed.mp3", *photos], watermark, label)
            def prepare():
                try:
                    duration = ffmpeg_utils.get_media_duration(video)
                except Exception:
                    raise RequestProblem("Could not determine this video's length. Please try again.", 503, operation_complete=True) from None
                if not duration or duration <= 0 or not math.isfinite(duration):
                    raise RequestProblem("Could not determine this video's length. Please try again.", 503, operation_complete=True)
                if duration < LIPSYNC_MIN_SEC or duration > LIPSYNC_MAX_SEC:
                    raise RequestProblem(f"Lip-sync only works on clips between {LIPSYNC_MIN_SEC} and {LIPSYNC_MAX_SEC} seconds.", 413, operation_complete=True)
                blocked = _storage_block(uid, video.stat().st_size, OUTPUT_DIR / f"{req.job_id}_final_lipsync.mp4")
                if blocked is not None:
                    payload = json.loads(blocked.body) if hasattr(blocked, "body") else blocked.content
                    raise RequestProblem(payload["error"], blocked.status_code, operation_complete=True)
                if LIPSYNC_TEST_MODE:
                    return 0
                cost = max(1, round(duration * lipsync_rate(_get_pricing_config().get("lipsyncCreditsPerSec", 10), resolution)))
                balance = get_credits(uid)
                if not debit_confirmed(balance):
                    raise RequestProblem("Your balance could not be checked. No generation has started.", 503)
                if balance < cost:
                    raise RequestProblem("You do not have enough credits for lip-sync. Add credits and start a new take.", 402, operation_complete=True)
                return cost
            def launch(receipt):
                jobs_progress[f"lipsync_{req.job_id}"] = {"status": "processing", "percent": 5, "message": "Preparing...",
                    "error": None, "result": None, "generation_id": None, "operation_id": receipt.stem, "operation_complete": False}
                def worker():
                    from lipsync_operations import finish
                    try:
                        # Admin-configurable (Lip-sync tab): "wan3" (direct Alibaba, the default) or "topview".
                        _lip_provider_cfg = _get_pricing_config().get("lipsyncProvider")
                        _lip_provider = _lip_provider_cfg if _lip_provider_cfg in ("topview", "wan3", "eleven") else "wan3"
                        lipsync_service.lipsync_worker(req.job_id, _lip_provider, "lipsync-2", ELEVENLABS_API_KEY, "", FAL_API_KEY,
                            DASHSCOPE_API_KEY, DASHSCOPE_WORKSPACE_ID, DASHSCOPE_REGION, resolution, watermark, TOPVIEW_API_KEY,
                            ai_label=label)
                    finally:
                        progress = jobs_progress.get(f"lipsync_{req.job_id}", {})
                        try:
                            refund_cb = None if LIPSYNC_TEST_MODE else (
                                lambda amount, operation_id: _ld_refund(uid, amount, req.job_id, operation_id, "lipsync-no-video"))
                            state = finish(receipt, OUTPUT_DIR, progress, refund=refund_cb)
                            if state == "unknown":
                                progress.update(status="error", error="The lip-sync result could not be confirmed. Please contact support before starting another take.")
                            progress.update(operation_id=receipt.stem, operation_complete=state in ("done", "failed"))
                        except Exception:
                            progress.update(status="error", error="The lip-sync result could not be saved safely. Please contact support before retrying.",
                                            operation_id=receipt.stem, operation_complete=False)
                try:
                    threading.Thread(target=worker, daemon=True).start()
                except Exception:
                    jobs_progress[f"lipsync_{req.job_id}"] = {"status": "error", "percent": 0,
                        "error": "The lip-sync request could not be confirmed. Please contact support before retrying.", "operation_complete": False}
                    raise
            return run_intent(OUTPUT_DIR, req, uid, fingerprint, prepare,
                lambda amount, operation_id: deduct_credits(uid, amount, "lipsync", req.job_id, operation_id=operation_id),
                launch, jobs_progress.get(f"lipsync_{req.job_id}"), _sb_rpc, LIPSYNC_TEST_MODE)
        except RequestProblem as ex:
            return JSONResponse(ex.payload, status_code=ex.status)
        except (OSError, ValueError, TypeError):
            return JSONResponse({"error": "The lip-sync request could not be saved safely. Please contact support before retrying."}, status_code=503)
    return _short_edit(req.job_id, execute)

@app.get("/api/progress/lipsync/{job_id}")
def lipsync_progress(job_id: str, request: Request):
    guard = _job_guard(request, job_id)
    if guard is not None:
        return guard
    progress = jobs_progress.get(f"lipsync_{job_id}")
    if progress is None:
        from lipsync_operations import saved_progress
        progress = saved_progress(OUTPUT_DIR, job_id)
    return _public_progress(progress or {"status": "not_found"})

@app.get("/api/usage/{job_id}")
def usage(job_id: str, request: Request):
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    # Customers only ever see credits. The provider-side counters (tokens, characters, dollar cost) stay
    # inside usage_bucket() for the admin reports and are never sent to the browser.
    # "Credits used for this dubbing" is the real total of this project's credit history (every charge minus every
    # refund), read from the same history the Account page shows. The in-memory record only remembers the last
    # single charge, so it is just the fallback when the history cannot be read.
    import job_usage
    shown = dict(_job_charges.get(job_id, {}))
    real = job_usage.for_job(_current_uid(request), job_id, SUPABASE_URL, SUPABASE_SERVICE_KEY)
    if real is not None:
        shown.update(real)
    return shown

@app.get("/api/download/{filename}")
def download(filename: str, request: Request):
    # Only finished outputs ("<job id>_final_....") are ever served here, and
    # only to the user they belong to (was: any file name in OUTPUT_DIR, for
    # anyone, even without a login when the name ended in .mp4).
    if not _is_final_output(OUTPUT_DIR / filename):
        return JSONResponse({"error": "not found"}, status_code=404)
    _g = _job_guard(request, _job_id_from_output_path(OUTPUT_DIR / filename), allow_empty=False)
    if _g:
        return _g
    # Basic path-traversal guard. This was harmless before (files only ever
    # lived a few hours and had one shared name), but final outputs now
    # persist for up to CLEANUP_FINAL_OUTPUT_DAYS days, so it's worth closing
    # off "../" style filenames before they reach the filesystem.
    if "/" in filename or "\\" in filename or ".." in filename:
        return JSONResponse({"error": "not found"}, status_code=404)
    p = OUTPUT_DIR / filename
    if not p.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p, filename=filename)
@app.get("/api/segment_audio/{job_id}/{segment_id}")
def segment_audio(job_id: str, segment_id: str, request: Request):
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    if _bad_segment_id(segment_id): return JSONResponse({"error": "bad id"}, status_code=400)
    for ext, mt2 in ((".wav", "audio/wav"), (".mp3", "audio/mpeg")):
        p = line_audio_path(OUTPUT_DIR, job_id, segment_id, "stretched", ext)
        if p.exists():
            fr = FileResponse(p, media_type=mt2); fr.headers["Cache-Control"] = "no-store"; return fr
    return JSONResponse({"error": "not found"}, status_code=404)

@app.post("/api/cleanup_voices")
def cleanup_voices(request: Request, payload: dict = {}):
    if _rate_limited(request, "cleanup_voices", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    _g = _job_guard(request, payload.get("job_id") or "")
    if _g:
        return _g
    # Some flows (new project / reset) call this with keep: [] -- meaning
    # "wipe every Cloned_/Custom_ voice in the account". That must never be
    # allowed to sweep away a voice ANY user has saved to their library
    # (user_voices), since the ElevenLabs account is shared across every
    # user of this app, not scoped to whoever's session triggered cleanup.
    # Fail CLOSED: if we can't confirm the current saved-voice list (the
    # migration not run yet, or a transient Supabase problem), skip this
    # cleanup pass entirely rather than risk permanently deleting a paying
    # user's named, saved voice -- a few extra temp voices lingering an
    # extra cycle is cheap and harmless; deleting someone's saved voice by
    # mistake is not.
    keep = list(payload.get("keep") or [])
    try:
        keep.extend(_all_saved_voice_ids())
    except Exception as ex:
        print(f"[cleanup_voices] SKIPPED sweep -- could not verify saved voice list: {ex}")
        return {"deleted": 0, "errors": ["cleanup skipped: could not verify the saved-voice list (has the user_voices migration been run?)"]}
    result = eleven_service.cleanup_cloned_voices(ELEVENLABS_API_KEY, keep)
    # Also sweep Inworld -- unconditionally, not gated on the current admin
    # Voice Engine switch, since a voice created under Inworld while the
    # switch was pointed there still needs cleaning up even after Ali
    # flips back to ElevenLabs. No-ops harmlessly if INWORLD_API_KEY was
    # never set (see inworld_service.cleanup_cloned_voices).
    inworld_result = inworld_service.cleanup_cloned_voices(INWORLD_API_KEY, keep)
    result = {
        "deleted": int(result.get("deleted", 0)) + int(inworld_result.get("deleted", 0)),
        "errors": list(result.get("errors", [])) + list(inworld_result.get("errors", [])),
    }
    # Also remove this job's downloadable voice sample file(s) -- but ONLY
    # when the caller explicitly asks for it via wipe_samples: true (a real
    # "start fresh" moment: the ðŸ§¹ clean-old-clones button, or a workspace
    # reset). This must NOT happen on the routine after-every-clone
    # auto-cleanup call app.js fires to protect the shared ElevenLabs/Inworld
    # quota (see confirmCloning's wrapper) -- that call passes this same
    # job_id moments after /api/clone just wrote these exact sample files,
    # so wiping them here deleted the Download button's file before the user
    # ever got a chance to click it. Confirmed via Railway logs 2026-09-28:
    # POST /api/clone and POST /api/cleanup_voices for the same job_id landed
    # in the same instant, and the very next requests were 404s on
    # /api/download_voice_sample for that job. keep (above) only protects
    # voice IDs at the provider level -- it has no bearing on these local
    # sample files, so it can't be used to distinguish the two cases; an
    # explicit flag is the only reliable way.
    job_id = payload.get("job_id") or ""
    if job_id and payload.get("wipe_samples"):
        try:
            safe_job = "".join(c for c in job_id if c.isalnum() or c in "_-")
            for p in OUTPUT_DIR.glob(f"voice_sample_{safe_job}_*.wav"):
                try:
                    p.unlink()
                except Exception:
                    pass
        except Exception:
            pass
    return result

@app.get("/api/download_voice_sample/{job_id}/{speaker}")
def download_voice_sample(job_id: str, speaker: str, request: Request):
    _g = _job_guard(request, job_id, allow_empty=False)
    if _g:
        return _g
    """Serves the isolated voice sample used to create a speaker's clone â€”
    NOT the ElevenLabs voice model itself (ElevenLabs does not allow exporting
    cloned voices at all). This is the reference recording assembled from the
    user's own video before upload, kept only until this job's cleanup_voices
    call (new project / reset / explicit cleanup)."""
    safe_speaker = "".join(c for c in speaker if c.isalnum()).strip() or "speaker"
    safe_job = "".join(c for c in job_id if c.isalnum() or c in "_-")
    p = OUTPUT_DIR / f"voice_sample_{safe_job}_{safe_speaker}.wav"
    if not p.exists():
        return JSONResponse({"error": "This voice sample is no longer available."}, status_code=404)
    return FileResponse(p, media_type="audio/wav", filename=f"{speaker}_voice_sample.wav")

@app.post("/api/upload_custom_voice")
async def upload_custom_voice(request: Request, file: UploadFile = File(...), speaker: str = Form("Speaker 1"), job_id: str = Form(""),
                              for_text_voice: str = Form(""), sample_language: str = Form(""), voice_consent: str = Form("")):
    uid = _current_uid(request)
    if not uid: return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    _g = _job_guard(request, job_id)
    if _g:
        return _g
    # Text to voice (text_voice.py) always speaks with Inworld, so its own-voice clone is made there whatever the Voice Engine switch
    # says. The sample may be in any of the app's languages (or a recording from the page) and then gets the Arabic accent.
    for_text = for_text_voice.strip().lower() in ("true", "1", "yes", "on")
    sample_lang = "ar"
    if for_text:
        if voice_consent.strip().lower() not in ("true", "1", "yes", "on"):
            return JSONResponse({"error": "Please confirm that this is your own voice or that you have permission to use it."}, status_code=400)
        try:
            sample_lang = text_voice.clean_language(sample_language or "ar")
        except ValueError as ex:
            return JSONResponse({"error": str(ex)}, status_code=400)
    # Which engine will actually create this voice -- resolved BEFORE the
    # authorize gate (used to be after) so the gate's ElevenLabs shared-quota
    # check only applies when ElevenLabs is actually the engine being used;
    # also feeds the cost check below so it uses THIS engine's own rate --
    # same reasoning as /api/clone above.
    engine = "inworld" if for_text else _active_voice_engine()
    ok, plan_or_error = _authorize_new_clones(uid, 1, engine=engine)
    if not ok:
        return JSONResponse({"error": customer_message(plan_or_error)}, status_code=402)
    nm = (file.filename or "").lower()
    if not nm.endswith((".mp3", ".wav", ".webm", ".ogg", ".m4a") if for_text else (".mp3", ".wav")):
        return {"error": "Only MP3, WAV or a recording made on this page can be used." if for_text else "Only MP3 or WAV files are allowed."}
    data = await file.read()
    if len(data) > 10 * 1024 * 1024: return {"error": "File too large (max 10 MB / 20 seconds)."}
    # Uploading a custom voice hits the same ElevenLabs POST /v1/voices/add
    # endpoint -- and the same paid voice-creation quota -- as "Clone Selected
    # Voices" in /api/clone above, so charge it the same admin-configurable
    # price (cloneCredits). Checked up front so a low balance is rejected
    # before spending provider quota; debited after local upload validation
    # and returned if no voice is delivered.
    cfg = _get_pricing_config()
    from credit_billing import credit_amount
    try:
        clone_cost = credit_amount(cfg.get("inworldCloneCredits" if engine == "inworld" else "cloneCredits", 5))
    except ValueError:
        return JSONResponse({"error": "The cloning price is unavailable. Please try again later."}, status_code=503)
    bal = get_credits(uid)
    if bal is not None and bal < clone_cost:
        plural = "s" if clone_cost != 1 else ""
        return JSONResponse({"error": customer_message(f"Insufficient credits (creating a custom voice costs {clone_cost} credit{plural}). Click your credits at the top of the page to buy credits.")}, status_code=402)
    import uuid as _u
    tmp = OUTPUT_DIR / f"custom_upload_{_u.uuid4().hex}.bin"
    tmp.write_bytes(data)
    debit_id = str(_u.uuid4())
    balance = deduct_credits(uid, clone_cost, "custom_voice", job_id or None, operation_id=debit_id)
    if not debit_confirmed(balance):
        tmp.unlink(missing_ok=True)
        if balance is None:
            _short_clone_settle(uid, debit_id, "cancelled", clone_cost)
        message = "Not enough credits to clone this voice." if balance is False else "We couldn't confirm the payment. No voice was cloned; please try again later."
        return JSONResponse({"error": message, "operation_id": debit_id}, status_code=402 if balance is False else 503)
    try:
        if engine == "inworld":
            res = inworld_service.add_custom_voice(job_id or "custom", speaker, tmp, INWORLD_API_KEY,
                                                   **({"language_code": sample_lang} if for_text else {}))
        else:
            res = eleven_service.add_custom_voice(job_id or "custom", speaker, tmp, ELEVENLABS_API_KEY)
    except Exception as e:
        from user_errors import friendly_error as _fe
        res = "ERROR: " + _fe(e, "custom voice")
    finally:
        try: tmp.unlink()
        except Exception: pass
    if not isinstance(res, str) or not res.strip() or res.startswith("ERROR"):
        settled = _short_clone_settle(uid, debit_id, "failed", clone_cost)
        refunded = clone_cost if settled is not None else 0
        return {"error": (f"The voice could not be cloned. We refunded {refunded} credits." if refunded else
                          "The voice could not be cloned. Your refund is pending and will be retried automatically."), "credits_charged": clone_cost-refunded,
                "credits_refunded": refunded, "refund_pending": clone_cost-refunded, "operation_id": debit_id}
    _short_clone_settle(uid, debit_id, "delivered", 0)
    _save_user_voice(uid, res, speaker, "", job_id or "")
    if engine == "inworld":
        _tag_voice_engine(res, engine)
    _increment_clone_usage(uid, 1)
    preparing = False
    if for_text and sample_lang != "ar":
        text_voice.localize_later(res)          # the Arabic accent, about two minutes, in the background
        preparing = True
    return {"status": "success", "voice_id": res, "credits_charged": clone_cost, "credits_refunded": 0, "operation_id": debit_id,
            **({"preparing": True} if preparing else {})}

def account_summary(request: Request):
    uid = _current_uid(request)
    if not uid: return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    credits = get_credits(uid)
    if credits is None:
        credits = int(_get_pricing_config().get("freeCredits", 100))
    return {"credits": credits, "purchases": [], "spends": []}

@app.get("/account")
def account_page():
    # Same uiStyle injection as home() above, plus the no-cache header that
    # route already had and this one was previously missing (so an admin's
    # uiStyle flip -- or any future account.html change -- shows up without
    # needing a hard refresh, matching app.js/index.html/styles.css's
    # existing no-cache treatment).
    html = (BASE_DIR / "account.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


# ===== USAGE RECORDING: log every credit deduction to credit_spends =====
def _record_spend(uid, action, credits, job_id=None, generated_seconds=None):
    try:
        body = {"uid": uid, "action": action, "job_id": job_id, "credits": credits}
        # generated_seconds: duration (seconds) of the final dubbed audio this
        # spend represents â€” only set for "generate" jobs. Requires the
        # credit_spends table to have a generated_seconds numeric column
        # (see the ALTER TABLE note this was introduced with).
        if generated_seconds is not None:
            body["generated_seconds"] = round(float(generated_seconds), 2)
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/credit_spends",
            data=json.dumps(body).encode("utf-8"),
            headers={"apikey": SUPABASE_SERVICE_KEY, "Content-Type": "application/json", "Prefer": "return=minimal"},
            method="POST")
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass
# Debit history is written atomically by lisan_atomic_debit.
threading.Thread(target=_credit_recovery, daemon=True, name="credit-recovery").start()




# ===== SUBTITLE FILE -> CORRECTS THE TRANSCRIPT (short dub page; the long dub has its own route above) =====
class SubsAlignRequest(BaseModel):
    source_language: str = "en"
    @field_validator("source_language")
    @classmethod
    def _source_ok(cls, value):
        return source_jobs.validate(value)
    text: str = ""
    filename: str = ""
    mode: str = "auto"
    add_missed: bool = False
    segments: List[dict] = []


@app.post("/api/subs/align")
async def subs_align_route(body: SubsAlignRequest, request: Request):
    """The editor sends its lines and the text of the user's English subtitle file; the answer is the same lines with
    the subtitle's wording in them (see subs_align.py: matched by the words, so a subtitle of a whole film with another
    clock works). Nothing is stored and nothing is charged."""
    if not _current_uid(request) and not _is_logged_in(request):
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if len(body.segments) > 3000 or len(body.text) > subs_align.MAX_CHARS:
        return JSONResponse({"error": customer_message(subs_align.reason_message("too_big")), "reason": "too_big"}, status_code=400)
    ok, info = subs_align.check_file(body.text, body.filename, source_language=body.source_language)
    if not ok:
        return JSONResponse({"error": customer_message(subs_align.reason_message(info, body.source_language)), "reason": info}, status_code=400)
    rows = [r for r in body.segments if isinstance(r, dict)]
    new_rows, rep = await asyncio.to_thread(subs_align.correct_rows, rows, body.text, body.filename, body.mode, body.add_missed, source_language=body.source_language)
    if not rep.get("ok"):
        return JSONResponse({"error": customer_message(subs_align.reason_message(rep.get("reason"), body.source_language)), "reason": rep.get("reason")}, status_code=400)
    return {"ok": True, "segments": new_rows, "report": rep}


# ===== DUB LONG VIDEO (videos of several minutes; see longdub_service.py) =====
# Everything heavy lives in longdub_service.py; this block only wires it to
# this app's credits, e-mail and pricing settings and exposes the routes.
# Every /api/longdub/<id> route checks the job belongs to the logged-in user.
_ld_email_last = {"reason": ""}      # why the last long-dub e-mail was not sent (shown in the event log)


def _send_plain_email(to_email, subject, body_text):
    """Same Resend call as _send_expiry_email / /api/contact, for any subject
    and text. Silently does nothing when RESEND_API_KEY isn't set."""
    if not RESEND_API_KEY:
        _ld_email_last["reason"] = "RESEND_API_KEY is not set on the server"
        print("[longdub] e-mail not sent: RESEND_API_KEY is not set")
        return False
    if not to_email:
        _ld_email_last["reason"] = "no e-mail address was found for this user"
        print("[longdub] e-mail not sent: no address found for the user")
        return False
    payload = json.dumps({
        "from": "Lisan AI <noreply@lisanai.org>",
        "to": [to_email],
        "subject": subject,
        "text": body_text,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "LisanAI-Backend/1.0 (+https://lisanai.org)",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            try:
                service_usage_monitor.record_resend_usage(_resend_quota_header(r))
            except Exception:
                pass
            if r.status in (200, 201):
                return True
            _ld_email_last["reason"] = f"Resend answered HTTP {r.status}"
            return False
    except Exception as ex:
        detail = str(ex)
        try:
            detail += " " + ex.read().decode("utf-8", "ignore")[:200]     # the answer Resend gave (HTTPError)
        except Exception:
            pass
        _ld_email_last["reason"] = f"Resend send failed: {detail}"[:300]
        print(f"[longdub] Resend send failed: {detail}")
        return False


# ==================== GETTING-STARTED EMAILS (onboarding.py, 1.108.0) ====================
# Only for people who ticked "Send me tips for getting started"; at most three emails, only while they have not made
# anything yet. Off until the admin switch is turned on (Activity tab).

def _onboarding_opt_in(access_token, lang):
    """Records the ticked box for the account behind this login (its id and creation time come from Supabase)."""
    try:
        req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/user", headers={"Authorization": f"Bearer {access_token}", "apikey": SUPABASE_ANON_KEY})
        with urllib.request.urlopen(req, timeout=10) as r:
            u = json.load(r)
        created = None
        try:
            from datetime import datetime
            created = datetime.fromisoformat(str(u.get("created_at")).replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
        if u.get("id"):
            onboarding.opt_in(u["id"], created, "ar" if lang == "ar" else "en")
    except Exception as ex:
        print(f"[onboarding] opt-in not recorded: {ex}")


def _send_html_email(to_email, subject, body_html, body_text, unsubscribe_url=""):
    """Resend, like _send_plain_email, with an HTML body, replies going to the contact address and a one-click
    unsubscribe header (mail programs show their own "Unsubscribe" button for it)."""
    if not RESEND_API_KEY or not to_email:
        return False
    msg = {"from": "Lisan AI <noreply@lisanai.org>", "to": [to_email], "subject": subject, "html": body_html, "text": body_text,
           "reply_to": CONTACT_TO_EMAIL}
    if unsubscribe_url:
        msg["headers"] = {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    try:
        req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(msg).encode("utf-8"), method="POST",
                                     headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json",
                                              "User-Agent": "LisanAI-Backend/1.0 (+https://lisanai.org)"})
        with urllib.request.urlopen(req, timeout=10) as r:
            try:
                service_usage_monitor.record_resend_usage(_resend_quota_header(r))
            except Exception:
                pass
            return r.status in (200, 201)
    except Exception as ex:
        print(f"[onboarding] Resend send failed: {ex}")
        return False


def _onboarding_made_something(uid):
    """True once the account has paid for any step, has a Text to voice project or a long dub; None if unknown."""
    try:
        if longdub_service.list_jobs_for_uid(uid):
            return True
        if (text_voice.admin_summary().get(str(uid)) or {}).get("projects"):
            return True
    except Exception:
        pass
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    try:
        req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/credit_spends?uid=eq.{uid}&credits=gt.0&select=action&limit=1",
                                     headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(req, timeout=10) as r:
            return bool(json.load(r))
    except Exception as ex:
        print(f"[onboarding] could not check {uid}: {ex}")
        return None


def _onboarding_credits(uid):
    try:
        c = get_credits(uid)
        return c if isinstance(c, int) and not isinstance(c, bool) else None
    except Exception:
        return None


def _onboarding_loop():
    while True:
        try:
            if onboarding.enabled():
                c = onboarding.run(_send_html_email, _onboarding_made_something, _email_for_uid, _onboarding_credits)
                if c["sent"] or c["failed"]:
                    print(f"[onboarding] sent {c['sent']}, failed {c['failed']}, skipped {c['skipped']}")
        except Exception as ex:
            print(f"[onboarding] round failed: {ex}")
        keep_awake.sleep(3600)


threading.Thread(target=_onboarding_loop, daemon=True, name="onboarding-emails").start()


_UNSUB_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lisan AI</title></head><body style="margin:0;background:#f5f6fb;font-family:'Segoe UI',Arial,sans-serif;color:#1f2937;">
<div style="max-width:520px;margin:60px auto;background:#fff;border-radius:14px;padding:32px;text-align:center;box-shadow:0 2px 10px rgba(26,35,126,.08);">
<img src="/logo.png" width="56" height="56" alt="Lisan AI" style="border-radius:12px;"><h2 style="color:#1a237e;">%s</h2><p>%s</p>
<p dir="rtl" style="margin-top:18px;"><b style="color:#1a237e;">%s</b><br>%s</p><p><a href="/" style="color:#c9952b;font-weight:700;">lisanai.org</a></p></div></body></html>"""


@app.get("/unsubscribe")
def onboarding_unsubscribe_page(u: str = "", t: str = ""):
    """The link in every getting-started email. One click: no more of these emails."""
    if not onboarding.check_token(u, t):
        return HTMLResponse(_UNSUB_PAGE % ("This link is not valid", "Please use the newest email, or switch the emails off on your Account page.",
                                           "هذا الرابط غير صالح", "يُرجى استخدام أحدث رسالة، أو إيقاف الرسائل من صفحة حسابك."), status_code=400)
    onboarding.opt_out(u)
    return HTMLResponse(_UNSUB_PAGE % ("You are unsubscribed", "You will get no more getting-started emails from Lisan AI. Emails about your own projects (for example “your long dub is ready”) still arrive.",
                                       "تم إلغاء اشتراكك", "لن تصلك بعد الآن رسائل نصائح البدء من Lisan AI. أما الرسائل الخاصة بمشاريعك (مثل «الدبلجة الطويلة جاهزة») فتصلك كالمعتاد."))


@app.post("/unsubscribe")
def onboarding_unsubscribe_oneclick(u: str = "", t: str = ""):
    """One-click unsubscribe from the mail program's own button (List-Unsubscribe-Post)."""
    if onboarding.check_token(u, t):
        onboarding.opt_out(u)
        return {"ok": True}
    return JSONResponse({"error": "invalid"}, status_code=400)


class OnboardingPrefs(BaseModel):
    tips: bool = False
    lang: str = ""


@app.get("/api/onboarding/prefs")
def onboarding_prefs_get(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    return {"tips": onboarding.wants(uid)}


@app.post("/api/onboarding/prefs")
def onboarding_prefs_post(body: OnboardingPrefs, request: Request):
    """The Account page switch. Turning it on later only sends the emails that are still due (accounts up to 10 days old)."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "onboarding_prefs", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": "Too many requests. Please wait a moment."}, status_code=429)
    ok = onboarding.opt_in(uid, None, "ar" if body.lang == "ar" else "en") if body.tips else onboarding.opt_out(uid)
    if not ok:
        return JSONResponse({"error": "This setting could not be saved. Please try again."}, status_code=503)
    return {"tips": onboarding.wants(uid)}


class EmailPrefs(BaseModel):
    ready: bool = True


@app.get("/api/email/prefs")
def email_prefs_get(request: Request):
    """1.117.1: the Account page switch for the two "ready" emails (a finished long dub, finished corrections)."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    return {"ready": email_prefs.wants_ready(uid)}


@app.post("/api/email/prefs")
def email_prefs_post(body: EmailPrefs, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "email_prefs", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": "Too many requests. Please wait a moment."}, status_code=429)
    if not email_prefs.set_ready(uid, bool(body.ready)):
        return JSONResponse({"error": "This setting could not be saved. Please try again."}, status_code=503)
    return {"ready": email_prefs.wants_ready(uid)}


@app.get("/api/admin/onboarding")
def admin_onboarding_get(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return onboarding.stats()


class AdminOnboarding(BaseModel):
    enabled: bool = False


@app.post("/api/admin/onboarding")
def admin_onboarding_post(body: AdminOnboarding, request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    onboarding.set_enabled(body.enabled)
    return onboarding.stats()


@app.get("/api/admin/onboarding/preview")
def admin_onboarding_preview(request: Request, step: int = 1, lang: str = "ar"):
    """One email exactly as it is sent (with 100 credits as the example balance), for the admin's preview."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    subject, body_html, _ = onboarding.render(step if step in onboarding.STEPS else 1, "ar" if lang == "ar" else "en", "", 100)
    return {"subject": subject, "html": body_html}


@app.get("/api/admin/seed_acting")
def admin_seed_acting_get(request: Request):
    """Film-like acting (1.111.0): the switch, the price per line and whether the keys it needs are set."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {**seed_acting.settings(), "ready": seed_acting.ready(FAL_API_KEY, GEMINI_API_KEY)}


class AdminSeedActing(BaseModel):
    on: bool = False
    per_line: int = 1
    shout: Optional[bool] = None      # 1.119.0: act the shouted lines of a long dub like the original (None = leave as it is)


@app.post("/api/admin/seed_acting")
def admin_seed_acting_post(body: AdminSeedActing, request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    st = seed_acting.set_settings(on=body.on, per_line=body.per_line, shout=body.shout)
    return {**st, "ready": seed_acting.ready(FAL_API_KEY, GEMINI_API_KEY)}


@app.get("/api/admin/short_design")
def admin_short_design_get(request: Request):
    """Which design the short-dub page shows (1.113.0)."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return short_design.settings()


class AdminShortDesign(BaseModel):
    new: bool = False


@app.post("/api/admin/short_design")
def admin_short_design_post(body: AdminShortDesign, request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return short_design.set_settings(body.new)


def _picture_num(value, default):
    import math
    try:
        n = float(value)
        return max(0.0, n) if not isinstance(value, bool) and math.isfinite(n) else float(default)
    except (TypeError, ValueError, OverflowError):
        return float(default)


def _ld_pricing():
    cfg = _get_pricing_config()
    # Long dubs always use Inworld (cloning there is unlimited, so every
    # speaker is cloned fresh and the copy is deleted when the job ends) --
    # so its rates apply whatever the admin's Voice Engine switch says.

    def _num(v, d):
        try:
            return float(v) if v is not None else float(d)
        except (TypeError, ValueError):
            return float(d)

    return {
        "fee": int(_num(cfg.get("transcribeCredits"), 3)),
        "analysis_per_min": _num(cfg.get("longDubAnalysisPerMin"), 2),
        # flat server-time fee per long dub, paid with the analysis (see longdub_service.compute_estimate)
        "flat": int(_num(cfg.get("longDubFlatCredits"), 10)),
        "chars_per_credit": int(_num(cfg.get("inworldCharsPerCredit"), 60)) or 60,
        "clone_credits": int(_num(cfg.get("inworldCloneCredits"), 5)),
        "merge_credits": int(_num(cfg.get("mergeCredits"), 1)),
        # The longest video is the longest one the speaker check can listen to (one number in speaker_vote_live, 60 minutes);
        # old persisted ten-minute settings no longer cap uploads.
        "max_min": longdub_service.speaker_vote_live.ENGINE_MAX_MIN,
        # the speaker check: two extra listening requests per video (measured about $0.05 for 7.8 minutes), flat + per minute
        "speaker_check_flat": int(_num(os.environ.get("SPEAKER_CHECK_FLAT_CREDITS"), longdub_service.SPEAKER_CHECK_FLAT)),
        "speaker_check_per_min": _num(os.environ.get("SPEAKER_CHECK_CREDITS_PER_MIN"), longdub_service.SPEAKER_CHECK_PER_MIN),
        # the second listen (speech_second.py): the whole voice track is listened to once more, flat + per minute
        "speech_check_flat": int(_num(os.environ.get("SPEECH_CHECK_FLAT_CREDITS"), longdub_service.SPEECH_CHECK_FLAT)),
        "speech_check_per_min": _num(os.environ.get("SPEECH_CHECK_CREDITS_PER_MIN"), longdub_service.SPEECH_CHECK_PER_MIN),
        # shortening lines that are too long for their time (with a meaning check): a reserve per minute in the dubbing price,
        # 1 credit per line actually shortened, the rest given back
        "shorten_per_min": _num(os.environ.get("SHORTEN_CREDITS_PER_MIN"), longdub_service.SHORTEN_PER_MIN),
        "picture_flat": int(_picture_num(os.environ.get("PICTURE_FLAT_CREDITS"), PICTURE_FLAT_CREDITS)),
        "picture_per_min": _picture_num(os.environ.get("PICTURE_CREDITS_PER_MIN"), PICTURE_CREDITS_PER_MIN),
        # lip-sync: same per-second price as Step 7, and its own length limit
        "lipsync_per_sec": _num(cfg.get("lipsyncCreditsPerSec"), 40),
        "lipsync_max_min": _num(cfg.get("longDubLipsyncMaxMin"), 3),
        # the admin's lip-sync provider (Lip-Sync tab): lip-sync only uses it for its clips (1.115.0)
        "lipsync_provider": cfg.get("lipsyncProvider") if cfg.get("lipsyncProvider") in ("topview", "wan3", "eleven") else "wan3",
        # music repair (music_fill.py): credits per hole in the kept music that the AI model fills; only holes really filled are charged
        "music_fill_credits": int(_num(cfg.get("musicFillCredits"), os.environ.get("MUSIC_FILL_CREDITS", 10) or 10)),
    }


def _ld_charge(uid, amount, action, job_id, seconds=None, operation_id=None):
    """A long-video charge. The operation ID saved in the job makes a repeat return the earlier receipt."""
    return deduct_credits(uid, int(amount), action, job_id, None, operation_id)


def _ld_refund(uid, amount, job_id, debit_id=None, key=None):
    """Returns a confirmed receipt, or None. With the ID of the original charge the refund can be repeated safely
    (and is repeated in the background if the reply is lost); without it (a job paid before IDs existed) it is the
    older single grant. The history row is written only after the grant is confirmed."""
    import longdub_billing
    amount = int(amount)
    if amount <= 0:
        return True
    if debit_id:
        return longdub_billing.settle(_sb_rpc, DATA_DIR, uid, amount, debit_id, key or "refund")
    return longdub_billing.legacy(_sb_rpc, _record_spend, uid, amount, job_id)


def _longdub_refund_recovery():
    import longdub_billing
    while True:
        try:
            longdub_billing.reconcile(_sb_rpc, DATA_DIR)
            for picture_job in list(longdub_service._JOBS.values()):
                if picture_job.get("picture_refund_pending") and not picture_job.get("picture_refund_done"):
                    with longdub_service._lock_for(picture_job["id"]):
                        longdub_service._picture_refund(picture_job)
        except Exception:
            print("[credits] long-video refund recovery will retry later")
        keep_awake.sleep(60)


threading.Thread(target=_longdub_refund_recovery, daemon=True, name="longdub-refund-recovery").start()


def _ld_email_address(uid):
    """The user's e-mail: the profiles table first, then the sign-in account
    itself (Supabase auth), so a missing profile e-mail can't silence a job's mail."""
    addr = _email_for_uid(uid)
    if addr:
        return addr
    if uid and SUPABASE_URL and SUPABASE_SERVICE_KEY:
        try:
            import urllib.parse as _uparse
            req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/admin/users/{_uparse.quote(str(uid), safe='')}",
                                         headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
            with urllib.request.urlopen(req, timeout=10) as r:
                addr = (json.load(r).get("email") or "").strip() or None
            if addr:
                print("[longdub] profile had no e-mail; used the sign-in account's address")
            return addr
        except Exception as ex:
            print(f"[longdub] could not look up the user's e-mail: {ex}")
    return None


def _ld_email(uid, subject, text):
    _ld_email_last["reason"] = ""
    return _send_plain_email(_ld_email_address(uid), subject, text)


# ---- Permanent record of every step (table long_dub_events, SQL sent with
# v1.52.0). Written by one background thread so a slow database never slows a
# job down; a failed write is printed to the server log, never raised.
import queue as _queue
_ld_event_q = _queue.Queue()


def _ld_event_writer():
    while True:
        row = _ld_event_q.get()
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    f"{SUPABASE_URL}/rest/v1/long_dub_events",
                    data=json.dumps(row).encode("utf-8"),
                    headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY),
                             "Content-Type": "application/json", "Prefer": "return=minimal"},
                    method="POST")
                urllib.request.urlopen(req, timeout=8).read()
                break
            except Exception as ex:
                if attempt == 2:
                    print(f"[longdub] event NOT saved (has the long_dub_events SQL been run?): {row} -> {_http_error_detail(ex)}")
                else:
                    _time.sleep(2)


threading.Thread(target=_ld_event_writer, daemon=True).start()


def _ld_log_event(uid, job_id, step, status, detail="", credits=None):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return
    row = {"job_id": job_id, "uid": uid, "step": step, "status": status, "detail": str(detail or "")[:1500]}
    if credits is not None:
        row["credits"] = int(credits)
    _ld_event_q.put(row)


def _ld_is_studio(uid):
    """Long dub is a Studio-plan feature: an active subscription whose
    plan key or plan name says 'studio'."""
    prof = _read_subscription_profile(uid) or {}
    if prof.get("subscription_status") != "active":
        return False
    key = str(prof.get("subscription_plan_key") or "").strip().lower()
    if "studio" in key:
        return True
    try:
        plan = _get_subscription_plan(key) or {}
    except Exception:
        plan = {}
    return "studio" in str(plan.get("name") or "").lower()


def _ld_allowed(uid):
    if LONGDUB_ALL_TIERS or _ld_is_studio(uid):
        return True, ""
    return False, "Long dub is available with the Studio plan. Upgrade from the Buy menu or the Pricing page."


def _ld_capacity(job, need):
    with longdub_service.account_lock(job['uid']):
        return _ld_reserve_capacity(job, need)


def _ld_reserve_capacity(job, need):
    blocked = _storage_block(job["uid"], need, reservation_id=job["id"])
    if blocked is not None:
        detail = json.loads(blocked.body)
        return False, detail.get("error", "Storage unavailable"), blocked.status_code
    seconds = longdub_service._total_secs(job)
    scratch = max(disk_guard.WORK_LONG_GB, seconds * 44100 * 4 * 8 / _GB + 0.5)
    ok, _ = disk_guard.check(int(job.get("size") or 0), scratch, _is_final_output)
    if not ok:
        return False, disk_guard.REFUSAL_MESSAGE, 503
    job['reserved_output_bytes'] = max(0, int(need))
    job['capacity_reserved'] = True
    longdub_service._save(job)
    return True, "", 200


longdub_service.configure(capacity=_ld_capacity, get_credits=get_credits, charge=_ld_charge, refund=_ld_refund, watermark=_wm_needed,
                          ai_label=ai_label.get, send_email=_ld_email, wants_ready_email=email_prefs.wants_ready, email_error=lambda: _ld_email_last.get("reason", ""), pricing=_ld_pricing,
                          log_event=_ld_log_event, allowed=_ld_allowed)


def _ld_studio_only(uid):
    ok, msg = _ld_allowed(uid)
    return None if ok else JSONResponse({"error": msg, "studio_required": True}, status_code=403)


def _ld_job(request: Request, job_id: str):
    """(uid, job, error_response) -- error_response is set when the caller
    isn't logged in or the job isn't theirs (404 either way, so job ids of
    other users are never confirmed to exist)."""
    uid = _current_uid(request)
    if not uid:
        return None, None, JSONResponse({"error": "Please log in to continue."}, status_code=401)
    job = longdub_service.load_job(job_id)
    if not job or job.get("uid") != uid:
        return uid, None, JSONResponse({"error": "We couldn't find that project."}, status_code=404)
    return uid, job, None


# ===== TEXT TO VOICE (text_voice.py): a text in any of the app's languages, or Arabic, spoken in Arabic =====
import text_voice
import feedback

_tv_rate = {"at": 0.0, "cpc": 60}


def _text_voice_cpc():
    """The voice rate, read at most once a minute (the page asks for the price every few seconds while it waits)."""
    if _time.time() - _tv_rate["at"] > 60:
        try:
            _tv_rate["cpc"] = int(_ld_pricing()["chars_per_credit"]) or 60
            _tv_rate["at"] = _time.time()
        except Exception as ex:
            print(f"[text-voice] price list not read, keeping {_tv_rate['cpc']}: {ex}")
    return _tv_rate["cpc"]


text_voice.configure(
    charge=lambda uid, amount, action, job_id, operation_id=None: deduct_credits(uid, int(amount), action, job_id, None, operation_id),
    refund=lambda uid, amount, job_id, debit_id=None, key=None: _ld_refund(uid, amount, job_id, debit_id=debit_id, key=key),
    # the same voice rate as the long dub (Inworld), whatever the Voice Engine switch says: Text to voice always speaks with Inworld
    chars_per_credit=_text_voice_cpc,
    voice_status=text_voice.voice_status,
    # a finished MP3 is kept like every other finished file: 30 days with a subscription, otherwise 48 hours
    keep_hours=lambda uid: _text_voice_keep_hours(uid),
)
threading.Thread(target=text_voice.recover, daemon=True, name="text-voice-recover").start()


def _text_voice_keep_hours(uid):
    """Hours a finished Text to voice MP3 is kept: 30 days with an active subscription, otherwise 48 hours. None when the
    subscription could not be read: then nothing is removed now and the hourly clean-up asks again (a subscriber's file is
    never removed because of a short database outage)."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    try:
        req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{uid}&select=subscription_status",
                                     headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
    except Exception as ex:
        print(f"[text-voice] subscription not read for the clean-up, nothing removed now: {ex}")
        return None
    active = bool(rows) and rows[0].get("subscription_status") == "active"
    return CLEANUP_FINAL_OUTPUT_DAYS * 24 if active else PAYONCE_OUTPUT_HOURS


def _text_voice_cleanup_loop():
    while True:
        text_voice.cleanup_old()
        keep_awake.sleep(3600)


threading.Thread(target=_text_voice_cleanup_loop, daemon=True, name="text-voice-cleanup").start()


def _own_inworld_voices(uid):
    """[{voice_id, name}] of this account's saved voices made with Inworld (the only ones Text to voice can speak with), or None
    when the list could not be read."""
    if not uid or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    rows = None
    for sel in ("elevenlabs_voice_id,name,voice_engine", "elevenlabs_voice_id,name"):
        try:
            req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/user_voices?uid=eq.{uid}&select={sel}&order=created_at.desc",
                                         headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.load(r)
            break
        except Exception as ex:
            print(f"[text-voice] own voices not read ({sel}): {ex}")
    if rows is None:
        return None
    return [{"voice_id": r["elevenlabs_voice_id"], "name": r.get("name") or "", "status": text_voice.voice_status(r["elevenlabs_voice_id"])}
            for r in rows if r.get("elevenlabs_voice_id") and r.get("voice_engine") == "inworld"]


def _text_voice_job(request, job_id):
    """(uid, project) or (None, ready response)."""
    uid = _current_uid(request)
    if not uid:
        return None, JSONResponse({"error": "Please log in to continue."}, status_code=401)
    job = text_voice.owned(job_id, uid)
    if not job:
        return None, JSONResponse({"error": "not found"}, status_code=404)
    return uid, job


def _text_voice_answer(ok_err, job_id, uid=None):
    ok, err = ok_err
    if not ok:
        return JSONResponse({"error": customer_message(err[0])}, status_code=err[1])
    out = text_voice.public(text_voice.load(job_id))
    if uid:
        out["credits"] = get_credits(uid)
    return out


@app.get("/text-voice")
def text_voice_page():
    html = (BASE_DIR / "text_voice.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


@app.get("/api/text_voice/config")
def text_voice_config(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    p = _ld_pricing()
    return {"enabled": text_voice.ENABLED, "languages": text_voice.source_languages(), "max_chars": text_voice.MAX_CHARS,
            "translate_per_1000": text_voice.TRANSLATE_PER_1000, "arabic_per_1000": text_voice.ARABIC_PER_1000,
            "chars_per_credit": p["chars_per_credit"], "clone_credits": p["clone_credits"],
            "can_clone": bool(_subscription_active(uid)), "credits": get_credits(uid)}


@app.get("/api/text_voice/voices")
def text_voice_voices(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    got = inworld_service.fetch_library(INWORLD_API_KEY)
    rows = [dict(v) for v in (got.get("voices") or [])]
    if rows:
        import voice_numbers
        voice_numbers.assign("inworld", rows)            # the same numbers as everywhere else ("Male voice 17")
        rows.sort(key=lambda v: (v.get("arabic") is False, v.get("number") or 0))
    mine = _own_inworld_voices(uid)
    return {"library": [{k: v.get(k) for k in ("voice_id", "name", "gender", "age", "arabic", "number", "preview_url")} for v in rows],
            "mine": mine or [], **({"error": got.get("error")} if not rows and got.get("error") else {})}


@app.get("/api/text_voice/projects")
def text_voice_projects(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    return {"projects": text_voice.list_jobs(uid)}


@app.post("/api/text_voice/new")
def text_voice_new(request: Request, payload: dict):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "text_voice_new", 30, 3600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    job, err = text_voice.new_job(uid, (payload or {}).get("text"), (payload or {}).get("source_language"), (payload or {}).get("title"),
                                  cues=(payload or {}).get("cues"))
    if err:
        return JSONResponse({"error": customer_message(err[0])}, status_code=err[1])
    return text_voice.public(job)


@app.get("/api/text_voice/{job_id}")
def text_voice_get(job_id: str, request: Request):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    return text_voice.public(job)


@app.delete("/api/text_voice/{job_id}")
def text_voice_delete(job_id: str, request: Request):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    ok, err = text_voice.delete_job(job)
    return {"status": "success", "deleted": True} if ok else JSONResponse({"error": err[0]}, status_code=err[1])


@app.post("/api/text_voice/{job_id}/speakers")
def text_voice_speakers(job_id: str, request: Request, payload: dict):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    updates = (payload or {}).get("speakers") or []
    wanted = {str((u or {}).get("voice_id") or "").strip() for u in updates if isinstance(u, dict)} - {""}
    if wanted:
        # only a stock voice or one of this account's own voices: a voice id of somebody else is never accepted
        own = {v["voice_id"] for v in (_own_inworld_voices(uid) or [])}
        for vid in wanted:
            if vid not in own and not inworld_service.is_library_voice(vid, INWORLD_API_KEY):
                return JSONResponse({"error": "This voice cannot be used here. Please choose another one."}, status_code=400)
    return _text_voice_answer(text_voice.set_speakers(job, updates), job_id)


@app.post("/api/text_voice/{job_id}/lines")
def text_voice_lines(job_id: str, request: Request, payload: dict):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    return _text_voice_answer(text_voice.set_lines(job, (payload or {}).get("lines") or []), job_id)


@app.post("/api/text_voice/{job_id}/prepare")
def text_voice_prepare(job_id: str, request: Request):
    uid, _no = _paid_uid(request)
    if _no is not None:
        return _no
    job = text_voice.owned(job_id, uid)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return _text_voice_answer(text_voice.start_prepare(job), job_id, uid)


@app.post("/api/text_voice/{job_id}/speak")
def text_voice_speak(job_id: str, request: Request):
    uid, _no = _paid_uid(request)
    if _no is not None:
        return _no
    job = text_voice.owned(job_id, uid)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    own = None
    for sp in job["speakers"]:          # a saved voice may have been deleted since it was chosen
        vid = sp.get("voice_id")
        if vid and not inworld_service.is_library_voice(vid, INWORLD_API_KEY):
            own = own if own is not None else {v["voice_id"] for v in (_own_inworld_voices(uid) or [])}
            if vid not in own:
                return JSONResponse({"error": f"The voice chosen for {sp['name']} is no longer in your voices. Please choose another one."}, status_code=400)
    return _text_voice_answer(text_voice.start_speak(job), job_id, uid)


@app.post("/api/text_voice/{job_id}/line/{line_id}/tashkeel")
def text_voice_line_tashkeel(job_id: str, line_id: str, request: Request):
    """The Tashkeel button of one line (free, like the one in Long dub)."""
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    if _rate_limited(request, "text_voice_tashkeel", 60, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    ok, err, fresh = text_voice.tashkeel_line(job, line_id)
    if not ok:
        return JSONResponse({"error": customer_message(err[0])}, status_code=err[1])
    return text_voice.public(fresh)


@app.get("/api/text_voice/{job_id}/audio")
def text_voice_audio(job_id: str, request: Request):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    path = text_voice.audio_path(job)
    if not path:
        return JSONResponse({"error": "The audio is not ready yet."}, status_code=404)
    if not request.headers.get("range") or request.headers.get("range", "").startswith("bytes=0-"):
        text_voice.note_download(job)          # counted once per download or first play, for the admin's Activity view
    name = _re_sec.sub(r"[^A-Za-z0-9_\- ]+", "", job.get("title") or "")[:60].strip() or "lisan-ai-voice"
    return FileResponse(path, media_type="audio/mpeg", filename=name + ".mp3")


@app.post("/api/text_voice/{job_id}/options")
def text_voice_options(job_id: str, request: Request, payload: dict):
    """The speed of the whole text and the pronunciation list (free)."""
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    ok, res = text_voice.set_options(job, payload)
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return {**text_voice.public(text_voice.load(job_id) or job), "pronunciation_bad": res.get("bad", 0)}


@app.get("/api/text_voice/{job_id}/subtitles")
def text_voice_subtitles(job_id: str, request: Request, marks: int = 0):
    """Subtitles (SRT) timed to the current MP3. Free."""
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    srt = text_voice.subtitles(job, marks=bool(marks))
    if not srt:
        return JSONResponse({"error": "Generate the audio first: the subtitles follow the finished MP3."}, status_code=404)
    name = _re_sec.sub(r"[^A-Za-z0-9_\- ]+", "", job.get("title") or "")[:60].strip() or "lisan-ai-voice"
    return Response(("\ufeff" + srt).encode("utf-8"), media_type="application/x-subrip; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.srt"'})


@app.get("/api/text_voice/{job_id}/lines.zip")
def text_voice_lines_zip(job_id: str, request: Request):
    """Every line as its own MP3 (cut from the current MP3), in one ZIP. Free; the ZIP is not kept."""
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    if _rate_limited(request, "text_voice_zip", 20, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    import tempfile as _tf
    from starlette.background import BackgroundTask
    work = Path(_tf.mkdtemp(prefix="tvzip_"))
    try:
        made = text_voice.lines_zip(job, work / "lines.zip")
    except Exception as ex:
        print(f"[text-voice] {job_id} lines zip failed: {ex}")
        made = None
    if not made:
        shutil.rmtree(work, ignore_errors=True)
        return JSONResponse({"error": "Generate the audio first: the separate lines are cut from the finished MP3."}, status_code=404)
    name = _re_sec.sub(r"[^A-Za-z0-9_\- ]+", "", job.get("title") or "")[:60].strip() or "lisan-ai-voice"
    return FileResponse(made, media_type="application/zip", filename=name + "-lines.zip",
                        background=BackgroundTask(lambda: shutil.rmtree(work, ignore_errors=True)))


@app.post("/api/text_voice/read_file")
async def text_voice_read_file(request: Request, file: UploadFile = File(...)):
    """The text of an uploaded .txt, .docx or .srt file, for the text box (free; the file is not kept)."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "text_voice_read_file", 30, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    data = await file.read(text_voice.READ_FILE_MAX + 1)
    text, err = text_voice.read_text_file(file.filename, data)
    if err:
        return JSONResponse({"error": customer_message(err)}, status_code=400)
    out = {"text": text, "chars": len(text)}
    if str(file.filename or "").lower().endswith((".srt", ".vtt")):      # the subtitles' times, for "Keep the times of my subtitles" (1.96.4)
        cues = text_voice.subtitle_cues(text_voice._decode(data))
        if cues and len(cues) <= text_voice.MAX_LINES and "\n".join(c["text"] for c in cues) == text:
            out["cues"] = cues
    return out


@app.get("/api/text_voice/{job_id}/line/{line_id}")
def text_voice_line_audio(job_id: str, line_id: str, request: Request):
    uid, job = _text_voice_job(request, job_id)
    if not uid:
        return job
    path = text_voice.line_audio_path(job, line_id)
    if not path:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg")


@app.get("/dub-long")
def dub_long_page():
    html = (BASE_DIR / "dub_long.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


def _public_limits():
    """The size and length limits the customer-facing pages quote. The same numbers the upload checks use, so a page can never say one
    thing while the server enforces another: the short dub (normal and with lip-sync) and the long dub."""
    return {
        "short_min_sec": NO_LIPSYNC_MIN_SEC, "short_max_sec": NO_LIPSYNC_MAX_SEC, "short_lipsync_max_sec": LIPSYNC_MAX_SEC,
        "short_max_mb": MAX_UPLOAD_MB, "short_trim_max_mb": MAX_TRIM_UPLOAD_MB,
        "long_min_sec": int(longdub_service.MIN_SEC), "long_max_min": int(longdub_service.speaker_vote_live.ENGINE_MAX_MIN),
        "long_max_upload_mb": longdub_service.MAX_UPLOAD_BYTES // 1048576,
        # 1.129.1: lip-sync is shown as "Alpha" while it runs on Wan 3.0; with Eleven Lipsync chosen in admin the badge and the
        # alpha notes go away (mode_switch.js reads this), and they come back when the admin switches back.
        "lipsync_alpha": _lipsync_alpha(),
        "long_lipsync_max_min": _long_lipsync_max_min(),
    }


def _long_lipsync_max_min():
    """1.129.2: the longest long dub with lip-sync (admin: longDubLipsyncMaxMin), for the Help page."""
    try:
        return max(1, int(float((_get_pricing_config() or {}).get("longDubLipsyncMaxMin") or 3)))
    except Exception:
        return 3


def _lipsync_alpha():
    try:
        return (_get_pricing_config() or {}).get("lipsyncProvider") != "eleven"
    except Exception:
        return True


@app.get("/api/limits")
def public_limits():
    """Public (no login): the pages read these numbers so FAQ, Help and the app quote the limits the server really enforces."""
    return JSONResponse(_public_limits(), headers={"Cache-Control": "no-cache"})


@app.get("/api/longdub/config")
def longdub_config(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    p = _ld_pricing()
    return {
        "voice_retention_days": voice_admin.retention_days(DATA_DIR),
        "max_min": p["max_min"], "min_sec": longdub_service.MIN_SEC,
        "limits": _public_limits(),
        "chunk_bytes": longdub_service.CHUNK_BYTES,
        "max_upload_mb": longdub_service.MAX_UPLOAD_BYTES // 1048576,
        "fee": p["fee"], "analysis_per_min": p["analysis_per_min"], "flat": p["flat"],
        "speaker_check_flat": p["speaker_check_flat"], "speaker_check_per_min": p["speaker_check_per_min"],
        "speech_check_flat": p["speech_check_flat"], "speech_check_per_min": p["speech_check_per_min"],
        "shorten_per_min": p["shorten_per_min"],
        "picture_available": image_unit.enabled(),
        "credits": get_credits(uid), "studio": bool(LONGDUB_ALL_TIERS or _ld_is_studio(uid)), "watermark": bool(_wm_needed(uid)),
        "max_speakers": longdub_service.MAX_SPEAKERS, "terms_version": longdub_service.TERMS_VERSION,
        "lipsync": {"available": longdub_service.lipsync_available(), "per_sec": p["lipsync_per_sec"],
                    "rates": lipsync_rates(p["lipsync_per_sec"]), "max_min": p["lipsync_max_min"]},
        "music_fill": {"available": bool(FAL_API_KEY) and longdub_service.music_fill.ENABLED, "credits": p["music_fill_credits"]},
    }


@app.get("/api/longdub")
def longdub_list(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    jobs = longdub_service.list_jobs_for_uid(uid)
    if not _get_api_settings().get("jobs_visible", True):
        jobs = [j for j in jobs if not isinstance(j.get("api"), dict)]      # the owner chose to keep API jobs out of the website's list
    return {"jobs": [customer_payload(longdub_service.public_view(j)) for j in jobs],
            "credits": get_credits(uid)}


class LongDubInit(BaseModel):
    picture: bool = True
    source_language: str = "en"
    @field_validator("source_language")
    @classmethod
    def _source_ok(cls, value):
        return source_jobs.validate(value)
    filename: str = ""
    size: int = 0
    speakers: int = 2
    speakers_chosen: bool = True     # False: the person left the box empty, so the 2 above is only a default for the price estimate
    lipsync: bool = False
    lip_res: str = ""            # "480P" / "720P" / "1080P"; empty = 720P
    name: str = ""
    description: str = ""


@app.post("/api/longdub/init")
def longdub_init(body: LongDubInit, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    _vid = str(body.filename or "").lower().endswith(tuple(longdub_service.VIDEO_EXTS))
    _blk = _storage_block(uid, dub_review.output_budget(body.size if _vid else 0, 0, _vid))
    if _blk is not None:
        return _blk          # no point in uploading a big file that could not be saved
    _dg_ok, _ = disk_guard.check(int(body.size or 0), disk_guard.WORK_LONG_GB, _is_final_output)
    if not _dg_ok:
        return JSONResponse({"error": customer_message(disk_guard.REFUSAL_MESSAGE), "capacity": True}, status_code=503)
    job, err = longdub_service.init_upload(uid, body.filename, body.size, body.speakers, body.lipsync,
                                            body.name, body.description, body.lip_res, source_language=body.source_language,
                                            speakers_chosen=body.speakers_chosen, picture=body.picture)
    if err:
        return JSONResponse({"error": customer_message(err[0])}, status_code=err[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubLink(LongDubInit):
    url: str = ""


@app.post("/api/longdub/init-link")
def longdub_init_link(body: LongDubLink, request: Request):
    """Like /api/longdub/init, but the video comes from a link (Google Drive, Dropbox or a direct file link) that the
    server downloads itself (link_fetch.py, 1.100.0). The page then only watches the job and calls /finish when the
    download is complete, exactly as after a normal upload."""
    import link_fetch
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "longdub_link", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    try:
        src = link_fetch.normalise(body.url)
        resp, filename, size = link_fetch.probe(src, longdub_service.ALLOWED_EXTS, longdub_service.MAX_UPLOAD_BYTES)
    except link_fetch.LinkError as e:
        print(f"[longdub] link refused for {uid}: {e.key} {e.detail}")
        return JSONResponse({"error": e.message, "link_error": e.key}, status_code=400)
    started = False
    try:
        _vid = filename.lower().endswith(tuple(longdub_service.VIDEO_EXTS))
        _blk = _storage_block(uid, dub_review.output_budget(size if _vid else 0, 0, _vid))
        if _blk is not None:
            return _blk
        _dg_ok, _ = disk_guard.check(int(size), disk_guard.WORK_LONG_GB, _is_final_output)
        if not _dg_ok:
            return JSONResponse({"error": customer_message(disk_guard.REFUSAL_MESSAGE), "capacity": True}, status_code=503)
        job, err = longdub_service.init_upload(uid, filename, size, body.speakers, body.lipsync,
                                                body.name, body.description, body.lip_res, source_language=body.source_language,
                                                speakers_chosen=body.speakers_chosen, picture=body.picture)
        if err:
            return JSONResponse({"error": customer_message(err[0])}, status_code=err[1])
        job["link"] = {"url": src, "kind": link_fetch.kind(src), "state": "fetching", "error": ""}
        longdub_service._save(job)
        longdub_service._ev(job, "link_download", "started", f"{job['link']['kind']} size={size}")
        started = link_fetch.start(job, resp, longdub_service)
        return customer_payload(longdub_service.public_view(job))
    finally:
        if not started:
            try:
                resp.close()
            except Exception:
                pass


@app.post("/api/longdub/{job_id}/link-retry")
def longdub_link_retry(job_id: str, request: Request):
    """Download the link again after it stopped (network trouble, a server restart). The file must be the same size."""
    import link_fetch
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    if job.get("status") != "uploading" or not isinstance(job.get("link"), dict):
        return JSONResponse({"error": "This project is not waiting for a link."}, status_code=409)
    if link_fetch.active(job["id"]):
        return customer_payload(longdub_service.public_view(job))
    try:
        resp, _name, size = link_fetch.probe(job["link"]["url"], longdub_service.ALLOWED_EXTS, longdub_service.MAX_UPLOAD_BYTES)
    except link_fetch.LinkError as e:
        return JSONResponse({"error": e.message, "link_error": e.key}, status_code=400)
    if size != int(job.get("size") or 0):
        resp.close()
        return JSONResponse({"error": link_fetch.MSG["changed"], "link_error": "changed"}, status_code=409)
    job["received"] = []
    job["percent"] = 0
    job["link"].update(state="fetching", error="")
    longdub_service._save(job)
    if not link_fetch.start(job, resp, longdub_service):
        resp.close()
    return customer_payload(longdub_service.public_view(job))


@app.post("/api/longdub/{job_id}/source-language")
def long_switch_language(job_id: str, body: dict, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, problem = longdub_service.switch_source_language(job, body.get("source_language"))
    if not ok:
        return JSONResponse({"error": problem[0]}, status_code=problem[1])
    return customer_payload(longdub_service.public_view(job))


@app.post("/api/longdub/{job_id}/speaker-count")
def long_set_speaker_count(job_id: str, body: dict, request: Request):
    """The answer to "you said N, we found M": keep N or take M. Resumes the paused analysis."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, problem = longdub_service.choose_speaker_count(job, body.get("count"))
    if not ok:
        return JSONResponse({"error": problem[0]}, status_code=problem[1])
    return customer_payload(longdub_service.public_view(job))


@app.post("/api/longdub/{job_id}/speaker-merge")
def long_set_speaker_merge(job_id: str, body: dict, request: Request):
    """The answer to "you said N, the checks tell only M people apart": "keep" N or "use" M. Resumes the paused analysis."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, problem = longdub_service.choose_speaker_merge(job, body.get("choice"))
    if not ok:
        return JSONResponse({"error": problem[0]}, status_code=problem[1])
    return customer_payload(longdub_service.public_view(job))


# ===== Lip-sync only (1.115.0, lipsync_only.py): a video and its finished dubbed audio track, the lips moved to the track =====
@app.get("/lipsync")
def lipsync_only_page():
    html = (BASE_DIR / "lipsync_only.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


def _ls_job(request: Request, job_id: str):
    uid = _current_uid(request)
    if not uid:
        return None, None, JSONResponse({"error": "Please log in to continue."}, status_code=401)
    job = lipsync_only.load(job_id)
    if not job or job.get("uid") != uid:
        return uid, None, JSONResponse({"error": "We couldn't find that order."}, status_code=404)
    return uid, job, None


@app.get("/api/lipsync_only")
def lipsync_only_list(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    p = _ld_pricing()
    return {"orders": lipsync_only.list_for(uid), "available": lipsync_only.available() and bool(LIPSYNC_ENABLED),
            "credits": get_credits(uid), "rates": lipsync_rates(p["lipsync_per_sec"]), "max_min": p["max_min"],
            "watermark": bool(_wm_needed(uid)), "chunk_bytes": lipsync_only.CHUNK,
            "max_video_mb": lipsync_only.MAX_VIDEO_BYTES // 1048576, "max_audio_mb": lipsync_only.MAX_AUDIO_BYTES // 1048576}


class LipsyncOnlyNew(BaseModel):
    video_name: str
    video_size: int
    audio_name: str
    audio_size: int
    name: str = ""
    resolution: str = "720P"
    consent: bool = False


@app.post("/api/lipsync_only")
def lipsync_only_new(body: LipsyncOnlyNew, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if not body.consent:
        return JSONResponse({"error": "Please confirm that you hold the rights to the video and the audio track."}, status_code=400)
    if not (lipsync_only.available() and LIPSYNC_ENABLED):
        return JSONResponse({"error": "Lip-sync is temporarily unavailable. Please check back soon."}, status_code=503)
    if _rate_limited(request, "lipsync_only_new", 10, 3600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    job, error = lipsync_only.create(uid, body.video_name, body.video_size, body.audio_name, body.audio_size, body.name, body.resolution)
    if error:
        return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    return lipsync_only.public(job)


@app.put("/api/lipsync_only/{job_id}/chunk")
async def lipsync_only_chunk(job_id: str, which: str, index: int, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    try:
        clen = int(request.headers.get("content-length") or 0)
    except ValueError:
        clen = 0
    if clen > lipsync_only.CHUNK + 4096:
        return JSONResponse({"error": "The upload was interrupted. Please try again."}, status_code=413)
    try:
        data = await request.body()
    except ClientDisconnect:
        return JSONResponse({"error": "The upload was interrupted. Please try again."}, status_code=400)
    ok, msg = await asyncio.to_thread(lipsync_only.write_chunk, job, which, index, data)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=400)
    return {"ok": True}


@app.post("/api/lipsync_only/{job_id}/uploaded")
def lipsync_only_uploaded(job_id: str, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    ok, error = lipsync_only.finish_upload(lipsync_only.load(job_id) or job)
    if not ok:
        return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    return lipsync_only.public(lipsync_only.load(job_id))


@app.get("/api/lipsync_only/{job_id}")
def lipsync_only_get(job_id: str, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    return lipsync_only.public(job)


class LipsyncOnlyStart(BaseModel):
    credits: int


@app.post("/api/lipsync_only/{job_id}/start")
def lipsync_only_start(job_id: str, body: LipsyncOnlyStart, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    if not (lipsync_only.available() and LIPSYNC_ENABLED):
        return JSONResponse({"error": "Lip-sync is temporarily unavailable. Please check back soon."}, status_code=503)
    ok, error = lipsync_only.confirm(job, body.credits)
    if not ok:
        return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    return lipsync_only.public(lipsync_only.load(job_id))


@app.get("/api/lipsync_only/{job_id}/download")
def lipsync_only_download(job_id: str, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    res = job.get("result") or {}
    path = OUTPUT_DIR / str(res.get("file") or "")
    if job.get("status") != "done" or not res.get("file") or not path.exists():
        return JSONResponse({"error": "This video is not available any more."}, status_code=404)
    safe = _re_sec.sub(r"[^\w\- ]+", "", job.get("name") or "lipsync").strip() or "lipsync"
    return FileResponse(path, media_type="video/mp4", filename=f"{safe}_lipsync.mp4")


@app.delete("/api/lipsync_only/{job_id}")
def lipsync_only_delete(job_id: str, request: Request):
    uid, job, err = _ls_job(request, job_id)
    if err: return err
    ok, error = lipsync_only.delete(job)
    if not ok:
        return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    return {"ok": True}


@app.put("/api/longdub/{job_id}/chunk")
async def longdub_chunk(job_id: str, index: int, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    try:
        clen = int(request.headers.get("content-length") or 0)
    except ValueError:
        clen = 0
    if clen > longdub_service.CHUNK_BYTES + 4096:
        return JSONResponse({"error": "The upload was interrupted. Please try again."}, status_code=413)
    try:
        data = await request.body()
    except ClientDisconnect:
        # The browser dropped the connection part-way through this chunk (a phone changing network, a closed
        # laptop lid, Safari pausing a background tab). Nothing has been written yet -- the chunk is only saved after
        # it has arrived whole -- and the page already sends the same chunk again, so this is not an error.
        return JSONResponse({"error": "The upload was interrupted. Please try again."}, status_code=400)
    ok, msg = await asyncio.to_thread(longdub_service.write_chunk, job, index, data)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=400)
    _held = job.get("reattach") if job.get("status") == "editing" and job.get("reattach") else job
    return {"ok": True, "received_count": len(_held.get("received", []))}


@app.post("/api/longdub/{job_id}/finish")
def longdub_finish(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    if job.get("reattach") or (job.get("status") == "analyzing" and job.get("restoring")):
        ok, e = longdub_service.finish_restore(job, uid)
    else:
        ok, e = longdub_service.finish_upload(job, uid)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    v = customer_payload(longdub_service.public_view(longdub_service.load_job(job_id) or job))
    v["credits"] = get_credits(uid)
    return v


class LongDubProject(BaseModel):
    name: str = ""
    description: str = ""


@app.put("/api/longdub/{job_id}/project")
def longdub_project_update(job_id: str, body: LongDubProject, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, e = longdub_service.update_project(job, body.name, body.description)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubSubtitle(BaseModel):
    text: str = ""
    filename: str = ""
    mode: str = "auto"
    add_missed: bool = False


@app.post("/api/longdub/{job_id}/subtitle")
def longdub_subtitle_attach(job_id: str, body: LongDubSubtitle, request: Request):
    """Optional: the English subtitle of this video. Used by the analysis to correct the transcript (see subs_align.py)."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, e = longdub_service.attach_subtitle(job, body.text, body.filename, body.mode, body.add_missed)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


@app.delete("/api/longdub/{job_id}/subtitle")
def longdub_subtitle_remove(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, e = longdub_service.remove_subtitle(job)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubPicture(BaseModel):
    enabled: bool


@app.post("/api/longdub/{job_id}/picture-option")
def longdub_picture_option(job_id: str, body: LongDubPicture, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    ok, e = longdub_service.set_picture_option(job, uid, body.enabled)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubLipRes(BaseModel):
    resolution: str = ""


@app.post("/api/longdub/{job_id}/lipres")
def longdub_lipres(job_id: str, body: LongDubLipRes, request: Request):
    """Change the lip-sync resolution of a project that is not paid for yet."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    ok, e = longdub_service.set_lipsync_resolution(job, uid, body.resolution)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


@app.post("/api/longdub/{job_id}/redo")
def longdub_redo(job_id: str, request: Request):
    """Redo a finished project: a new project with the same lines, translations and options.
    Costs nothing here -- the user attaches the original file again, sees the exact price and confirms."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    ok, res = longdub_service.redo_project(job, uid)
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return customer_payload(longdub_service.public_view(res))


@app.post("/api/longdub/{job_id}/park")
def longdub_park(job_id: str, request: Request):
    """Save and close: the text stays, the video and audio copies leave the server. Costs nothing."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, e = longdub_service.park_job(job, "user")
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubReattach(BaseModel):
    filename: str = ""
    size: int = 0


@app.post("/api/longdub/{job_id}/reattach")
def longdub_reattach(job_id: str, body: LongDubReattach, request: Request):
    """The user picked the original file again for a saved project (upload then uses the same /chunk and /finish routes)."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    _dg_ok, _ = disk_guard.check(int(body.size or 0), disk_guard.WORK_LONG_GB, _is_final_output)
    if not _dg_ok:
        return JSONResponse({"error": customer_message(disk_guard.REFUSAL_MESSAGE), "capacity": True}, status_code=503)
    ok, e = longdub_service.restore_init(job, uid, body.filename, body.size)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return customer_payload(longdub_service.public_view(job))


class LongDubAccept(BaseModel):
    agree: bool = False


@app.post("/api/longdub/{job_id}/accept")
def longdub_accept(job_id: str, body: LongDubAccept, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    ok, e = longdub_service.accept(job, uid, body.agree)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    v = customer_payload(longdub_service.public_view(job))
    v["credits"] = get_credits(uid)
    return v


@app.get("/api/longdub/{job_id}")
def longdub_status(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    v = customer_payload(longdub_service.public_view(job))
    if job.get("status") == "uploading":
        v["received"] = sorted(job.get("received", []))
    elif job.get("status") == "editing" and job.get("reattach"):
        v["received"] = sorted(job["reattach"].get("received", []))
    else:
        v["received"] = []
    return v


_LD_SPEAKER_REASONS = ("no_detected_turn", "speaker_not_supported", "weak_time_coverage", "overlapping_speech", "short_reply",
                       "word_in_gap", "word_speaker_disagrees", "word_crosses_turns", "smoothed_assignment",
                       "missing_word_times", "little_speaker_evidence", "invalid_line_times", "voters_split", "candidate_rejected",
                       "conversation_suggests")


def _ld_speaker_review(r):
    """The "check speaker" evidence saved with a line: only a known confidence, a bounded coverage number and reasons from a fixed list
    (a project made before this existed simply has none, and the editor shows nothing)."""
    conf = r.get("speaker_confidence")
    if conf not in ("low", "medium", "high"):
        return {}
    reasons = [x for x in (r.get("speaker_reasons") or []) if x in _LD_SPEAKER_REASONS][:8]
    try:
        cov = min(1.0, max(0.0, float(r.get("speaker_time_coverage") or 0.0)))
    except (TypeError, ValueError):
        cov = 0.0
    out = {"speaker_confidence": conf, "speaker_reasons": reasons, "speaker_time_coverage": round(cov, 3)}
    if "conversation_suggests" in reasons and r.get("sense_speaker_id"):
        out["sense_speaker_id"] = str(r["sense_speaker_id"])[:20]      # who the conversation suggests (line_sense.py)
    return out


def _ld_public_rows(rows, job=None):
    # Word-level timings stay on the server -- the editor only needs the text and the times.
    unheard = set()
    if job is not None:
        try:
            unheard = longdub_service.unheard_ids(job, rows)    # lines where the AI heard no speech (added or timed by hand)
        except Exception:
            unheard = set()
    overlap_map = dub_review.overlaps(rows)
    out = []
    for r in rows:
        d = {k: r.get(k) for k in ("segment_id", "start", "end", "speaker", "speaker_id", "gender", "emotion", "text", "arabic_text")}
        d["waqf"] = r.get("waqf") or "auto"
        d["overlaps"] = overlap_map.get(r.get("segment_id"), [])
        d["emotion_review"] = dub_review.emotion_review(r)
        d["heard"] = r.get("segment_id") not in unheard
        d["manual_time"] = bool(r.get("manual_time"))
        for key in ("source_start", "source_end"):
            if key in r: d[key] = r[key]
        d["gender_check"] = bool(r.get("gender_check"))      # the Arabic of this line had to guess a gender: a person is asked to look
        d["cut_check"] = r.get("cut_check")          # "start" / "end" / "both": a cut next to this line may be wrong, a person is asked to look
        d.update(_ld_speaker_review(r))
        d.update(acting_direction.view(r))      # "How it is said" (1.110.0)
        out.append(d)
    return out


@app.get("/api/longdub/{job_id}/segments")
def longdub_get_segments(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    rows = _ld_public_rows(longdub_service.read_segments(job), job)
    return {"segments": rows, "status": job.get("status"), "reviewed_batches": job.get("reviewed_batches", {}),
            "batches": dub_review.batches(rows, job.get("reviewed_batches")),
            "warnings": job.get("warnings", []), "speaker_list": job.get("speaker_list", []),
            "stated_speakers": job.get("stated_speakers"), "detected_speakers": job.get("detected_speakers")}


class LongDubEdits(BaseModel):
    edits: List[dict] = []


@app.put("/api/longdub/{job_id}/segments")
def longdub_put_segments(job_id: str, body: LongDubEdits, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, res = longdub_service.update_segments(job, body.edits)
    if not ok:
        return JSONResponse({"error": customer_message(res)}, status_code=409)
    return {"ok": True, "changed": res}


class LongDubLineTime(BaseModel):
    segment_id: str = ""
    start: float = 0.0
    end: float = 0.0
    manual: bool = False


@app.post("/api/longdub/{job_id}/segments/time")
def longdub_line_time(job_id: str, body: LongDubLineTime, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, rows = longdub_service.set_line_time(job, body.segment_id, body.start, body.end, body.manual)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "segments": _ld_public_rows(rows, job)}


@app.post("/api/longdub/{job_id}/player")
async def longdub_player(job_id: str, request: Request):
    """Makes (the first time) a small playable copy of the original for the "Enter man." player."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    path, e = await asyncio.to_thread(longdub_service.ensure_preview, job)
    if e:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return {"ok": True, "url": f"/api/longdub/{job_id}/media", "kind": "video" if job.get("has_video") else "audio",
            "duration": job.get("duration") or 0}


@app.get("/api/longdub/{job_id}/media")
def longdub_media(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    p = longdub_service.preview_path(job)
    if not p.exists():
        return JSONResponse({"error": "The player copy is not ready."}, status_code=404)
    return FileResponse(p, media_type="video/mp4" if job.get("has_video") else "audio/mp4",
                        headers={"Cache-Control": "private, max-age=600"})


class LongDubLineRef(BaseModel):
    segment_id: str = ""


@app.post("/api/longdub/{job_id}/segments/insert")
def longdub_line_insert(job_id: str, body: LongDubLineRef, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, rows, new_id = longdub_service.insert_line(job, body.segment_id)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "segments": _ld_public_rows(rows, job), "new_id": new_id}


class LongDubLineSplit(BaseModel):
    segment_id: str = ""
    position: int = -1


@app.post("/api/longdub/{job_id}/segments/split")
def longdub_line_split(job_id: str, body: LongDubLineSplit, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, rows, new_id = longdub_service.split_line(job, body.segment_id, body.position)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "segments": _ld_public_rows(rows, job), "new_id": new_id}


@app.post("/api/longdub/{job_id}/segments/delete")
def longdub_line_delete(job_id: str, body: LongDubLineRef, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, rows = longdub_service.delete_line(job, body.segment_id)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "segments": _ld_public_rows(rows, job)}


class LongDubSpeakers(BaseModel):
    speakers: List[dict] = []


@app.put("/api/longdub/{job_id}/speakers")
def longdub_put_speakers(job_id: str, body: LongDubSpeakers, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg = longdub_service.set_speakers(job, body.speakers)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "speaker_list": job.get("speaker_list", [])}


@app.get("/api/longdub/{job_id}/preview")
def longdub_preview(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    if job.get("status") != "editing":
        return JSONResponse({"error": "This job is not open for editing."}, status_code=409)
    # Arabic words that have no tashkeel get it before the price is fixed
    # (the marks are characters, so this can raise the price).
    added, terr = longdub_service.ensure_tashkeel(job)
    if terr:
        return JSONResponse({"error": customer_message(terr)}, status_code=503)
    p = longdub_service.dub_price(job)
    p["credits"] = get_credits(uid)
    try:
        p["music"] = longdub_service.music_quote(job)
    except Exception as ex:
        p["music"] = {"repairs": 0, "max_credits": 0, "error": customer_message(str(ex))}
    p["tashkeel_added"] = added
    return customer_payload(p)


class LongDubConfirm(BaseModel):
    expected_due: int = -1
    room: str = ""
    tracks: bool = False        # also keep the dubbed voices and the music / effects as separate files
    keep_music: bool = True
    music_budget: int = 0  # user-confirmed maximum; charge only successful repairs
    delivery_mode: str = ""    # how the voice speaks: "", stable, balanced or creative (anything else counts as "")


@app.post("/api/longdub/{job_id}/confirm")
def longdub_confirm(job_id: str, body: LongDubConfirm, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    blocked = _ld_studio_only(uid)
    if blocked:
        return blocked
    _vid = str(job.get("ext") or "").lower() in longdub_service.VIDEO_EXTS
    _need = dub_review.output_budget(job.get("size"), job.get("duration"), _vid, body.tracks)
    permitted, reason, status = _ld_capacity(job, _need)
    if not permitted:
        return JSONResponse({"error": customer_message(reason)}, status_code=status)
    ok, e = longdub_service.confirm(job, uid, body.expected_due, body.room, body.tracks, body.keep_music, body.music_budget, body.delivery_mode)
    if not ok:
        extra = {}
        if e[1] == 409 and job.get("status") == "editing":
            extra = {"price": longdub_service.dub_price(job)}
        return JSONResponse({"error": customer_message(e[0]), **extra}, status_code=e[1])
    v = customer_payload(longdub_service.public_view(job))
    v["credits"] = get_credits(uid)
    return v


@app.get("/api/longdub/{job_id}/download")
def longdub_download(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    p = longdub_service.result_file(job)
    if job.get("status") != "done" or p is None:
        return JSONResponse({"error": "This file has expired or was already deleted."}, status_code=404)
    base = Path(job.get("filename") or "video").stem[:80] or "video"
    ext = p.suffix
    return FileResponse(p, media_type="video/mp4" if ext == ".mp4" else ("audio/mp4" if ext == ".m4a" else "audio/mpeg"), filename=f"{base}_dubbed{ext}")


@app.get("/api/longdub/{job_id}/track/{which}")
def longdub_track(job_id: str, which: str, request: Request):
    """The optional separate tracks of a finished dub: the dubbed voices alone, or the music and effects alone."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    p = longdub_service.track_file(job, which)
    if p is None:
        return JSONResponse({"error": "This file was not made, or it has expired or was deleted."}, status_code=404)
    base = Path(job.get("filename") or "video").stem[:80] or "video"
    label = {"voices": "dubbed_voices", "effects": "music_and_effects"}[which]
    return FileResponse(p, media_type="audio/mp4", filename=f"{base}_{label}.m4a")


@app.get("/api/longdub/{job_id}/subtitles")
def longdub_subtitles(job_id: str, request: Request, lang: str = "ar", fmt: str = "srt"):
    """Subtitle file (.srt or .vtt) of the lines of a long dub: Arabic, English or both. Free; nothing is generated."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    code = languages.get(job.get("source_language")).code
    if lang not in ("ar", code, "both") or fmt not in subs_export.FORMATS:
        return JSONResponse({"error": "Choose Arabic, the original language or both, and SRT or VTT."}, status_code=400)
    if job.get("status") not in ("editing", "done"):
        return JSONResponse({"error": "The subtitles are available once the lines are ready."}, status_code=409)
    text, n = subs_export.export(longdub_service.read_segments(job), "en" if lang == code else lang, fmt)
    if not n:
        return JSONResponse({"error": "There is no text for this language yet."}, status_code=404)
    base = (Path(job.get("filename") or "video").stem[:80] or "video")
    fname = f"{base}_{lang}.{fmt}"
    from urllib.parse import quote as _q
    ascii_name = "".join(c if (c.isascii() and c not in '"\\;') else "_" for c in fname) or f"subtitles.{fmt}"
    return Response(
        content=("\ufeff" + text).encode("utf-8"),
        media_type=("text/vtt" if fmt == "vtt" else "application/x-subrip") + "; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{_q(fname)}"})


class LongDubPublishPack(BaseModel):
    title: str = ""
    description: str = ""
    keywords: str = ""


def _publish_pack_view(record):
    """What the page needs to show a saved pack (the pack and the words it was made from)."""
    return {"saved": True, "input": record.get("input") or {}, "pack": record.get("pack") or {}}


@app.get("/api/longdub/{job_id}/publish_pack")
def longdub_publish_pack_get(job_id: str, request: Request):
    """The YouTube publishing pack saved for this project, if one was made."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    record = publish_pack.load(longdub_service.job_dir(job["id"]))
    return _publish_pack_view(record) if record else {"saved": False}


@app.post("/api/longdub/{job_id}/publish_pack")
def longdub_publish_pack_make(job_id: str, body: LongDubPublishPack, request: Request):
    """Write the Arabic YouTube title, description, tags, hashtags and chapters from the dubbed lines. Free: one small
    text request, no credits. The result is checked against YouTube's limits and saved with the project."""
    if _rate_limited(request, "publish_pack", 6, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    if job.get("status") != "done":
        return JSONResponse({"error": "The publishing pack is available once your dub is finished."}, status_code=409)
    inp = publish_pack.clean_input(body.title, body.description, body.keywords)
    if not inp:
        return JSONResponse({"error": "Type the title of your original video first."}, status_code=400)
    try:
        duration = longdub_service._total_secs(job)
    except Exception:
        duration = float(job.get("duration") or 0)
    source_name = languages.get(job.get("source_language")).english_name
    pack, why = publish_pack.generate(job["id"], inp, longdub_service.read_segments(job), duration, source_name, GEMINI_API_KEY)
    if not pack:
        message = {
            "no_lines": "There are no dubbed lines to write from yet.",
            "bad_answer": "The writing helper did not give a usable answer this time. Please try again.",
        }.get(why, "The writing helper is busy right now. Please try again in a minute.")
        return JSONResponse({"error": message}, status_code=409 if why == "no_lines" else 503)
    record = {"input": inp, "pack": pack, "made_at": int(_time.time())}
    try:
        publish_pack.save(longdub_service.job_dir(job["id"]), record)
    except OSError:
        return JSONResponse({"error": "We couldn't find that project."}, status_code=404)
    return _publish_pack_view(record)


@app.get("/api/longdub/{job_id}/publish_pack.zip")
def longdub_publish_pack_zip(job_id: str, request: Request):
    """One .zip: the texts, the Arabic subtitles and the dubbed audio as an audio-only file (what YouTube's 'Add dub' asks for)."""
    if _rate_limited(request, "publish_pack_zip", 10, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    record = publish_pack.load(longdub_service.job_dir(job["id"]))
    if not record:
        return JSONResponse({"error": "Make the publishing texts first."}, status_code=404)
    from starlette.background import BackgroundTask
    import tempfile
    work = Path(tempfile.mkdtemp(prefix="lisan-pack-"))
    try:
        rows = longdub_service.read_segments(job)
        srt, _n = subs_export.export(rows, "ar", "srt")
        vtt, _m = subs_export.export(rows, "ar", "vtt")
        result = longdub_service.result_file(job) if job.get("status") == "done" else None
        if result is None:
            audio_path, audio_name, audio_note = None, None, "The dubbed file has expired or was deleted, so it is not in this pack."
        else:
            audio_path, audio_name, audio_note = publish_pack.prepare_audio(result, work, ffmpeg_utils.run_ffmpeg)
        dest = work / "publishing_pack.zip"
        publish_pack.build_zip(dest, record["pack"], record.get("input") or {}, srt if _n else "", vtt if _m else "",
                               audio_path, audio_name, audio_note)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        return JSONResponse({"error": "We couldn't build the pack. Please try again."}, status_code=500)
    base = Path(job.get("filename") or "video").stem[:60] or "video"
    ascii_base = "".join(c if (c.isascii() and c.isalnum()) else "_" for c in base) or "video"
    return FileResponse(str(dest), media_type="application/zip", filename=f"{ascii_base}_youtube_pack.zip",
                        background=BackgroundTask(lambda: shutil.rmtree(work, ignore_errors=True)))


class LongDubGlossary(BaseModel):
    text: str = ""


@app.put("/api/longdub/{job_id}/glossary")
def longdub_glossary_put(job_id: str, body: LongDubGlossary, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, res = longdub_service.set_glossary(job, body.text[:20000])
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return res


@app.get("/api/longdub/{job_id}/glossary/check")
def longdub_glossary_check(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    missing, mine = longdub_service.glossary_check(job)
    return {"missing": len(missing), "mine": len(mine)}


@app.post("/api/longdub/{job_id}/glossary/apply")
def longdub_glossary_apply(job_id: str, request: Request):
    if _rate_limited(request, "glossary", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, res = longdub_service.glossary_apply(job)
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return res


class LongDubMerge(BaseModel):
    from_id: str = ""
    into_id: str = ""


@app.post("/api/longdub/{job_id}/speakers/merge")
def longdub_merge_speakers(job_id: str, body: LongDubMerge, request: Request):
    """Two speakers become one: the lines of the first move to the second (free)."""
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, res = longdub_service.merge_speakers(job, body.from_id, body.into_id)
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return {"ok": True, "moved": res["moved"], "speaker_list": job.get("speaker_list", [])}


@app.post("/api/longdub/{job_id}/speakers/{speaker_id}/retranslate")
def longdub_speaker_retranslate(job_id: str, speaker_id: str, request: Request):
    """The person changed a speaker's gender: translate that speaker's lines (and the lines next to them) again."""
    if _rate_limited(request, "gender_retranslate", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, res = longdub_service.retranslate_for_gender(job, speaker_id)
    if not ok:
        return JSONResponse({"error": customer_message(res[0])}, status_code=res[1])
    return res


class LongDubRetranslate(BaseModel):
    segment_id: str = ""


@app.post("/api/longdub/{job_id}/retranslate")
def longdub_retranslate(job_id: str, body: LongDubRetranslate, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, arabic = longdub_service.retranslate_line(job, body.segment_id)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "arabic_text": arabic, "emotion": longdub_service.line_emotion(job, body.segment_id)}


@app.post("/api/longdub/{job_id}/tashkeel")
def longdub_tashkeel(job_id: str, body: LongDubRetranslate, request: Request):
    if _rate_limited(request, "tashkeel", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, msg, arabic = longdub_service.tashkeel_line(job, body.segment_id)
    if not ok:
        return JSONResponse({"error": customer_message(msg)}, status_code=409)
    return {"ok": True, "arabic_text": arabic, "complete": msg == longdub_service.TASHKEEL_COMPLETE}


@app.delete("/api/longdub/{job_id}")
def longdub_delete(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err:
        return err
    ok, e = longdub_service.delete_job(job, uid)
    if not ok:
        return JSONResponse({"error": customer_message(e[0])}, status_code=e[1])
    return {"ok": True}


def _ld_startup():
    try:
        longdub_service.resume_all()
        longdub_service.start_housekeeping()
    except Exception as _ld_ex:
        print(f"[longdub] startup error: {_ld_ex}")
    try:
        lipsync_only.resume()           # 1.115.0: lip-sync-only orders interrupted by a restart carry on
        def _ls_house():
            while True:
                lipsync_only.housekeeping()
                time.sleep(6 * 3600)
        threading.Thread(target=_ls_house, daemon=True, name="lipsync-only-housekeeping").start()
    except Exception as _ls_ex:
        print(f"[lipsync-only] startup error: {_ls_ex}")


# Resume interrupted long jobs a little after start-up so the app is fully up
# (and the first normal requests aren't competing with a resumed job).
_ld_timer = threading.Timer(20.0, _ld_startup)
_ld_timer.daemon = True
_ld_timer.start()


@app.get("/api/account/summary")
def account_summary(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
        
    import urllib.request as _ur
    
    def _fetch_and_filter(table):
        url = f"{SUPABASE_URL}/rest/v1/{table}?select=*&order=created_at.desc&limit=500"
        hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
        try:
            req = _ur.Request(url, headers=hdrs)
            with _ur.urlopen(req, timeout=10) as r:
                all_rows = json.load(r)
            if isinstance(all_rows, list):
                return [x for x in all_rows if str(x.get("uid")) == str(uid)]
        except Exception as e:
            print(f"[account_summary] Error fetching {table}: {e}")
        return []

    spends = _fetch_and_filter("credit_spends")
    orders = [dict(o, kind="pack") for o in _fetch_and_filter("credit_orders")]

    # Monthly plan credits (one row per paid subscription invoice, written by
    # _grant_subscription_credits) belong in the same list -- until now they
    # only showed up inside the total balance. Tolerant of the table having
    # no created_at column yet: falls back to unordered rows with no date.
    grants = []
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    for order_q in ("&order=created_at.desc", ""):
        try:
            req = _ur.Request(
                f"{SUPABASE_URL}/rest/v1/subscription_invoices?uid=eq.{uid}&select=*{order_q}&limit=200",
                headers=hdrs)
            with _ur.urlopen(req, timeout=10) as r:
                rows = json.load(r)
            grants = [{"created_at": g.get("created_at"), "credits": g.get("credits"),
                       "session_id": g.get("invoice_id"), "kind": "subscription"} for g in rows]
            break
        except Exception as e:
            print(f"[account_summary] Error fetching subscription_invoices{order_q}: {_http_err_detail(e)}")
    purchases = orders + grants
    purchases.sort(key=lambda p: p.get("created_at") or "", reverse=True)

    return {
        "credits": get_credits(uid) or 0,
        "purchases": purchases,
        "spends": spends
    }


# ===== "Your Finished Files" on the Account page =====
# Ownership of a job_id is decided by whether it shows up in this uid's own
# credit_spends rows (already written for every generate/merge/clone call --
# see _record_spend above), not a separate jobs table.
_MY_JOB_FILE_SUFFIXES = {
    "audio": "_final_dubbed.mp3",
    "video": "_final_dubbed_video.mp4",
    "lipsync": "_final_lipsync.mp4",
    "voices": "_final_voices.m4a",        # long dub: the dubbed voices alone (optional)
    "effects": "_final_effects.m4a",      # long dub: retained music / effects
    "corrections": "_final_corrections.m4a",
}


def _job_belongs_to_uid(uid: str, job_id: str) -> bool:
    if not uid or not job_id or not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    import urllib.request as _ur
    import urllib.parse as _up
    url = f"{SUPABASE_URL}/rest/v1/credit_spends?uid=eq.{_up.quote(str(uid), safe='')}&job_id=eq.{_up.quote(str(job_id), safe='')}&select=job_id&limit=1"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            return bool(json.load(r))
    except Exception:
        return False


# ---- storage per user -------------------------------------------------------------
def _user_job_ids(uid):
    """{job_id: newest created_at} of this user's jobs (from credit_spends), or None when the lookup failed."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/credit_spends?uid=eq.{uid}&select=job_id,created_at&order=created_at.desc&limit=1000"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        rows = []
        for offset in range(0, 200000, 1000):
            req = _ur.Request(url + f"&offset={offset}", headers=hdrs)
            with _ur.urlopen(req, timeout=10) as r:
                page = json.load(r)
            rows.extend(page)
            if len(page) < 1000:
                break
        else:
            return None  # refuse a storage check instead of using an incomplete history
    except Exception as e:
        print("[storage] job lookup error:", e)
        return None
    latest_seen = {}
    for row in rows:
        jid = row.get("job_id")
        if not jid or "/" in jid or "\\" in jid or ".." in jid:
            continue
        ts = row.get("created_at") or ""
        if jid not in latest_seen or ts > latest_seen[jid]:
            latest_seen[jid] = ts
    return latest_seen


def _job_output_files(jid):
    return [OUTPUT_DIR / f"{jid}{suffix}" for suffix in _MY_JOB_FILE_SUFFIXES.values()]


def _fmt_storage(nbytes):
    gb = nbytes / _GB
    if gb >= 1:
        return f"{gb:.2f} GB".replace(".00 GB", " GB")
    return f"{max(0.0, nbytes) / 1048576:.0f} MB"


def _storage_summary(uid, job_ids=None):
    """{"used_bytes", "quota_bytes", "quota_gb", "percent", "full", "plan_name", "subscribed"} for one user, or None
    when the user's jobs could not be looked up (callers then never block anybody)."""
    jobs = job_ids if job_ids is not None else _user_job_ids(uid)
    if jobs is None:
        return None
    used = 0
    for project in longdub_service.list_jobs_for_uid(uid):
        jobs.setdefault(project["id"], "")
    for jid in jobs:
        for p in _job_output_files(jid):
            try:
                if p.exists():
                    used += p.stat().st_size
            except Exception:
                pass
    subscribed, plan_name, gb = False, "", PAYONCE_STORAGE_GB
    try:
        prof = _read_subscription_profile(uid) if SUPABASE_SERVICE_KEY else None
        if prof is None:
            return None
        if prof.get("subscription_status") == "active":
            plan = _get_subscription_plan(prof.get("subscription_plan_key") or "")
            subscribed, plan_name, gb = True, plan.get("name") or "", float(plan.get("storage_gb") or STORAGE_FALLBACK_GB)
    except Exception as ex:
        print("[storage] plan lookup error:", ex)
        return None
    used += text_voice.audio_bytes(uid)          # the spoken lines and MP3s of Text to voice
    # Reference clips belong to the owner and count toward storage, too.
    for project in longdub_service.list_jobs_for_uid(uid):
        refdir = longdub_service.job_dir(project["id"]) / "editrefs"
        if refdir.is_dir():
            used += sum(p.stat().st_size for p in refdir.glob("*.wav") if p.is_file())
    quota = int(gb * _GB)
    return {"used_bytes": used, "quota_bytes": quota, "quota_gb": gb,
            "percent": round(100.0 * used / quota, 1) if quota > 0 else 100.0,
            "full": used >= quota, "plan_name": plan_name, "subscribed": subscribed}


def _storage_block(uid, need_bytes=0, replaces=None, reservation_id=None):
    """None when a new file of about need_bytes may be saved, else a 409 JSONResponse telling the user to delete
    finished files first. `replaces` = a file this job will overwrite (its size is given back). Guests and lookup
    failures are never blocked."""
    if not uid:
        return None
    try:
        sm = _storage_summary(uid)
    except Exception as ex:
        print("[storage] check failed:", ex)
        return JSONResponse({"error": "We could not check available storage. Please retry before starting."}, status_code=503)
    if sm is None:
        return JSONResponse({"error": "We could not check available storage. Please retry before starting."}, status_code=503)
    used, quota = sm["used_bytes"], sm["quota_bytes"]
    for project in longdub_service.list_jobs_for_uid(uid):
        reserved = project.get('status') in ('accepted', 'analyzing', 'confirmed', 'dubbing') or (
            project.get('capacity_reserved') and project.get('status') in ('uploading', 'estimated', 'editing') and not project.get('parked_at'))
        if project.get("id") != reservation_id and reserved:
            used += int(project.get("reserved_output_bytes") or 0)
    try:
        if replaces is not None and Path(replaces).exists():
            used = max(0, used - Path(replaces).stat().st_size)
    except Exception:
        pass
    need = max(0, int(need_bytes or 0))
    tail = ("Delete some finished files on your Account page to free space" +
            ("" if sm["subscribed"] and sm["plan_name"] == "Studio" else ", or upgrade your plan for more storage") + ".")
    if used >= quota:
        msg = f"Your storage is full ({_fmt_storage(used)} of {_fmt_storage(quota)} used). {tail}"
    elif need and used + need > quota:
        msg = (f"Not enough storage: this needs about {_fmt_storage(need)} but only {_fmt_storage(quota - used)} is free "
               f"({_fmt_storage(used)} of {_fmt_storage(quota)} used). {tail}")
    else:
        return None
    return JSONResponse({"error": msg, "storage_full": True, "storage": sm}, status_code=409)


@app.get("/api/storage")
def my_storage(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    sm = _storage_summary(uid)
    return {"storage": sm}


@app.get("/api/my_jobs")
def my_jobs(request: Request):
    """Every job of this user's that still has a finished output on disk --
    backs the Account page's file list. Reuses credit_spends for ownership
    instead of a new table; a job with no final file left (never produced
    one, or past the 30-day window) is simply left out. Also returns the
    user's storage meter (used / quota)."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    latest_seen = _user_job_ids(uid)
    jobs = []
    try:            # Long dub projects are charged under their own id, so their finished files are in the loop below too
        long_projects = {p["id"]: p for p in longdub_service.list_jobs_for_uid(uid)}
    except Exception as ex:
        print(f"[my_jobs] long dub projects not read: {ex}")
        long_projects = {}
    for jid, created_at in (latest_seen or {}).items():          # (None: the dub history could not be read; Text to voice is still listed)
        audio = OUTPUT_DIR / f"{jid}_final_dubbed.mp3"
        video = OUTPUT_DIR / f"{jid}_final_dubbed_video.mp4"
        lip = OUTPUT_DIR / f"{jid}_final_lipsync.mp4"
        existing = [p for p in (audio, video, lip) if p.exists()]
        if not existing:
            continue
        newest_mtime = max(p.stat().st_mtime for p in existing)
        jobs.append({
            "job_id": jid,
            "created_at": created_at,
            "has_audio": audio.exists(),
            "has_video": video.exists(),
            "has_lipsync": lip.exists(),
            "bytes": sum(p.stat().st_size for p in existing) + sum(
                (OUTPUT_DIR / f"{jid}{_MY_JOB_FILE_SUFFIXES[k]}").stat().st_size for k in ("voices", "effects")
                if (OUTPUT_DIR / f"{jid}{_MY_JOB_FILE_SUFFIXES[k]}").exists()),
            "expires_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(newest_mtime + CLEANUP_FINAL_OUTPUT_DAYS * 86400)),
        })
        project = long_projects.get(jid)
        if project is not None:     # 1.101.0: shown with its name, "Open project" and the separate tracks, not as an unnamed file
            jobs[-1].update(kind="longdub", title=longdub_service.project_name(project),
                            tracks=[k for k in longdub_service.TRACK_KINDS if longdub_service.track_file(project, k) is not None])
    try:            # the MP3s made with Text to voice (text_voice.py), kept by the same rule
        jobs += text_voice.finished_for(uid, CLEANUP_FINAL_OUTPUT_DAYS * 24 if _subscription_active(uid) else PAYONCE_OUTPUT_HOURS)
    except Exception as ex:
        print(f"[my_jobs] text to voice files not listed: {ex}")
    jobs.sort(key=lambda j: j["created_at"] or "", reverse=True)
    return {"jobs": jobs, "storage": _storage_summary(uid, latest_seen) if latest_seen is not None else None}


class AiLabelBody(BaseModel):
    corner: str = ""


@app.get("/api/ai_label")
def ai_label_get(request: Request):
    """The EU "AI modified" label this account puts on its videos: corner "tl" / "tr" / "bl" / "br", or "" (off)."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    return {"corner": ai_label.get(uid)}


@app.post("/api/ai_label")
def ai_label_post(body: AiLabelBody, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "ai_label", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": "Too many requests. Please wait a moment."}, status_code=429)
    corner = (body.corner or "").strip()
    if corner and corner not in ai_label.CORNERS:
        return JSONResponse({"error": "Please choose a corner or Off."}, status_code=400)
    saved = ai_label.set_(uid, corner)
    if saved is None:
        return JSONResponse({"error": "This setting could not be saved. Please try again."}, status_code=503)
    return {"corner": saved}


@app.get("/api/projects")
def my_projects(request: Request):
    """Every Long dub and Text to voice project of this account, for the Account page's Projects tab (1.101.0).
    Only an overview: each row opens the project on its own page, where all the work is done."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    out = []
    try:
        hide_api = not _get_api_settings().get("jobs_visible", True)
        for j in longdub_service.list_jobs_for_uid(uid):
            st = j.get("status") or ""
            if st == "account_cleanup" or (hide_api and isinstance(j.get("api"), dict)):
                continue
            files = [f for f in _job_output_files(j["id"]) if f.exists()]
            out.append({"kind": "longdub", "id": j["id"], "name": longdub_service.project_name(j), "status": st,
                        "minutes": round(float(j.get("duration") or 0) / 60.0, 1), "updated": j.get("updated") or j.get("created") or 0,
                        "bytes": sum(f.stat().st_size for f in files), "open": "/dub-long?open=" + j["id"]})
    except Exception as ex:
        print(f"[projects] long dub projects not listed: {ex}")
    try:
        sizes = {f["job_id"]: f.get("bytes") or 0 for f in text_voice.finished_for(uid)}
        for t in text_voice.list_jobs(uid, limit=300):
            out.append({"kind": "text", "id": t["id"], "name": t.get("title") or "", "status": "done" if t.get("audio_ready") else "draft",
                        "lines": t.get("lines") or 0, "updated": t.get("updated") or 0, "bytes": sizes.get(t["id"], 0),
                        "open": "/text-voice?open=" + t["id"]})
    except Exception as ex:
        print(f"[projects] text to voice projects not listed: {ex}")
    out.sort(key=lambda p: float(p.get("updated") or 0), reverse=True)
    return {"projects": out}


@app.get("/api/my_jobs/{job_id}/{kind}")
def my_job_file(job_id: str, kind: str, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    suffix = _MY_JOB_FILE_SUFFIXES.get(kind)
    if not suffix or "/" in job_id or "\\" in job_id or ".." in job_id:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _job_belongs_to_uid(uid, job_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    p = OUTPUT_DIR / f"{job_id}{suffix}"
    if not p.exists():
        return JSONResponse({"error": "This file has expired or was already deleted."}, status_code=404)
    media_type = "audio/mpeg" if kind == "audio" else ("audio/mp4" if kind in ("voices", "effects") else "video/mp4")
    return FileResponse(p, media_type=media_type, filename=p.name)


@app.delete("/api/my_jobs/{job_id}")
def delete_my_job(job_id: str, request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if "/" in job_id or "\\" in job_id or ".." in job_id:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _job_belongs_to_uid(uid, job_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    removed = 0
    for suffix in _MY_JOB_FILE_SUFFIXES.values():
        p = OUTPUT_DIR / f"{job_id}{suffix}"
        try:
            if p.exists():
                p.unlink()
                removed += 1
        except Exception:
            pass
        _drop_backup_copy(f"{job_id}{suffix}")      # "delete" means the off-site backup copy too, not only the server's file
    try:
        sm = _storage_summary(uid)
    except Exception:
        sm = None
    return {"status": "success", "removed": removed, "storage": sm}


def _drop_backup_copy(name):
    """Remove the off-site (R2) backup copy of one finished file. Best effort: when it cannot be done now, the
    automatic age limit in r2_backup.py removes the copy later. Never raises."""
    try:
        r2_backup.delete_final_output(name)
    except Exception as ex:
        print(f"[erase] backup copy of {name} could not be removed now: {ex}")


# What "Delete all my files now" may remove of a short dub besides the finished files: the original upload, the
# line audio and drafts, and the separated tracks. Never the small JSON receipts and lip-sync records next to them:
# those are what stops a charge or a refund being repeated, so they are not media and are never touched here.
_ERASE_MEDIA_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".pcm")


def _short_job_busy(job_id):
    """True while any step of this short dub is running or a lip-sync is still recorded as active."""
    for key in (job_id, f"merge_{job_id}", f"emotions_{job_id}", f"generate_{job_id}", f"lipsync_{job_id}"):
        progress = jobs_progress.get(key)
        if isinstance(progress, dict) and progress.get("status") == "processing":
            return True
    if operation_active(job_id):
        return True
    for folder in (OUTPUT_DIR, UPLOAD_DIR):
        if (folder / f"{job_id}_lipsync_active.json").exists():
            return True
    return False


def _erase_short_job(job_id):
    """Everything media this server keeps of one short dub (finished files and their backup copies, line audio and
    drafts, the original upload, the separated tracks). Returns how many finished files were removed, or None when
    the job was left alone because it is still being worked on."""
    jid = str(job_id or "")
    if not _JOB_ID_RE.fullmatch(jid):
        return 0
    if _short_job_busy(jid):
        return None
    import glob as _glob
    removed = 0
    for suffix in _MY_JOB_FILE_SUFFIXES.values():
        p = OUTPUT_DIR / f"{jid}{suffix}"
        try:
            if p.exists():
                p.unlink()
                removed += 1
        except Exception:
            pass
        _drop_backup_copy(f"{jid}{suffix}")
    for folder, pattern in ((OUTPUT_DIR, _glob.escape(jid) + "_*"), (UPLOAD_DIR, _glob.escape(jid) + "*")):
        try:
            found = list(folder.glob(pattern))
        except Exception:
            continue
        for p in found:
            try:
                if p.is_symlink():
                    continue
                if p.is_dir():
                    if p.name == f"{jid}_separated":
                        shutil.rmtree(p, ignore_errors=True)
                elif p.suffix.lower() in _ERASE_MEDIA_EXTS:
                    p.unlink()
            except Exception:
                pass
    return removed


def _may_still_have_files(last_seen, days=35):
    """False only when the job's newest history entry is clearly older than the longest time any file or backup
    copy is kept (30 days, plus the backup's own one-day margin). Anything unreadable counts as recent."""
    try:
        import datetime as _dt
        when = _dt.datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=_dt.timezone.utc)
        return (_dt.datetime.now(_dt.timezone.utc) - when).total_seconds() < days * 86400
    except Exception:
        return True


@app.post("/api/account/delete_files")
def delete_all_my_files(request: Request):
    """Account page: "Delete all my files now". Removes this user's finished files (and their off-site backup
    copies), short-dub working files and uploads, and Long dub projects. Keeps the account, credits, purchase
    history and saved voices. Anything still being processed is left alone and reported, never deleted half-way."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "erase_files", 5, 600):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    jobs = _user_job_ids(uid)
    if jobs is None:
        return JSONResponse({"error": "This feature is temporarily unavailable. Please try again later."}, status_code=503)
    projects_removed, skipped, long_ids = 0, 0, set()
    with longdub_service.account_lock(uid):
        for project in longdub_service.list_jobs_for_uid(uid):
            jid = project.get("id")
            long_ids.add(jid)
            try:
                ok, _err = longdub_service.delete_job(project, uid)
            except Exception as ex:
                print(f"[erase] long dub project {jid} could not be deleted now: {ex}")
                ok = False
            if ok:
                projects_removed += 1
            else:
                skipped += 1
    files_removed = 0
    for jid, last_seen in jobs.items():
        if jid in long_ids:
            continue                         # a long dub project's own files went with the project (or it is busy and stays)
        if not _may_still_have_files(last_seen):
            continue                         # older than every retention limit: nothing of it is left to find, and no backup copy either
        result = _erase_short_job(jid)
        if result is None:
            skipped += 1
        else:
            files_removed += result
    tv_removed, tv_busy = text_voice.delete_all_for(uid)      # Text to voice projects: their text and their MP3s
    files_removed += tv_removed
    skipped += tv_busy
    try:
        sm = _storage_summary(uid)
    except Exception:
        sm = None
    return {"status": "success", "files_removed": files_removed, "projects_removed": projects_removed,
            "skipped_busy": skipped, "storage": sm}


def account_summary_diag(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
        
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/credit_spends?select=*&order=created_at.desc&limit=5"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    
    raw_data = []
    err = None
    status_code = None
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            status_code = r.status
            raw_data = json.load(r)
    except Exception as e:
        err = str(e)
        
    return {
        "uid_used": str(uid),
        "supabase_status": status_code,
        "raw_count": len(raw_data) if isinstance(raw_data, list) else "not a list",
        "error": err,
        "first_row": raw_data[0] if raw_data else None,
        "credits": get_credits(uid) or 0
    }


# --- PUBLIC PAGES ROUTING (Auto-injected fix) ---
@app.get("/help")
@app.get("/help.html")
def public_help_page():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "help.html"))

@app.get("/privacy")
@app.get("/privacy.html")
def public_privacy_page():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy.html"))

@app.get("/api-docs")
def public_api_docs_page():
    """The customer guide to the public API (static page; the test tool is embedded in it)."""
    return FileResponse(Path(__file__).resolve().parent / "api_docs.html", media_type="text/html")


@app.get("/terms")
@app.get("/terms.html")
def public_terms_page():
    from fastapi.responses import FileResponse
    import os
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "terms.html"))


# --- SEARCH ENGINES: robots.txt + sitemap.xml ---------------------------------
import guides
# Public pages are listed for Google; the app, the admin pages, the API and the
# login/gate pages are not. SITE_URL (Railway variable) overrides the address.
SITE_URL = (os.environ.get("SITE_URL") or "https://lisanai.org").rstrip("/")
SITEMAP_PAGES = ["/", "/pricing", "/help", "/privacy", "/terms", "/imprint"] + guides.paths()      # the guides (guides.py)


@app.get("/guides")
def guides_index():
    return HTMLResponse(guides.index_html(), headers={"Cache-Control": "public, max-age=600"})


@app.get("/guides/{slug}")
def guides_page(slug: str):
    page = guides.guide_html(slug)
    if page is None:
        return HTMLResponse("Not found", status_code=404)
    return HTMLResponse(page, headers={"Cache-Control": "public, max-age=600"})


@app.get("/robots.txt")
def robots_txt():
    from fastapi.responses import PlainTextResponse
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /admin\n"
        "Disallow: /app$\n"
        "Disallow: /app/\n"
        "Disallow: /account\n"
        "Disallow: /auth/\n"
        "Disallow: /gate\n"
        "Disallow: /debug-keys\n"
        "\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )
    return PlainTextResponse(body, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sitemap.xml")
def sitemap_xml():
    from fastapi.responses import Response
    urls = "".join(f"  <url><loc>{SITE_URL}{p}</loc></url>\n" for p in SITEMAP_PAGES)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + urls + '</urlset>\n')
    return Response(xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})

    
    # ============================================================
# ADMIN ROUTES â€” protected by APP_PASSWORD env var
# ============================================================
import hmac
import time
import secrets

# In-memory admin session tokens (valid for 4 hours)
_ADMIN_TOKENS = {}
ADMIN_TOKEN_TTL = 4 * 3600  # 4 hours

# ---- Durable backing store for admin sessions, same reasoning as
# _persist_session/_restore_session_from_db up in AUTH: _ADMIN_TOKENS is
# plain in-memory state, wiped on every Railway restart, which used to
# force a fresh /admin login after every deploy even mid-session.
# Needs one new Supabase table (run once in the SQL editor):
#   CREATE TABLE IF NOT EXISTS admin_sessions (
#     token text PRIMARY KEY,
#     created_at timestamptz DEFAULT now()
#   );
# From 30 October 2026 Supabase no longer gives a new table API access by itself: this grant is part of creating it
# (without it the server gets "permission denied"). Only service_role, because only this server reads and writes it.
#   GRANT SELECT, INSERT, UPDATE, DELETE ON public.admin_sessions TO service_role;
def _persist_admin_session(token):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY or not token:
        return

    def _run():
        import urllib.request as _ur
        body = json.dumps({"token": token}).encode("utf-8")
        req = _ur.Request(
            f"{SUPABASE_URL}/rest/v1/admin_sessions",
            data=body,
            headers={
                "apikey": SUPABASE_SERVICE_KEY,
                **sb_auth(SUPABASE_SERVICE_KEY),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="POST")
        try:
            _ur.urlopen(req, timeout=10)
        except Exception as ex:
            print(f"[admin-session] could not persist session: {ex}")

    threading.Thread(target=_run, daemon=True).start()


def _restore_admin_session_from_db(token):
    if not token or not _SAFE_TOKEN_RE.fullmatch(str(token)):
        return None
    """Returns the session's created_at as epoch seconds if the token
    exists and is still within ADMIN_TOKEN_TTL, else None. The expiry
    check happens server-side in the query itself (created_at=gt.<cutoff>)
    so an already-expired row is never even fetched."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY or not token:
        return None
    import urllib.parse as _uparse
    try:
        cutoff = _uparse.quote(
            (datetime.now(timezone.utc) - timedelta(seconds=ADMIN_TOKEN_TTL)).isoformat(), safe="")
        url = (f"{SUPABASE_URL}/rest/v1/admin_sessions?token=eq.{token}"
               f"&created_at=gt.{cutoff}&select=created_at")
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_SERVICE_KEY,
            **sb_auth(SUPABASE_SERVICE_KEY),
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.load(r)
    except Exception as ex:
        print(f"[admin-session] could not restore session: {ex}")
        return None
    if not rows:
        return None
    try:
        return datetime.fromisoformat(rows[0]["created_at"].replace("Z", "+00:00")).timestamp()
    except Exception:
        # Found a valid, non-expired row but couldn't parse its timestamp --
        # treat it as freshly restored rather than reject a legitimate login.
        return time.time()


def _admin_check(request):
    """Returns True if request has a valid admin token."""
    tok = request.headers.get("X-Admin-Token", "")
    if not tok:
        return False
    if tok not in _ADMIN_TOKENS:
        restored_ts = _restore_admin_session_from_db(tok)
        if restored_ts is None:
            return False
        _ADMIN_TOKENS[tok] = restored_ts
    # Check expiry
    if time.time() - _ADMIN_TOKENS[tok] > ADMIN_TOKEN_TTL:
        del _ADMIN_TOKENS[tok]
        return False
    return True

# The settings last read successfully (also on disk): used when the database cannot be read for a moment, so a timeout never
# swaps the admin's prices and switches for the built-in defaults. See pricing_cache.py.
_pricing_last_good = pricing_cache.LastGood(DATA_DIR / "pricing_last_good.json")

def _get_pricing_config():
    """Returns pricing config from DB, with defaults if not set."""
    # Uses Supabase service key to read from a `pricing_config` table
    # If table doesn't exist or is empty, returns defaults
    from signup_credits import configured_amount, DEFAULT_SIGNUP_CREDITS
    defaults = {
        "freeCredits": DEFAULT_SIGNUP_CREDITS,
        "minReserve": 150,
        "maxVideoMin": 60,
        # Real per-step charges -- these are the ones actually read by
        # _watch_and_deduct() and /api/merge_video below.
        "transcribeCredits": 3,
        "mergeCredits": 1,
        "charsPerCredit": 60,
        "cloneCredits": 5,
        # Lip-sync (Step 7, Wan 3.0 via Alibaba Model Studio) is billed per
        # second of the source video, not a flat fee. Real cost, confirmed
        # by Ali's own test: $1.73 for a 15-second clip at 720P = ~$0.1153/sec.
        # Credit packs sell for as little as $0.006/credit (the 25,000-credit
        # Studio pack), so pricing has to clear the cost even at that bulk
        # rate, not just at the $0.01/credit starter rate. 40 credits/sec
        # gives ~52% margin at the cheapest pack and up to ~71% at the
        # starter pack (2025-09 numbers -- re-check if Alibaba's per-second
        # rate changes, or if the resolution in lipsync_service.py's Wan 3.0
        # call ever changes from 720P). See /api/lipsync for how it's charged.
        # Editable live from the admin panel without a redeploy -- this is
        # only the fallback used if that panel has never set a value.
        "lipsyncCreditsPerSec": 40,
        # Which lip-sync provider /api/lipsync calls -- "topview" (Topview
        # AI's API Router, reselling the same Wan 3.0 model at a lower price,
        # see TOPVIEW_API_KEY in config.py) or "wan3" (direct Alibaba Model
        # Studio call, see DASHSCOPE_API_KEY). Defaults to "topview" as of
        # 2026-11-16 (Ali's call: "prepare the switch in admin page and set
        # topview as default"). Editable live from the admin Lip-sync tab.
        # 1.99.2 (Ali, 16 Nov 2026): back to "wan3" -- Topview's API refused his test clip in
        # its safety review although the same clip works in Topview's own app.
        "lipsyncProvider": "wan3",
        # Google Analytics 4 Measurement ID (e.g. "G-XXXXXXXXXX"), set from
        # the admin panel. Empty string = analytics off. The landing() route
        # below injects Google's gtag.js snippet server-side into the page
        # only when this is set, so nothing is tracked until admin turns it on.
        "gaMeasurementId": "",
        "packs": DEFAULT_PACKS,
        # Monthly subscription (Ali's request, 2026-09-26): an alternative to
        # the one-time packs above -- recurring monthly charge that grants
        # this many credits every billing period AND keeps that user's
        # finished outputs for the full CLEANUP_FINAL_OUTPUT_DAYS (30) instead
        # of the short PAYONCE_OUTPUT_HOURS (48h) window pay-once/free users
        # get. See /api/billing/subscribe and the stripe_webhook handling of
        # invoice.paid / customer.subscription.* further down. Editable live
        # from the admin panel (Pricing tab) -- these are only the fallback
        # defaults used if that panel has never saved a value.
        "subscriptionName": "Pro Monthly",
        "subscriptionCredits": 4000,
        "subscriptionPriceUsd": 29.0,
        # Draft multi-tier replacement for the three flat fields just above
        # -- see DEFAULT_SUBSCRIPTION_PLANS' comment. Additive/inert until
        # /api/billing/subscribe is generalized to read it.
        "subscriptionPlans": DEFAULT_SUBSCRIPTION_PLANS,
        # On/off switch for the site-wide "private testing" access gate
        # (see SITE_GATE_PASSWORD in config.py and AuthMiddleware in this
        # file). The actual password lives only in Railway's env var --
        # this is just whether that gate is currently enforced, so Ali can
        # flip it off/on from the admin panel without a Railway trip.
        # Defaults to True so setting the env var alone reproduces the
        # original always-on behavior until someone changes this in admin.
        "siteGateEnabled": True,
        # Independent on/off switches for the two automatic usage-alert
        # emails -- see _eleven_alerts_enabled / _railway_alerts_enabled
        # above. Both default to True (send them) so nothing changes until
        # Ali visits admin and turns one off. Only gates the EMAIL; polling
        # and the admin dashboard's live numbers are unaffected.
        "elevenAlertsEnabled": True,
        "railwayAlertsEnabled": True,
        # Third e-mail switch (Oct 2026): "the server disk is getting full".
        # See disk_guard.py. Defaults to True like the other two.
        "diskAlertsEnabled": True,
        # Which voice engine NEW clones + generations use -- "elevenlabs"
        # (default, unchanged behavior) or "inworld" (added 2026-09-27, see
        # inworld_service.py). A voice already cloned keeps using whichever
        # engine created it forever (_voice_engines_for_ids) -- this switch
        # only decides what happens going forward, so flipping it back and
        # forth never breaks an existing saved voice.
        "voiceEngine": "elevenlabs",
        # Inworld's OWN per-step rates, separate from charsPerCredit/
        # cloneCredits above (which are ElevenLabs' rates, kept under their
        # original names for backward compatibility -- no DB migration
        # needed for those two). Added 2026-09-27 because the two engines'
        # real costs are genuinely different (see the research notes in this
        # session's history) -- a single shared rate would over- or under-
        # charge whichever engine it wasn't tuned for. _watch_and_deduct()
        # below reads each engine's own char count from usage_bucket() and
        # applies its own rate; /api/clone and /api/upload_custom_voice pick
        # the matching clone rate by engine. Defaulted equal to ElevenLabs'
        # own defaults as a safe starting point -- Ali should verify/adjust
        # these once real Inworld invoice data is in (per this session's
        # established pattern: trust the vendor's own billing over a guess).
        "inworldCharsPerCredit": 60,
        "inworldCloneCredits": 5,
        # Custom-voice storage slots on the Inworld plan (100 on On-Demand).
        # Inworld has no API that reports this, so it's set by hand here and
        # used by service_usage_monitor to show "used / limit" and to send the
        # "slots running out" alert email. Raise it when the plan is upgraded.
        "inworldSlotLimit": 100,
        # Which visual skin the customer-facing app pages (index.html /app,
        # account.html /account) use -- "classic" (default, today's live
        # design, unchanged) or "new" (the ElevenLabs-inspired redesign
        # reviewed at https://claude.ai/artifact/7bxXu3iYVkriAssDK4QvNn,
        # added 2026-09-28). Purely cosmetic: home()/account_page() below
        # set class="ui-new" on <body> server-side when this is "new", and
        # styles.css's body.ui-new block re-tints CSS custom properties --
        # same mechanism as the existing dark-mode toggle, nothing
        # functional changes either way. Flippable live from the admin
        # panel's "App Appearance" card -- takes effect on next page load,
        # no redeploy needed.
        "uiStyle": "classic",
        # Which design of the public home page visitors see: "classic" (the original) or "studio" (serif, square corners).
        # Switched in the admin panel's "Home Page Design" card; see landing_look.py. Stored in pricing_config.landing_style.
        "landingStyle": "classic",
        # Long dub (longdub_service.py): longest video allowed, in
        # minutes, and the per-minute charge for transcribing + speaker
        # detection + translating it. Both editable in the admin panel.
        "longDubMaxMin": 60,
        "longDubAnalysisPerMin": 2,
        "longDubFlatCredits": 10,
        "longDubLipsyncMaxMin": 3,
        # Credits charged per cent of Gemini cost (translate, emotions and the other Gemini calls of a short dub).
        # 1 = a credit per cent, as before. Used by the Generate charge and by the button prices (see /api/pricing).
        "geminiCreditsPerCent": 1.0,
        # Parallel jobs, gated by memory (see whisper_service.CONC): max jobs at once, real memory one job can reach (GB),
        # the ceiling as % of the server's memory limit, and the limit itself in GB (0 = read it from the container).
        "concurrency": {"max": 2, "needGb": 5.0, "pct": 80, "limitGb": 0},
        # The AI helper (chat box): on/off, the whole site's daily spending cap in dollars, daily messages per signed-in user / per guest.
        "assistant": {"enabled": True, "dailyBudgetUsd": 2.0, "userDailyMsgs": 60, "guestDailyMsgs": 15, "notes": "", "creditsPerCent": 1.0},
    }
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return defaults
    try:
        import urllib.request as _ur
        # order=updated_at.desc&limit=1 -- this table is meant to hold exactly
        # one row (id="singleton"), but nothing in Supabase actually enforces
        # that uniqueness, and the upsert in _save_pricing_config() below can
        # only truly merge into the existing row if "id" is a real primary/
        # unique key there. If it isn't, every save quietly INSERTs another
        # "singleton" row instead of updating one, and a plain SELECT with no
        # ORDER BY returns them in whatever order Postgres feels like -- which
        # is exactly the "admin edit shows up, then reverts" flicker Ali saw
        # with the subscription name. Explicitly taking the most-recently-
        # updated row makes every read deterministic regardless of whether
        # duplicates exist underneath; it's a no-op if there's truly only one
        # row. Worth checking Supabase's table editor for multiple rows with
        # id="singleton" -- if there are several, a UNIQUE constraint on id
        # would stop new ones from being created (this fix only papers over
        # existing duplicates, it doesn't prevent new ones).
        url = f"{SUPABASE_URL}/rest/v1/pricing_config?id=eq.singleton&select=*&order=updated_at.desc&limit=1"
        hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=5) as r:
            rows = json.load(r)
        if rows and isinstance(rows, list) and len(rows) > 0:
            row = rows[0]
            cfg = {
                "freeCredits": configured_amount(row.get("free_credits", defaults["freeCredits"])),
                "minReserve": row.get("min_reserve", defaults["minReserve"]),
                "maxVideoMin": row.get("max_video_min", defaults["maxVideoMin"]),
                "transcribeCredits": row.get("transcribe_credits", defaults["transcribeCredits"]),
                "mergeCredits": row.get("merge_credits", defaults["mergeCredits"]),
                "charsPerCredit": row.get("chars_per_credit", defaults["charsPerCredit"]),
                "cloneCredits": row.get("clone_credits", defaults["cloneCredits"]),
                "lipsyncCreditsPerSec": row.get("lipsync_credits_per_sec", defaults["lipsyncCreditsPerSec"]),
                "lipsyncProvider": row.get("lipsync_provider") or defaults["lipsyncProvider"],
                "gaMeasurementId": row.get("ga_measurement_id", defaults["gaMeasurementId"]),
                "packs": row.get("packs", defaults["packs"]),
                # "or" (not a plain .get default) -- once the column exists,
                # an untouched singleton row has it present but NULL, and
                # .get()'s default only fires when the key is missing
                # entirely, not when its value is None.
                "subscriptionName": row.get("subscription_name") or defaults["subscriptionName"],
                "subscriptionCredits": row.get("subscription_credits") or defaults["subscriptionCredits"],
                "subscriptionPriceUsd": row.get("subscription_price_usd") or defaults["subscriptionPriceUsd"],
                "subscriptionPlans": row.get("subscription_plans") or defaults["subscriptionPlans"],
                # NOT the "or" pattern used above -- this is a boolean, and
                # "False or True" would wrongly become True, silently
                # ignoring an admin who turned the gate off. None (column
                # missing OR present-but-NULL) is the only case that should
                # fall back to the default; an explicit True/False from the
                # admin panel must always win.
                "siteGateEnabled": defaults["siteGateEnabled"] if row.get("site_gate_enabled") is None else bool(row.get("site_gate_enabled")),
                "elevenAlertsEnabled": defaults["elevenAlertsEnabled"] if row.get("eleven_alerts_enabled") is None else bool(row.get("eleven_alerts_enabled")),
                "railwayAlertsEnabled": defaults["railwayAlertsEnabled"] if row.get("railway_alerts_enabled") is None else bool(row.get("railway_alerts_enabled")),
                "diskAlertsEnabled": defaults["diskAlertsEnabled"] if row.get("disk_alerts_enabled") is None else bool(row.get("disk_alerts_enabled")),
                "voiceEngine": row.get("voice_engine") or defaults["voiceEngine"],
                "inworldCharsPerCredit": row.get("inworld_chars_per_credit") or defaults["inworldCharsPerCredit"],
                "inworldCloneCredits": row.get("inworld_clone_credits") or defaults["inworldCloneCredits"],
                "inworldSlotLimit": row.get("inworld_slot_limit") or defaults["inworldSlotLimit"],
                # "or" (not a plain .get default), same reasoning as
                # siteGateEnabled above but for a string column: before the
                # ui_style migration is run, or on an untouched row, this
                # column simply isn't present in `row` and .get() returns
                # None, falling back to "classic" -- safe either way.
                "uiStyle": row.get("ui_style") or defaults["uiStyle"],
                # Unknown or missing (column not added yet, untouched row) means the classic design.
                "landingStyle": landing_look.clean_look(row.get("landing_style")) or defaults["landingStyle"],
                "longDubMaxMin": row.get("long_dub_max_min") or defaults["longDubMaxMin"],
                "longDubAnalysisPerMin": defaults["longDubAnalysisPerMin"] if row.get("long_dub_analysis_per_min") is None else row.get("long_dub_analysis_per_min"),
                "longDubFlatCredits": defaults["longDubFlatCredits"] if row.get("long_dub_flat_credits") is None else row.get("long_dub_flat_credits"),
                "longDubLipsyncMaxMin": row.get("long_dub_lipsync_max_min") or defaults["longDubLipsyncMaxMin"],
                "geminiCreditsPerCent": _gemini_cpc(row.get("gemini_credits_per_cent")),
                "concurrency": _conc_cfg(row.get("concurrency")),
                "assistant": _assistant_cfg(row.get("assistant")),
            }
            _pricing_last_good.remember(cfg)
            return cfg
    except Exception as ex:
        print(f"[admin] pricing_config load error: {ex}")
        # The database could not be read (a timeout, a short outage): go on with the settings last read successfully, not
        # with the built-in defaults. Keys added since then fall back to their defaults.
        kept, age = _pricing_last_good.recall()
        if kept is not None:
            print(f"[admin] pricing_config: using the settings read {int(age)} s ago")
            merged = dict(defaults)
            merged.update(kept)
            return merged
    return defaults

def _conc_cfg(v):
    """Parallel-job settings from the database (a dict or JSON text), each value kept inside a safe range."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            v = None
    v = v if isinstance(v, dict) else {}

    def num(k, lo, hi, d):
        try:
            x = float(v.get(k))
        except (TypeError, ValueError):
            return d
        return min(hi, max(lo, x)) if x == x else d
    return {"max": int(num("max", 1, 4, 2)), "needGb": num("needGb", 1, 20, 5.0),
            "pct": num("pct", 30, 95, 80), "limitGb": num("limitGb", 0, 256, 0)}


def _assistant_cfg(v):
    """The AI helper's admin settings (a dict or JSON text), each value kept inside a safe range."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            v = None
    v = v if isinstance(v, dict) else {}

    def num(k, lo, hi, d):
        try:
            x = float(v.get(k))
        except (TypeError, ValueError):
            return d
        return min(hi, max(lo, x)) if x == x else d
    return {"enabled": bool(v.get("enabled", True)), "dailyBudgetUsd": num("dailyBudgetUsd", 0, 1000, 2.0),
            "userDailyMsgs": int(num("userDailyMsgs", 1, 1000, 60)), "guestDailyMsgs": int(num("guestDailyMsgs", 0, 1000, 15)),
            "notes": str(v.get("notes") or "").strip()[:6000], "creditsPerCent": num("creditsPerCent", 0, 100, 1.0)}


def _apply_assistant(cfg=None):
    try:
        assistant_service.set_settings(_assistant_cfg(cfg if cfg is not None else _get_pricing_config().get("assistant")))
    except Exception as ex:
        print(f"[assistant] could not apply the settings: {ex}")


def _apply_concurrency(cfg=None):
    """Hands the admin's parallel-job settings to the queue. Never raises."""
    try:
        whisper_service.set_concurrency(_conc_cfg(cfg if cfg is not None else _get_pricing_config().get("concurrency")))
    except Exception as ex:
        print(f"[queue] could not apply the parallel-job settings: {ex}")


def _concurrency_refresher():
    while True:
        keep_awake.sleep(60)          # reads the settings from the database: not while the site is quiet
        _apply_concurrency()
        _apply_assistant()


def _gemini_cpc(v):
    """Credits per cent of Gemini cost: a number from 0.1 to 100, 1 when missing or unreadable."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 1.0
    return min(100.0, max(0.1, x)) if x == x else 1.0


def _save_pricing_config(config):
    """Saves pricing config to DB (upsert â€” creates the singleton row if it
    doesn't exist yet, updates it if it does). Previously this used PATCH,
    which only updates an EXISTING row matching id=eq.singleton â€” if that
    row had never been created, PATCH silently matched zero rows and
    returned success without writing anything, so admin edits looked saved
    but never actually persisted (and public pages kept showing defaults)."""
    from credit_billing import validate_pricing
    try:
        config = validate_pricing(config)
    except ValueError as ex:
        return False, str(ex)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False, "Supabase not configured"  # not in DB, but UI already shows current values
    try:
        import re as _re
        import urllib.request as _ur
        # Accept either the bare Measurement ID ("G-NBWB2VYYE4") or the
        # whole <script> snippet Google's setup page tells you to paste --
        # pull just the "G-..." ID out of whatever was typed in, so pasting
        # Google's full install snippet into this one field still works.
        _raw_ga = (config.get("gaMeasurementId") or "").strip()
        _ga_match = _re.search(r"G-[A-Za-z0-9]{4,20}", _raw_ga)
        _clean_ga = _ga_match.group(0) if _ga_match else _raw_ga
        body = json.dumps({
            "id": "singleton",
            "free_credits": config.get("freeCredits", 100),
            "min_reserve": config.get("minReserve", 150),
            "max_video_min": config.get("maxVideoMin", 60),
            "transcribe_credits": config.get("transcribeCredits", 3),
            "merge_credits": config.get("mergeCredits", 1),
            "chars_per_credit": config.get("charsPerCredit", 60),
            "clone_credits": config.get("cloneCredits", 5),
            "lipsync_credits_per_sec": config.get("lipsyncCreditsPerSec", 10),
            "lipsync_provider": config.get("lipsyncProvider") if config.get("lipsyncProvider") in ("topview", "wan3", "eleven") else "wan3",
            "ga_measurement_id": _clean_ga,
            "packs": config.get("packs", []),
            "subscription_name": config.get("subscriptionName", "Pro Monthly"),
            "subscription_credits": config.get("subscriptionCredits", 4000),
            "subscription_price_usd": config.get("subscriptionPriceUsd", 29.0),
            "subscription_plans": config.get("subscriptionPlans", []),
            "site_gate_enabled": bool(config.get("siteGateEnabled", True)),
            "eleven_alerts_enabled": bool(config.get("elevenAlertsEnabled", True)),
            "railway_alerts_enabled": bool(config.get("railwayAlertsEnabled", True)),
            "voice_engine": config.get("voiceEngine") if config.get("voiceEngine") in ("elevenlabs", "inworld") else "elevenlabs",
            "inworld_chars_per_credit": config.get("inworldCharsPerCredit", 60),
            "inworld_clone_credits": config.get("inworldCloneCredits", 5),
            "inworld_slot_limit": max(1, int(config.get("inworldSlotLimit") or 100)),
            "ui_style": config.get("uiStyle") if config.get("uiStyle") in ("classic", "new") else "classic",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }).encode("utf-8")
        # on_conflict=id -- without this, "resolution=merge-duplicates" only
        # upserts correctly if PostgREST can already tell "id" is this
        # table's unique/primary key on its own. If it can't (a very plausible
        # explanation for the flakiness reported here: an edit shows up once,
        # then reverts), every save silently INSERTs another row instead of
        # updating the one row this table is meant to hold -- explicit
        # on_conflict=id forces the ON CONFLICT target instead of leaving it
        # to guesswork. If "id" genuinely has no unique constraint in
        # Supabase, this makes the save fail loudly (surfaced to the admin
        # panel below) instead of quietly misbehaving -- that failure would
        # mean a UNIQUE constraint on pricing_config.id needs adding directly
        # in Supabase, which isn't something this code can do on its own.
        url = f"{SUPABASE_URL}/rest/v1/pricing_config?on_conflict=id"
        hdrs = {
            "apikey": SUPABASE_SERVICE_KEY,
            **sb_auth(SUPABASE_SERVICE_KEY),
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"
        }
        req = _ur.Request(url, data=body, headers=hdrs, method="POST")
        with _ur.urlopen(req, timeout=10) as r:
            pass
        failed_settings = []
        # The two Long dub settings are written in their OWN request:
        # if their columns don't exist yet (SQL not run), only this small
        # write fails -- the main save above (everything else) is unaffected.
        try:
            _ld_body = json.dumps({
                "id": "singleton",
                "long_dub_max_min": max(1, int(float(config.get("longDubMaxMin") or 10))),
                "long_dub_analysis_per_min": max(0.0, float(config.get("longDubAnalysisPerMin") if config.get("longDubAnalysisPerMin") is not None else 2)),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_ld_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _ld_ex:
            print(f"[admin] long-dub settings not saved (has the long_dub_* SQL been run?): {_ld_ex}")
            failed_settings.append("long-video limits and analysis price: " + _http_error_detail(_ld_ex))
        # The long-dub flat fee also gets its OWN request: its column
        # (long_dub_flat_credits) may not exist yet, and then only this write fails.
        try:
            _ff_body = json.dumps({
                "id": "singleton",
                "long_dub_flat_credits": max(0, int(float(config.get("longDubFlatCredits") if config.get("longDubFlatCredits") is not None else 10))),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_ff_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _ff_ex:
            print(f"[admin] long-dub flat fee not saved (has long_dub_flat_credits been added to pricing_config?): {_ff_ex}")
            failed_settings.append("long-video processing price: " + _http_error_detail(_ff_ex))
        # The disk-alert switch also gets its OWN request: if its column hasn't been
        # added yet (see the ALTER TABLE in the release notes), only this write
        # fails and the main save above is unaffected.
        try:
            _da_body = json.dumps({
                "id": "singleton",
                "disk_alerts_enabled": bool(config.get("diskAlertsEnabled", True)),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_da_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _da_ex:
            print(f"[admin] disk-alert switch not saved (has disk_alerts_enabled been added to pricing_config?): {_da_ex}")
            failed_settings.append("storage alerts: " + _http_error_detail(_da_ex))
        # The Gemini price factor in its own request too: if its column has not been added yet, only this write fails.
        try:
            _gc_body = json.dumps({
                "id": "singleton",
                "gemini_credits_per_cent": _gemini_cpc(config.get("geminiCreditsPerCent")),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_gc_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _gc_ex:
            print(f"[admin] Gemini price factor not saved (has gemini_credits_per_cent been added to pricing_config?): {_gc_ex}")
            failed_settings.append("text price factor: " + _http_error_detail(_gc_ex))
        # The AI helper's settings in their own request too (one JSON column, see the SQL in the admin page).
        try:
            _as_body = json.dumps({
                "id": "singleton",
                "assistant": _assistant_cfg(config.get("assistant")),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_as_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _as_ex:
            print(f"[admin] AI helper settings not saved (has the assistant column been added to pricing_config?): {_as_ex}")
            failed_settings.append("helper settings: " + _http_error_detail(_as_ex))
        # Parallel-job settings in their own request too (one JSON column, see the SQL in the admin page).
        try:
            _cc_body = json.dumps({
                "id": "singleton",
                "concurrency": _conc_cfg(config.get("concurrency")),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_cc_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _cc_ex:
            print(f"[admin] parallel-job settings not saved (has the concurrency column been added to pricing_config?): {_cc_ex}")
            failed_settings.append("parallel-job settings: " + _http_error_detail(_cc_ex))
        # ...and the lip-sync length limit in its own request too (its column came later).
        try:
            _ll_body = json.dumps({
                "id": "singleton",
                "long_dub_lipsync_max_min": max(1, int(float(config.get("longDubLipsyncMaxMin") or 3))),
            }).encode("utf-8")
            with _ur.urlopen(_ur.Request(url, data=_ll_body, headers=hdrs, method="POST"), timeout=10):
                pass
        except Exception as _ll_ex:
            print(f"[admin] long-dub lip-sync limit not saved (has the long_dub_lipsync_max_min SQL been run?): {_ll_ex}")
            failed_settings.append("lip-sync length limit: " + _http_error_detail(_ll_ex))
        # The home page design in its own request too, and only when it changed: its column (landing_style) may not exist
        # yet, and then only choosing a different design fails (with the SQL to run), not every other admin save.
        try:
            if "landingStyle" in config:
                _want_look = landing_look.clean_look(config.get("landingStyle")) or landing_look.DEFAULT_LOOK
                if _want_look != (_get_pricing_config().get("landingStyle") or landing_look.DEFAULT_LOOK):
                    _lk_body = json.dumps({"id": "singleton", "landing_style": _want_look}).encode("utf-8")
                    with _ur.urlopen(_ur.Request(url, data=_lk_body, headers=hdrs, method="POST"), timeout=10):
                        pass
        except Exception as _lk_ex:
            print(f"[admin] home page design not saved (has landing_style been added to pricing_config?): {_lk_ex}")
            failed_settings.append("home page design: " + _http_error_detail(_lk_ex) + " (run once in Supabase: ALTER TABLE pricing_config ADD COLUMN IF NOT EXISTS landing_style text;)")
        if failed_settings:
            return False, "Some settings were saved, but these could not be saved: " + "; ".join(failed_settings) + ". Review and save again."
        return True, None
    except Exception as ex:
        detail = _http_error_detail(ex)
        print(f"[admin] pricing_config save error: {detail}")
        return False, detail

# Parallel-job settings: applied once at start-up and then every minute (and right after the admin saves).
# Placed after _get_pricing_config / _save_pricing_config so everything they use already exists.
_apply_concurrency()
assistant_service.set_key(GEMINI_API_KEY)
_apply_assistant()
threading.Thread(target=_concurrency_refresher, daemon=True, name="concurrency-refresh").start()

_admin_fail_all: List[float] = []


class AdminLoginRequest(BaseModel):
    code: str = ""
    password: str = ""

@app.post("/api/admin/login")
def admin_login(req: AdminLoginRequest, request: Request):
    if _login_rate_limited(request):
        return JSONResponse({"error": "Too many attempts. Try again in a few minutes."}, status_code=429)
    code = req.code or req.password
    if not code or not ADMIN_PASSWORD:
        return JSONResponse({"error": "admin access disabled"}, status_code=403)
    # Global cap on top of the per-IP one: the per-IP key comes from the
    # X-Forwarded-For header, which a client can forge to look like a new
    # address on every try. Across ALL callers, no more than this many wrong
    # admin codes per window.
    _now = time.time()
    _admin_fail_all[:] = [t for t in _admin_fail_all if _now - t < 600]
    if len(_admin_fail_all) >= 30:
        return JSONResponse({"error": "Too many attempts. Try again in a few minutes."}, status_code=429)
    if not _safe_eq(code, ADMIN_PASSWORD):
        _record_login_fail(request)
        _admin_fail_all.append(_now)
        print(f"[security] wrong admin code from {_client_ip(request)}")
        return JSONResponse({"error": "invalid code"}, status_code=401)
    token = secrets.token_urlsafe(32)
    _ADMIN_TOKENS[token] = _time.time()
    _persist_admin_session(token)
    return {"token": token}
def _get_generated_minutes():
    """Aggregate generated-audio duration from credit_spends (action='generate'
    rows carry a generated_seconds field â€” see _record_spend). Returns
    (per_user_seconds: {uid: total_seconds_all_time}, this_month_seconds: float).
    Requires credit_spends to have a generated_seconds numeric column."""
    import urllib.request as _ur
    per_user = {}
    month_total = 0.0
    now = time.gmtime()
    month_start = f"{now.tm_year:04d}-{now.tm_mon:02d}-01T00:00:00"
    url = f"{SUPABASE_URL}/rest/v1/credit_spends?action=eq.generate&select=uid,generated_seconds,created_at&limit=5000&order=created_at.desc"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r) or []
    except Exception:
        rows = []
    for row in rows:
        secs = float(row.get("generated_seconds") or 0)
        uid = row.get("uid") or ""
        if uid:
            per_user[uid] = per_user.get(uid, 0.0) + secs
        if (row.get("created_at") or "") >= month_start:
            month_total += secs
    return per_user, month_total


def _get_lipsync_spend_this_month():
    """Estimated real-dollar lip-sync spend this month, split by who actually
    billed it: Alibaba direct ("wan3") priced from catalog rates (see
    alibaba_cost.py), and Topview ("topview") priced mostly from the real
    charged_usd it reports per job (see topview_cost.py) -- added 2026-11-16
    when Topview became the default lip-sync provider, so a month with both
    providers' runs no longer gets priced as if every row were Alibaba.
    credit_spends holds what customers were charged (used by alibaba_cost.py's
    fallback for rows with no run record). An estimate of money already
    spent, not a balance -- neither provider has a balance API this app can
    reach."""
    import urllib.request as _ur
    import urllib.parse as _up
    now = time.gmtime()
    month_start = f"{now.tm_year:04d}-{now.tm_mon:02d}-01T00:00:00"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}

    def _rows(table, select, extra=""):
        out, off = [], 0
        while off < 20000:
            url = (f"{SUPABASE_URL}/rest/v1/{table}?select={select}&created_at=gte.{_up.quote(month_start)}"
                   f"{extra}&order=created_at.asc&limit=1000&offset={off}")
            try:
                with _ur.urlopen(_ur.Request(url, headers=hdrs), timeout=10) as r:
                    chunk = json.load(r) or []
            except Exception:
                return None
            out.extend(chunk)
            if len(chunk) < 1000:
                break
            off += 1000
        return out

    spends = _rows("credit_spends", "credits,created_at,job_id", "&action=eq.lipsync") or []
    # Widest select first; fall back a column at a time for a DB where the
    # 2026-11-16 migration (provider, charged_usd) hasn't been run yet, same
    # pattern as the pre-existing billed_seconds fallback below.
    runs = _rows("lipsync_runs", "job_id,resolution,status,created_at,billed_seconds,provider,charged_usd")
    if runs is None:
        runs = _rows("lipsync_runs", "job_id,resolution,status,created_at,billed_seconds,provider")
    if runs is None:
        runs = _rows("lipsync_runs", "job_id,resolution,status,created_at,billed_seconds")
    if runs is None:      # the billed_seconds column has not been added yet either
        runs = _rows("lipsync_runs", "job_id,resolution,status,created_at") or []

    # Rows with no provider recorded predate the Topview switch -- they can
    # only be Alibaba (it was the only provider then).
    topview_runs = [r for r in runs if r.get("provider") == "topview"]
    topview_jobs = {r.get("job_id") for r in topview_runs}
    # 1.129.0: Eleven Lipsync runs are counted on their own (their recorded charged_usd), never as Alibaba
    eleven_runs = [r for r in runs if r.get("provider") == "eleven"]
    topview_jobs = topview_jobs | {r.get("job_id") for r in eleven_runs}
    wan3_runs = [r for r in runs if r.get("provider") not in ("topview", "eleven")]
    # A charge with no matching run at all (rare: the row insert itself
    # failed) is assumed Alibaba by alibaba_cost.py's own fallback -- keep
    # that assumption, just don't let it double-count a charge that really
    # belongs to a known Topview job.
    wan3_spends = [s for s in spends if (s.get("job_id") or "") not in topview_jobs]

    base = float(_get_pricing_config().get("lipsyncCreditsPerSec", 40) or 40)
    est = alibaba_cost.estimate(wan3_spends, wan3_runs, base, today=time.strftime("%Y-%m-%d", now))
    est["credits_this_month"] = sum(float(r.get("credits") or 0) for r in spends)

    tv_est = topview_cost.estimate(topview_runs)
    est["topview"] = tv_est          # {estimated_usd, runs, runs_from_charges, runs_assumed, assumed_usd}
    eleven_usd = round(sum(float(r.get("charged_usd") or 0) for r in eleven_runs if r.get("status") == "succeeded"), 2)
    est["eleven"] = {"estimated_usd": eleven_usd, "runs": sum(1 for r in eleven_runs if r.get("status") == "succeeded")}
    est["combined_usd"] = round(est["estimated_usd"] + tv_est["estimated_usd"] + eleven_usd, 2)
    return est


# Removed 2026-09-25 (Ali): _get_clone_count_this_month(), a DB-side
# "cumulative clone operations this month" estimate that turned out to
# answer the wrong question -- Ali actually wanted ElevenLabs' own
# voice-cloning-credit quota (voice_add_edit_counter / max_voice_add_edits,
# a real monthly quota ElevenLabs itself enforces and that does NOT free up
# when a cloned voice is deleted), not a count of operations this app
# happened to log. That real number now comes straight from ElevenLabs via
# service_usage_monitor.get_eleven_cached() (clone_ops_used/clone_ops_limit/
# clone_ops_percent) -- see eleven_service.get_subscription_usage()'s
# docstring for the full explanation of the three different quotas.


@app.get("/api/admin/billing_health")
def admin_billing_health(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    from billing_health import load_health
    return JSONResponse(load_health(_sb_rpc), headers={"Cache-Control": "no-store"})


@app.get("/api/admin/service_usage")
def admin_service_usage(request: Request):
    """Real (or best-available-estimate) usage numbers for every
    third-party service this app depends on, so the admin dashboard can
    show which one needs a plan/credit top-up before a user hits an
    error. See service_usage_monitor.py's module docstring for exactly
    what's real-time, what's cached, and what's an estimate for each
    service, and why."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    eleven = service_usage_monitor.get_eleven_cached()
    eleven["alert_percent"] = service_usage_monitor.ALERT_PERCENT
    inworld = service_usage_monitor.get_inworld_cached()
    inworld["alert_percent"] = service_usage_monitor.ALERT_PERCENT
    resend = service_usage_monitor.get_resend_cached()
    r2 = r2_backup.get_storage_usage()
    alibaba = _get_lipsync_spend_this_month()
    topview = alibaba.pop("topview", {})
    return {"elevenlabs": eleven, "inworld": inworld, "resend": resend, "r2": r2, "alibaba": alibaba,
            "topview": topview, "fal": fal_usage.read(FAL_API_KEY)}


_biz_cache = {}   # days -> (epoch, result); a Stripe + database read takes a few seconds, so keep it for a minute


@app.get("/api/admin/business")
def admin_business(request: Request, days: int = 30, refresh: int = 0):
    """Everything the admin Business tab shows (see business_metrics.py). days = 7 / 30 / 90 / 365, 0 = all time."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    days = days if days in (7, 30, 90, 365, 0) else 30
    hit = _biz_cache.get(days)
    if hit and not refresh and _time.time() - hit[0] < 60:
        return hit[1]
    try:
        res = business_metrics.compute({
            "sb_url": SUPABASE_URL, "sb_key": SUPABASE_SERVICE_KEY,
            "stripe_key": STRIPE_SECRET_KEY, "stripe_mod": stripe,
            "pricing": _get_pricing_config(),
        }, days)
    except Exception as ex:
        print(f"[admin] business metrics failed: {type(ex).__name__}: {ex}")
        return JSONResponse({"error": f"{type(ex).__name__}: {ex}"[:300]}, status_code=500)
    _biz_cache[days] = (_time.time(), res)
    return res


@app.get("/api/admin/overview")
def admin_overview(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    # Aggregate metrics
    import urllib.request as _ur
    def _fetch_count(table):
        url = f"{SUPABASE_URL}/rest/v1/{table}?select=*"
        hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY), "Prefer": "count=exact"}
        try:
            req = _ur.Request(url, headers=hdrs, method="HEAD")
            with _ur.urlopen(req, timeout=5) as r:
                return int(r.headers.get("Content-Range", "*/0").split("/")[-1])
        except Exception:
            return 0
    def _fetch_rows(table, limit=20):
        url = f"{SUPABASE_URL}/rest/v1/{table}?order=created_at.desc&limit={limit}&select=*"
        hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
        try:
            req = _ur.Request(url, headers=hdrs)
            with _ur.urlopen(req, timeout=5) as r:
                return json.load(r) or []
        except Exception:
            return []
    profiles = _fetch_rows("profiles", 1000)
    total_users = len(profiles)
    # Combined total (permanent + subscription_credits, same two buckets as
    # get_credits) -- subscription_credits is simply absent from each row
    # until that migration has been run, so `or 0` keeps this correct
    # either way.
    _total_balance = lambda p: (p.get("credits") or 0) + (p.get("subscription_credits") or 0)
    credits_outstanding = sum(_total_balance(p) for p in profiles)
    paying_users = sum(1 for p in profiles if not p.get("is_guest", True) and _total_balance(p) > 150)
    orders = _fetch_rows("credit_orders", 1000)
    revenue = sum(o.get("credits", 0) for o in orders) / 100.0  # 100 cr = $1
    recent_jobs = _fetch_rows("credit_spends", 20)
    _per_user_secs, _month_secs = _get_generated_minutes()
    return {
        "total_users": total_users,
        "paying_users": paying_users,
        "credits_outstanding": credits_outstanding,
        "revenue_usd": revenue,
        "minutes_generated_this_month": round(_month_secs / 60.0, 1),
        "recent_jobs": [{"created_at": j.get("created_at",""), "uid": j.get("uid",""), "user_name": "",
                         "action": j.get("action",""), "credits": j.get("credits",0), "status": "done",
                         "generated_seconds": j.get("generated_seconds")} for j in recent_jobs]
    }

# ===== ADMIN: NEW USERS AND WHAT THEY DID (Ali, Nov 2026) =====================
# Who signed up in the chosen period and what each did: Text to voice (from its projects on disk), short dubs and long dubs
# (from credit_spends), purchases (credit_orders). Users who use the app a lot are marked, so Ali can ask them for feedback or
# make them an offer. Read only.
_ACTIVITY_ACTIONS = {
    "short": ("transcribe", "generate", "merge", "lipsync", "regenerate_line", "clone", "custom_voice"),
    "long": ("long_dub_estimate", "long_dub_analysis", "long_dub_dub", "long_dub_music_fill"),
}


def _activity_rows(path):
    req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/{path}", headers={"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r) or []


def _activity_emails(ids):
    """{account id: e-mail} for these accounts. The e-mail lives in the sign-in accounts (Supabase auth), not in the profiles
    table. Best effort: when it cannot be read the list still shows, without e-mails."""
    want, found = set(ids), {}
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        for page in range(1, 26):
            req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/admin/users?page={page}&per_page=200", headers=hdrs)
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
            accounts = (data.get("users") if isinstance(data, dict) else data) or []
            for a in accounts:
                if a.get("id") in want:
                    found[a["id"]] = a.get("email") or ""
            if len(found) >= len(want) or len(accounts) < 200:
                break
    except Exception as ex:
        print(f"[admin] activity e-mails could not be read: {ex}")
    return found


def _engaged(u):
    """Uses the app a lot: three or more MP3s or dubs made, three or more projects, or a purchase."""
    return (u["purchases"] > 0 or u["text"]["audio_runs"] >= 3 or u["text"]["projects"] >= 3
            or u["short_dubs"] >= 3 or u["long_dubs_confirmed"] >= 1)


@app.get("/api/admin/activity")
def admin_activity(request: Request, days: int = 7):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    days = max(1, min(int(days or 7), 365))
    since = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time() - days * 86400))
    try:
        profiles = _activity_rows("profiles?select=id,display_name,created_at,credits,subscription_credits,subscription_status"
                                  f"&created_at=gte.{since}&order=created_at.desc&limit=1000")
        ids = [p["id"] for p in profiles if p.get("id")]
        spends, orders = [], []
        for i in range(0, len(ids), 40):
            chunk = ",".join(ids[i:i + 40])
            spends += _activity_rows(f"credit_spends?select=uid,action,credits,created_at,job_id&uid=in.({chunk})&limit=10000")
            try:
                orders += _activity_rows(f"credit_orders?select=uid,credits,created_at&uid=in.({chunk})&limit=1000")
            except Exception:
                pass
    except Exception as ex:
        print(f"[admin] activity lookup failed: {ex}")
        return JSONResponse({"error": "The user list could not be read just now. Please try again."}, status_code=503)
    tv = text_voice.admin_summary()
    emails = _activity_emails(ids) if ids else {}
    try:
        fb = feedback.for_admin()
    except Exception as ex:
        print(f"[admin] feedback could not be read: {ex}")
        fb = {"users": {}, "answers": [], "invites": []}
    by_uid = {}
    for s in spends:
        by_uid.setdefault(s.get("uid"), []).append(s)
    users = []
    for p in profiles:
        uid = p["id"]
        ss = by_uid.get(uid, [])
        acts = {}
        for s in ss:
            acts[s.get("action") or ""] = acts.get(s.get("action") or "", 0) + 1
        short_jobs = {s.get("job_id") for s in ss if s.get("action") in _ACTIVITY_ACTIONS["short"] and s.get("job_id")}
        short_done = {s.get("job_id") for s in ss if s.get("action") in ("generate", "merge") and s.get("job_id")}
        try:
            long_jobs = longdub_service.list_jobs_for_uid(uid)
        except Exception:
            long_jobs = []
        t = tv.get(str(uid)) or {"projects": 0, "chars": 0, "arabic_made": 0, "audio_made": 0, "audio_runs": 0, "downloads": 0,
                                 "languages": [], "speakers_max": 0, "failures": 0, "last_failure": None, "last_active": 0}
        last = max([s.get("created_at") or "" for s in ss] + [""])
        if t.get("last_active"):
            last = max(last, _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t["last_active"])))
        u = {"id": uid, "email": emails.get(uid) or "", "name": p.get("display_name") or "", "signed_up": p.get("created_at"),
             "credits": (p.get("credits") or 0) + (p.get("subscription_credits") or 0), "subscribed": p.get("subscription_status") == "active",
             "spent": sum(int(s.get("credits") or 0) for s in ss if int(s.get("credits") or 0) > 0 and not str(s.get("action") or "").endswith("refund")),
             "purchases": sum(1 for o in orders if o.get("uid") == uid), "text": t,
             "short_started": len(short_jobs), "short_dubs": len(short_done),
             "long_started": len(long_jobs),
             "long_dubs_confirmed": sum(1 for j in long_jobs if j.get("status") in ("confirmed", "dubbing", "done", "completed", "finished")),
             "actions": acts, "last_active": last}
        u["feedback"] = fb["users"].get(str(uid)) or None
        u["short_trace"] = short_trace.summary(uid)
        u["did_nothing"] = not (t["projects"] or short_jobs or long_jobs or u["purchases"])
        u["engaged"] = _engaged(u)
        users.append(u)
    n = len(users)
    funnel = {"signed_up": n,
              "text_project": sum(1 for u in users if u["text"]["projects"]),
              "text_arabic": sum(1 for u in users if u["text"]["arabic_made"]),
              "text_audio": sum(1 for u in users if u["text"]["audio_made"]),
              "text_download": sum(1 for u in users if u["text"]["downloads"])}
    totals = {"signed_up": n, "did_nothing": sum(1 for u in users if u["did_nothing"]),
              "text": funnel["text_project"], "short": sum(1 for u in users if u["short_started"]),
              "short_finished": sum(1 for u in users if u["short_dubs"]),
              "long": sum(1 for u in users if u["long_started"]), "long_confirmed": sum(1 for u in users if u["long_dubs_confirmed"]),
              "bought": sum(1 for u in users if u["purchases"]), "engaged": sum(1 for u in users if u["engaged"]),
              "text_failures": sum(1 for u in users if u["text"]["failures"]),
              "answered": sum(1 for u in users if (u["feedback"] or {}).get("answered"))}
    users.sort(key=lambda u: (not u["engaged"], u["did_nothing"], u["signed_up"] or ""), reverse=False)
    return {"days": days, "since": since, "totals": totals, "funnel": funnel, "users": users}


# ===== FEEDBACK QUESTION AND INVITE LINKS (feedback.py, Ali, Nov 2026) =====================================================
# Users who use the app a lot are asked once, after downloading a finished result, how they like Lisan AI (1-5 stars) and what
# to improve. A good answer gets a thank-you with their own invite link: a friend who signs up with it gives them 50 credits
# (at most 10 friends). The gift is a credit adjustment with a fixed operation id per friend, so it is never given twice.
def _engaged_uid(uid):
    """_engaged for one account (the same rule as the admin's Activity tab). False when it cannot be read."""
    try:
        spends = _activity_rows(f"credit_spends?select=action,job_id&uid=eq.{urllib.parse.quote(str(uid), safe='')}&limit=5000")
    except Exception as ex:
        print(f"[feedback] activity of an account could not be read: {ex}")
        return False
    try:
        orders = _activity_rows(f"credit_orders?select=credits&uid=eq.{urllib.parse.quote(str(uid), safe='')}&limit=50")
    except Exception:
        orders = []
    t = text_voice.admin_summary(uid).get(str(uid)) or {"projects": 0, "audio_runs": 0}
    try:
        long_jobs = longdub_service.list_jobs_for_uid(uid)
    except Exception:
        long_jobs = []
    return _engaged({"purchases": len(orders), "text": t,
                     "short_dubs": len({s.get("job_id") for s in spends if s.get("action") in ("generate", "merge") and s.get("job_id")}),
                     "long_dubs_confirmed": sum(1 for j in long_jobs if j.get("status") in ("confirmed", "dubbing", "done", "completed", "finished"))})


def _invite_gift(referrer, credits, operation_id, reason):
    from credit_actions import ActionProblem, adjust
    try:
        adjust(_sb_rpc, {"uid": referrer, "delta": credits, "operation_id": operation_id, "reason": reason})
        print(f"[invite] {credits} credits thank-you added ({operation_id})")
        return True
    except (ActionProblem, ValueError) as ex:
        print(f"[invite] thank-you not added yet ({operation_id}): {ex}")
        return False


def _account_created(uid):
    """When this account was made (seconds), or None when it cannot be read."""
    try:
        rows = _activity_rows(f"profiles?select=created_at&id=eq.{urllib.parse.quote(str(uid), safe='')}")
        import datetime as _dt
        return _dt.datetime.fromisoformat(str(rows[0]["created_at"]).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _invite_view(uid):
    return {"link": feedback.invite_link(uid), **feedback.invite_status(uid)}


@app.get("/api/feedback/ask")
def feedback_ask(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "feedback_ask", 30, 3600):
        return {"ask": False}
    if not feedback.should_ask(uid) or not _engaged_uid(uid):
        return {"ask": False}
    feedback.note_asked(uid)
    return {"ask": True}


@app.post("/api/feedback")
def feedback_answer(request: Request, payload: dict):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "feedback_answer", 10, 3600):
        return JSONResponse({"error": _RATE_LIMIT_MSG}, status_code=429)
    ok, err = feedback.answer(uid, (payload or {}).get("stars"), (payload or {}).get("text"), (payload or {}).get("page"))
    if not ok:
        return JSONResponse({"error": err}, status_code=400)
    out = {"ok": True}
    try:
        if int((payload or {}).get("stars")) >= 4:
            out["invite"] = _invite_view(uid)
    except Exception as ex:
        print(f"[feedback] invite link not shown: {ex}")
    return out


@app.get("/api/invite")
def invite_info(request: Request):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    return _invite_view(uid)


@app.post("/api/invite/claim")
def invite_claim(request: Request, payload: dict):
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    if _rate_limited(request, "invite_claim", 10, 3600):
        return JSONResponse({"error": _RATE_LIMIT_MSG}, status_code=429)
    status = feedback.claim(uid, (payload or {}).get("code"), _account_created(uid), _invite_gift)
    print(f"[invite] claim: {status}")
    return {"status": status}


@app.get("/api/signup_signal")
def signup_signal(request: Request):
    """{"sign_up": true, "ga": "G-..."} once for a new account, so the page sends Google Analytics the "sign_up" event that Google Ads
    counts as a goal (1.97.6). Nothing is used up while no Google Analytics ID is set in the admin panel."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    import re as _re
    ga = (_get_pricing_config().get("gaMeasurementId") or "").strip()
    if LOCAL_DEV or not _re.fullmatch(r"G-[A-Za-z0-9]{4,20}", ga):
        return {"sign_up": False, "ga": ""}
    sent = feedback.signup_signal(uid, _account_created(uid))
    if sent:
        print("[signup] new account reported to Google Analytics")
    return {"sign_up": sent, "ga": ga if sent else ""}


# the actions in credit_spends that mean a finished result: a short dub's voices, its video, a lip-sync, a long dub, a Text to voice MP3
_RESULT_ACTIONS = ("generate", "merge", "lipsync", "long_dub_dub", "text_voice_speak")


@app.get("/api/first_result_signal")
def first_result_signal(request: Request):
    """{"first_result": true, "ga": "G-..."} once, after the account's first finished result, so the page sends Google Analytics the
    "first_result" event (1.102.0). Google Ads can count it as the goal: people who really use the app, not only sign up.
    "done": true tells the page that it never needs to ask again."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"error": "Please log in to continue."}, status_code=401)
    import re as _re
    ga = (_get_pricing_config().get("gaMeasurementId") or "").strip()
    if LOCAL_DEV or not _re.fullmatch(r"G-[A-Za-z0-9]{4,20}", ga):
        return {"first_result": False, "done": False, "ga": ""}
    if _rate_limited(request, "first_result_signal", 60, 3600):
        return {"first_result": False, "done": False, "ga": ""}
    created = _account_created(uid)
    if feedback.first_result_signal(uid, False, created)[1]:                  # already sent, or an older account: no database read
        return {"first_result": False, "done": True, "ga": ""}
    try:
        acts = ",".join(_RESULT_ACTIONS)
        made = bool(_activity_rows(f"credit_spends?select=action&uid=eq.{urllib.parse.quote(str(uid), safe='')}"
                                   f"&action=in.({acts})&credits=gt.0&limit=1"))
    except Exception as ex:
        print(f"[first-result] results of an account could not be read: {ex}")
        return {"first_result": False, "done": False, "ga": ""}
    sent, done = feedback.first_result_signal(uid, made, created)
    if sent:
        print("[first-result] first finished result reported to Google Analytics")
    return {"first_result": sent, "done": done, "ga": ga if sent else ""}


@app.get("/api/admin/feedback")
def admin_feedback(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    retried = feedback.retry_gifts(_invite_gift)
    data = feedback.for_admin()
    ids = sorted({a["uid"] for a in data["answers"]} | {i["by"] for i in data["invites"]} | {i["friend"] for i in data["invites"]})
    emails = _activity_emails([i for i in ids if i and i != "deleted account"]) if ids else {}
    for a in data["answers"]:
        a["email"] = emails.get(a["uid"], "")
    for i in data["invites"]:
        i["by_email"], i["friend_email"] = emails.get(i["by"], ""), emails.get(i["friend"], "")
    return {"answers": data["answers"], "invites": data["invites"], "retried": retried,
            "gift_credits": feedback.GIFT_CREDITS, "max_gifts": feedback.MAX_GIFTS}


@app.get("/api/admin/users")
def admin_users(request: Request, q: str = ""):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/profiles?order=created_at.desc&limit=500&select=*"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            users = json.load(r) or []
    except Exception as ex:
        return JSONResponse({"error": str(ex)}, status_code=500)
    # Filter by search query
    if q:
        ql = q.lower()
        users = [u for u in users if ql in (str(u.get("display_name","")) + str(u.get("email","")) + str(u.get("id",""))).lower()]
    per_user_secs, _ = _get_generated_minutes()
    for u in users:
        u["minutes_generated"] = round(per_user_secs.get(u.get("id", ""), 0.0) / 60.0, 1)
    return {"users": users}

@app.post("/api/admin/adjust_credits")
async def admin_adjust_credits(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    from credit_actions import ActionProblem, adjust
    try:
        return adjust(_sb_rpc, await request.json())
    except ValueError as ex:
        return JSONResponse({"error": str(ex)}, status_code=400)
    except ActionProblem as ex:
        return JSONResponse({"error": str(ex), "operation_complete": ex.complete}, status_code=ex.status)

def _http_error_detail(ex):
    """str(HTTPError) only ever gives 'HTTP Error 400: Bad Request' -- it drops
    the actual response body, which is where Supabase/PostgREST puts the real
    reason (e.g. which column or constraint). Read that body when present so
    failures are diagnosable from the toast instead of guessed at blindly."""
    detail = str(ex)
    try:
        if hasattr(ex, "read"):
            body = ex.read().decode("utf-8", errors="ignore")
            if body:
                detail = f"{detail} â€” {body}"
    except Exception:
        pass
    return detail

def _log_spend(uid, action, credits, job_id=None, reason=None):
    """Helper: insert into credit_spends. Returns True on success, or the
    error string on failure (previously this always returned None either
    way, which made the admin UI's 'Spend log error: None' warning show up
    on every adjustment regardless of whether it actually failed).

    Note: credit_spends has no 'reason' column (that lives in credit_audit,
    which is where manual admin adjustments are meant to record it) -- the
    'reason' param here is accepted but intentionally NOT written to
    credit_spends, since sending an unknown column made Supabase reject the
    whole insert with 400 Bad Request. job_id is only included when set, so
    a NULL-vs-omitted mismatch can't trip up the column's constraints."""
    import urllib.request as _ur
    row = {
        "uid": uid, "action": action, "credits": credits,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    }
    if job_id:
        row["job_id"] = job_id
    body = json.dumps(row).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/credit_spends"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY), "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="POST")
        with _ur.urlopen(req, timeout=5) as r: pass
        return True
    except Exception as ex:
        detail = _http_error_detail(ex)
        print(f"[admin] log_spend error: {detail}")
        return detail

def _log_audit(target_uid, delta, reason):
    """Helper: insert into credit_audit. Returns True on success, or the
    error string on failure (same missing-return bug as _log_spend above â€”
    this previously always returned None, masking real insert failures such
    as the credit_audit table not existing in Supabase)."""
    import urllib.request as _ur
    body = json.dumps({
        "admin": "admin", "target_uid": target_uid, "delta": delta,
        "reason": reason,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    }).encode("utf-8")
    url = f"{SUPABASE_URL}/rest/v1/credit_audit"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY), "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        req = _ur.Request(url, data=body, headers=hdrs, method="POST")
        with _ur.urlopen(req, timeout=5) as r: pass
        return True
    except Exception as ex:
        detail = _http_error_detail(ex)
        print(f"[admin] log_audit error: {detail}")
        return detail

@app.get("/api/admin/pricing_debug")
def admin_pricing_debug(request: Request):
    """Read-only diagnostic: shows exactly what Supabase's REST API returns
    for the pricing_config singleton row -- the real HTTP status and body,
    or the exact exception -- instead of _get_pricing_config()'s silent
    fall-through to hardcoded defaults on ANY failure (which is the right
    behavior for public-facing pages during a real Supabase outage, but
    makes a permissions or schema problem invisible from the outside).
    Use this whenever Supabase's own Table Editor shows a value saved
    correctly but it still isn't showing up on the public site -- this
    tells you whether the read itself is being blocked or erroring (e.g. a
    Row Level Security policy on this table with no SELECT rule for
    whatever role SUPABASE_SERVICE_KEY actually authenticates as) rather
    than just silently returning nothing. Safe to leave in permanently --
    unlike the old test_save route this replaces in spirit, this makes no
    writes at all."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return {"error": "SUPABASE_URL/SUPABASE_SERVICE_KEY not configured"}
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/pricing_config?id=eq.singleton&select=*&order=updated_at.desc&limit=1"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            body = r.read().decode("utf-8")
        return {"http_status": r.status, "body": body}
    except Exception as ex:
        return {"error": _http_error_detail(ex)}

@app.get("/api/admin/pricing")
def admin_get_pricing(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return _get_pricing_config()

@app.post("/api/admin/pricing")
async def admin_save_pricing(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Could not read the settings. Reload the page and save again."}, status_code=400)
    ok, err = _save_pricing_config(body)
    if ok:
        _apply_concurrency(body.get("concurrency"))
        _apply_assistant(body.get("assistant"))
        _gate_switch.apply(bool(body.get("siteGateEnabled", True)))      # the gate switch takes effect now, not at the next refresh
    # Surface the real reason to the admin panel instead of a bare "ok:
    # false" -- previously a failed save just showed "unknown error" since
    # nothing but the server logs ever saw the actual exception.
    return {"ok": ok, "error": err}

# "Raise the prices by a factor" (admin Pricing tab): the ORIGINAL prices (factor 1) and the factor last applied to them.
# The prices saved in pricing_config are always original x factor, so applying a new factor replaces the old one instead of
# multiplying the already raised prices again. Kept on the server's own disk (the volume), next to site_gate_state.json.
PRICE_FACTOR_FILE = DATA_DIR / "price_factor.json"
PRICE_FACTOR_IDS = ("transcribeCredits", "mergeCredits", "inworldCharsPerCredit", "inworldCloneCredits", "longDubAnalysisPerMin",
                    "longDubFlatCredits", "charsPerCredit", "cloneCredits", "geminiCreditsPerCent")


def _price_factor_state():
    try:
        d = json.loads(PRICE_FACTOR_FILE.read_text(encoding="utf-8"))
        factor = float(d.get("factor") or 1)
        base = {k: float(v) for k, v in (d.get("base") or {}).items() if k in PRICE_FACTOR_IDS and float(v) > 0}
        return {"factor": factor if 1 <= factor <= 100 else 1.0, "base": base, "saved_at": d.get("saved_at")}
    except Exception:
        return {"factor": 1.0, "base": {}, "saved_at": None}


@app.get("/api/admin/price_factor")
def admin_get_price_factor(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return _price_factor_state()


@app.post("/api/admin/price_factor")
async def admin_save_price_factor(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        factor = float(body.get("factor"))
        if not (1 <= factor <= 100):
            raise ValueError("The factor must be between 1 and 100.")
        base = {}
        for k, v in (body.get("base") or {}).items():
            if k in PRICE_FACTOR_IDS:
                v = float(v)
                if not (v > 0 and v < 1e7):
                    raise ValueError(f"The original price of {k} is not a positive number.")
                base[k] = round(v, 4)
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex) or "Could not read the factor."}, status_code=400)
    try:
        tmp = PRICE_FACTOR_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"factor": factor, "base": base,
                                   "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}), encoding="utf-8")
        os.replace(tmp, PRICE_FACTOR_FILE)
    except Exception as ex:
        return JSONResponse({"ok": False, "error": f"The factor could not be saved: {ex}"}, status_code=500)
    return {"ok": True, **_price_factor_state()}


@app.get("/api/admin/price_backups")
def admin_price_backups(request: Request):
    """"Restore earlier prices": the price fields as saved in each daily database backup (R2), newest first."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import r2_backup
    found = r2_backup.price_backups()
    if not found:
        return {"backups": [], "note": "No database backup with saved prices was found (is R2 configured?)."}
    return {"backups": found}


@app.get("/api/admin/audit")
def admin_audit(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import urllib.request as _ur
    url = f"{SUPABASE_URL}/rest/v1/credit_audit?order=created_at.desc&limit=100&select=*"
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    try:
        req = _ur.Request(url, headers=hdrs)
        with _ur.urlopen(req, timeout=10) as r:
            rows = json.load(r) or []
    except Exception:
        rows = []
    return {"audit": rows}

@app.get("/api/admin/lipdebug/{job_id}")
def admin_lipdebug(job_id: str, request: Request):
    """The exact files a long dub's lip-sync clips were sent to the engine with (picture + sound) and what the engine
    returned, as one zip -- kept for 7 days. job_id may be the first characters of the id (8 or more)."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import re as _re
    import zipfile as _zf
    from starlette.background import BackgroundTask
    jid = (job_id or "").strip().lower()
    if not _re.fullmatch(r"[0-9a-f\-]{8,36}", jid):
        return JSONResponse({"error": "That is not a job id."}, status_code=400)
    base = longdub_service.LIPDBG_DIR
    hits = [d for d in (base.iterdir() if base.exists() else []) if d.is_dir() and d.name.startswith(jid)]
    if len(hits) != 1:
        return JSONResponse({"error": "No saved lip-sync files for that job (kept 7 days, and only for jobs run after this feature was added)." if not hits
                             else "More than one job starts with that; type more characters of the id."}, status_code=404)
    d = hits[0]
    tmp = base / f"_{d.name}.zip"
    with _zf.ZipFile(tmp, "w", compression=_zf.ZIP_STORED) as z:
        for f in sorted(d.iterdir()):
            if f.is_file():
                z.write(f, f.name)
    return FileResponse(str(tmp), media_type="application/zip", filename=f"lipsync_{d.name[:8]}.zip",
                        background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))


@app.get("/api/admin/longdub_log")
def admin_longdub_log(request: Request, q: str = "", limit: int = 300, date_from: str = "", date_to: str = ""):
    """Step-by-step record of Long dub jobs (table long_dub_events) --
    for answering a complaint. q = a job id (or its first characters) or a
    user's email; empty = the newest events of all jobs."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import re as _re
    import urllib.parse as _up
    limit = max(1, min(int(limit or 300), 1000))
    q = (q or "").strip()
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    flt = ""
    note = ""
    # optional day range (UTC, both days included): date_from / date_to as YYYY-MM-DD
    import datetime as _dt
    try:
        d_from = _dt.date.fromisoformat(date_from.strip()) if (date_from or "").strip() else None
        d_to = _dt.date.fromisoformat(date_to.strip()) if (date_to or "").strip() else None
    except ValueError:
        return {"events": [], "note": "Dates must look like 2026-10-01."}
    if d_from:
        flt += f"created_at=gte.{d_from.isoformat()}T00:00:00Z&"
    if d_to:
        flt += f"created_at=lt.{(d_to + _dt.timedelta(days=1)).isoformat()}T00:00:00Z&"
    try:
        if "@" in q:
            # the e-mail lives in the sign-in accounts (Supabase auth), not in the profiles table
            want = q.lower()
            found_uid = None
            for page in range(1, 26):
                req = urllib.request.Request(f"{SUPABASE_URL}/auth/v1/admin/users?page={page}&per_page=200", headers=hdrs)
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.load(r)
                users = data.get("users") if isinstance(data, dict) else data
                if not users:
                    break
                for u in users:
                    if (u.get("email") or "").strip().lower() == want:
                        found_uid = u.get("id")
                        break
                if found_uid or len(users) < 200:
                    break
            if not found_uid:
                return {"events": [], "note": "No user with that email."}
            flt += f"uid=eq.{found_uid}&"
        elif q:
            if not _re.fullmatch(r"[0-9a-fA-F-]{4,36}", q):
                return {"events": [], "note": "Enter a job id (or its first characters) or an email."}
            flt += f"job_id=like.{q.lower()}*&"
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/long_dub_events?{flt}select=*&order=id.desc&limit={limit}", headers=hdrs)
        with urllib.request.urlopen(req, timeout=10) as r:
            events = json.load(r) or []
    except Exception as ex:
        return {"events": [], "note": f"Could not read the log (has the long_dub_events SQL been run?): {_http_error_detail(ex)}"}
    events.reverse()
    return {"events": events, "note": note}

@app.post("/api/admin/db_backup_now")
def admin_db_backup_now(request: Request):
    """Admin "Back up now" button: copies the Supabase tables to R2 right away (even if today's copy exists)
    and reports, table by table, what worked -- so a problem is visible here instead of only in the server log."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return r2_backup.backup_db_tables(SUPABASE_URL, SUPABASE_SERVICE_KEY, force=True)


@app.get("/api/admin/health")
def admin_health(request: Request):
    """Wired-or-not check for every third-party service this app depends
    on. Three different depths of "check" here, same honesty rule as
    service_usage_monitor.py: a real reachability call where one exists
    for free, without side effects, AND without false negatives for a
    legitimately-scoped key (Supabase, Stripe, R2), and a plain "is the
    key/config present" check everywhere that isn't true (ElevenLabs,
    Gemini, DashScope, Resend). ElevenLabs/Gemini would cost real quota
    just to check the light is green; DashScope has no free reachability
    endpoint at all with the credentials this app has (see
    service_usage_monitor.py's module docstring); Resend's only read
    endpoints require a "Full access" key and 401 for a "Sending access
    only" key even though that key sends mail fine, so a live check there
    would cry wolf for the more common, more secure key setup. Sentry is
    a special case: it checks whether sentry_sdk.init() actually
    succeeded (see SENTRY_INITIALIZED above), not just whether
    SENTRY_DSN is set, since that init call has silently failed before
    while the DSN stayed set."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import urllib.request as _ur
    import base64 as _b64
    def _check(url, hdrs):
        try:
            req = _ur.Request(url, headers=hdrs)
            with _ur.urlopen(req, timeout=5) as r:
                return "ok" if r.status == 200 else f"http_{r.status}"
        except Exception:
            return "fail"
    supabase = _check(f"{SUPABASE_URL}/rest/v1/profiles?limit=1",
                       {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}) \
        if (SUPABASE_URL and SUPABASE_SERVICE_KEY) else "not_configured"
    eleven = "ok" if ELEVENLABS_API_KEY else "not_configured"
    gemini = "ok" if GEMINI_API_KEY else "not_configured"
    dashscope = "ok" if (DASHSCOPE_API_KEY and DASHSCOPE_WORKSPACE_ID) else "not_configured"
    if STRIPE_SECRET_KEY:
        basic = _b64.b64encode(f"{STRIPE_SECRET_KEY}:".encode("utf-8")).decode("ascii")
        stripe_status = _check("https://api.stripe.com/v1/balance", {"Authorization": f"Basic {basic}"})
    else:
        stripe_status = "not_configured"
    # Resend: NOT a real reachability check, on purpose -- GET /domains
    # requires a "Full access" API key, and 401s/403s for a key scoped to
    # "Sending access only" even though that key sends mail just fine.
    # A live check here would show a false red FAIL for exactly the safer,
    # more common key setup, so this stays a shallow "key is set" check
    # like ElevenLabs/Gemini/DashScope above, all of which have the same
    # problem (no side-effect-free way to verify the key actually works).
    resend_status = "ok" if RESEND_API_KEY else "not_configured"
    r2_status = r2_backup.check_reachable()
    sentry_status = "ok" if SENTRY_INITIALIZED else ("fail" if SENTRY_DSN else "not_configured")
    inworld = "ok" if INWORLD_API_KEY else "not_configured"
    # Newest complete nightly copy of the Supabase tables in R2 (see r2_backup.backup_db_tables).
    db_backup = None
    if r2_status == "ok":
        try:
            db_backup = r2_backup.latest_db_backup()
        except Exception:
            db_backup = None
    # The services that run on our own server (no outside company): installed or not. find_spec only looks, it imports nothing heavy.
    import importlib.util as _iu
    def _installed(mod):
        try:
            return "ok" if _iu.find_spec(mod) is not None else "fail"
        except Exception:
            return "fail"
    try:
        import face_unit as _fu
        face = _fu.status()
    except Exception:
        face = "fail"
    try:
        ga = "ok" if (_get_pricing_config().get("gaMeasurementId") or "").strip() else "not_configured"
    except Exception:
        ga = "?"
    return {
        "supabase": supabase, "inworld": inworld, "elevenlabs": eleven, "gemini": gemini,
        "dashscope": dashscope, "stripe": stripe_status, "resend": resend_status,
        "r2": r2_status, "sentry": sentry_status, "db_backup": db_backup,
        "fal": "ok" if FAL_API_KEY else "not_configured", "huggingface": "ok" if HF_TOKEN else "not_configured",
        "qwen": "ok" if (os.environ.get("DASHSCOPE_SG_API_KEY") and os.environ.get("DASHSCOPE_SG_WORKSPACE_ID")) else "not_configured",
        "analytics": ga, "face": face, "whisper": _installed("faster_whisper"), "pyannote": _installed("pyannote.audio"),
        "demucs": _installed("demucs"), "ffmpeg": "ok" if shutil.which("ffmpeg") else "fail",
    }


# ---------------------------------------------------------------------------
# Planned-maintenance banner. The admin sets a FROM / TO window (stored in UTC)
# and an optional note; every page that loads /dialogs.js shows a bar with the
# times in each visitor's own time zone. Stored as a tiny JSON file on the
# volume (DATA_DIR), so it needs no database change and survives the very
# redeploy it announces.
# ---------------------------------------------------------------------------
_MAINT_FILE = DATA_DIR / "maintenance.json"
_MAINT_MAX_NOTE = 300
_MAINT_MAX_DAYS = 14
_maint_cache = {"mtime": None, "data": None}


def _maint_read():
    """Saved maintenance settings as a dict ({} when none/unreadable)."""
    try:
        mt = os.path.getmtime(_MAINT_FILE)
    except OSError:
        _maint_cache.update(mtime=None, data={})
        return {}
    if _maint_cache["mtime"] == mt and _maint_cache["data"] is not None:
        return _maint_cache["data"]
    try:
        d = json.loads(_MAINT_FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _maint_cache.update(mtime=mt, data=d)
    return d


def _maint_parse(v):
    """ISO-8601 time -> aware UTC datetime, or None."""
    if not isinstance(v, str) or not v.strip() or len(v) > 40:
        return None
    try:
        dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _maint_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@app.get("/api/maintenance")
def maintenance_public():
    """What the banner needs: nothing unless a window is switched on and has
    not finished yet."""
    d = _maint_read()
    start, end = _maint_parse(d.get("start")), _maint_parse(d.get("end"))
    now = datetime.now(timezone.utc)
    if d.get("enabled") and start and end and now < end:
        out = {"active": True, "start": _maint_iso(start), "end": _maint_iso(end),
               "message": str(d.get("message") or "")[:_MAINT_MAX_NOTE]}
    else:
        out = {"active": False}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/maintenance")
def admin_maintenance_get(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    d = _maint_read()
    return {"enabled": bool(d.get("enabled")), "start": d.get("start") or "",
            "end": d.get("end") or "", "message": d.get("message") or ""}


@app.post("/api/admin/maintenance")
async def admin_maintenance_set(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Invalid request."}, status_code=400)
    enabled = bool(body.get("enabled"))
    note = str(body.get("message") or "").strip()[:_MAINT_MAX_NOTE]
    start, end = _maint_parse(body.get("start")), _maint_parse(body.get("end"))
    if enabled:
        if not start or not end:
            return JSONResponse({"error": "Please choose both a From and a To time."}, status_code=400)
        if end <= start:
            return JSONResponse({"error": "The To time must be after the From time."}, status_code=400)
        if end <= datetime.now(timezone.utc):
            return JSONResponse({"error": "The To time is already in the past."}, status_code=400)
        if (end - start) > timedelta(days=_MAINT_MAX_DAYS):
            return JSONResponse({"error": f"A maintenance window can be at most {_MAINT_MAX_DAYS} days long."}, status_code=400)
    data = {"enabled": enabled, "message": note,
            "start": _maint_iso(start) if start else "", "end": _maint_iso(end) if end else ""}
    try:
        _MAINT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MAINT_FILE.with_name(_MAINT_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, _MAINT_FILE)
    except Exception as ex:
        print(f"[maintenance] could not save: {ex}")
        return JSONResponse({"error": "Could not save the maintenance notice."}, status_code=500)
    _maint_cache.update(mtime=None, data=None)
    return {"ok": True, **data}


@app.get("/api/admin/storage")
def admin_storage(request: Request):
    """Real disk usage of the Railway volume mounted at DATA_DIR (/data) --
    not an API call to Railway, just shutil.disk_usage on the mount the
    container already sees. Also reports how much of that is this app's own
    30-day-retention final outputs, so it's clear how much of any growth is
    this feature specifically vs. everything else on the volume."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import shutil
    try:
        total, used, free = shutil.disk_usage(str(DATA_DIR))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    final_count = 0
    final_bytes = 0
    try:
        for p in OUTPUT_DIR.glob("*"):
            if p.is_file() and p.name.endswith(_FINAL_OUTPUT_SUFFIXES):
                final_count += 1
                final_bytes += p.stat().st_size
    except Exception:
        pass
    gb = 1024 ** 3
    return {
        "total_gb": round(total / gb, 2),
        "used_gb": round(used / gb, 2),
        "free_gb": round(free / gb, 2),
        "percent_used": round(used / total * 100, 1) if total else 0,
        "final_output_count": final_count,
        "final_output_gb": round(final_bytes / gb, 2),
        # where the space actually is, and what the disk guard is doing
        "breakdown_gb": {
            "uploads": round(disk_guard._tree_size(UPLOAD_DIR) / gb, 2),
            "outputs": round(disk_guard._tree_size(OUTPUT_DIR) / gb, 2),
            "long_dub_projects": round(disk_guard._tree_size(DATA_DIR / "longjobs") / gb, 2),
        },
        "guard": {
            "refuses_below_free_gb": round(disk_guard.RESERVE_GB + disk_guard.WORK_SHORT_GB, 2),
            "reserve_gb": disk_guard.RESERVE_GB,
            "refusals_since_start": disk_guard.get_cached().get("refusals", 0),
            "last_cleanup_freed_mb": disk_guard.get_cached().get("last_cleanup_freed_mb", 0),
            "alert_email": bool(_disk_alerts_enabled()),
        },
    }

@app.get("/api/admin/resource_usage")
def admin_resource_usage(request: Request):
    """What the server really uses and costs on Railway, measured inside the container (see resource_meter.py):
    memory now, the idle floor and average of the last 24 hours, the billing month so far with a projection, and what
    each kind of job costs on average. Compare the month figure with the Railway bill."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    out = resource_meter.summary()
    try:
        out["queue"] = whisper_service.queue_state()
    except Exception:
        out["queue"] = None
    try:
        out["network"] = net_meter.summary()          # GB sent out this billing month, by where it went
    except Exception as ex:
        out["network"] = {"error": str(ex)[:200]}
    try:
        out["sleep"] = keep_awake.state()             # whether the server may sleep right now
    except Exception:
        out["sleep"] = None
    return out

@app.get("/api/admin/railway_memory")
def admin_railway_memory(request: Request):
    """Last-polled Railway memory reading for this service (see
    railway_monitor.py) -- cached in-process, not a live Railway call, so
    this is instant and never burns Railway's API rate limit. Returns
    {"ok": false, "error": "RAILWAY_API_TOKEN not set"} until Ali adds
    that env var on Railway; the admin page shows that message plainly."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = railway_monitor.get_cached()
    data["alert_percent"] = railway_monitor.ALERT_PERCENT
    return data

def _read_cgroup_memory():
    """Reads THIS CONTAINER's own memory accounting from the cgroup
    filesystem. Unlike /proc/meminfo -- which was tried first in an earlier
    version of this endpoint and turned out to report the whole physical
    HOST's memory (Railway's shared underlying machine, not just this
    service's container), since /proc/meminfo isn't namespaced by Docker --
    the cgroup files under /sys/fs/cgroup ARE scoped correctly to just this
    container by the kernel itself, and are almost certainly the exact
    source Railway's own graph reads from (Railway runs on standard
    container cgroups same as any other Docker host). Tries cgroup v2 (the
    modern unified hierarchy) first, falls back to v1."""
    result = {"version": None, "used_mb": None, "limit_mb": None,
              "cache_mb": None, "anon_mb": None, "error": None}

    def _mb(byte_val):
        return round(byte_val / (1024 * 1024), 1)

    try:  # cgroup v2
        with open("/sys/fs/cgroup/memory.current") as f:
            used = int(f.read().strip())
        result["version"] = "v2"
        result["used_mb"] = _mb(used)
        try:
            with open("/sys/fs/cgroup/memory.max") as f:
                raw = f.read().strip()
            result["limit_mb"] = None if raw == "max" else _mb(int(raw))
        except Exception:
            pass
        try:
            with open("/sys/fs/cgroup/memory.stat") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) != 2:
                        continue
                    key, val = parts[0], int(parts[1])
                    if key == "file":       # page cache charged to this container
                        result["cache_mb"] = _mb(val)
                    elif key == "anon":     # real heap/stack memory this container holds
                        result["anon_mb"] = _mb(val)
        except Exception:
            pass
        return result
    except Exception:
        pass

    try:  # cgroup v1 fallback
        with open("/sys/fs/cgroup/memory/memory.usage_in_bytes") as f:
            used = int(f.read().strip())
        result["version"] = "v1"
        result["used_mb"] = _mb(used)
        try:
            with open("/sys/fs/cgroup/memory/memory.limit_in_bytes") as f:
                raw = int(f.read().strip())
            # v1 reports a near-int64-max sentinel when there's no real limit
            result["limit_mb"] = None if raw > 10 ** 15 else _mb(raw)
        except Exception:
            pass
        try:
            with open("/sys/fs/cgroup/memory/memory.stat") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) != 2:
                        continue
                    key, val = parts[0], int(parts[1])
                    if key == "cache":
                        result["cache_mb"] = _mb(val)
                    elif key == "rss":
                        result["anon_mb"] = _mb(val)
        except Exception:
            pass
        return result
    except Exception as e:
        result["error"] = f"cgroup memory files not readable: {e}"
        return result


@app.get("/api/admin/mem_diag")
def admin_mem_diag(request: Request):
    """TEMPORARY diagnostic (Sept 2026 memory-plateau investigation, same
    status as _log_mem in whisper_service.py -- remove once the plateau is
    understood): a one-shot, read-only breakdown of the CONTAINER's actual
    memory, not just this one process's. Answers the specific question of
    whether a sustained multi-GB reading on Railway's own memory graph is
    real application memory or reclaimable Linux page cache -- Railway
    doesn't document what its metric includes, and a Railway support reply
    claiming it's "just reporting what your app uses" hasn't been verified
    against this app's own container.

    The authoritative numbers come from _read_cgroup_memory() (see above),
    which is correctly scoped to just this container. /proc/meminfo is also
    included below, but only as host-wide background context -- it reports
    Railway's whole shared physical machine, not this container, so don't
    read its numbers as "this app's memory". Also walks /proc/<pid>/status
    for every process visible in this container (PID namespaces ARE
    isolated per-container, unlike /proc/meminfo) as a substitute for
    `ps aux`, since the slim python:3.12-slim base image doesn't ship a
    `ps` binary. No side effects, nothing here can make the plateau worse."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    def _kb_to_mb(kb):
        return round(kb / 1024, 1)

    cgroup = _read_cgroup_memory()

    host_meminfo = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                if key in ("MemTotal", "MemAvailable"):
                    value_kb = int(parts[1].strip().split()[0])
                    host_meminfo[key + "_mb"] = _kb_to_mb(value_kb)
    except Exception:
        pass

    processes = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/status") as f:
                    name = None
                    rss_kb = None
                    for line in f:
                        if line.startswith("Name:"):
                            name = line.split(":", 1)[1].strip()
                        elif line.startswith("VmRSS:"):
                            rss_kb = int(line.split()[1])
                    if name and rss_kb:
                        processes.append({"pid": int(entry), "name": name, "rss_mb": _kb_to_mb(rss_kb)})
            except Exception:
                continue
    except Exception:
        pass
    processes.sort(key=lambda p: p["rss_mb"], reverse=True)

    # Disk cache sizes are context only: they do not measure resident weights
    # or prove which files contribute to the container page cache. The new
    # runtime flags report cached model objects, not their memory sizes.
    model_cache_dirs = []
    try:
        for cache_dir in whisper_service._model_cache_dirs():
            total_bytes = 0
            file_count = 0
            for root, _dirs, files in os.walk(cache_dir):
                for name in files:
                    try:
                        total_bytes += os.path.getsize(os.path.join(root, name))
                        file_count += 1
                    except Exception:
                        pass
            model_cache_dirs.append({
                "path": str(cache_dir),
                "size_mb": _kb_to_mb(total_bytes / 1024),
                "file_count": file_count,
            })
    except Exception:
        pass

    idle_minutes = round((_time.time() - app_state.last_job_activity) / 60, 1)
    from memory_diagnostics import snapshot as _memory_snapshot
    try:
        runtime = _memory_snapshot(globals())
    except Exception:
        runtime = {"error": "The runtime inventory is temporarily unavailable."}

    return {
        "runtime": runtime,
        "cgroup": cgroup, "host_meminfo": host_meminfo, "processes": processes,
        "model_cache_dirs": model_cache_dirs,
        "idle_minutes": idle_minutes,
        "model_cache_idle_threshold_minutes": MODEL_CACHE_IDLE_MINUTES,
    }

# Removed 2026-09-26 (Ali confirmed): /api/admin/purge_old_jobs and
# /api/admin/clear_sessions, formerly wired to admin.html's "Danger Zone"
# card. Both were no-ops. purge_old_jobs looked for subdirectories under
# OUTPUT_DIR, but every job's files are stored flat (job_id_final_dubbed.mp3,
# etc.) -- os.path.isdir() was never true, so it always reported "Purged 0"
# regardless of file age, and real retention is already handled correctly
# by _cleanup_worker()'s two-tier (30d subscriber / 48h pay-once) sweep.
# clear_sessions only cleared _session_users, a minor uid-lookup cache --
# it never touched _valid_tokens, _sessions, or the persistent app_sessions
# table that actually decide whether a cookie is logged in, so it logged
# out precisely nobody; the cache just silently repopulated on the next
# request. If a real "force everyone to log out right now" tool is wanted
# later (e.g. after a key rotation), it would need to clear all three of
# those plus truncate app_sessions.

# Serve the admin HTML page
@app.get("/admin")
def admin_page(request: Request):
    # Was "if not APP_PASSWORD": that blocked the page itself as soon as the
    # shared APP_PASSWORD was removed, even with ADMIN_PASSWORD set.
    if not ADMIN_PASSWORD:
        return JSONResponse({"error": "admin access disabled"}, status_code=403)
    from pathlib import Path
    p = Path(__file__).parent / "admin.html"
    if not p.exists():
        return JSONResponse({"error": "admin.html not found"}, status_code=404)
    # Stamp the current APP_VERSION (config.py) into the page each time it's
    # served, so the admin dashboard always shows what's actually deployed
    # without admin.html itself needing to change when the version bumps.
    # (Previously also showed Railway's raw deployment id as a self-updating
    # cross-check -- dropped per Ali: a hex id doesn't mean anything to a
    # human, so it didn't actually help confirm what shipped. Bump
    # APP_VERSION by hand instead: patch (third number) for a fix, minor
    # (middle number) when a feature is added.)
    html = p.read_text(encoding="utf-8").replace("{{APP_VERSION}}", APP_VERSION)
    return HTMLResponse(html)


# ============================================================
# PUBLIC PRICING â€” readable by anyone (no auth needed)
# ============================================================
@app.get("/api/pricing")
def public_pricing():
    """Returns the user-facing pricing config (packs), plus the real
    per-step charges (transcribeCredits/mergeCredits/charsPerCredit/
    cloneCredits/lipsyncCreditsPerSec) so the app's own credit badges can
    show what a button actually costs instead of a guessed or hardcoded
    number. No auth required â€” these are prices, not secrets.

    Also returns voiceEngine (which engine is active for brand-new clones
    right now) plus that engine's own inworldCharsPerCredit/
    inworldCloneCredits rates -- added 2026-09-27 so app.js's badges (e.g.
    the Clone/Upload Custom Voice cost badges) show the CORRECT rate for
    whichever engine is actually going to be charged, instead of always
    showing ElevenLabs' numbers even after admin switches to Inworld."""
    cfg = _get_pricing_config()
    return {
        "packs": cfg.get("packs", []),
        "transcribeCredits": cfg.get("transcribeCredits", 3),
        "mergeCredits": cfg.get("mergeCredits", 1),
        "charsPerCredit": cfg.get("charsPerCredit", 60),
        "cloneCredits": cfg.get("cloneCredits", 5),
        "lipsyncCreditsPerSec": cfg.get("lipsyncCreditsPerSec", 10),
        "lipsyncRates": lipsync_rates(cfg.get("lipsyncCreditsPerSec", 10)),      # credits per second at 480P / 720P / 1080P
        # Neutral names on purpose: this answer is public, so it must not name the voice providers.
        "voiceEngine": "v2" if cfg.get("voiceEngine") == "inworld" else "v1",
        "altCharsPerCredit": cfg.get("inworldCharsPerCredit", 60),
        "altCloneCredits": cfg.get("inworldCloneCredits", 5),
        "geminiCreditsPerCent": _gemini_cpc(cfg.get("geminiCreditsPerCent")),
    }

@app.get("/api/billing/packs")
def billing_packs_dynamic():
    """Returns credit packs from pricing_config (managed by admin panel),
    keyed by each pack's own 'key' field â€” see _keyed_packs(). This is what
    the landing page and the in-app buy modal both fetch to render pack
    cards, and both now loop over whatever keys come back here instead of
    a fixed list, so any number of packs with any keys will show up.

    Also returns the subscription tiers (admin's "Subscription Tiers" table)
    so both the public /pricing page and the in-app Buy modal can render one
    tile per tier and pass its key to /api/billing/subscribe -- see
    DEFAULT_SUBSCRIPTION_PLANS' comment for how this is actually used as of
    2026-09-27."""
    cfg = _get_pricing_config()
    packs_array = cfg.get("packs") or DEFAULT_PACKS
    # no-cache -- this is live, admin-editable data (the exact field that
    # prompted this: the subscription plan name), so a browser silently
    # reusing a cached copy of this response would show stale pricing
    # indefinitely after an admin change, same reasoning as landing()'s
    # HTMLResponse above.
    return JSONResponse({
        "packs": _keyed_packs(packs_array),
        # Legacy flat plan -- kept for backward compatibility with any
        # caller that still reads it, but nothing in this codebase does
        # anymore (both pricing.html and app.js render subscriptionPlans
        # below instead). Only _get_subscription_plan's own fallback path
        # (a profile with no subscription_plan_key) still uses these values,
        # read there directly from pricing_config, not from this response.
        "subscription": {
            "name": cfg.get("subscriptionName") or "Pro Monthly",
            "credits": int(cfg.get("subscriptionCredits") or 4000),
            "amount_usd": float(cfg.get("subscriptionPriceUsd") or 29.0),
        },
        "subscriptionPlans": _plans_for_public_display(cfg.get("subscriptionPlans") or DEFAULT_SUBSCRIPTION_PLANS),
        # 1.107.0: credits for one minute of long dub, so the cards can say "about N minutes of long dub"
        "longDubPerMin": _long_dub_per_min(),
    }, headers={"Cache-Control": "no-cache"})


LONG_DUB_EXAMPLE_SEC, LONG_DUB_EXAMPLE_SPEAKERS = 600, 2


def _long_dub_per_min():
    """Credits per minute of a typical long dub (a 10-minute video with 2 speakers, no lip-sync), from the same
    estimate the Long dub page shows before anything is paid, so it follows every price change in admin. 0 if unknown."""
    try:
        est = longdub_service.compute_estimate(LONG_DUB_EXAMPLE_SEC, _ld_pricing(), speakers=LONG_DUB_EXAMPLE_SPEAKERS,
                                               has_video=True, picture=True)
        per = float(est["total"]) / (LONG_DUB_EXAMPLE_SEC / 60.0)
        return round(per, 1) if per > 0 and math.isfinite(per) else 0
    except Exception as ex:
        print(f"[pricing] long dub minutes could not be worked out: {ex}")
        return 0

# ==================== WHAT A FINISHED MINUTE COSTS (Pricing page) ====================
# The typical credits for one finished minute over the last 90 days, from the real credit history (see
# cost_per_minute.py for exactly what counts). Public on purpose: it is a total, never a name, id or date. Hidden
# until there are enough projects and customers; SHOW_COST_PER_MINUTE=0 in Railway hides it at any time.
def _cpm_enabled():
    return os.environ.get("SHOW_COST_PER_MINUTE", "1").strip().lower() not in ("0", "false", "no", "off")


def _cpm_read_meta(job_id):
    """Length and 'which project does this correction belong to' of one long-dub project file. Read and forgotten."""
    if not longdub_service._valid_id(job_id):
        return None
    path = longdub_service.job_dir(job_id) / "job.json"
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as stream:
        job = json.load(stream)
    return {"duration": job.get("duration"), "edit_of": job.get("edit_of")}


def _cpm_refresh():
    return cost_per_minute.compute(SUPABASE_URL, SUPABASE_SERVICE_KEY, _cpm_read_meta)


@app.get("/api/cost_per_minute")
def cost_per_minute_public():
    headers = {"Cache-Control": "public, max-age=600"}
    if not _cpm_enabled():
        return JSONResponse({"ok": False}, headers=headers)
    summary = cost_per_minute.cached(_cpm_refresh)
    cfg = _get_pricing_config()
    return JSONResponse(cost_per_minute.public_figure(
        summary, cfg.get("packs") or DEFAULT_PACKS, cfg.get("subscriptionPlans") or DEFAULT_SUBSCRIPTION_PLANS), headers=headers)


def _cpm_warm_up():
    # First figure a minute or two after start, so the first visitor to /pricing does not find it empty.
    time.sleep(120)
    try:
        cost_per_minute.cached(_cpm_refresh, start_thread=False)
    except Exception:
        pass


threading.Thread(target=_cpm_warm_up, daemon=True, name="cost-per-minute-warm-up").start()

# ==================== AI HELPER (chat box) ====================
# The chat widget (chat.js) posts here. The model only ever receives: the Help page text, the facts in
# assistant_service.py, the current prices (built below from the admin settings) and, for a signed-in visitor,
# a summary of THAT visitor's own account built here from their own user id. See assistant_service.py.

def _assistant_pricing_text():
    cfg = _get_pricing_config()
    L = ["1 credit is worth about 1 US cent at the standard rate (packs and subscriptions can make a credit cheaper)."]
    try:
        for p in (cfg.get("packs") or DEFAULT_PACKS):
            if isinstance(p, dict):
                L.append(f"Credit pack \"{p.get('name') or p.get('key')}\": {p.get('credits')} credits for ${p.get('price_usd', p.get('price', '?'))} (pay once).")
    except Exception:
        pass
    try:
        for p in _plans_for_public_display(cfg.get("subscriptionPlans") or DEFAULT_SUBSCRIPTION_PLANS):
            if isinstance(p, dict):
                extra = f", up to {p.get('clones_per_month')} new voice clones a month" if p.get("clones_per_month") else ""
                L.append(f"Monthly plan \"{p.get('name')}\": ${p.get('price_usd')} a month, {p.get('credits_per_month')} credits each month "
                         f"(unused monthly credits do not roll over), {p.get('voice_slots')} saved voices{extra}, {p.get('storage_gb')} GB of file storage, "
                         "files kept 30 days.")
        L.append(f"Without a subscription finished files are kept {PAYONCE_OUTPUT_HOURS} hours and the storage is {PAYONCE_STORAGE_GB} GB.")
    except Exception:
        pass
    try:
        eng = "inworld" if cfg.get("voiceEngine") == "inworld" else "elevenlabs"
        cpc = cfg.get("inworldCharsPerCredit" if eng == "inworld" else "charsPerCredit", 60)
        clone = cfg.get("inworldCloneCredits" if eng == "inworld" else "cloneCredits", 5)
        L.append(f"Short dub (video up to 30 seconds): Start (transcribe) = {cfg.get('transcribeCredits', 3)} credits. Generate Arabic Audio = "
                 f"1 credit per {cpc} characters of Arabic text (at least 1 credit) plus the small AI cost of translation, tashkeel and emotions "
                 f"(shown on the buttons). Merge into video = {cfg.get('mergeCredits', 1)} credit(s). Cloning a voice = {clone} credits. "
                 "The exact price of each button is printed on the button itself.")
        r = lipsync_rates(cfg.get("lipsyncCreditsPerSec", 10))
        L.append("Lip-sync video (alpha): credits per second of video: " + ", ".join(f"{k} = {v}" for k, v in r.items()) + ".")
    except Exception:
        pass
    try:
        p = _ld_pricing()
        L.append(f"Long dub: videos up to {p['max_min']:g} minutes; analysis {p['analysis_per_min']:g} credits per minute of video plus a flat {p['flat']} credits "
                 f"plus a speaker check of {p['speaker_check_flat']} credits flat and {p['speaker_check_per_min']:g} per minute (two extra checks of who says each line and a check that each line makes sense for its speaker; a reserve: what they really use is kept, the rest given back, all of it if the check cannot run) "
                 f"plus a second listen of {p['speech_check_flat']} credits flat and {p['speech_check_per_min']:g} per minute (the speech is listened to once more to catch missed or misheard sentences; returned if it cannot run) "
                 f"(shown as the estimate before the user accepts); then the dub itself is priced on the lines and voices and shown before accepting, "
                 f"with a reserve of {p['shorten_per_min']:g} credits per minute for shortening lines that are too long for their time "
                 f"(1 credit per line shortened, each shorter line is checked to keep the same meaning; the unused part is given back); "
                 f"lip-sync for long dubs up to {p['lipsync_max_min']:g} minutes.")
    except Exception:
        pass
    try:
        cpc = float(assistant_service.SETTINGS.get("credits_per_cent") or 0)
        if cpc <= 0:
            L.append("Using this AI helper chat is free.")
        else:
            L.append(f"Using this AI helper chat costs credits: about {assistant_service.avg_usd() * cpc / 0.01:.2f} of a credit per question on average "
                     "(longer questions and longer answers cost a little more). The counter at the top of the chat shows what the current chat has cost; "
                     "it is billed in whole credits as the fractions add up. When the credits are gone the chat stops until the user adds credits.")
    except Exception:
        pass
    return "\n".join(L)


_assistant_acct_cache = {}


def _assistant_account_text(uid, job_id=""):
    """A plain-text summary of THIS user's account. Everything is looked up with this user's id only."""
    now = time.time()
    ck = (uid, job_id or "")
    c = _assistant_acct_cache.get(ck)
    if c and now - c[0] < 20:
        return c[1]
    L = []
    try:
        cr = get_credits(uid)
        L.append(f"Credits balance now: {cr if cr is not None else 'unknown'}.")
    except Exception:
        pass
    sub_active = False
    try:
        prof = _read_subscription_profile(uid) or {}
        st = prof.get("subscription_status") or "none"
        if st == "active":
            sub_active = True
            plan = _get_subscription_plan(prof.get("subscription_plan_key") or "") or {}
            end = str(prof.get("subscription_current_period_end") or "")[:10]
            L.append(f"Subscription: active, plan \"{plan.get('name')}\", renews/ends on {end or 'unknown'}"
                     + (", set to CANCEL at the end of the period" if prof.get("subscription_cancel_at_period_end") else "") + ".")
        else:
            L.append(f"Subscription: none active (status: {st}).")
    except Exception:
        pass
    try:
        import urllib.request as _ur
        url = f"{SUPABASE_URL}/rest/v1/credit_spends?uid=eq.{uid}&select=action,credits,job_id,created_at&order=created_at.desc&limit=12"
        hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
        with _ur.urlopen(_ur.Request(url, headers=hdrs), timeout=8) as r:
            rows = json.load(r)
        if rows:
            L.append("Recent credit history (newest first; negative = given back):")
            for x in rows:
                L.append(f"- {str(x.get('created_at') or '')[:16].replace('T', ' ')} UTC: {x.get('action')} {x.get('credits')} credits"
                         + (f" (job {str(x.get('job_id'))[:8]})" if x.get("job_id") else ""))
    except Exception as ex:
        print("[assistant] history lookup failed:", ex)
    try:
        jobs = longdub_service.list_jobs_for_uid(uid)[:6]
        if jobs:
            L.append("Long-dub projects (newest first):")
            for j in jobs:
                v = longdub_service.public_view(j)
                s = f"- \"{v.get('name') or v.get('filename')}\": status {v.get('status')}"
                if v.get("stage"):
                    s += f", stage {v.get('stage')}"
                if v.get("percent") is not None and v.get("status") not in ("done", "error"):
                    s += f", {v.get('percent')}%"
                if v.get("message"):
                    s += f", message: {str(v.get('message'))[:160]}"
                if v.get("error"):
                    s += f", error: {str(v.get('error'))[:200]}"
                if v.get("duration"):
                    s += f", length {round(float(v['duration']))} s"
                L.append(s)
    except Exception as ex:
        print("[assistant] long-dub lookup failed:", ex)
    try:
        ids = _user_job_ids(uid)
        if ids is not None:
            files = []
            for jid in ids:
                for kind, suf in _MY_JOB_FILE_SUFFIXES.items():
                    p = OUTPUT_DIR / f"{jid}{suf}"
                    if p.exists():
                        age_h = (now - p.stat().st_mtime) / 3600
                        keep_h = CLEANUP_FINAL_OUTPUT_DAYS * 24 if sub_active else PAYONCE_OUTPUT_HOURS
                        files.append(f"- {kind} file of job {jid[:8]}, {_fmt_storage(p.stat().st_size)}, deleted automatically in about {max(0, round(keep_h - age_h))} hours")
            sm = _storage_summary(uid, ids)
            if sm:
                L.append(f"Saved files: {len(files)}; storage used {_fmt_storage(sm['used_bytes'])} of {_fmt_storage(sm['quota_bytes'])}"
                         + (" (FULL: delete finished files on the Account page before saving new ones)" if sm["full"] else "") + ".")
            L += files[:10]
    except Exception as ex:
        print("[assistant] files lookup failed:", ex)
    try:
        if job_id and _JOB_ID_RE.fullmatch(str(job_id)):
            uid_owner = _job_owner.get(job_id)
            ok = (str(uid_owner) == str(uid)) if uid_owner else _job_belongs_to_uid(uid, job_id)
            if ok:
                for label, key in (("Short dub on screen", job_id), ("Audio generation for it", f"generate_{job_id}")):
                    d = _public_progress(jobs_progress.get(key))
                    if isinstance(d, dict):
                        L.append(f"{label} (a snapshot taken just now; how long it has stood at this point is NOT known): status {d.get('status')}, {d.get('percent', d.get('progress', ''))}%, message: {str(d.get('message') or d.get('error') or '')[:200]}")
    except Exception as ex:
        print("[assistant] job lookup failed:", ex)
    text = "\n".join(L)[:5000]
    if len(_assistant_acct_cache) > 500:
        _assistant_acct_cache.clear()
    _assistant_acct_cache[ck] = (now, text)
    return text


class AssistantRequest(BaseModel):
    messages: list = []
    lang: str = ""
    page: str = ""
    job_id: str = ""


_assist_owed = {}                    # uid -> credits owed for chat (a fraction below 1), carried between messages
_assist_owed_lock = threading.Lock()
_ASSIST_OWED_FILE = Path(DATA_DIR) / "assistant_owed.json"
try:
    _assist_owed.update({str(k): float(v) for k, v in json.loads(_ASSIST_OWED_FILE.read_text(encoding="utf-8")).items()})
except Exception:
    pass


def _assist_owed_save():
    try:
        _ASSIST_OWED_FILE.write_text(json.dumps({k: round(v, 4) for k, v in _assist_owed.items() if v > 0}), encoding="utf-8")
    except Exception:
        pass


@app.post("/api/assistant")
def assistant_chat(req: AssistantRequest, request: Request):
    """Answer a signed-in question; owed whole credits use durable debit IDs."""
    uid = _current_uid(request)
    if not uid:
        return JSONResponse({"ok": False, "answer": "Please sign in to use the helper.", "support": False, "login": True}, status_code=401)
    paused = _billing_pause_response()
    if paused is not None:
        return paused
    if _rate_limited(request, "assistant", 20, 600):
        return JSONResponse({"ok": False, "answer": "You are sending messages too fast. Please wait a minute.", "support": False}, status_code=429)
    contents = assistant_service.clean_messages(req.messages)
    if not contents:
        return JSONResponse({"ok": False, "answer": "", "support": False}, status_code=400)
    from assistant_billing import Ledger, CheckpointProblem, account_lock, owed_value
    try:
        cpc = owed_value(assistant_service.SETTINGS.get("credits_per_cent") or 0)
        with account_lock(uid):
            bal = get_credits(uid)
            if cpc > 0 and not debit_confirmed(bal):
                raise CheckpointProblem("Your balance could not be checked. The helper is temporarily paused.")
            ledger = Ledger(DATA_DIR, uid)
            debit = lambda amount, operation_id: deduct_credits(uid, amount, "assistant", None, operation_id=operation_id)
            if cpc > 0 or ledger.state.get("pending"):
                bal, recovered, pending = ledger.settle(debit, bal)
                if recovered:
                    assistant_service.add_charged(recovered)
                if pending:
                    raise CheckpointProblem("The previous helper charge is awaiting confirmation. Please retry later.")
                # A replayed debit reports its historical balance, so refresh
                # before allowing a new paid helper request.
                bal = get_credits(uid)
                if not debit_confirmed(bal):
                    raise CheckpointProblem("Your balance could not be checked. The helper is temporarily paused.")
            if cpc > 0 and bal < 1:
                return JSONResponse({"ok": False, "nocredits": True, "billed": True, "credits": bal, "cost": 0,
                    "answer": "You have no credits left, so the helper is paused. Add credits and ask again.", "support": False},
                    headers={"Cache-Control": "no-store"})
            ledger.begin_question()
            acct = _assistant_account_text(uid, (req.job_id or "")[:40])
            out = assistant_service.handle(contents, _assistant_pricing_text(), acct, True, f"u:{uid}", uid,
                                           (req.lang or "")[:5], (req.page or "")[:60])
            usd = owed_value(out.pop("usd", 0) or 0)
            cost = usd * cpc / owed_value("0.01") if out.get("ok") else owed_value(0)
            ledger.finish_question(cost)
            charged = 0
            pending = False
            if cpc > 0 and cost > 0:
                bal, charged, pending = ledger.settle(debit, bal)
                if charged:
                    assistant_service.add_charged(charged)
            _assistant_acct_cache.clear()
            out["cost"] = round(float(cost), 4)
            out["billed"] = cpc > 0
            out["billing_pending"] = pending
            if debit_confirmed(bal):
                out["credits"] = bal
            return JSONResponse(out, headers={"Cache-Control": "no-store"})
    except CheckpointProblem as ex:
        return JSONResponse({"ok": False, "answer": str(ex), "support": True, "billing_pending": True},
                            status_code=503, headers={"Cache-Control": "no-store"})
    except Exception:
        return JSONResponse({"ok": False, "answer": "The helper request could not be confirmed. Please contact support before retrying.",
                             "support": True, "billing_pending": True}, status_code=503, headers={"Cache-Control": "no-store"})


@app.get("/api/assistant/credits")
def assistant_credits(request: Request):
    """The chat box's credit counter: the signed-in visitor's own balance (nothing for guests)."""
    uid = _current_uid(request)
    out = {"signed_in": bool(uid), "credits": None, "billed": float(assistant_service.SETTINGS.get("credits_per_cent") or 0) > 0}
    if uid:
        try:
            out["credits"] = get_credits(uid)
        except Exception:
            pass
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/assistant")
def admin_assistant(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"today": assistant_service.today(), "settings": assistant_service.SETTINGS, "log": assistant_service.recent_log(150)}


@app.post("/api/contact")
def contact_form(req: ContactRequest, request: Request):
    """Public contact form (landing page + in-app) -- emails
    CONTACT_TO_EMAIL via Resend. No auth required; rate-limited per IP."""
    if req.hp:
        # Honeypot field a real visitor never sees or fills in --
        # pretend success and do nothing, so bots get no signal.
        return {"ok": True}

    ip = _client_ip(request)
    now = time.time()
    attempts = [t for t in _contact_attempts.get(ip, []) if now - t < CONTACT_WINDOW_SEC]
    if len(attempts) >= CONTACT_MAX_ATTEMPTS:
        return JSONResponse({"ok": False, "error": "Too many messages sent. Please try again later."}, status_code=429)

    name = (req.name or "").strip()[:100]
    email = (req.email or "").strip()[:200]
    message = (req.message or "").strip()[:5000]

    if not email or "@" not in email or "." not in email.split("@")[-1] or " " in email:
        return JSONResponse({"ok": False, "error": "Please enter a valid email address."}, status_code=400)
    if not message:
        return JSONResponse({"ok": False, "error": "Please enter a message."}, status_code=400)

    if not RESEND_API_KEY:
        print("[contact] RESEND_API_KEY not set -- cannot send contact email")
        return JSONResponse({"ok": False, "error": "We can't take messages through this form right now. Please email us at contact@lisanai.org."}, status_code=503)

    attempts.append(now)
    _contact_attempts[ip] = attempts

    subject = f"Lisan AI contact form: {name or email}"
    body_text = f"From: {name or '(no name given)'} <{email}>\n\n{message}"
    payload = json.dumps({
        "from": "Lisan AI Contact <contact@lisanai.org>",
        "to": [CONTACT_TO_EMAIL],
        "reply_to": email,
        "subject": subject,
        "text": body_text,
    }).encode("utf-8")
    try:
        contact_req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                # Resend sits behind Cloudflare, which blocks Python's default
                # "Python-urllib/3.x" User-Agent as a bot signature (Cloudflare
                # error 1010). A normal-looking User-Agent avoids that block.
                "User-Agent": "LisanAI-Backend/1.0 (+https://lisanai.org)",
            },
            method="POST",
        )
        with urllib.request.urlopen(contact_req, timeout=10) as r:
            if r.status not in (200, 201):
                raise RuntimeError(f"Resend returned status {r.status}")
            try:
                service_usage_monitor.record_resend_usage(_resend_quota_header(r))
            except Exception:
                pass
        return {"ok": True}
    except urllib.error.HTTPError as ex:
        try:
            err_body = ex.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = "(could not read response body)"
        print(f"[contact] Resend send failed: HTTP {ex.code} -- {err_body}")
        return JSONResponse({"ok": False, "error": "Message could not be sent. Please email us directly."}, status_code=502)
    except Exception as ex:
        print(f"[contact] Resend send failed: {ex}")
        return JSONResponse({"ok": False, "error": "Message could not be sent. Please email us directly."}, status_code=502)



# Removed 2026-09-26: the temporary /api/admin/test_save diagnostic route
# that used to live here. Its own "Test 2: can we WRITE pricing_config"
# check POSTed a hardcoded body containing "packs": [] straight to the real
# pricing_config singleton row on every single GET of this route (no admin
# button, just loading the URL) -- so any time it was hit (e.g. while
# debugging something unrelated in the admin panel), it silently wiped the
# live one-time-pack list back to empty. This is almost certainly why packs
# stopped showing on the landing page: _save_pricing_config() itself was
# never the problem, this leftover diagnostic route was overwriting its
# result behind the scenes. Re-add your packs in the admin Pricing tab and
# hit Save once to restore them -- this route can no longer wipe them again.
@app.get("/api/admin/diag_bg/{job_id}")
async def diag_bg(job_id: str, request: Request):
    """Diagnostic: list separated folder contents for a job."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    
    import os
    from media_paths import job_background_audio, UPLOAD_DIR
    
    result = {
        "job_id": job_id,
        "upload_dir": str(UPLOAD_DIR),
        "separated_folder_exists": False,
        "separated_files": [],
        "job_background_audio_result": None,
        "glob_results": {},
        "alternative_files": {},
    }
    
    # Check if the separated folder exists
    sep_folder = UPLOAD_DIR / f"{job_id}_separated"
    result["separated_folder_exists"] = sep_folder.exists()
    
    # List all files in the separated folder
    if sep_folder.exists():
        for root, dirs, files in os.walk(sep_folder):
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, sep_folder)
                try:
                    size = os.path.getsize(full)
                except Exception:
                    size = -1
                result["separated_files"].append({"path": rel, "size": size})
    
    # Check what job_background_audio returns
    bg = job_background_audio(job_id)
    result["job_background_audio_result"] = str(bg) if bg else None
    
    # Check each glob pattern individually
    p1 = sorted(UPLOAD_DIR.glob(f"{job_id}_separated/**/no_vocals.wav"))
    result["glob_results"]["pattern_1_no_vocals"] = [str(p) for p in p1]
    
    # Look for alternative names Demucs might produce
    alt_names = [
        "no_vocals.wav", "accompaniment.wav", "other.wav",
        "background.wav", "bg.wav", "instrumental.wav",
        "vocals.wav", "drums.wav", "bass.wav"
    ]
    for name in alt_names:
        found = sorted(UPLOAD_DIR.glob(f"{job_id}_separated/**/{name}"))
        if found:
            result["alternative_files"][name] = [str(p) for p in found]
    
    return result



# TEMPORARY DIAGNOSTIC v2 â€” thorough background audio lookup
@app.get("/api/admin/diag_bg/{job_id}")
async def diag_bg(job_id: str, request: Request):
    """Diagnostic v2: lists ALL files matching job_id, ALL _separated folders."""
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    
    import os
    from media_paths import job_background_audio, UPLOAD_DIR
    
    result = {
        "job_id": job_id,
        "upload_dir": str(UPLOAD_DIR),
        "upload_dir_exists": UPLOAD_DIR.exists(),
        "files_matching_prefix": [],
        "all_separated_folders": [],
        "no_vocals_files_anywhere": [],
        "job_background_audio_result": None,
    }
    
    # 1. List ALL files matching the job_id prefix (not just _separated)
    if UPLOAD_DIR.exists():
        for p in UPLOAD_DIR.iterdir():
            if p.name.startswith(job_id):
                try:
                    size = p.stat().st_size
                except Exception:
                    size = -1
                result["files_matching_prefix"].append({
                    "name": p.name,
                    "is_dir": p.is_dir(),
                    "size": size
                })
    
    # 2. List ALL _separated folders in the uploads dir
    if UPLOAD_DIR.exists():
        for p in UPLOAD_DIR.iterdir():
            if p.is_dir() and "_separated" in p.name:
                # List contents of this separated folder
                files_inside = []
                for root, dirs, files in os.walk(p):
                    for f in files:
                        full = os.path.join(root, f)
                        rel = os.path.relpath(full, UPLOAD_DIR)
                        try:
                            size = os.path.getsize(full)
                        except Exception:
                            size = -1
                        files_inside.append({"path": rel, "size": size})
                result["all_separated_folders"].append({
                    "folder": p.name,
                    "file_count": len(files_inside),
                    "files": files_inside[:20]  # limit to first 20
                })
    
    # 3. Search ENTIRE uploads dir for any file named no_vocals.wav
    if UPLOAD_DIR.exists():
        for p in UPLOAD_DIR.rglob("no_vocals.wav"):
            result["no_vocals_files_anywhere"].append(str(p))
        # Also check for accompaniment.wav (Demucs default name)
        for p in UPLOAD_DIR.rglob("accompaniment.wav"):
            result["no_vocals_files_anywhere"].append(str(p))
    
    # 4. Check what job_background_audio returns
    bg = job_background_audio(job_id)
    result["job_background_audio_result"] = str(bg) if bg else None
    
    return result



@app.get("/dub-long-edit")
def longdub_edit_page():
    html = (BASE_DIR / "dub_long_edit.html").read_text(encoding="utf-8")
    if (_get_pricing_config().get("uiStyle") or "classic") == "new":
        html = html.replace("<body>", '<body class="ui-new">', 1)
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


@app.get("/longdub_editor.css")
def longdub_editor_css():
    return FileResponse(BASE_DIR / "longdub_editor.css", media_type="text/css", headers=_NO_CACHE_HEADERS)


@app.get("/longdub_editor.js")
def longdub_editor_js():
    return FileResponse(BASE_DIR / "longdub_editor.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/line_card.js")
def line_card_js():
    """The line card of the long-dub page and the correction page (1.112.0)."""
    return FileResponse(BASE_DIR / "line_card.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/acting_field.js")
def acting_field_js():
    """The "How it is said" field (1.110.0), shared by the short dub, the long dub and the correction page."""
    return FileResponse(BASE_DIR / "acting_field.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/longdub_player.js")
def longdub_player_js():
    """The time dialog shared by the long-dub page and the correction page."""
    return FileResponse(BASE_DIR / "longdub_player.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.post("/api/longdub/{job_id}/review")
async def longdub_review_page(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    body = await request.json()
    correction = bool(body.get("correction"))
    with longdub_service._lock_for(job_id):
        rows = longdub_edits.rows(job) if correction else longdub_service.read_segments(job)
        page = int(body.get("page", -1))
        if page < 0 or page * 10 >= len(rows) or job.get("status") not in ("editing", "done"):
            return JSONResponse({"error": "Choose a valid group of lines."}, status_code=400)
        key = "correction_reviewed" if correction else "reviewed_batches"
        if body.get("reviewed", True):
            job.setdefault(key, {})[str(page)] = dub_review.batch_hash(rows[page*10:page*10+10])
        else:
            job.setdefault(key, {}).pop(str(page), None)
        longdub_service._save(job)
    return {"reviewed_batches": job[key], "batches": dub_review.batches(rows, job[key])}


@app.get("/api/longdub/{job_id}/corrections")
def longdub_corrections_view(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    return err if err else customer_payload(longdub_edits.view(job))


@app.put("/api/longdub/{job_id}/corrections")
def longdub_corrections_save(job_id: str, body: LongDubEdits, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    try:
        with longdub_service._lock_for(job_id):
            longdub_edits.edit(job, body.edits)
        return customer_payload(longdub_edits.view(job))
    except (ValueError, TypeError, KeyError) as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=400)


class LongDubCorrectionSelection(BaseModel):
    selected: List[str] = []
    token: str = ""


class LongDubCorrectionAction(BaseModel):
    segment_id: str = ""
    position: int = -1


@app.post("/api/longdub/{job_id}/corrections/line/{operation}")
def longdub_correction_line(job_id: str, operation: str, body: LongDubCorrectionAction, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if operation not in ("insert", "split", "delete", "retranslate", "tashkeel"):
        return JSONResponse({"error": "Unknown line action."}, status_code=400)
    if _rate_limited(request, "correction_line", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    try:
        new_id = longdub_edits.line_operation(job, operation, body.segment_id, body.position)
        result = customer_payload(longdub_edits.view(job))
        complete = new_id == longdub_service.TASHKEEL_COMPLETE          # 1.119.4: nothing to add -- the page says so
        result["new_id"] = None if complete else new_id
        if complete:
            result["tashkeel_complete"] = True
        return result
    except (ValueError, TypeError, KeyError) as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)


@app.post("/api/longdub/{job_id}/corrections/player")
async def longdub_correction_player(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    source = longdub_edits.player_source(job)
    if source is None:
        return JSONResponse({"error": "Choose the original file in the player, or attach it for audio style checks."}, status_code=409)
    path = longdub_service.preview_path(source)
    if not path.exists():
        # Preparing a read-only preview needs no change to the completed parent's state.
        preview_job = dict(source, status="editing")
        path, error = await asyncio.to_thread(longdub_service.ensure_preview, preview_job)
        if error:
            return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    return {"url": f"/api/longdub/{source['id']}/media", "kind": "video" if source.get("has_video") else "audio"}


@app.post("/api/longdub/{job_id}/corrections/emotion")
async def longdub_correction_emotion(job_id: str, body: LongDubCorrectionAction, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if _rate_limited(request, "emotion_review", 20, 60):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    row = next((r for r in longdub_edits.rows(job) if r["segment_id"] == body.segment_id), None)
    source = longdub_edits.listening_source(job)
    audio = longdub_service._wd(source) / "vocals_mono.wav" if source else None
    if audio is None or not audio.exists():
        # 1.113.1: no separated voices (the attached original is still being prepared, or its copy was removed after a day
        # without use): listen to the original sound of the player instead -- the voices with the music, still enough to hear the style.
        heard = longdub_edits.player_source(job)
        audio = longdub_service.preview_path(heard) if heard else None
    if not row:
        return JSONResponse({"error": "This line is not part of the selected project."}, status_code=409)
    if audio is None or not audio.exists():
        # the page then cuts the line from the original file opened in its player (it stays on the customer's computer) and sends
        # only that clip to /corrections/emotion_clip
        return JSONResponse({"error": "The original audio is not on the server. Open this project with its original file (Choose original file), then check the style.",
                             "code": "no_original_audio"}, status_code=409)
    if row["end"] - row["start"] > 30:
        return JSONResponse({"error": "Split this line before checking its style."}, status_code=400)
    return _emotion_audio_review(job_id, audio, row["start"], row["end"], row.get("emotion"))


@app.post("/api/longdub/{job_id}/corrections/emotion_clip")
async def longdub_correction_emotion_clip(job_id: str, request: Request, segment_id: str = Form(""), clip: UploadFile = File(...)):
    """1.113.1: "Check from audio" with only the original file opened in the page's player (never uploaded): the page records
    this one line (at most 30 s) from it and sends only that clip here."""
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if _rate_limited(request, "emotion_review", 20, 60):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    row = next((r for r in longdub_edits.rows(job) if r["segment_id"] == segment_id), None)
    if not row:
        return JSONResponse({"error": "This line is not part of the selected project."}, status_code=409)
    if row["end"] - row["start"] > 30:
        return JSONResponse({"error": "Split this line before checking its style."}, status_code=400)
    data = await clip.read(3_000_001)
    if not 500 <= len(data) <= 3_000_000:
        return JSONResponse({"error": "The line could not be recorded from your file. Please try again."}, status_code=400)
    import uuid
    name = uuid.uuid4().hex
    raw, sample = OUTPUT_DIR / ("style_clip_" + name + ".bin"), OUTPUT_DIR / ("style_clip_" + name + ".mp3")
    try:
        raw.write_bytes(data)
        await asyncio.to_thread(ffmpeg_utils.run_ffmpeg, ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-t", "31", "-vn",
                                                          "-ar", "16000", "-ac", "1", str(sample)])
        return await asyncio.to_thread(emotion_review.inspect, job_id, sample, row.get("emotion"), GEMINI_API_KEY)
    except Exception as ex:
        print(f"[longdub] style check from a recorded clip failed: {type(ex).__name__}: {ex}")
        return JSONResponse({"error": "The line could not be checked. Please try again."}, status_code=503)
    finally:
        raw.unlink(missing_ok=True)
        sample.unlink(missing_ok=True)


@app.post("/api/longdub/{job_id}/corrections/shorter")
async def longdub_correction_shorter(job_id: str, body: LongDubCorrectionAction, request: Request):
    """1.114.0: a shorter Arabic wording of one line with the same meaning, for the "Shorter Arabic" button of a line whose end
    was cut. Nothing is changed here: the page shows the wording and the customer decides. Free (a few tenths of a cent)."""
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if _rate_limited(request, "line_shorter", 20, 60):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    if job.get("status") != "done" or longdub_edits.active(job):
        return JSONResponse({"error": "Wait for this project to finish before editing."}, status_code=409)
    try:
        text = await asyncio.to_thread(longdub_edits.suggest_shorter, job, body.segment_id)
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
    except Exception as ex:
        print(f"[longdub] shorter wording failed: {type(ex).__name__}: {ex}")
        return JSONResponse({"error": "The AI service did not answer. Please try again."}, status_code=503)
    return {"ok": True, "segment_id": body.segment_id, "text": text}


@app.post("/api/longdub/{job_id}/corrections/quote")
def longdub_corrections_quote(job_id: str, body: LongDubCorrectionSelection, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    try:
        return customer_payload(longdub_edits.quote(job, body.selected))
    except (ValueError, TypeError) as ex:
        answer = {"error": customer_message(str(ex))}
        if str(ex).startswith(longdub_edits.NEEDS_ORIGINAL): answer["code"] = "needs_original"      # the page sends the opened file (1.116.0)
        return JSONResponse(answer, status_code=409)


@app.post("/api/longdub/{job_id}/corrections/dub")
def longdub_corrections_dub(job_id: str, body: LongDubCorrectionSelection, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    with longdub_service.account_lock(uid):
        blocked = _storage_block(uid, longdub_edits.output_budget(job))
        if blocked is not None: return blocked
        try:
            child = longdub_edits.start(job, body.selected, body.token)
            return customer_payload(longdub_service.public_view(child))
        except (ValueError, TypeError) as ex:
            return JSONResponse({"error": customer_message(str(ex))}, status_code=409)


@app.post("/api/longdub/{job_id}/corrections/finish")
def longdub_corrections_finish(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    try:
        longdub_edits.finish(job)
        return {"ok": True}
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)


@app.post("/api/longdub/{job_id}/corrections/restore")
def longdub_corrections_restore(job_id: str, body: LongDubReattach, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if job.get("status") != "done" or longdub_edits.active(job):
        return JSONResponse({"error": "Wait until the project finishes."}, status_code=409)
    ok, message = disk_guard.check(int(body.size or 0), disk_guard.WORK_LONG_GB, _is_final_output)
    if not ok: return JSONResponse({"error": customer_message(disk_guard.REFUSAL_MESSAGE)}, status_code=503)
    ok, child = longdub_service.redo_project(job, uid, for_edits=True)
    if not ok: return JSONResponse({"error": customer_message(child[0])}, status_code=child[1])
    child["restore_for_edits"] = job_id
    ok, error = longdub_service.restore_init(child, uid, body.filename, body.size)
    if not ok: return JSONResponse({"error": customer_message(error[0])}, status_code=error[1])
    job["edit_restore_id"] = child["id"]
    longdub_service._save(job); longdub_service._save(child)
    return customer_payload(longdub_service.public_view(child))




def _short_speech_spans(job_id, bg):
    rows = (jobs_progress.get(job_id) or {}).get("segments") or []
    return dub_background.speech_spans(bg.parent / "speech_spans.json", rows)


def _short_merge_price(req):
    merge = max(1, int(_get_pricing_config().get("mergeCredits", 1)))
    fee = max(0, int(_get_pricing_config().get("musicFillCredits", 10)))
    video = find_job_video(req.job_id)
    dub = OUTPUT_DIR / f"{req.job_id}_final_dubbed.mp3"
    if video is None or not dub.exists():
        raise ValueError("Upload the original video and generate its dubbed voices first.")
    bg = job_background_audio(req.job_id)
    repairs = 0
    music_kept, music_note = True, ""
    import speech_removal
    removal_file = bg.parent / speech_removal.FILE_NAME if bg is not None else None
    removals = speech_removal.read(removal_file) if removal_file is not None else []
    if removal_file is not None and removal_file.exists():
        merge = 0  # exporting an explicit local cleanup adds no local-work fee
    if bg is not None and req.keep_music:
        spans = _short_speech_spans(req.job_id, bg)
        muted = OUTPUT_DIR / f"{req.job_id}_price_muted.wav"
        clean = dub_background.mute(bg, bg.parent / "vocals.wav", muted, spans)
        try:
            repairs = dub_background.count_repairs(clean, spans, OUTPUT_DIR / f"{req.job_id}_price.pcm", original=bg, recording=video, vocals=bg.parent / "vocals.wav") if clean == muted else 0
            if repairs and not FAL_API_KEY:
                raise ValueError("Music inpainting is temporarily unavailable.")
        except ValueError as ex:
            # The music under the speech cannot be rebuilt reliably (almost no clean background is left, or the
            # silent stretches are too long). The merge is still possible: the background stays silent while the
            # original speakers talk and is unchanged elsewhere. The quote tells the user, who must accept it.
            repairs, music_kept, music_note = 0, False, customer_message(str(ex))
            print(f"[merge-quote] {req.job_id}: music not preserved: {music_note}")
    return {"merge": merge, "music_each": fee, "music_repairs": repairs, "music_max": repairs * fee,
            "music_charged": 0, "max_total": merge + repairs * fee, "music_kept": music_kept, "music_note": music_note,
            "speech_removal_revision": speech_removal.revision(removals), "speech_removal_required": bool(removals)}


@app.post("/api/merge_video/quote")
def merge_video_quote(req: MergeRequest, request: Request):
    guard = _job_guard(request, req.job_id, allow_empty=False)
    if guard: return guard
    uid, error = _paid_uid(request)
    if error is not None: return error
    if not begin_operation(req.job_id):
        return JSONResponse({"error": "Wait for the current operation to finish."}, status_code=409)
    try:
        return _short_merge_price(req)
    except Exception as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
    finally:
        finish_operation(req.job_id)


@app.post("/api/merge_video")
@resource_meter.metered("shortdub_merge", lambda req, *a, **k: getattr(req, "job_id", ""))
def merge_video(req: MergeRequest, request: Request):
    guard = _job_guard(request, req.job_id, allow_empty=False)
    if guard: return guard
    uid, error = _paid_uid(request)
    if error is not None: return error
    if not begin_operation(req.job_id):
        return JSONResponse({"error": "Wait for the current operation to finish."}, status_code=409)
    price = None
    try:
        price = _short_merge_price(req)
        token = getattr(req, "speech_removal_revision", "")
        if (token or price.get("speech_removal_required")) and token != price.get("speech_removal_revision"):
            return JSONResponse({"error": "Saved speech sections changed. Check the export price again."}, status_code=409)
        if req.accepted_credits != price["max_total"]:
            return JSONResponse({"error": "The price changed. Check the new price and confirm again."}, status_code=409)
        _merge_say(req.job_id, 1, "Starting...")
        _result = _merge_video_run(req, request, price)
        _merge_say(req.job_id, 100, "Done", status="done" if isinstance(_result, dict) and _result.get("status") == "success" else "error")
        return _result
    except Exception as ex:
        _merge_say(req.job_id, 100, "Failed", status="error")
        charged = price.get("music_charged", 0) + price.get("merge_charged", 0) if price else 0
        if charged:
            _ld_refund(uid, charged, req.job_id)
        return JSONResponse({"error": customer_message(str(ex))}, status_code=503)
    finally:
        finish_operation(req.job_id)


@app.get("/dub_long_edit.js")
def longdub_edit_script():
    return FileResponse(BASE_DIR / "dub_long_edit.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)



class EmotionReviewRequest(_JobIdModel):
    job_id: str = ""
    segment_id: str = ""
    start: float = 0
    end: float = 0
    emotion: str = "neutral"


@app.post("/api/emotion/review")
def short_emotion_review(body: EmotionReviewRequest, request: Request):
    guard = _job_guard(request, body.job_id, allow_empty=False)
    if guard: return guard
    if _rate_limited(request, "emotion_review", 20, 60):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    source = UPLOAD_DIR / f"{body.job_id}_audio.wav"
    if not source.exists(): return JSONResponse({"error": "Attach the original audio first."}, status_code=409)
    duration = ffmpeg_utils.get_media_duration(source)
    if not math.isfinite(body.start + body.end) or body.start < 0 or body.end <= body.start or body.end > duration or body.end-body.start > 30:
        return JSONResponse({"error": "Choose a line of at most 30 seconds inside the original audio."}, status_code=400)
    return _emotion_audio_review(body.job_id, source, body.start, body.end, body.emotion)


class ActingNoteRequest(_JobIdModel):
    job_id: str = ""
    text: str = ""
    english: str = ""
    arabic: str = ""


def _acting_error(message):
    code = "acting_unclear" if message == acting_direction.UNCLEAR else "acting_unavailable"
    return JSONResponse({"error": message, "code": code}, status_code=400 if code == "acting_unclear" else 503)


@app.post("/api/acting_note")
def short_acting_note(body: ActingNoteRequest, request: Request):
    """Short dub, "How it is said" (1.110.0): what the customer wrote for one line -> the short English note the voice gets.
    The page keeps it on the line and sends it with the line (Segment.acting). The small AI cost is part of the dub's AI cost."""
    guard = _job_guard(request, body.job_id, allow_empty=False)
    if guard: return guard
    if _rate_limited(request, "acting_note", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    note, error = acting_direction.from_user(body.job_id, body.text, GEMINI_API_KEY, body.english, body.arabic)
    if error:
        return _acting_error(error)
    return {"ok": True, "acting": note, "acting_text": " ".join(body.text.split())[:acting_direction.MAX_INPUT] if note else ""}


class LongDubActing(BaseModel):
    segment_id: str = ""
    text: str = ""
    correction: bool = False


@app.post("/api/longdub/{job_id}/acting")
async def longdub_acting(job_id: str, body: LongDubActing, request: Request):
    """Long dub and its correction page, "How it is said" (1.110.0): saves the customer's direction for one line (an empty text
    removes it, so the AI's own note is used again). Returns what the field shows now."""
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if _rate_limited(request, "acting_note", LIGHT_RATE_MAX, LIGHT_RATE_WINDOW_SEC):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    def current(job):
        if body.correction:
            if job.get("status") != "done" or longdub_edits.active(job):
                raise ValueError("Wait for this project to finish before editing.")
            return longdub_edits.rows(job)
        if job.get("status") != "editing":
            raise ValueError("This job is not open for editing.")
        return longdub_service.read_segments(job)
    try:
        row = next((r for r in current(job) if r.get("segment_id") == body.segment_id), None)
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
    if row is None:
        return JSONResponse({"error": "This line is not part of the selected project."}, status_code=404)
    note, error = await asyncio.to_thread(acting_direction.from_user, job_id, body.text, GEMINI_API_KEY,
                                          row.get("text") or "", row.get("arabic_text") or "")
    if error:
        return _acting_error(error)
    with longdub_service._lock_for(job_id):
        job = longdub_service.load_job(job_id) or job       # fresh: other lines may have been saved while the note was made
        try:
            rows = current(job)
        except ValueError as ex:
            return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
        row = next((r for r in rows if r.get("segment_id") == body.segment_id), None)
        if row is None:
            return JSONResponse({"error": "This line is not part of the selected project."}, status_code=404)
        shown = acting_direction.apply(row, body.text, note)
        if body.correction:
            longdub_edits._save_rows(job, rows)
        else:
            longdub_service._write_segments(job, rows)
    return {"ok": True, "segment_id": body.segment_id, **shown}


def _emotion_audio_review(job_id, source, start, end, emotion):
    # A random local filename prevents two listeners replacing one another's sample.
    import uuid
    sample = OUTPUT_DIR / ("style_check_" + uuid.uuid4().hex + ".mp3")
    try:
        ffmpeg_utils.cut_audio_segment(str(source), start, end-start, sample)
        return emotion_review.inspect(job_id, sample, emotion, GEMINI_API_KEY)
    except Exception as ex:
        return JSONResponse({"error": str(ex)}, status_code=503)
    finally:
        sample.unlink(missing_ok=True)


@app.post("/api/longdub/{job_id}/emotion/review")
async def long_emotion_review(job_id: str, request: Request):
    uid, job, err = _ld_job(request, job_id)
    if err: return err
    if _rate_limited(request, "emotion_review", 20, 60):
        return JSONResponse({"error": customer_message(_RATE_LIMIT_MSG)}, status_code=429)
    body = await request.json()
    row = next((r for r in longdub_service.read_segments(job) if r["segment_id"] == body.get("segment_id")), None)
    source = longdub_service._wd(job) / "vocals_mono.wav"
    if job.get("status") != "editing" or not row or not source.exists():
        return JSONResponse({"error": "Attach the original file and open a valid line first."}, status_code=409)
    if row["end"] - row["start"] > 30:
        return JSONResponse({"error": "Split this line before checking its style."}, status_code=400)
    return _emotion_audio_review(job_id, source, row["start"], row["end"], row.get("emotion"))


# ===== Public API (v1): keys, limits, settings, balance, and paid long-dub endpoints =================
# All of the logic lives in api_v1.py / api_settings.py (tested with fakes); this block only connects them to
# the database, the balance, the plan gate and the browser login the website already uses. The API stays OFF
# until the owner switches it on in Admin > API. The dubbing endpoints (api_dub.py) reach the website's own long-dub
# route code through _ApiLongDub below, so every plan, balance, storage and payment rule is the website's.
import api_settings
import api_v1
import api_errors
import api_core
import api_jobs
import urllib.error
from starlette.concurrency import run_in_threadpool


def _api_rest(method, path, body=None, prefer=None):
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise RuntimeError("database unavailable")
    hdrs = {"apikey": SUPABASE_SERVICE_KEY, **sb_auth(SUPABASE_SERVICE_KEY)}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if prefer:
        hdrs["Prefer"] = prefer
    req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/{path}", data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


_api_settings_cache = {"at": 0.0, "value": None}


def _get_api_settings(force=False):
    """Current API settings (cached 20 s). If the database cannot be read the last known settings stay in
    force; with none known the defaults apply, and the default is OFF."""
    now = time.time()
    if not force and _api_settings_cache["value"] is not None and now - _api_settings_cache["at"] < 20:
        return _api_settings_cache["value"]
    try:
        rows = _api_rest("GET", "api_settings?id=eq.1&select=settings&limit=1")
        value = api_settings.normalize(rows[0].get("settings") if rows else {})
    except Exception:
        value = _api_settings_cache["value"] or api_settings.normalize({})
    _api_settings_cache["value"] = value
    _api_settings_cache["at"] = now
    return value


_api_eligible_cache = {}


def _api_eligible(uid):
    """May this account use the API? The same Studio-plan gate the website applies to long dubbing
    (cached 60 s so a busy key does not query the plan on every request)."""
    hit = _api_eligible_cache.get(uid)
    now = time.time()
    if hit and hit[1] > now:
        return hit[0]
    ok = bool(_ld_allowed(uid)[0])
    if len(_api_eligible_cache) > 5000:
        _api_eligible_cache.clear()
    _api_eligible_cache[uid] = (ok, now + 60)
    return ok


def _api_insert(table, row):
    try:
        out = _api_rest("POST", table, row, prefer="return=representation")
    except urllib.error.HTTPError as ex:
        if ex.code == 409:            # PostgREST answers 409 when a unique key already exists
            raise api_core.Conflict()
        raise
    return out[0] if isinstance(out, list) and out else (out or {})


def _api_balance(uid):
    """The two credit buckets exactly as get_credits() adds them up, kept apart for the API's Balance object."""
    import urllib.parse as _up
    try:
        rows = _api_rest("GET", f"profiles?id=eq.{_up.quote(str(uid), safe='')}&select=credits,subscription_credits")
        row = rows[0]
        perm, sub = int(row.get("credits") or 0), int(row.get("subscription_credits") or 0)
    except Exception:
        return None
    return {"credits": perm + sub, "subscription_credits": sub, "permanent_credits": perm}


def _ld_out(resp):
    """(status, dict) of what a website route returned (a plain dict, or a JSONResponse)."""
    if hasattr(resp, "body") and hasattr(resp, "status_code"):
        try:
            data = json.loads(resp.body)
        except Exception:
            data = {}
        return resp.status_code, (data if isinstance(data, dict) else {})
    return 200, (resp if isinstance(resp, dict) else {})


class _ApiLongDub:
    """How the public API reaches the website's long-dub code. Every paid or state-changing call goes through the
    website's own route functions with the same Request (whose account is the API key's account), so the plan gate, the
    billing pause, storage and disk checks, the one-payment-per-step record and the refunds are exactly the website's."""

    def load(self, job_id):
        return longdub_service.load_job(job_id)

    def jobs_for(self, uid):
        return longdub_service.list_jobs_for_uid(uid)

    def pricing(self, job):
        return longdub_service._job_pricing(job)

    def result_files(self, job):
        out = {}
        p = longdub_service.result_file(job)
        if p is not None:
            out["mixed"] = (p.stat().st_size, p.suffix)
        for kind, which in (("dialogue", "voices"), ("background", "effects")):
            t = longdub_service.track_file(job, which)
            if t is not None:
                out[kind] = (t.stat().st_size, t.suffix)
        return out

    def file_response(self, job, kind):
        which = api_jobs.RESULT_KINDS.get(kind)
        p = longdub_service.result_file(job) if kind == "mixed" else longdub_service.track_file(job, which)
        if p is None:
            return None
        base = Path(job.get("filename") or "video").stem[:80] or "video"
        label = {"mixed": "dubbed", "dialogue": "dubbed_voices", "background": "music_and_effects"}[kind]
        return FileResponse(p, media_type=api_jobs.media_type(p.suffix), filename=f"{base}_{label}{p.suffix}")

    def tag(self, job_id, patch):
        job = longdub_service.load_job(job_id)
        if job is None:
            raise KeyError(job_id)
        with longdub_service._lock_for(job_id):
            api = job.get("api") if isinstance(job.get("api"), dict) else {}
            api.update(patch)
            job["api"] = api
            longdub_service._save(job)

    async def create(self, request, params):
        body = LongDubInit(filename=params["filename"], size=params["size"], speakers=params["speakers"],
                           name=params["name"], description=params["description"], source_language=params.get("source_language", "en"))
        return _ld_out(await run_in_threadpool(longdub_init, body, request))

    async def create_link(self, request, params):
        """POST /v1/jobs/from-link (1.106.0): the same as the website's "From a link" box."""
        body = LongDubLink(filename="link", size=1, speakers=params["speakers"], name=params["name"],
                           description=params["description"], source_language=params.get("source_language", "en"), url=params["url"])
        return _ld_out(await run_in_threadpool(longdub_init_link, body, request))

    async def link_retry(self, request, job_id):
        return _ld_out(await run_in_threadpool(longdub_link_retry, job_id, request))

    async def switch_source(self, request, job_id, source_language):
        return _ld_out(await run_in_threadpool(long_switch_language, job_id, {"source_language": source_language}, request))

    async def chunk(self, request, job_id, index):
        return _ld_out(await longdub_chunk(job_id, index, request))

    async def finish(self, request, job_id):
        return _ld_out(await run_in_threadpool(longdub_finish, job_id, request))

    async def accept(self, request, job_id):
        # the caller has approved a quote under the API terms; the website's own consent step is satisfied by that approval
        return _ld_out(await run_in_threadpool(longdub_accept, job_id, LongDubAccept(agree=True), request))

    async def preview(self, request, job_id):
        return _ld_out(await run_in_threadpool(longdub_preview, job_id, request))

    async def confirm(self, request, job_id, expected_due, tracks, keep_music, music_budget, delivery_mode=""):
        body = LongDubConfirm(expected_due=int(expected_due), room="", tracks=bool(tracks), keep_music=bool(keep_music),
                              music_budget=int(music_budget), delivery_mode=str(delivery_mode or ""))      # voice style (1.106.0)
        return _ld_out(await run_in_threadpool(longdub_confirm, job_id, body, request))

    async def delete(self, request, job_id):
        return _ld_out(await run_in_threadpool(longdub_delete, job_id, request))


_api_deps = api_v1.Deps(
    select=lambda table, query: _api_rest("GET", f"{table}?{query}") or [],
    insert=_api_insert,
    update=lambda table, query, patch: _api_rest("PATCH", f"{table}?{query}", patch, prefer="return=minimal"),
    settings=_get_api_settings,
    balance=_api_balance,
    eligible=_api_eligible,
    owner_uid=_current_uid,
    pepper=api_v1.pepper_from_env,
    delete=lambda table, query: _api_rest("DELETE", f"{table}?{query}", prefer="return=minimal"),
    ld=_ApiLongDub(),
)
_api_router, _api_owner_router, _api_limiter = api_v1.build(_api_deps)
app.include_router(_api_router)
app.include_router(_api_owner_router)
app.add_exception_handler(api_v1.ApiError, api_v1.handle_api_error)
assistant_service.api_enabled = lambda: bool(_get_api_settings().get("enabled"))      # the AI helper mentions the API only while it is open


@app.get("/api/admin/api_settings")
def admin_get_api_settings(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"settings": _get_api_settings(force=True), "pepper_set": api_v1.pepper_from_env() is not None,
            "limits": {name: {"min": lo, "max": hi, "default": d, "label": label}
                       for name, (d, lo, hi, label) in api_settings.NUMBERS.items()}}


@app.post("/api/admin/api_settings")
async def admin_save_api_settings(request: Request):
    if not _admin_check(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = None
    clean, err = api_settings.validate(body)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    if clean["enabled"] and api_v1.pepper_from_env() is None:
        return JSONResponse({"ok": False, "error": "The API cannot be switched on yet: the server secret API_KEY_PEPPER (at least 32 characters) is not set in Railway."}, status_code=400)
    try:
        _api_rest("POST", "api_settings?on_conflict=id", {"id": 1, "settings": clean, "updated_at": datetime.now(timezone.utc).isoformat()},
                  prefer="resolution=merge-duplicates,return=minimal")
    except Exception as ex:
        print(f"[api_settings] save failed: {type(ex).__name__}")
        return JSONResponse({"ok": False, "error": "The settings could not be saved. Run api_phase1.sql in Supabase once, then try again."}, status_code=503)
    _api_settings_cache["value"] = clean
    _api_settings_cache["at"] = time.time()
    return {"ok": True, "settings": clean}

# Voice storage controls are independent of prices and use the persistent data volume.
import voice_admin
from contextlib import contextmanager, ExitStack

_voice_admin_state_lock = threading.Lock()
_voice_admin_state = {'running': False, 'requests': 0, 'token': '', 'error': ''}


@app.middleware("http")
async def keep_awake_touch(request, call_next):
    """Every request from outside counts as the site being used (see keep_awake.py)."""
    keep_awake.touch()
    return await call_next(request)


@app.middleware("http")
async def voice_cleanup_gate(request, call_next):
    tracked = request.method not in ('GET', 'HEAD', 'OPTIONS') and request.url.path.startswith('/api/') and not request.url.path.startswith('/api/admin/voice_management')
    if tracked:
        with _voice_admin_state_lock:
            if _voice_admin_state['running']:
                return JSONResponse({'error': 'Voice cleanup is running. Please try again when it finishes.'}, status_code=503)
            _voice_admin_state['requests'] += 1
    try:
        return await call_next(request)
    finally:
        if tracked:
            with _voice_admin_state_lock:
                _voice_admin_state['requests'] -= 1


def _voice_admin_projects():
    if not longdub_service.LONG_DIR.is_dir():
        raise ValueError('The project inventory could not be verified.')
    projects = []
    for directory in longdub_service.LONG_DIR.iterdir():
        if not directory.is_dir():
            continue
        if directory.is_symlink() or not longdub_service._valid_id(directory.name):
            raise ValueError('A project folder could not be verified. Cleanup is blocked.')
        job = longdub_service.load_job(directory.name)
        if not isinstance(job, dict) or job.get('id') != directory.name:
            raise ValueError('A project record could not be read. Cleanup is blocked.')
        projects.append(job)
    return projects


@contextmanager
def _voice_admin_context():
    projects = _voice_admin_projects()
    with ExitStack() as held:
        for job in sorted(projects, key=lambda j: j['id']):
            held.enter_context(longdub_service._lock_for(job['id']))
        if {j['id'] for j in _voice_admin_projects()} != {j['id'] for j in projects}:
            raise ValueError('The project inventory changed. Please refresh it.')
        yield


def _voice_admin_saved():
    rows = []
    for offset in range(0, 100000, 1000):
        page = _api_rest('GET', 'user_voices?select=id,uid,elevenlabs_voice_id&order=id&limit=1000&offset=' + str(offset))
        if not isinstance(page, list) or any(not isinstance(r, dict) or not r.get('id') for r in page):
            raise ValueError('The saved voice inventory could not be verified.')
        rows.extend(page)
        if len(page) < 1000:
            return rows
    raise ValueError('The complete saved voice inventory could not be verified.')


def _voice_admin_delete_saved(vid):
    # Use the freshly verified row IDs, never an untrusted query fragment.
    for row in _voice_admin_saved():
        if row.get('elevenlabs_voice_id') == vid:
            _api_rest('DELETE', 'user_voices?id=eq.' + urllib.parse.quote(str(row['id']), safe=''), prefer='return=minimal')


def _voice_admin_busy():
    return bool(longdub_service._RUNNING or _voice_admin_state['requests'] or
                any(p.get('status') == 'processing' for p in list(jobs_progress.values()) if isinstance(p, dict)) or
                any(j.get('status') in voice_admin.BUSY for j in _voice_admin_projects()))


def _voice_admin_manager():
    return voice_admin.Manager(DATA_DIR, lambda: voice_admin.list_custom(inworld_service, INWORLD_API_KEY),
        _voice_admin_projects, _voice_admin_saved, longdub_service._save, _voice_admin_delete_saved,
        lambda vid: voice_admin.delete_custom(inworld_service, INWORLD_API_KEY, vid),
        busy=_voice_admin_busy, context=_voice_admin_context)


@app.get('/api/admin/voice_management')
def admin_voice_management(request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        return JSONResponse({'settings': voice_admin.read_settings(DATA_DIR)}, headers={'Cache-Control': 'no-store'})
    except ValueError as ex:
        return JSONResponse({'error': str(ex)}, status_code=503)


@app.post('/api/admin/voice_management/settings')
async def admin_voice_settings(request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        return {'ok': True, 'settings': voice_admin.save_settings(DATA_DIR, await request.json())}
    except (ValueError, OSError):
        return JSONResponse({'error': 'Choose 1 to 30 whole days. If saving still fails, check the server data volume.'}, status_code=400)


@app.get('/api/admin/voice_management/inventory')
def admin_voice_inventory(request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        with _voice_admin_context():
            result = _voice_admin_manager().inventory()
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception:
        try:
            voices = voice_admin.list_custom(inworld_service, INWORLD_API_KEY)
            rows = [{**v, 'category': 'unverified', 'projects': [], 'saved_rows': 0, 'selectable': False} for v in voices]
            return JSONResponse({'voices': rows, 'total': len(rows), 'counts': {'unverified': len(rows)},
                'cleanup_busy': True, 'pending_cleanup': [],
                'warning': 'Stored voices were counted, but their project or saved-library references could not be verified. Cleanup is blocked.'},
                headers={'Cache-Control': 'no-store'})
        except Exception:
            return JSONResponse({'error': 'The complete voice, project and saved-library inventory could not be verified. Nothing was deleted.'}, status_code=503)


@app.post('/api/admin/voice_management/preview')
async def admin_voice_preview(request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        body = await request.json()
        return _voice_admin_manager().preview(body.get('ids'))
    except ValueError as ex:
        return JSONResponse({'error': str(ex)}, status_code=409)
    except Exception:
        return JSONResponse({'error': 'Cleanup could not be previewed. Verify the inventories and try again.'}, status_code=503)


@app.post('/api/admin/voice_management/cleanup')
async def admin_voice_cleanup(request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        body = await request.json()
        token = body.get('token')
        manager = _voice_admin_manager()
        manager.status(token)  # verify durable confirmation exists before starting
        with _voice_admin_state_lock:
            if _voice_admin_state['running'] or _voice_admin_busy():
                return JSONResponse({'error': 'Wait for running jobs or cleanup to finish.'}, status_code=409)
            _voice_admin_state.update(running=True, token=token, error='')
        def worker():
            try:
                manager.execute(token)
            except Exception as ex:
                with _voice_admin_state_lock:
                    _voice_admin_state['error'] = str(ex) if isinstance(ex, ValueError) else 'Cleanup stopped. Refresh the inventory and retry the pending cleanup.'
            finally:
                with _voice_admin_state_lock:
                    _voice_admin_state['running'] = False
        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            with _voice_admin_state_lock:
                _voice_admin_state['running'] = False
            raise
        return {'ok': True, 'token': token}
    except Exception:
        return JSONResponse({'error': 'Cleanup confirmation could not be read. Preview it again.'}, status_code=400)


@app.get('/api/admin/voice_management/cleanup/{token}')
def admin_voice_cleanup_status(token: str, request: Request):
    if not _admin_check(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    try:
        result = _voice_admin_manager().status(token)
        with _voice_admin_state_lock:
            if _voice_admin_state['token'] == token:
                result['running'] = _voice_admin_state['running']
                result['error'] = _voice_admin_state['error']
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception:
        return JSONResponse({'error': 'Cleanup status could not be read.'}, status_code=404)



# Explicit original-speech cleanup is free metadata work, separate from line timing.
class SpeechRemovalEdits(BaseModel):
    ranges: list = []
    revision: str = ""


@app.get("/speech_removal.js")
def speech_removal_script():
    return FileResponse(BASE_DIR / "speech_removal.js", media_type="application/javascript", headers=_NO_CACHE_HEADERS)


@app.get("/speech_removal.css")
def speech_removal_styles():
    return FileResponse(BASE_DIR / "speech_removal.css", media_type="text/css", headers=_NO_CACHE_HEADERS)


def _short_removal_location(job_id, request):
    guard = _job_guard(request, job_id, allow_empty=False)
    if guard: return None, 0, guard
    uid = _current_uid(request)
    owner = _job_owner.get(job_id) or _uid_for_job(job_id)
    if not uid or not owner or str(owner) != str(uid):
        return None, 0, JSONResponse({"error": "not found"}, status_code=404)
    bg = job_background_audio(job_id)
    if bg is None:
        return None, 0, JSONResponse({"error": "Attach the original file before editing speech removal."}, status_code=409)
    source = resolve_job_audio(job_id) or find_job_video(job_id)
    duration = ffmpeg_utils.get_media_duration(source) if source is not None else 0
    return bg.parent / "speech_removals.json", duration, None


@app.get("/api/speech-removals/{job_id}")
def short_speech_removals(job_id: str, request: Request):
    import speech_removal
    path, duration, error = _short_removal_location(job_id, request)
    if error: return error
    try:
        ranges = speech_removal.read(path)
        return {"ranges": ranges, "revision": speech_removal.revision(ranges), "duration": duration}
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)


@app.put("/api/speech-removals/{job_id}")
def short_save_speech_removals(job_id: str, body: SpeechRemovalEdits, request: Request):
    import speech_removal
    path, duration, error = _short_removal_location(job_id, request)
    if error: return error
    if not begin_operation(job_id):
        return JSONResponse({"error": "Wait for the current operation to finish."}, status_code=409)
    try:
        return speech_removal.write(path, body.ranges, duration, body.revision)
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
    finally:
        finish_operation(job_id)


@app.get("/api/longdub/{job_id}/speech-removals")
def long_speech_removals(job_id: str, request: Request):
    import speech_removal
    uid, job, error = _ld_job(request, job_id)
    if error: return error
    try:
        ranges = speech_removal.read(longdub_service._wd(job) / speech_removal.FILE_NAME)
        return {"ranges": ranges, "revision": speech_removal.revision(ranges), "duration": longdub_service._total_secs(job)}
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)


@app.put("/api/longdub/{job_id}/speech-removals")
def long_save_speech_removals(job_id: str, body: SpeechRemovalEdits, request: Request):
    import speech_removal
    uid, job, error = _ld_job(request, job_id)
    if error: return error
    try:
        with longdub_service._lock_for(job_id):
            job = longdub_service.load_job(job_id)
            if not job or str(job.get("uid")) != str(uid):
                return JSONResponse({"error": "not found"}, status_code=404)
            if job.get("status") not in ("editing", "done") or longdub_edits.active(job):
                return JSONResponse({"error": "Wait for this project to finish."}, status_code=409)
            result = speech_removal.write(longdub_service._wd(job) / speech_removal.FILE_NAME,
                                         body.ranges, longdub_service._total_secs(job), body.revision)
            longdub_service._ev(job, "speech_removal_saved", "ok", f"{len(result['ranges'])} explicit source sections; nothing charged")
            return result
    except ValueError as ex:
        return JSONResponse({"error": customer_message(str(ex))}, status_code=409)
