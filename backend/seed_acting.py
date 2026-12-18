"""Film-like acting: a line spoken again by Seed Audio 1.5 (on fal), acted like the original line (1.111.0).

Ali's listening test (1 Dec 2026, The Switch, 6 angry lines): Seed with two voice samples won on every line, with a big gap to the
Inworld acting -- sample 1 is Lisan's own Arabic voice for that speaker (so the voice stays ours), sample 2 is the ORIGINAL line
(so Seed hears how the actor said it). The earlier whole-clip test also showed Seed's weak points, so every take here is checked:
  - the AI listens to the take and compares it with the Arabic text; a missing, added or mispronounced word fails it, one more take
    is tried, and when that fails too the line keeps its Inworld take (the dub is never worse than without this);
  - a take Seed refuses (its content checker, mostly famous voices) keeps the Inworld take;
  - the Arabic is written in the standard Unicode order (NFC) before it is sent: with the shadda before the vowel Seed refuses the
    line ("The prompt must include the complete text to be spoken", measured 1 Dec 2026);
  - a sample must be 2-30 s long: short original lines are padded with silence.

Used by the long dub (every line, when the admin switch is on, see longdub_service), by the short dub (generate_worker and the
line button) and by the long-dub correction page (the line button). The admin switch and the price per line live in
DATA_DIR/seed_acting/settings.json (no database change). Nothing here raises; every function returns a plain result.
"""
import json
import os
import re
import threading
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import DATA_DIR

MODEL = "bytedance/seed-audio-1.5/text-to-audio"
USD_PER_MIN = 0.15                      # fal price of Seed Audio 1.5 text-to-audio, per minute of speech made (1 Dec 2026)
DEFAULT_PER_LINE = 2                    # credits per line for the customer (1 credit = 1 cent; our cost is about half a cent; 2 since 1.120.0, Ali)
DEFAULT_WORKERS = 4                     # takes made at the same time (each takes about 15-30 s)
CALL_TIMEOUT_SEC = 150
MIN_SAMPLE_SEC = 2.0
MAX_SAMPLE_SEC = 29.0
TRIES = 4                               # 1.121.0: 4 instead of 2 (Ali, 12 Dec 2026: a fallback to the copied voice is obvious)
_FOLDER = Path(DATA_DIR) / "seed_acting"
_FILE = _FOLDER / "settings.json"
_lock = threading.Lock()

# What Lisan's own voice reads for the voice sample (once per speaker and job): calm, ordinary Arabic, about 8-10 seconds.
SAMPLE_TEXT = ("مَرْحَبًا، هٰذَا صَوْتِي فِي حَدِيثٍ عَادِيٍّ. أَتَكَلَّمُ بِهُدُوءٍ وَوُضُوحٍ، ثُمَّ أَسْأَلُ: كَيْفَ حَالُكَ الْيَوْمَ؟ "
               "وَأُجِيبُ: بِخَيْرٍ، وَالْحَمْدُ لِلّٰهِ، شُكْرًا لَكَ.")


# ------------------------------------------------------------------ admin switch and price

def settings():
    """{"on": bool, "per_line": int, "workers": int}. Off until the admin switches it on."""
    try:
        d = json.loads(_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    try:
        per_line = max(0, min(20, int(d.get("per_line", DEFAULT_PER_LINE))))
    except (TypeError, ValueError):
        per_line = DEFAULT_PER_LINE
    try:
        workers = max(1, min(8, int(d.get("workers", DEFAULT_WORKERS))))
    except (TypeError, ValueError):
        workers = DEFAULT_WORKERS
    # "shout" (1.119.0): shouted lines of a long dub are acted like the original even while "on" is off. On unless switched off.
    return {"on": d.get("on") is True, "shout": d.get("shout") is not False, "per_line": per_line, "workers": workers}


def set_settings(on=None, per_line=None, shout=None):
    cur = settings()
    if on is not None:
        cur["on"] = bool(on)
    if shout is not None:
        cur["shout"] = bool(shout)
    if per_line is not None:
        try:
            cur["per_line"] = max(0, min(20, int(per_line)))
        except (TypeError, ValueError):
            pass
    try:
        with _lock:
            _FOLDER.mkdir(parents=True, exist_ok=True)
            tmp = _FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur), encoding="utf-8")
            os.replace(tmp, _FILE)
    except Exception as ex:
        print(f"[seed_acting] settings not saved: {ex}")
    return settings()


