"""Free clean-up of the lines after the speakers are known (no AI call, no cost).

The speech recogniser and the speaker detector cut the transcript at pauses and at changes of voice, and they are not
always right at the edge between two speakers. Two mistakes are common and can be recognised from the text itself:

* a short phrase of ONE speaker split in two ("Good" | "Lord. You're a confidential informant.") - the two lines are
  joined again once both have the same speaker;
* the first word or two of a sentence left alone on a line of their own, with the rest of the sentence on the next line
  of the same speaker a little later ("How's" | "your face?"; the lower-case start of the second line shows it continues) -
  the two lines are joined, and the joined line starts where the voice really starts;
* the first words of a sentence stuck to the END of the previous speaker's line ("And that is? My Immunity" | "Agreement
  with the federal government...") - one sentence is said by one voice, so its unfinished beginning moves to the line
  that finishes it. Nothing is invented: the words only change line, and a line that gained words early gets its start
  moved back to where the voice really begins (looked up in the separated voices).

tidy_lines(rows, vocals) -> (rows, report). Never raises: any problem returns the rows as they were.
"""
import languages, lang_text
import os
import re

SENT_END = re.compile(r"[.!?؟…][\"'”’)\]]*\s*$")
INTERRUPTED = re.compile(r"[-–—]\s*$")
NOT_END = {"mr.", "mrs.", "ms.", "dr.", "st.", "jr.", "sr.", "vs.", "no.", "mt.", "prof.", "gen.", "col.", "sgt.", "lt.", "capt."}
MERGE_GAP = 0.25            # seconds: lines further apart than this are not one phrase
MAX_LINE_SEC = 15.0         # a joined line is never longer than this (the same cap the transcript is built with)
MAX_TAIL_WORDS = 8          # an unfinished beginning longer than this is left alone (probably a real interruption)
MIN_VOICE_SEC = 0.25        # a stretch of voice shorter than this is a breath or noise, not words
ONSET_BACK_MAX = 6.0        # a line's start is never moved back by more than this
SNAP_STARTS = os.environ.get("LONGDUB_SNAP_STARTS", "1").strip().lower() not in ("0", "false", "off", "no")
BURST_ABOVE_FLOOR_DB = 15.0 # a short word ("Fine.") is a burst this far above the quiet of its line, even when it is too short for the other two ears
BURST_MIN_SEC = 0.1
LEAD_SILENCE_MIN = 1.0      # a line whose first voiced sound comes this long after its stated start has a start that is too early
LEAD_MARGIN = 0.25          # the corrected start lies this long before the first voiced sound (a soft "sh" or "th" comes before the pitch)
LEAD_MIN_AFTER = 0.3        # at least this much of the line must remain after that sound
LEAD_MAX_SHIFT = 10.0       # a start is never moved later by more than this
FRAGMENT_MAX_WORDS = 3      # a first part of this many words or fewer, cut off before the sentence ends ("How's" | "your face?")
FRAGMENT_MAX_GAP = 2.5      # seconds: the recogniser sometimes places the first word long before the rest (measured: 1.5 s)
AFTER_PREVIOUS_SEC = 0.25   # the search for a joined line's voice starts this long after the end of the line before it
FRAGMENT_MOVE_MIN = 0.3     # the joined line starts later than the first part claimed only when the voice really starts this much later


def _ends_sentence(text, source_language="en"):
    if languages.get(source_language).code != "en":
        return lang_text.ends_sentence(text, source_language, profile="tidy")
    t = str(text or "").strip()
    return bool(SENT_END.search(t)) and t.split()[-1].lower() not in NOT_END if t else False


def _tokens(text):
    return str(text or "").split()


def _same_voice(a, b):
    ka = a.get("speaker_id") if a.get("speaker_id") is not None else a.get("speaker")
    kb = b.get("speaker_id") if b.get("speaker_id") is not None else b.get("speaker")
    return ka == kb


def _join_text(a, b):
    return (str(a or "").strip() + " " + str(b or "").strip()).strip()


