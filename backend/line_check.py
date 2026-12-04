"""What went wrong with a corrected line, in words the customer can act on (1.114.0).

Ali's correction of The Switch (4 Dec 2026): line 7 was dubbed four times and its last word was cut every time. The "How it is said"
note said "reading the card out loud in a measured…", so the voice read slowly with a half-second pause in the middle, the take did
not fit its time even at the highest allowed speed, and the end was cut -- silently. After each corrected line the correction run
now measures the take (free) and, when the line was not cut, lets the AI check its words (about 0.1 cent):
  - cut: how long the voice needed at the highest allowed speed and how much time the line has;
  - pauses inside the line, placed after the word they follow;
  - a slow reading, compared with an ordinary Arabic speaking rate;
  - the words of the "How it is said" note (and the style) that make a voice slow;
  - a missing or wrong word (the same letter-by-letter check as the film-like acting).
The result is kept on the project per line with a fingerprint of everything that shapes the voice, so it is shown only while
the line is unchanged. Nothing here raises; every function returns plain data.
"""
import hashlib
import json
import re
import subprocess

NORMAL_LETTERS_PER_SEC = 11.0      # the same rough Arabic speaking rate as the fit badge (line_card.js)
SLOW_SHARE = 0.25                  # read this much slower than the normal rate: called slow
PAUSE_SEC = 0.3                    # a silence inside the line at least this long is a pause
SILENCE_DB = -35
SLOW_WORDS = ("measured", "slowly", "slow", "pausing", "pauses", "pause", "hesitant", "hesitating", "hesitation", "hesitantly",
              "deliberate", "deliberately", "drawn out", "drawn-out", "dragging", "lingering", "unhurried", "carefully", "careful",
              "trailing off", "savoring", "savouring", "halting", "reflective", "contemplative", "dreamy", "sleepy", "weary")


def letters(text):
    return len(re.sub(r"[^ء-ي]", "", str(text or "")))


def words(text):
    return [w for w in re.split(r"\s+", str(text or "").strip()) if w]


def fingerprint(row, voice_text=""):
    """Everything that shapes the voice of a line: a check is shown only while all of it is unchanged."""
    keys = ("text", "arabic_text", "start", "end", "emotion", "waqf", "speaker_id", "acting", "acting_user_note", "acting_seed")
    data = {k: row.get(k) for k in keys}
    data["voice_text"] = voice_text
    return hashlib.sha1(json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def slow_words(*texts):
    """The words of the note / style that make a voice slow, in the order they appear."""
    found = []
    for t in texts:
        low = " " + re.sub(r"[^a-z\- ]", " ", str(t or "").lower()) + " "
        for w in SLOW_WORDS:
            if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) and w not in found:
                if not any(w in f or f in w for f in found):
                    found.append(w)
    return found


def silences(path):
    """[(start, end)] of the silences of an audio file, and its duration. ([], 0) when it cannot be read."""
    try:
        p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", f"silencedetect=noise={SILENCE_DB}dB:d=0.12",
                            "-f", "null", "-"], capture_output=True, text=True, timeout=60)
        err = p.stderr
        dur = 0.0
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
        if m:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        out, start = [], None
        for line in err.splitlines():
            if "silence_start:" in line:
                start = float(line.split("silence_start:")[1].split()[0])
            elif "silence_end:" in line:
                end = float(line.split("silence_end:")[1].split("|")[0].strip())
                out.append((max(0.0, start if start is not None else 0.0), end))
                start = None
        if start is not None:
            out.append((start, dur))
        return out, dur
    except Exception:
        return [], 0.0


def speech_shape(path, text):
    """How the take is read: {"speech": seconds from the first to the last sound, "pauses": [{"after": word, "sec": s}],
    "rate": letters per second without the pauses}. None when the file cannot be read."""
    sil, dur = silences(path)
    if dur <= 0:
        return None
    head = sil[0][1] if sil and sil[0][0] <= 0.02 else 0.0
    tail = sil[-1][0] if sil and sil[-1][1] >= dur - 0.02 and sil[-1][0] > head else dur
    speech = max(0.01, tail - head)
    inner = [(a, b) for a, b in sil if a > head + 0.05 and b < tail - 0.05 and b - a >= PAUSE_SEC]
    ws = words(text)
    sizes = [max(1, letters(w)) for w in ws] or [1]
    total = float(sum(sizes))
    pauses = []
    for a, b in inner:
        frac = ((a + b) / 2 - head) / speech
        done, after = 0.0, ""
        for w, n in zip(ws, sizes):
            if (done + n) / total <= frac + 0.02:
                after = w
            done += n
        pauses.append({"after": after, "sec": round(b - a, 2)})
    talk = max(0.01, speech - sum(b - a for a, b in inner))
    return {"speech": round(speech, 2), "pauses": pauses, "rate": round(letters(text) / talk, 1) if letters(text) else 0.0}


def diagnose(raw_path, row, meta, room, tempo_max, note_text=""):
    """The free part of the check of one corrected line (see the module text). meta is ld._fit_line's answer for the take used."""
    out = {"cut": False, "need": None, "have": round(float(room), 2), "pauses": [], "slow_pct": 0, "note_words": []}
    try:
        raw = float(meta.get("raw") or 0)
        dur = float(meta.get("dur") or 0)
        if dur > room + 0.02:
            out["cut"] = True
            out["need"] = round(raw / tempo_max, 2) if raw else round(dur, 2)
        shape = speech_shape(raw_path, row.get("arabic_text") or "")
        if shape:
            out["pauses"] = shape["pauses"]
            if shape["rate"] and shape["rate"] < NORMAL_LETTERS_PER_SEC * (1 - SLOW_SHARE):
                out["slow_pct"] = int(round((1 - shape["rate"] / NORMAL_LETTERS_PER_SEC) * 100))
        out["note_words"] = slow_words(note_text, row.get("emotion"))
    except Exception:
        pass
    return out


def has_problem(check):
    return bool(check and (check.get("cut") or check.get("word_problem")))