def ready(fal_key, gemini_key):
    """Can takes be made at all (both keys are needed: Seed makes the take, the AI checks the words)."""
    return bool((fal_key or "").strip()) and bool((gemini_key or "").strip())


def enabled(fal_key, gemini_key):
    """The admin switch is on and the keys are there: every line of a dub gets a take."""
    return settings()["on"] and ready(fal_key, gemini_key)


# 1.119.0: shouted lines. Ali, 12 Dec 2026: "shouting and yelling is not in the same level or volume or acting enthusiasm as the
# original". The standard voice only reads an instruction, so its shout is tame; the film-like take copies the real one. A line
# counts as shouted when its style says so (the listener's label or the customer's own choice) or when its acting note does
# ("shouting across the camp"). Loudness is NOT used: in a finished film mix a shout is hardly louder than a firm sentence
# (measured on a whole part of Ali's film: the loudest lines, +5 to +7 dB, were calm ones such as "Tonight, then.").
SHOUT_TAGS = ("shouting", "yelling", "screaming")
_SHOUT_WORDS = re.compile(r"\b(shout(s|ed|ing)?|yell(s|ed|ing)?|scream(s|ed|ing)?|roar(s|ed|ing)?|bellow(s|ed|ing)?|holler(s|ed|ing)?|"
                          r"cry(ing)? out|cries out|call(s|ed|ing)? out|battle cry|war cry|at the top of (his|her|their) (voice|lungs))\b", re.I)


def is_shout(row):
    """True when this line is shouted in the original, as far as its style and its acting note tell."""
    try:
        row = row or {}
        tags = {p.strip().lower() for p in str(row.get("emotion") or "").split(",")}
        if tags & set(SHOUT_TAGS):
            return True
        return bool(_SHOUT_WORDS.search(str(row.get("acting_user_note") or "")) or _SHOUT_WORDS.search(str(row.get("acting") or "")))
    except Exception:
        return False


# 1.119.1: the labels caught nothing on Ali's film (12 Dec 2026), so the VOICE decides. Measured on that whole part (130 lines):
# its speakers talk at 80 to 130 Hz, and every shouted line sits far above its speaker: the town crier at 310 to 440 Hz,
# "Bilal!" at 340, "Speak!" at 340 to 370, "By al-Lat and al-Uzza!" at 160 against that man's usual 94. Loudness says nothing
# (those lines were not louder). A line is shouted when its pitch is SHOUT_PITCH_RATIO times its speaker's usual pitch -- the
# median of his own lines, but never more than a normal speaking pitch for his gender, so a speaker who only ever shouts (the
# crier) is still recognised.
SHOUT_PITCH_RATIO = 1.6
SHOUT_PITCH_CAP = {"male": 130.0, "female": 220.0}
SHOUT_PITCH_CAP_UNKNOWN = 160.0