def merge_split_phrases(rows, source_language="en"):
    """Join neighbouring lines of the same speaker when the first stops in the middle of a sentence."""
    out, joined = [], 0
    for row in rows:
        if out:
            prev = out[-1]
            gap = float(row["start"]) - float(prev["end"])
            if (_same_voice(prev, row) and gap <= MERGE_GAP and not _ends_sentence(prev.get("text"), source_language=source_language)
                    and not INTERRUPTED.search(str(prev.get("text") or ""))
                    and float(row["end"]) - float(prev["start"]) <= MAX_LINE_SEC
                    and not (prev.get("locked") or row.get("locked"))):
                prev["end"] = row["end"]
                prev["text"] = _join_text(prev.get("text"), row.get("text"))
                if "words" in prev or "words" in row:
                    prev["words"] = list(prev.get("words") or []) + list(row.get("words") or [])
                joined += 1
                continue
        out.append(row)
    return out, joined


def voiced_onset(vocals, lo, hi):
    """Where the first steady stretch of a voiced sound (a pitch, not a rustle or a clink) starts between lo and hi seconds, or None.
    The level alone is too late for a quiet first word ("How's"): the pitch shows the voice a fraction of a second earlier."""
    try:
        import numpy as np
        import soundfile as sf
        import pitch_check
        if hi - lo < MIN_VOICE_SEC:
            return None
        sr = sf.info(str(vocals)).samplerate
        x, _ = sf.read(str(vocals), start=int(max(0.0, lo) * sr), frames=int((hi - lo) * sr), dtype="float32", always_2d=True)
        f0 = pitch_check.f0_frames(x.mean(axis=1), sr)
        voiced = np.nonzero(f0)[0]
        return None if voiced.size == 0 else max(0.0, lo) + float(voiced[0]) * pitch_check.HOP_SEC
    except Exception:
        return None


def merge_fragments(rows, vocals=None, source_language="en"):
    """Join a short unfinished first part with the line after it (same speaker, up to FRAGMENT_MAX_GAP later) when that line
    starts with a small letter, i.e. continues the sentence. The first part must carry no punctuation at its end: a comma or
    a dash is a pause the speaker made, not a cut by the recogniser. Returns (rows, joined)."""
    out, joined = [], 0
    for row in rows:
        if out:
            prev = out[-1]
            ta, tb = str(prev.get("text") or "").strip(), str(row.get("text") or "").strip()
            gap = float(row["start"]) - float(prev["end"])
            if (ta and tb and _same_voice(prev, row) and gap > MERGE_GAP and gap <= FRAGMENT_MAX_GAP
                    and len(_tokens(ta)) <= FRAGMENT_MAX_WORDS and ta[-1].isalnum()
                    and tb[0].isalpha() and tb[0].islower()
                    and float(row["end"]) - float(prev["start"]) <= MAX_LINE_SEC
                    and not (prev.get("locked") or row.get("locked"))):
                start = float(prev["start"])
                if vocals is not None:
                    # the line before may still be sounding a moment after its stated end ("Good." trails to 17.45 s although its
                    # end says 17.3 s): look for the voice only after that
                    before = out[-2] if len(out) >= 2 else None
                    lo = start if before is None else max(start, float(before["end"]) + AFTER_PREVIOUS_SEC)
                    onset = voiced_onset(vocals, lo, float(row["end"]) + 0.2)
                    if onset is not None and onset - start >= FRAGMENT_MOVE_MIN:
                        start = min(float(row["start"]), max(start, onset - 0.05))
                prev["start"] = round(start, 2)
                prev["end"] = row["end"]
                prev["text"] = _join_text(prev.get("text"), row.get("text"))
                if "words" in prev or "words" in row:
                    prev["words"] = list(prev.get("words") or []) + list(row.get("words") or [])
                joined += 1
                continue
        out.append(row)
    return out, joined