def shout_by_pitch(rows, pitch, genders=None):
    """Ids of the lines whose voice is raised to a shout. pitch = {segment_id: median Hz of the line} (lines without a steady
    pitch are simply not in it), genders = {speaker_id: "male" / "female"}. Pure; never raises."""
    try:
        genders = genders or {}
        by_speaker = {}
        for r in rows:
            hz = pitch.get(r.get("segment_id"))
            if hz:
                by_speaker.setdefault(r.get("speaker_id"), []).append(float(hz))
        out = []
        for r in rows:
            hz = pitch.get(r.get("segment_id"))
            own = sorted(by_speaker.get(r.get("speaker_id")) or [])
            if not hz or not own:
                continue
            usual = own[len(own) // 2] if len(own) % 2 else 0.5 * (own[len(own) // 2 - 1] + own[len(own) // 2])
            ref = min(usual, SHOUT_PITCH_CAP.get(genders.get(r.get("speaker_id")), SHOUT_PITCH_CAP_UNKNOWN))
            if float(hz) >= SHOUT_PITCH_RATIO * ref:
                out.append(r["segment_id"])
        return out
    except Exception:
        return []


def auto_ids(rows, fal_key, gemini_key, heard=()):
    """Which lines of a dub get a film-like take by themselves: None = every line (the admin's main switch), otherwise the ids of
    the shouted lines that have Arabic text ([] when that is switched off or the keys are missing). heard = the ids the voice
    itself marks as shouted (shout_by_pitch); the style and the acting note count as well (is_shout)."""
    if enabled(fal_key, gemini_key):
        return None
    if not (settings()["shout"] and ready(fal_key, gemini_key)):
        return []
    heard = set(heard or ())
    return [r["segment_id"] for r in rows if (r.get("arabic_text") or "").strip() and (r["segment_id"] in heard or is_shout(r))]


def line_price(n_lines):
    """Credits for the film-like acting of n lines."""
    return max(0, int(n_lines)) * settings()["per_line"]


# ------------------------------------------------------------------ samples

def clean_text(text):
    """The Arabic as Seed must get it: standard Unicode order (NFC), one line."""
    return unicodedata.normalize("NFC", " ".join(str(text or "").split()))


def _dur(path):
    try:
        import ffmpeg_utils
        return float(ffmpeg_utils.get_media_duration(path) or 0)
    except Exception:
        return 0.0


def _ffmpeg(cmd):
    import ffmpeg_utils
    ffmpeg_utils.run_ffmpeg(cmd)


def original_clip(source, start, end, out_path):
    """The original line (the actor's own delivery) as an mp3 of 2-29 s (shorter lines are padded with silence). Path or None."""
    try:
        a = max(0.0, float(start) - 0.1)
        b = float(end) + 0.15
        if b - a > MAX_SAMPLE_SEC:
            b = a + MAX_SAMPLE_SEC
        if b - a < 0.2:
            return None
        # 1.121.0: a short line gets half of its padding before it and half after it. With all the silence after it, Seed heard
        # a short phrase followed by a long pause and copied a slow, drawn-out delivery (Ali, 12 Dec 2026: "abnormally slowed").
        lead = max(0.0, (MIN_SAMPLE_SEC + 0.3 - (b - a)) / 2.0)
        _ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", str(source),
                 "-af", f"adelay={int(lead * 1000)}:all=1,apad=whole_dur={MIN_SAMPLE_SEC + 0.3:.1f}", "-ac", "1", "-ar", "44100",
                 "-b:a", "128k", str(out_path)])
        return Path(out_path) if MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1 else None
    except Exception as ex:
        print(f"[seed_acting] original clip not made: {type(ex).__name__}")
        return None


OWN_MIN_SEC = 1.2          # 1.120.0: less of a speaker's own speech than this and the voice sample comes from Lisan's voice instead


def own_voice_sample(src, out_path):
    """1.120.0: the speaker's OWN voice from the film as Seed's voice sample (a wav of his clear speech, cut and cleaned by the
    long dub). Ali's tests, 11-12 Dec 2026: every copied voice (Inworld from English and from Arabic, 10-28 s; five other engines)
    lost Mohammad's voice, while Seed given his own recording kept it in every line. Padded to 2 s, cut to 29 s. Path or None."""
    out_path = Path(out_path)
    try:
        if out_path.exists() and MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1:
            return out_path
        if not src or not Path(src).exists() or _dur(src) < OWN_MIN_SEC:
            return None
        _ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-af", f"apad=whole_dur={MIN_SAMPLE_SEC + 0.3:.1f}",
                 "-t", f"{MAX_SAMPLE_SEC:.1f}", "-ac", "1", "-ar", "44100", "-b:a", "128k", str(out_path)])
        return out_path if MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1 else None
    except Exception as ex:
        print(f"[seed_acting] own voice sample not made: {type(ex).__name__}: {str(ex)[:120]}")
        return None


def remember_film_voices(folder, job_id, delivered):
    """Short dub: notes which voice ids were copied from this video's own speakers ({speaker: voice_id}). Never raises."""
    try:
        f = Path(folder) / f"{job_id}_film_voices.json"
        try:
            known = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            known = {}
        known.update({str(v): str(s) for s, v in (delivered or {}).items() if v})
        f.write_text(json.dumps(known), encoding="utf-8")
    except Exception:
        pass


def film_voice_speaker(folder, job_id, voice_id):
    """The speaker whose voice in the video `voice_id` was copied from, or None (an uploaded or ready-made voice)."""
    try:
        return json.loads((Path(folder) / f"{job_id}_film_voices.json").read_text(encoding="utf-8")).get(str(voice_id))
    except Exception:
        return None


def own_voice_from_lines(source, spans, out_path, max_sec=20.0):
    """Short dub: the speaker's own voice cut from his longest lines in `source` (the separated voices), [(start, end)]. Path or None."""
    out_path = Path(out_path)
    try:
        if out_path.exists() and MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1:
            return out_path
        spans = sorted(((float(a), float(b)) for a, b in spans if float(b) - float(a) > 0.3), key=lambda s: s[0] - s[1])
        pick, acc = [], 0.0
        for a, b in spans:
            if acc >= max_sec:
                break
            pick.append((a, min(b, a + max_sec - acc)))
            acc += pick[-1][1] - a
        if acc < OWN_MIN_SEC:
            return None
        sel = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in pick)
        raw = out_path.with_suffix(".cut.wav")
        _ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-af", f"aselect='{sel}',asetpts=N/SR/TB",
                 "-ac", "1", "-ar", "44100", str(raw)])
        res = own_voice_sample(raw, out_path)
        try:
            raw.unlink()
        except Exception:
            pass
        return res
    except Exception as ex:
        print(f"[seed_acting] own voice from lines not made: {type(ex).__name__}: {str(ex)[:120]}")
        return None


def voice_sample(synth, out_path):
    """Lisan's own voice for one speaker: synth(text) -> audio bytes (the speaker's Inworld/ElevenLabs voice) reads SAMPLE_TEXT.
    Made once (an existing file is reused). Path or None."""
    out_path = Path(out_path)
    try:
        if out_path.exists() and MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1:
            return out_path
        audio = synth(SAMPLE_TEXT)
        if not audio:
            return None
        raw = out_path.with_suffix(".raw")
        raw.write_bytes(audio)
        _ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-af", f"apad=whole_dur={MIN_SAMPLE_SEC + 0.3:.1f}",
                 "-t", f"{MAX_SAMPLE_SEC:.1f}", "-ac", "1", "-ar", "44100", "-b:a", "128k", str(out_path)])
        try:
            raw.unlink()
        except Exception:
            pass
        return out_path if MIN_SAMPLE_SEC <= _dur(out_path) <= MAX_SAMPLE_SEC + 1 else None
    except Exception as ex:
        print(f"[seed_acting] voice sample not made: {type(ex).__name__}: {str(ex)[:120]}")
        return None


# ------------------------------------------------------------------ one take

# 1.131.0: since about 18 Dec 2026 the service accepts a second clip only as the voice of a second speaker who speaks: the
# original line given as an acting example ("@Audio2") is refused with "The prompt does not refer to all of the uploaded reference
# audio" whatever the wording (tested: 9 wordings, all refused; one clip accepted). Ali compared two ways on four of Mohammad's
# lines (one clip with the voice + the original line; the voice alone) and chose the voice alone. So by default only the
# speaker's own voice from the film is sent (SEED_ACT_PERF=1 brings the acting example back, if the service accepts it again).
PERFORMANCE_REF = os.environ.get("SEED_ACT_PERF", "0").strip().lower() in ("1", "true", "on", "yes")


def voice_prompt_for(text):
    """The instruction when only the voice is sent (the wording Ali chose in the test of 18 Dec 2026)."""
    return ("Speaker 1 uses the voice of @Audio1 (keep exactly this voice). Speaker 1 speaks Modern Standard Arabic, at a natural "
            "pace, and says exactly: «" + clean_text(text) + "» No music, no sound effects.")


def prompt_for(text, feeling=""):
    """Sample 1 = the voice (the speaker's own voice from the film since 1.120.0, Lisan's voice when there is too little of it),
    sample 2 = the acting (the original line); the words in «» exactly."""
    feel = re.sub(r"[^A-Za-z ,'-]", "", str(feeling or ""))[:80].strip()
    return ("Speaker 1 uses the voice of @Audio1 (keep exactly this voice). Speaker 1 performs the line exactly the way the actor in "
            "@Audio2 performs it: the same emotion, energy, loudness, pace, pauses and emphasis"
            + (f" ({feel})" if feel else "") + ". Speaker 1 speaks Modern Standard Arabic and says exactly: «" + clean_text(text)
            + "» No music, no sound effects.")