def burst_onset(vocals, lo, hi):
    """Where the first short loud burst (at least BURST_MIN_SEC, BURST_ABOVE_FLOOR_DB above the quiet of this stretch) starts between lo and
    hi seconds, or None. Hears a one-word line that is too short for a pitch run or a 0.25 s level run."""
    try:
        import numpy as np
        import soundfile as sf
        if hi - lo < BURST_MIN_SEC:
            return None
        sr = sf.info(str(vocals)).samplerate
        x, _ = sf.read(str(vocals), start=int(max(0.0, lo) * sr), frames=int((hi - lo) * sr), dtype="float32", always_2d=True)
        x = x.mean(axis=1)
        win = max(1, int(0.025 * sr))
        n = len(x) // win
        if n < 4:
            return None
        db = 20 * np.log10(np.sqrt((x[:n * win].reshape(n, win) ** 2).mean(axis=1)) + 1e-9)
        loud = db > max(np.percentile(db, 20) + BURST_ABOVE_FLOOR_DB, -50.0)
        need = max(1, int(round(BURST_MIN_SEC / 0.025)))
        run = 0
        for i, flag in enumerate(loud):
            run = run + 1 if flag else 0
            if run >= need:
                return max(0.0, lo) + (i - run + 1) * win / sr
        return None
    except Exception:
        return None


def _first_sound(vocals, lo, hi):
    """(where the first sound of speech starts between lo and hi, or None). Three independent ears: the pitch (a voiced sound, not a
    rustle), the level (a loud-enough stretch, which also hears a soft or unvoiced beginning) and short loud bursts (a one-word
    "Fine."); the EARLIEST of them counts, so a quiet or very short first word is never cut off because one of them missed it."""
    found = [t for t in (voiced_onset(vocals, lo, hi), voice_onset(vocals, lo, hi), burst_onset(vocals, lo, hi)) if t is not None]
    return min(found) if found else None


def _trusted_start(words):
    """The latest a line may start: the first word of the first run of words the recogniser heard close together (gaps under
    LEAD_SILENCE_MIN) that is longer than FRAGMENT_MAX_WORDS, or of the last run. Only a short run placed seconds before the rest
    ("You know," at 86.3 s, the rest at 91.1 s) may be skipped; a quiet but real start is never cut off (real run, 28 Oct:
    "Believe me. All that'd happen..." was started 1 s late, "Believe me." lost). None when the words have no times."""
    ws = []
    for w in words or []:
        try:
            ws.append((float(w["start"]), float(w["end"])))
        except (KeyError, TypeError, ValueError):
            return None
    if not ws:
        return None
    runs, cur = [], [ws[0]]
    for a, b in zip(ws, ws[1:]):
        if b[0] - a[1] >= LEAD_SILENCE_MIN:
            runs.append(cur)
            cur = []
        cur.append(b)
    runs.append(cur)
    for run in runs:
        if len(run) > FRAGMENT_MAX_WORDS:
            return run[0][0] - LEAD_MARGIN if run is not runs[0] else run[0][0]
    return runs[-1][0][0] - (LEAD_MARGIN if len(runs) > 1 else 0.0)


def snap_starts(rows, vocals=None):
    """A line whose stated start comes long before its first sound of speech (the recogniser put "You know," at 86.3 s, where the
    person before had just finished, but the voice says it at 91.1 s) is started where the speech really begins. ONLY the start
    changes: no word is removed, nothing of a dubbed sentence is ever cut. Where the voices cannot be read, or nothing clearly
    sounds, the line stays as it was. Returns (rows, [(segment_id, old_start, new_start)])."""
    moved = []
    if vocals is None or not SNAP_STARTS:
        return rows, moved
    for k, r in enumerate(rows):
        try:
            if r.get("locked"):
                continue
            start, end = float(r["start"]), float(r["end"])
            if end - start < LEAD_SILENCE_MIN + LEAD_MIN_AFTER:
                continue
            lo = start
            if k > 0:                       # the line before may still sound a moment after its stated end
                try:
                    lo = max(start, float(rows[k - 1]["end"]) + AFTER_PREVIOUS_SEC)
                except (KeyError, TypeError, ValueError):
                    pass
            if end - lo < LEAD_MIN_AFTER:
                continue
            sound = _first_sound(vocals, lo, end)
            if sound is None or sound - start < LEAD_SILENCE_MIN or end - sound < LEAD_MIN_AFTER:
                continue
            new = round(min(max(start, sound - LEAD_MARGIN), start + LEAD_MAX_SHIFT), 2)
            cap = _trusted_start(r.get("words"))
            if cap is not None and new > cap:
                new = round(max(start, cap), 2)      # never past words the recogniser heard together (a quiet "Believe me." is speech)
            if new - start < 0.05:
                continue
            r["start"] = new
            for w in r.get("words") or []:  # the word times that came before the voice follow the line
                if float(w["start"]) < new:
                    w["start"] = new
                    w["end"] = max(float(w["end"]), new)
            moved.append((r.get("segment_id"), round(start, 2), new))
        except Exception:
            continue
    return rows, moved