def _fal_take(fal_key, voice_path, perf_path, prompt):
    """One Seed call. Returns (audio bytes, None) or (None, "refused" | "error: ...")."""
    try:
        import fal_client
        client = fal_client.SyncClient(key=fal_key)
        urls = [client.upload_file(str(voice_path))] + ([client.upload_file(str(perf_path))] if perf_path else [])
        handle = client.submit(MODEL, arguments={"prompt": prompt, "audio_urls": urls, "output_format": "wav"})
        t0 = time.time()
        while True:
            status = handle.status()
            if isinstance(status, fal_client.Completed):
                if getattr(status, "error", None):
                    raise RuntimeError(str(status.error))
                break
            if time.time() - t0 > CALL_TIMEOUT_SEC:
                raise RuntimeError("timed out")
            time.sleep(1.5)
        res = handle.get()
        url = ((res or {}).get("audio") or {}).get("url")
        if not url:
            raise RuntimeError("no audio in the answer")
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read(), None
    except Exception as ex:
        msg = str(ex)
        if "content_policy" in msg or "content checker" in msg or "partner_validation" in msg:
            return None, "refused"
        return None, "error: " + msg[:160]


def _gemini_check(job_id, audio_path, text, gemini_key):
    """Does the take say every word right? (True, "") / (False, problem). An unclear answer counts as a failed check."""
    try:
        import base64
        import gemini_service
        from app_state import record_gemini
        small = Path(str(audio_path) + ".check.mp3")
        _ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-i", str(audio_path), "-ac", "1", "-ar", "16000", "-b:a", "48k", str(small)])
        aud = base64.b64encode(small.read_bytes()).decode("ascii")
        try:
            small.unlink()
        except Exception:
            pass
        # 1.113.1: letter by letter. Ali's long-dub test (4 Dec 2026) still had wrong letters inside correct-looking words.
        prompt = ("You check an Arabic dub line letter by letter. The script (Modern Standard Arabic, with its vowel marks) is: «"
                  + clean_text(text) + "». Listen to the audio carefully. ok is false when ANY word of the script is missing, an extra "
                  "word is spoken, or any letter is wrong, missing or added inside a word (for example ق said as ك or أ, ع dropped, ض said "
                  "as د, ث said as س or ت, ذ said as ز or د, ظ said as ز, ح said as ه, a shadda not doubled), or a vowel is wrong in a way "
                  "an Arabic listener would notice. Only the stop form of the very last word, the accent and the speed may differ. When "
                  "you are not sure, ok is false. kind says what the worst problem is: \"meaning\" when a wrong vowel or letter changes the "
                  "meaning (who speaks or is spoken to, for example كُنْتُ said as كُنْتَ or أَلَسْتُ as أَلَسْتَ; he or she; who does "
                  "what to whom), else \"missing_word\", \"extra_word\", \"letter\" or \"vowel\" (\"\" when ok). "
                  "Return JSON only: {\"ok\": true, \"kind\": \"\", \"problem\": \"\"}")
        payload = {"contents": [{"parts": [{"inline_data": {"mime_type": "audio/mpeg", "data": aud}}, {"text": prompt}]}],
                   "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 1024,
                                        "thinkingConfig": {"thinkingLevel": "medium"}}}
        data, _err = gemini_service.call_gemini(gemini_key, payload, timeout=60)
        record_gemini(job_id, data)
        if data is None:
            return False, CHECK_ERROR + " could not run"
        ans = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", gemini_service._answer_text(data).strip()))
        if ans.get("ok") is True:
            return True, ""
        kind = str(ans.get("kind") or "").strip().lower()
        return False, (f"[{kind}] " if kind in _SEVERITY else "") + str(ans.get("problem") or "words")[:120]
    except Exception as ex:
        return False, f"{CHECK_ERROR} failed ({type(ex).__name__})"


# 1.122.0: when every try fails, the take with the mildest problem is kept (Ali, 12 Dec 2026: a wrong vowel is better than a
# missing word). A check that could not run is retried once; if it still cannot run, the take counts as unchecked (mildest).
CHECK_ERROR = "the word check"
_SEVERITY = {"vowel": 1, "letter": 2, "extra_word": 3, "missing_word": 4, "meaning": 5}
# 1.125.0: a take whose only tries all change the meaning is never kept (Ali, 12 Dec 2026: «ألستُ» said «ألستَ» "changed the
# meaning"); the line then keeps the standard voice, which reads the vowel marks as written.
KEEP_BELOW = 5