TIGHTEN_TIMES = os.environ.get("LONGDUB_TIGHTEN_TIMES", "1").strip().lower() not in ("0", "false", "off", "no")
TIGHT_MIN_SHIFT = 0.08      # a start or end this close to the real sound is left as it is
TIGHT_MAX_START = 1.0       # a start is moved later by at most this (from there on snap_starts takes over: LEAD_SILENCE_MIN)
TIGHT_TAIL_SEC = 0.15        # the voice of the line before may still sound this long after the stated start
TIGHT_MAX_END = 0.6         # an end is moved later by at most this
TIGHT_MARGIN = 0.03         # the corrected start lies this long before the first sound (the mixer keeps the same 0.03 s of a take)
TIGHT_BELOW_SPEECH_DB = 30.0  # "quiet" is this far under the loud part of the line ...
TIGHT_ABOVE_FLOOR_DB = 8.0    # ... and never closer than this to the quietest part around it
TIGHT_MIN_CONTRAST_DB = 12.0  # a line that hardly rises above its surroundings is not measured at all
TIGHT_MIN_LINE = 0.3        # a line is never made shorter than this


def _line_levels(vocals, lo, hi):
    """(dB of every 0.01 s between lo and hi, the real lo) or (None, lo) when the voices cannot be read there."""
    try:
        import numpy as np
        import soundfile as sf
        sr = sf.info(str(vocals)).samplerate
        lo = max(0.0, lo)
        x, _ = sf.read(str(vocals), start=int(lo * sr), frames=int(max(0.0, hi - lo) * sr), dtype="float32", always_2d=True)
        x = x.mean(axis=1)
        win = max(1, int(round(0.01 * sr)))
        n = len(x) // win
        if n < 20:
            return None, lo
        return 20 * np.log10(np.sqrt((x[:n * win].reshape(n, win) ** 2).mean(axis=1)) + 1e-9), lo
    except Exception:
        return None, lo


def tighten_times(rows, vocals=None):
    """The recogniser states almost every line a third of a second before its voice (measured on a whole film part, 9 Dec 2026:
    91 of 106 starts early, median 0.36 s; ends early too, median 0.21 s), so the dubbed voice was heard before the mouth moved.
    A line with clear silence at its stated start is started at its first real sound; a line whose voice still sounds at its
    stated end is ended where the voice goes quiet. Times only move LATER, by small bounded steps; no text changes, nothing is
    cut, a line whose voice is already sounding at its stated start (joined to the line before, or stated right) is left alone,
    and so is a line that does not clearly rise above its surroundings. Returns (rows, {"starts": n, "ends": n, "moved": [...]})."""
    report = {"starts": 0, "ends": 0, "moved": []}
    if vocals is None or not TIGHTEN_TIMES:
        return rows, report
    import numpy as np
    found = []
    for r in rows:
        on = off = None
        try:
            start, end = float(r["start"]), float(r["end"])
            if not r.get("locked") and not r.get("manual_time") and end - start >= TIGHT_MIN_LINE:
                db, lo = _line_levels(vocals, start - 0.2, end + TIGHT_MAX_END + 0.3)
                if db is not None:
                    at = lambda t: int(round((t - lo) * 100))
                    a, b = max(0, at(start)), min(len(db), at(end))
                    if b - a >= 10:
                        # (the loud part is looked for a little past the stated end too: a line can be stated wholly before its voice)
                        speech, floor = float(np.percentile(db[a:min(len(db), b + int(TIGHT_MAX_END * 100))], 90)), float(np.percentile(db, 10))
                        thr = max(speech - TIGHT_BELOW_SPEECH_DB, floor + TIGHT_ABOVE_FLOOR_DB)
                        if speech > -55.0 and speech - thr >= TIGHT_MIN_CONTRAST_DB:
                            loud = db >= thr
                            # the start: silent around the stated start, then the first sound that lasts
                            # (the line before may trail a moment past the stated start: then the search begins where it stops)
                            q = None
                            for i in range(max(0, a - 5), min(len(db) - 10, a + int(TIGHT_TAIL_SEC * 100)) + 1):
                                if not loud[i:i + 10].any():      # 0.1 s of silence: a real gap, not the closure of a "t" or "k"
                                    q = i
                                    break
                            if q is not None:
                                stop = min(len(db), a + int(TIGHT_MAX_START * 100) + 1)
                                for i in range(max(a, q) + 5, stop):
                                    if loud[i] and loud[i:i + 10].mean() >= 0.6:
                                        on = lo + i / 100.0
                                        break
                                if on is not None:      # the three ears of snap_starts may hear a quieter beginning: the earliest counts
                                    quiet_from = lo + max(a, q) / 100.0
                                    other = _first_sound(vocals, quiet_from, min(end + TIGHT_MAX_END, quiet_from + TIGHT_MAX_START + 0.5))
                                    if other is not None and quiet_from <= other < on:
                                        on = other
                            # the end: still sounding at the stated end, then the first 0.12 s of silence
                            if b < len(db) and loud[max(a, b - 5):b + 1].any():
                                for j in range(b, min(len(db) - 12, b + int(TIGHT_MAX_END * 100)) + 1):
                                    if not loud[j:j + 12].any():
                                        off = lo + j / 100.0
                                        break
        except Exception:
            on = off = None
        found.append((on, off))
    for k, r in enumerate(rows):
        try:
            on, off = found[k]
            start, end = float(r["start"]), float(r["end"])
            new_end = end
            if off is not None and off - end >= TIGHT_MIN_SHIFT:
                new_end = round(off, 2)
                if k + 1 < len(rows):          # never into the next line (which may itself start later now)
                    nxt, nxt_on = float(rows[k + 1]["start"]), found[k + 1][0]
                    if nxt_on is not None and nxt_on - nxt >= TIGHT_MIN_SHIFT + TIGHT_MARGIN:
                        nxt = nxt_on - TIGHT_MARGIN
                    new_end = round(max(end, min(new_end, nxt - 0.02)), 2)
            new_start = start
            if on is not None and on - start >= TIGHT_MIN_SHIFT + TIGHT_MARGIN and new_end - (on - TIGHT_MARGIN) >= TIGHT_MIN_LINE:
                new_start = round(on - TIGHT_MARGIN, 2)
            if new_start == start and new_end == end:
                continue
            r["start"], r["end"] = new_start, new_end
            for w in r.get("words") or []:  # the word times that came before the voice follow the line
                if float(w["start"]) < new_start:
                    w["start"] = new_start
                    w["end"] = max(float(w["end"]), new_start)
            report["starts"] += new_start != start
            report["ends"] += new_end != end
            report["moved"].append((r.get("segment_id"), round(start, 2), new_start, round(end, 2), new_end))
        except Exception:
            continue
    return rows, report