def severity(problem):
    """How bad a failed take is (lower is better): 0 unchecked, 1 a vowel, 2 a letter (also an unlabelled problem), 3 an extra
    word, 4 a missing word."""
    p = str(problem or "")
    if p.startswith(CHECK_ERROR):
        return 0
    m = re.match(r"^\[([a-z_]+)\]", p)
    return _SEVERITY.get(m.group(1), 2) if m else 2


def take(job_id, text, voice_path, perf_path, out_path, fal_key, gemini_key, feeling="", call=None, check=None,
         keep_last=False, too_slow=None, on_try=None):
    """A checked take of one line. Returns {"ok": bool, "status": "ok"|"refused"|"words"|"slow"|"error"|"skipped", "detail",
    "seconds", "usd", "path", "kept"}. call/check replace the provider calls (tests). The caller adds "usd" to the job's cost.
    1.121.0: too_slow(path) -> True marks a take read too slowly; it is tried again like a word error. keep_last=True keeps the
    last take when every try failed the word or pace check (ok, "kept": True, the problem in "detail"): Ali, 12 Dec 2026, chose
    the speaker's own voice with a possible wrong letter over a switch to the copied voice; such lines are named to him."""
    call = call or _fal_take
    check = check or _gemini_check
    out = {"ok": False, "status": "skipped", "detail": "", "seconds": 0.0, "usd": 0.0, "path": None}
    if not (clean_text(text) and voice_path and (perf_path or not PERFORMANCE_REF) and ready(fal_key, gemini_key)):
        out["detail"] = "no text, sample or key"
        return out
    if PERFORMANCE_REF:
        prompt = prompt_for(text, feeling)
    else:                       # 1.131.0: the voice alone (see PERFORMANCE_REF)
        prompt, perf_path = voice_prompt_for(text), None
    best = None          # (severity, file, problem) of the mildest failed take (keep_last)
    for attempt in range(TRIES):
        if on_try is not None:          # 1.124.0: the progress shows which try is running
            try:
                on_try(attempt + 1, TRIES)
            except Exception:
                pass
        audio, err = call(fal_key, voice_path, perf_path, prompt)
        if audio is None:
            out.update(status="refused" if err == "refused" else "error", detail=str(err or "")[:160])
            if err == "refused":
                break               # the same voice sample is refused again: no second try
            continue
        Path(out_path).write_bytes(audio)
        secs = _dur(out_path)
        out["seconds"] += secs
        out["usd"] += secs / 60.0 * USD_PER_MIN
        slow = False
        if too_slow is not None:
            try:
                slow = bool(too_slow(out_path))
            except Exception:
                slow = False
        if slow:
            out.update(status="slow", detail="read too slowly")
            continue
        good, problem = check(job_id, out_path, text, gemini_key)
        if not good and str(problem).startswith(CHECK_ERROR):          # the check itself failed: once more
            good, problem = check(job_id, out_path, text, gemini_key)
        if good:
            out.update(ok=True, status="ok", detail=f"take {attempt + 1}", path=str(out_path))
            break
        out.update(status="words", detail=problem)
        sev = severity(problem)
        if keep_last and (best is None or sev < best[0]):
            bp = Path(str(out_path) + ".best.wav")
            bp.write_bytes(Path(out_path).read_bytes())
            best = (sev, bp, problem)
    if not out["ok"] and keep_last and best is not None and best[0] >= KEEP_BELOW:
        Path(best[1]).unlink(missing_ok=True)
        out.update(detail=f"meaning changed in every try: {best[2]}"[:160])
        best = None
    if not out["ok"] and keep_last and best is not None:
        os.replace(best[1], out_path)
        out.update(ok=True, kept=True, status="unchecked" if best[0] == 0 else "words", detail=best[2], path=str(out_path))
        return out
    if best is not None:
        Path(best[1]).unlink(missing_ok=True)
    if not out["ok"] and keep_last and out["status"] == "slow" and Path(out_path).exists():
        out.update(ok=True, kept=True, path=str(out_path))
        return out
    if not out["ok"]:
        try:
            Path(out_path).unlink(missing_ok=True)
        except Exception:
            pass
    return out


def pool(workers=None):
    return ThreadPoolExecutor(max_workers=workers or settings()["workers"], thread_name_prefix="seed_acting")