def _tail_start(tokens, source_language="en"):
    """Index of the first word of the unfinished last sentence, or None when the line holds no finished sentence."""
    cut = None
    for i, tok in enumerate(tokens[:-1]):
        if (SENT_END.search(tok) and tok.lower() not in NOT_END) if languages.get(source_language).code == "en" else lang_text.ends_sentence(" ".join(tokens[:i + 1]), source_language, profile="tidy"):
            cut = i + 1
    return cut


def voice_onset(vocals, lo, hi):
    """Where a sustained stretch of voice first starts between lo and hi seconds in the separated voices, or None."""
    try:
        import numpy as np
        import soundfile as sf
        if hi - lo < MIN_VOICE_SEC:
            return None
        info = sf.info(str(vocals))
        sr = info.samplerate
        x, _ = sf.read(str(vocals), start=int(max(0.0, lo) * sr), frames=int((hi - lo) * sr), dtype="float32", always_2d=True)
        x = x.mean(axis=1)
        win = max(1, int(0.03 * sr))
        n = len(x) // win
        if n < 3:
            return None
        rms = np.sqrt((x[:n * win].reshape(n, win) ** 2).mean(axis=1)) + 1e-9
        db = 20 * np.log10(rms)
        floor = np.percentile(db, 20)
        loud = db > max(floor + 12.0, -55.0)
        need = max(1, int(MIN_VOICE_SEC / 0.03))
        run = 0
        for i, flag in enumerate(loud):
            run = run + 1 if flag else 0
            if run >= need:
                return lo + (i - run + 1) * win / sr
        return None
    except Exception:
        return None


def shift_tail(a, b, cut, vocals=None):
    """Move the words of line a from word number `cut` on to the start of the NEXT line b. a keeps its first `cut` words.
    The times follow the words: from the word times when they exist, else a keeps its share of the time (by letters), and b
    starts where the voice of the moved words really starts (looked up in the separated voices)."""
    text = str(a.get("text") or "").strip()
    tokens = _tokens(text)
    tail = " ".join(tokens[cut:])
    keep = " ".join(tokens[:cut])
    old_end, old_start_b = float(a["end"]), float(b["start"])
    a_words, tail_words = a.get("words") or [], []
    if a_words and len(a_words) >= len(tokens):
        tail_words = a_words[cut:]
        a["words"] = a_words[:cut]
        if a["words"]:
            a["end"] = round(float(a["words"][-1]["end"]), 2)
    else:                                   # no word times (the text came from the subtitle): shrink by the share of letters kept
        share = max(0.2, len(keep) / max(1, len(text)))
        a["end"] = round(float(a["start"]) + (old_end - float(a["start"])) * share, 2)
        if "words" in a:
            a["words"] = []
    a["text"] = keep
    b["text"] = _join_text(tail, b.get("text"))
    if "words" in b or tail_words:
        b["words"] = list(tail_words) + list(b.get("words") or [])
    new_start = old_start_b
    if tail_words:
        new_start = min(new_start, float(tail_words[0]["start"]))
    if vocals is not None:                  # the voice of the words that moved starts before this line did: find where
        lo = max(float(a["end"]), old_start_b - ONSET_BACK_MAX)
        onset = voice_onset(vocals, lo, old_start_b)
        if onset is not None:
            new_start = min(new_start, max(lo, onset - 0.05))
    b["start"] = round(new_start, 2)


def shift_head(a, b, count):
    """Move the first `count` words of line b to the end of the PREVIOUS line a (the same, the other way round)."""
    text = str(b.get("text") or "").strip()
    tokens = _tokens(text)
    head, rest = " ".join(tokens[:count]), " ".join(tokens[count:])
    old_end_a, old_start_b = float(a["end"]), float(b["start"])
    b_words, head_words = b.get("words") or [], []
    if b_words and len(b_words) >= len(tokens):
        head_words = b_words[:count]
        b["words"] = b_words[count:]
        if b["words"]:
            b["start"] = round(float(b["words"][0]["start"]), 2)
        a["end"] = round(max(old_end_a, float(head_words[-1]["end"])), 2)
    else:
        share = max(0.2, len(rest) / max(1, len(text)))
        span = float(b["end"]) - old_start_b
        b["start"] = round(float(b["end"]) - span * share, 2)
        a["end"] = round(max(old_end_a, min(float(b["start"]), old_end_a + (old_start_b - old_end_a) + span * (1 - share))), 2)
        if "words" in b:
            b["words"] = []
    a["text"] = _join_text(a.get("text"), head)
    b["text"] = rest
    if "words" in a or head_words:
        a["words"] = list(a.get("words") or []) + list(head_words)


def move_unfinished_beginnings(rows, vocals=None, source_language="en"):
    """A sentence has one speaker: when a line ends in the middle of a sentence and the next line has another speaker,
    the unfinished beginning of that sentence moves to the line that finishes it."""
    moved = 0
    for k in range(len(rows) - 1):
        a, b = rows[k], rows[k + 1]
        if _same_voice(a, b) or a.get("locked") or b.get("locked"):
            continue
        text = str(a.get("text") or "").strip()
        if not text or _ends_sentence(text, source_language=source_language) or INTERRUPTED.search(text) or not str(b.get("text") or "").strip():
            continue
        tokens = _tokens(text)
        cut = _tail_start(tokens, source_language=source_language)
        if cut is None or len(tokens) - cut > MAX_TAIL_WORDS:
            continue                            # no finished sentence before it (an interruption), or too long to be a stray beginning
        shift_tail(a, b, cut, vocals)
        moved += 1
    return moved


CUT_FIELDS = ("cut_check", "cut_reasons")     # cut_check = "start", "end" or "both": which edge of this line is next to a cut that may be wrong; dropped when the person edits or confirms


def clear_flags(rows):
    for r in rows:
        for k in CUT_FIELDS:
            r.pop(k, None)


def flag_cut(a, b, reason):
    """Marks the cut between line a and the next line b as one a person should look at (a: its end, b: its start)."""
    for row, side in ((a, "end"), (b, "start")):
        row["cut_check"] = side if row.get("cut_check") in (None, side) else "both"     # a line between two doubtful cuts: both
        reasons = list(row.get("cut_reasons") or [])
        if reason not in reasons:
            reasons.append(reason)
        row["cut_reasons"] = reasons


def flag_doubtful_cuts(rows, source_language="en"):
    """After the fixes above: a cut between two speakers that still falls in the middle of a sentence (the line before ends
    without a full stop and without a dash, or the line after begins with a small letter) is shown to the person."""
    flagged = 0
    for k in range(len(rows) - 1):
        a, b = rows[k], rows[k + 1]
        if _same_voice(a, b):
            continue
        ta, tb = str(a.get("text") or "").strip(), str(b.get("text") or "").strip()
        if not ta or not tb:
            continue
        open_end = not _ends_sentence(ta, source_language=source_language) and not INTERRUPTED.search(ta)
        small_start = tb[0].isalpha() and tb[0].islower() and not _ends_sentence(ta, source_language=source_language)
        if open_end or small_start:
            flag_cut(a, b, "open_end" if open_end else "small_start")
            flagged += 1
    return flagged


def tidy_lines(rows, vocals=None, source_language="en"):
    """Returns (rows, {"joined": n, "moved": n, "flagged": n, "fragments": n}). The rows are changed in place and renumbered."""
    report = {"joined": 0, "moved": 0, "flagged": 0}
    try:
        ordered = sorted(rows, key=lambda r: (float(r["start"]), float(r["end"])))
        merged, report["joined"] = merge_split_phrases([dict(r) for r in ordered], source_language=source_language)
        merged, report["fragments"] = merge_fragments(merged, vocals, source_language=source_language)
        report["moved"] = move_unfinished_beginnings(merged, vocals, source_language=source_language)
        clear_flags(merged)
        report["flagged"] = flag_doubtful_cuts(merged, source_language=source_language)
        for i, r in enumerate(merged):
            r["segment_id"] = f"seg_{i}"
        return merged, report
    except Exception:
        return rows, {"joined": 0, "moved": 0, "flagged": 0, "fragments": 0, "error": True}
