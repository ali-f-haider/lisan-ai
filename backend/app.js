const EMOTIONS = ["neutral","happy","sad","angry","fearful","surprised","disgusted","shouting","whispering","screaming","yelling","crying","laughing","sarcastic","seductive","narrative","announcer","conversational","depressed","anxious","confident","indifferent","excited","serious","playful","terrified","relieved","thoughtful","mocking","pleading","commanding","slowly","rushed","drawn out","hesitant","stammering","softly","booming","sorrowful","frustrated","annoyed","appalled","awe","regretful","resigned","curious","deadpan","tired","sneezing","coughing","sighing","gasping"];
// Extra style tags (non-verbal / prosody examples) that are not part of the shared vocabulary above.
// They are offered as one-click options in the Step 2 dropdown only when the second voice engine is
// active (window._realPricing.voiceEngine === "v2"), but sanitizeStyle() below accepts them everywhere,
// so a manually typed tag is never stripped.
const EXTRA_STYLE_TAGS = ["laugh","sigh","clear throat","yawn","very fast","very quiet","high pitch"];
const CREDIT_USD = 0.01;
const GEMINI_IN_PER_M = 0.30, GEMINI_OUT_PER_M = 2.50;
const AUDIO_TOKENS_PER_SEC = 258;
const VOICE_USD_PER_1K_CHARS = 0.18;
const GEMINI_TEXT_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-flash-latest"];   // 3.8 Flash first since 1.91.1; 2.5 and 2.0 Flash no longer answer
const COIN_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v9"/><path d="M14.5 9.5c0-1-1.1-1.6-2.5-1.6s-2.5.6-2.5 1.6 1.1 1.6 2.5 1.6 2.5.6 2.5 1.6-1.1 1.6-2.5 1.6-2.5-.6-2.5-1.6"/></svg>`;
const NOTIFY_AUTO_CLOSE_MS = 10000;
// Timeline blocks are sized by how much English text a line has, not by its
// timespan (seg.end - seg.start) -- this constant converts character count
// into an "equivalent duration" at a typical speaking rate, so it can still
// be multiplied by the timeline's normal pixels-per-second scale.
const ENGLISH_CHARS_PER_SEC = 15;

let segmentsData = [], originalSegments = [];
let speakerVoices = {}, speakerVoiceNames = {};
let speakerChoices = {}, clonedBySpeaker = {};
let voicePools = { male: [], female: [] };
let availableVoices = [];
let segmentOffsets = {};
let currentSourceLanguage = "en";
let currentJobId = null, totalDuration = 0, isVideoUpload = false;
let transcribePollTimer = null, generatePollTimer = null, emotionPollTimer = null, lipsyncPollTimer = null;
let previewAudio = null, previewBtnCurrent = null;
window.clonedVoiceIds = [];


// Compute the "allowed" time window for a line (same logic the server uses to trim/fade).
// Returns { allowedStart, allowedEnd } in seconds. Anything beyond allowedEnd is the faded/cut part.
function allowedWindowFor(seg) {
    var sorted = segmentsData.slice().sort(function (a, b) { return a.start - b.start; });
    var idx = -1;
    for (var k = 0; k < sorted.length; k++) { if (sorted[k].segment_id === seg.segment_id) { idx = k; break; } }
    if (idx < 0) return { allowedStart: seg.start, allowedEnd: seg.end };
    var nextStart = (idx + 1 < sorted.length) ? sorted[idx + 1].start : (totalDuration > 0 ? totalDuration : seg.end + 5);
    var allowedEnd = Math.min(seg.end, nextStart - 0.005); // 5ms guard, matches server
    return { allowedStart: seg.start, allowedEnd: Math.max(allowedEnd, seg.start + 0.05) };
}



var FRIENDLY_GENERIC = "Something went wrong on our side. Please try again in a moment. If it keeps happening, please contact support.";
function friendly(msg) {
    msg = String(msg || "").replace(/^\s*ERROR:\s*/i, "").trim();
    if (!msg) return FRIENDLY_GENERIC;
    if (/voice_add_edit_limit_reached|monthly limit of voice add\/edit/i.test(msg)) {
        return "Voice cloning is temporarily unavailable. Please try again later, or choose a studio voice for this speaker in Step 4.";
    }
    if (/voice_not_found|voice was not found/i.test(msg)) {
        return "The voice for this speaker is no longer available. Please clone it again in Step 3.5 or choose a studio voice in Step 4.";
    }
    if (/gaierror|name resolution|URLError|ConnectionError|Connection aborted|Max retries exceeded|EOF occurred|SSLError|SSL|Network is unreachable|Connection refused|WinError 100|fetch failed|Failed to fetch|NetworkError|Load failed|Response ended prematurely/i.test(msg)) {
        return "Connection problem. Please check your internet connection and try again.";
    }
    // Safety net: anything that still looks technical is never shown as it is.
    if (/HTTP\s*\d{3}|\b[45]\d\d\s*[:)]|Traceback|Exception|TypeError|ReferenceError|SyntaxError|Unexpected token|JSON|\bundefined\b|\bnull\b|api[ _-]?key|\btokens?\b|supabase|cloudflare|\bR2\b|ffmpeg|ffprobe|stderr|\.py\b|\/api\/|[A-Za-z]:\\|\/tmp\/|Server error|Internal Server|Cannot (GET|POST)/i.test(msg)) {
        return FRIENDLY_GENERIC;
    }
    return msg;
}
// What we show after a dubbing run: only things a customer cares about.
function resultSummaryHtml(r) {
    r = r || {};
    var s = '<p>Lines dubbed: <strong>' + (r.segments_generated || 0) + '</strong> | Final length: <strong>' + (r.final_duration || 0) + 's</strong></p>';
    if ((r.tempo_warnings || 0) + (r.duration_cuts || 0) > 0) {
        s += '<p style="font-size:13px;color:#666;">Some lines were sped up or trimmed slightly to fit their time.</p>';
    }
    return s;
}
function notify(type, msg) {
    const panel = document.getElementById("notifyPanel");
    const div = document.createElement("div");
    div.className = "notify " + type;
    const m = document.createElement("div");
    m.className = "msg";
    m.textContent = (type === "error") ? friendly(msg) : msg;
    recordNotification(type, m.textContent);
    const ok = document.createElement("button");
    ok.textContent = "OK";
	ok.onclick = () => { div.remove(); if (!panel.children.length) panel.style.display = "none"; };
    div.appendChild(m); div.appendChild(ok);
	panel.appendChild(div); panel.style.display = "flex";
    while (panel.children.length > 6) panel.removeChild(panel.firstChild);
	setTimeout(() => { if (div.parentNode) { div.remove(); if (!panel.children.length) panel.style.display = "none"; } }, NOTIFY_AUTO_CLOSE_MS);
}

// ===== Notification history (this session only) =====
// Every message that appears as a pop-up is also written to a list the user can open with the small V tab under Log Out,
// because the pop-ups disappear after 10 seconds. The list itself is kept in this browser tab only; it is emptied on Log Out
// and at every new login. Since 1.104.0 each message is also noted once for the admin's "where people stop" view
// (short_trace.js / short_trace.py, our own message text only, kept 30 days).
const NOTIFY_LOG_KEY = "lisan_notify_log", NOTIFY_LOG_OWNER_KEY = "lisan_notify_log_owner", NOTIFY_LOG_MAX = 200;
var notifyLog = [], notifyUnread = 0, notifyHistoryOpen = false;
try {
    var _savedNotifyLog = JSON.parse(sessionStorage.getItem(NOTIFY_LOG_KEY) || "[]");
    if (Array.isArray(_savedNotifyLog)) notifyLog = _savedNotifyLog.filter(function (x) { return x && typeof x.text === "string" && isFinite(x.t); }).slice(-NOTIFY_LOG_MAX);
} catch (e) { notifyLog = []; }
function saveNotifyLog() { try { sessionStorage.setItem(NOTIFY_LOG_KEY, JSON.stringify(notifyLog)); } catch (e) {} }
function clearNotifyLog() {
    notifyLog = []; notifyUnread = 0; saveNotifyLog();
    if (typeof renderNotifyHistory === "function") renderNotifyHistory();
}
// Called when the account is known: a log that belongs to another account is dropped.
function notifyLogForUser(account, loginId) {
    // The owner is the account PLUS the server's id of this particular login. A new login (same person or not, from any
    // page, after an expired session or a Google sign-in) therefore always starts with an empty list; a renamed
    // account or a reload inside the same login keeps it.
    try {
        var key = String(account || "") + "|" + String(loginId || "");
        var owner = sessionStorage.getItem(NOTIFY_LOG_OWNER_KEY);
        if (owner !== null && owner !== key) clearNotifyLog();
        sessionStorage.setItem(NOTIFY_LOG_OWNER_KEY, key);
    } catch (e) {}
}
function recordNotification(type, text) {
    try {
        text = String(text == null ? "" : text);
        if (!text.trim()) return;
        notifyLog.push({ t: Date.now(), type: (type === "error" || type === "success") ? type : "info", text: text });
        try { if (window.lisanTrace) window.lisanTrace.msg(type, text); } catch (e2) {}
        if (notifyLog.length > NOTIFY_LOG_MAX) notifyLog = notifyLog.slice(-NOTIFY_LOG_MAX);
        if (!notifyHistoryOpen) notifyUnread++;
        saveNotifyLog();
        if (typeof renderNotifyHistory === "function") renderNotifyHistory();
    } catch (e) { /* the history must never break a notification */ }
}
function notifyTimeText(t) {
    var d = new Date(t), now = new Date();
    var time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    return d.toDateString() === now.toDateString() ? time : d.toLocaleDateString() + " " + time;
}
function copyTextToClipboard(text) {
    var fallback = function () {
        var ta = document.createElement("textarea"); ta.value = text; ta.style.cssText = "position:fixed;left:-9999px;top:0;";
        document.body.appendChild(ta); ta.select();
        var ok = false; try { ok = document.execCommand("copy"); } catch (e) {}
        document.body.removeChild(ta); return ok;
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return fallback(); });
    }
    return Promise.resolve(fallback());
}
function notifyHistoryLine(item) { return "[" + notifyTimeText(item.t) + "] " + item.text; }
function placeNotifyHistoryUI() {
    var bar = document.getElementById("userBar"), tab = document.getElementById("notifyHistoryBtn");
    if (!bar || !tab) return;
    var r = bar.getBoundingClientRect();
    document.documentElement.style.setProperty("--ubh", Math.round(r.bottom) + "px");
    var out = bar.querySelector('button[onclick="doLogout()"]') || bar.querySelector("button.btn-logout");        // the tab hangs under the Log Out button
    if (out) {
        var o = out.getBoundingClientRect();
        tab.style.left = Math.max(4, Math.round(o.left + o.width / 2 - 17)) + "px";
        tab.style.right = "auto";
    }
}
function renderNotifyHistory() {
    var tab = document.getElementById("notifyHistoryBtn"), box = document.getElementById("notifyHistoryPanel");
    if (!tab || !box) return;
    var T = {
        title: subsText("Notifications from this session", "إشعارات هذه الجلسة"),
        tab: subsText("Notification history", "سجل الإشعارات"),
        copyAll: subsText("Copy all", "نسخ الكل"), copy: subsText("Copy", "نسخ"), copied: subsText("Copied", "تم النسخ"),
        clear: subsText("Clear", "مسح"), close: subsText("Close", "إغلاق"),
        empty: subsText("No notifications yet. Messages that pop up on the right appear here and stay until you close this page.",
                        "لا توجد إشعارات بعد. الرسائل التي تظهر على اليمين تبقى هنا حتى تغلق هذه الصفحة."),
        note: subsText("Kept in this browser tab only, not saved on our servers.", "تُحفظ في تبويب المتصفح هذا فقط، ولا تُخزَّن على خوادمنا.")
    };
    tab.title = T.tab; tab.setAttribute("aria-label", T.tab);
    var dot = tab.querySelector(".nh-dot");
    if (dot) {
        dot.style.display = notifyUnread > 0 && !notifyHistoryOpen ? "block" : "none";
        dot.className = "nh-dot" + (notifyLog.slice(-notifyUnread).some(function (x) { return x.type === "error"; }) ? " nh-err" : "");
    }
    if (!notifyHistoryOpen) return;
    box.innerHTML = "";
    var head = document.createElement("div"); head.className = "nh-head";
    var h = document.createElement("strong"); h.textContent = T.title; head.appendChild(h);
    var btns = document.createElement("span"); btns.className = "nh-btns";
    var bAll = document.createElement("button"); bAll.type = "button"; bAll.textContent = T.copyAll; bAll.disabled = !notifyLog.length;
    bAll.onclick = function () { copyTextToClipboard(notifyLog.map(notifyHistoryLine).join("\n")).then(function () { bAll.textContent = T.copied; setTimeout(function () { bAll.textContent = T.copyAll; }, 1500); }); };
    var bClr = document.createElement("button"); bClr.type = "button"; bClr.textContent = T.clear; bClr.disabled = !notifyLog.length; bClr.onclick = clearNotifyLog;
    var bX = document.createElement("button"); bX.type = "button"; bX.textContent = "✕"; bX.title = T.close; bX.setAttribute("aria-label", T.close); bX.onclick = function () { toggleNotifyHistory(false); };
    btns.appendChild(bAll); btns.appendChild(bClr); btns.appendChild(bX); head.appendChild(btns); box.appendChild(head);
    var list = document.createElement("div"); list.className = "nh-list";
    if (!notifyLog.length) {
        var e = document.createElement("div"); e.className = "nh-empty"; e.textContent = T.empty; list.appendChild(e);
    }
    notifyLog.slice().reverse().forEach(function (item) {
        var row = document.createElement("div"); row.className = "nh-item " + item.type;
        var time = document.createElement("div"); time.className = "nh-time"; time.textContent = notifyTimeText(item.t);
        var text = document.createElement("div"); text.className = "nh-text"; text.textContent = item.text;
        var c = document.createElement("button"); c.type = "button"; c.className = "nh-copy"; c.textContent = T.copy;
        c.onclick = function () { copyTextToClipboard(notifyHistoryLine(item)).then(function () { c.textContent = T.copied; setTimeout(function () { c.textContent = T.copy; }, 1500); }); };
        row.appendChild(time); row.appendChild(text); row.appendChild(c); list.appendChild(row);
    });
    box.appendChild(list);
    var foot = document.createElement("div"); foot.className = "nh-foot"; foot.textContent = T.note; box.appendChild(foot);
}
function toggleNotifyHistory(open) {
    notifyHistoryOpen = typeof open === "boolean" ? open : !notifyHistoryOpen;
    var box = document.getElementById("notifyHistoryPanel"), tab = document.getElementById("notifyHistoryBtn");
    if (!box || !tab) return;
    if (notifyHistoryOpen) notifyUnread = 0;
    box.style.display = notifyHistoryOpen ? "flex" : "none";
    tab.setAttribute("aria-expanded", notifyHistoryOpen ? "true" : "false");
    tab.classList.toggle("open", notifyHistoryOpen);
    placeNotifyHistoryUI();
    renderNotifyHistory();
}
function buildNotifyHistoryUI() {
    if (document.getElementById("notifyHistoryBtn") || !document.body) return;
    var tab = document.createElement("button"); tab.type = "button"; tab.id = "notifyHistoryBtn"; tab.setAttribute("aria-expanded", "false");
    tab.innerHTML = '<svg viewBox="0 0 24 12" width="16" height="8" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 2l9 8 9-8"/></svg><span class="nh-dot" style="display:none"></span>';
    tab.onclick = function () { toggleNotifyHistory(); };
    var box = document.createElement("div"); box.id = "notifyHistoryPanel"; box.setAttribute("role", "dialog"); box.style.display = "none";
    document.body.appendChild(tab); document.body.appendChild(box);
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && notifyHistoryOpen) toggleNotifyHistory(false); });
    document.addEventListener("click", function (e) {
        if (!notifyHistoryOpen) return;
        if (e.target.closest && (e.target.closest("#notifyHistoryPanel") || e.target.closest("#notifyHistoryBtn"))) return;
        toggleNotifyHistory(false);
    });
    window.addEventListener("resize", placeNotifyHistoryUI);
    placeNotifyHistoryUI(); renderNotifyHistory();
    setTimeout(placeNotifyHistoryUI, 800); setTimeout(placeNotifyHistoryUI, 3000);   // the bar's contents (name, credits) fill in after load
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", buildNotifyHistoryUI); else buildNotifyHistoryUI();

// Credits per cent of Gemini cost, set in the admin page (1 = a credit per cent). Applies to Translate, Tashkeel and Emotions.
function geminiCredits(usd) { return usdToCredits(usd * (window._realPricing.geminiCreditsPerCent || 1)); }
function usdToCredits(usd) { return Math.max(0, Math.ceil(usd / CREDIT_USD)); }
function lineCostUsd(text, emotion) { return ((text || "").length + (emotion || "").length + 3) / 1000 * VOICE_USD_PER_1K_CHARS; }
function translateEstimateUsd() {
    const payloadChars = JSON.stringify(segmentsData.map(s => ({ t: s.text, d: Number((s.end - s.start).toFixed(2)) }))).length + 700;
    const tokIn = Math.ceil(payloadChars / 4);
    const tokOut = Math.ceil(segmentsData.reduce((a, s) => a + s.arabic_text.length, 0) / 3) + 2000;
    return tokIn / 1e6 * GEMINI_IN_PER_M + tokOut / 1e6 * GEMINI_OUT_PER_M;
}
function tashkeelEstimateUsd() {
    const chars = segmentsData.reduce((a, s) => a + (s.arabic_text || "").length, 0);
    const tok = Math.ceil(chars * 3) + 400;
    return tok / 1e6 * GEMINI_OUT_PER_M;
}
function emotionsEstimateUsd() {
    const sec = segmentsData.reduce((a, s) => a + Math.max(0, s.end - s.start), 0);
    const tok = Math.ceil(sec * AUDIO_TOKENS_PER_SEC) + segmentsData.length * 100;
    return tok / 1e6 * GEMINI_IN_PER_M + Math.ceil(tok * 0.1) / 1e6 * GEMINI_OUT_PER_M;
}
// Auto-Assign listens to each speaker that has no voice yet (up to 15 seconds each). Like the text steps, its cost is
// not charged when it runs: it is added to the price of Generate Arabic Audio.
function autoAssignEstimateUsd() {
    try {
        var sec = {}, seen = {};
        (segmentsData || []).forEach(function(s) { var n = s.speaker || "Speaker 1"; seen[n] = true; sec[n] = (sec[n] || 0) + Math.max(0, s.end - s.start); });
        var usd = 0;
        Object.keys(seen).forEach(function(n) {
            if (speakerChoices[n] || clonedBySpeaker[n]) return;
            var tokIn = Math.ceil(Math.min(15, sec[n]) * AUDIO_TOKENS_PER_SEC) + 250;
            usd += tokIn / 1e6 * GEMINI_IN_PER_M + 150 / 1e6 * GEMINI_OUT_PER_M;
        });
        return usd;
    } catch (e) { return 0; }
}
function generateEstimateUsd() {
    return segmentsData.reduce((a, s) => a + lineCostUsd(s.arabic_text, s.emotion), 0);
}
function setBadge(id, credits) {
    const el = document.getElementById(id);
    if (el) el.innerHTML = `${COIN_SVG}<strong>${credits}</strong>`;
}
// Translation, vowel marks and emotion detection are not charged when they run: their cost is settled inside the
// price of "Generate Arabic Audio". Their badges say so on hover, and a visible note sits under the buttons.
function setDeferredBadge(id, credits) {
    setBadge(id, credits);
    const el = document.getElementById(id);
    if (el) el.title = subsText("Not charged now: added to the price of Generate Arabic Audio.", "لا يُخصم الآن: يُضاف إلى سعر توليد الصوت العربي.");
}
// Real per-step charges from the server's own pricing config (admin-editable) --
// these fall back to the current server defaults until /api/pricing answers, so
// the badges below are never wrong even before that fetch completes.
window._realPricing = { transcribeCredits: 3, mergeCredits: 1, charsPerCredit: 60, cloneCredits: 5, altCharsPerCredit: 60, altCloneCredits: 5, voiceEngine: "v1", lipsyncCreditsPerSec: 40, lipsyncRates: { "480P": 20, "720P": 40, "1080P": 80 }, geminiCreditsPerCent: 1 };
// ---- Step 7: resolution of the lip-synced video (480p / 720p / 1080p), each with its credits per second.
function selectedLipsyncRes() {
    var el = document.getElementById("lipsyncRes");
    var v = el ? el.value : "720P";
    return (v === "480P" || v === "1080P") ? v : "720P";
}
function lipsyncRateFor(res) {
    var r = window._realPricing.lipsyncRates && window._realPricing.lipsyncRates[res];
    if (typeof r === "number") return r;
    var base = window._realPricing.lipsyncCreditsPerSec;
    return Math.max(1, Math.round(base * (res === "480P" ? 0.5 : res === "1080P" ? 2 : 1)));
}
function renderLipsyncRes() {
    var sel = document.getElementById("lipsyncRes");
    if (!sel) return;
    var ar = window.currentLang === "ar";
    var keep = selectedLipsyncRes();
    ["480P", "720P", "1080P"].forEach(function (r) {
        var o = sel.querySelector('option[value="' + r + '"]');
        if (!o) return;
        var t = r.replace("P", "p") + " (" + lipsyncRateFor(r) + (ar ? " رصيد/ثانية)" : " credits/sec)");
        if (o.textContent !== t) o.textContent = t;
    });
    sel.value = keep;
    var lb = document.getElementById("lipsyncResLabel");
    if (lb) lb.textContent = ar ? "دقة مزامنة الشفاه:" : "Lip-sync resolution:";
}
function onLipsyncResChange() { updateBadges(); }
async function loadRealPricing() {
    try {
        const res = await fetch("/api/pricing");
        if (res.ok) {
            const d = await res.json();
            if (typeof d.transcribeCredits === "number") window._realPricing.transcribeCredits = d.transcribeCredits;
            if (typeof d.mergeCredits === "number") window._realPricing.mergeCredits = d.mergeCredits;
            if (typeof d.charsPerCredit === "number") window._realPricing.charsPerCredit = d.charsPerCredit;
            if (typeof d.cloneCredits === "number") window._realPricing.cloneCredits = d.cloneCredits;
            if (typeof d.altCharsPerCredit === "number") window._realPricing.altCharsPerCredit = d.altCharsPerCredit;
            if (typeof d.altCloneCredits === "number") window._realPricing.altCloneCredits = d.altCloneCredits;
            if (typeof d.voiceEngine === "string") window._realPricing.voiceEngine = d.voiceEngine;
            if (typeof d.lipsyncCreditsPerSec === "number") window._realPricing.lipsyncCreditsPerSec = d.lipsyncCreditsPerSec;
            if (d.lipsyncRates && typeof d.lipsyncRates === "object") window._realPricing.lipsyncRates = d.lipsyncRates;
            if (typeof d.geminiCreditsPerCent === "number" && d.geminiCreditsPerCent > 0) window._realPricing.geminiCreditsPerCent = d.geminiCreditsPerCent;
        }
    } catch (e) {}
    updateBadges();
}
function updateBadges() {
    setBadge("badgeTranscribe", window._realPricing.transcribeCredits);
    setBadge("badgeImport", 0);
    setBadge("badgeSRT", 0);
    setBadge("badgeSBV", 0);
    setBadge("badgeSave", 0);
    setBadge("badgeLoad", 0);
    setDeferredBadge("badgeTranslate", geminiCredits(translateEstimateUsd()));
    setDeferredBadge("badgeTashkeel", geminiCredits(tashkeelEstimateUsd()));
    setDeferredBadge("badgeEmotions", geminiCredits(emotionsEstimateUsd()));
    setBadge("badgeAutoFix", 0);
    // Step 4: Auto-Assign listens to the speakers to match voices (a small text-AI cost, settled in Generate);
    // Browse Voice Library only previews existing
    // studio voices -- no new voice is created, so both are free. Choosing a
    // file is just a local file picker (no server call, no cost) -- only
    // clicking "Upload as this speaker's voice" actually creates a voice
    // (same ElevenLabs quota as Clone), so only THAT button carries the
    // cloneCredits price. (Both used to show the same badge, which read as
    // two separate 5-credit charges for one action.)
    setDeferredBadge("badgeAutoAssign", geminiCredits(autoAssignEstimateUsd()));      // listens to each speaker without a voice; settled in the Generate price
    if (!geminiCredits(autoAssignEstimateUsd())) {                                   // nothing left to match: say so on hover
        var aaEl = document.getElementById("badgeAutoAssign");
        if (aaEl) aaEl.title = subsText("Free now: every speaker already has a voice, so there is nothing to match.", "مجاني الآن: لكل متحدث صوت بالفعل، فلا يوجد ما يُطابَق.");
    }
    setBadge("badgeVoiceLibrary", 0);
    // Clone cost badges follow the engine that is active right now (the server decides it, and it is
    // the same one the real clone / custom-voice charges use), so the badge never misquotes the price.
    var _cloneRate = (window._realPricing.voiceEngine === "v2") ? window._realPricing.altCloneCredits : window._realPricing.cloneCredits;
    setBadge("badgeCvUpload", _cloneRate);
    setBadge("badgePrepareClone", 0);
    setBadge("badgeClone", _cloneRate);
    scheduleGeneratePrice();
    setBadge("badgeMerge", window._mergeQuoteBusy ? "…" : (window._mergeShownTotal != null ? window._mergeShownTotal : window._realPricing.mergeCredits));
    // Step 5.5's "Apply changes & rebuild MP3" only re-mixes with ffmpeg (no TTS
    // call), so it's free -- shown explicitly rather than left with no badge.
    setBadge("badgeApplyVolumes", 0);
    // Lip-sync is billed per second of video, not a flat fee, so it doesn't use
    // the coin-badge pattern -- update the rate shown in Step 7's note, and the
    // actual total-credits estimate shown right on the button (same formula as
    // the server's real charge in /api/lipsync: max(1, round(duration * rate))).
    renderLipsyncRes();
    var lsPerSec = lipsyncRateFor(selectedLipsyncRes());
    var lsRate = document.getElementById("lipsyncRateNote");
    if (lsRate) lsRate.textContent = lsPerSec;
    var lsCostNote = document.getElementById("lipsyncCostNote");
    if (lsCostNote) {
        if (typeof totalDuration === "number" && totalDuration > 0) {
            var lsCost = Math.max(1, Math.round(totalDuration * lsPerSec));
            lsCostNote.textContent = "(" + lsCost + " credits)";
        } else {
            lsCostNote.textContent = "";
        }
    }
}
async function fetchUsage() {
    const box = document.getElementById("usageBox");
    if (!box) return;
    if (!currentJobId) { box.classList.add("hidden"); return; }
    try {
        const res = await fetch(`/api/usage/${currentJobId}`);
        if (!res.ok) throw new Error("na");
        const u = await res.json();
        const used = Number(u.credits_charged);
        if (!isFinite(used) || used <= 0) { box.classList.add("hidden"); return; }
        box.classList.remove("hidden");
        const perMin = Number(u.credits_per_minute);
        const perMinText = (isFinite(perMin) && perMin > 0)
            ? (window.currentLang === "ar"
                ? ` (نحو ${perMin.toLocaleString()} رصيدًا لكل دقيقة منتهية)`
                : ` (about ${perMin.toLocaleString()} per finished minute)`)
            : "";
        box.innerHTML = (window.currentLang === "ar" ? "الرصيد المستخدم في هذه الدبلجة: " : "Credits used for this dubbing: ")
            + `<strong>${used.toLocaleString()}</strong>${perMinText}`;
    } catch (e) { box.classList.add("hidden"); }
}

async function geminiTextCall(key, prompt) {
    let lastErr = "";
    for (const m of GEMINI_TEXT_MODELS) {
        try {
            const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${m}:generateContent?key=${key}`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    contents: [{ parts: [{ text: prompt }] }],
                    generationConfig: { responseMimeType: "application/json" }
                })
            });
            if (!res.ok) { lastErr = `HTTP ${res.status}`; continue; }
            const data = await res.json();
            const txt = data && data.candidates && data.candidates[0] && data.candidates[0].content
                && data.candidates[0].content.parts && data.candidates[0].content.parts[0]
                ? data.candidates[0].content.parts[0].text : null;
            if (txt) return txt;
            lastErr = "empty response";
        } catch (e) { lastErr = e.message; }
    }
    throw new Error(lastErr || "Text engine call failed");
}
function stripFences(t) {
    t = String(t).trim();
    if (t.startsWith("```")) t = t.split("\n").slice(1).join("\n");
    if (t.endsWith("```")) t = t.replace(/```$/, "");
    return t.trim();
}
async function addTashkeel() {
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!geminiKey) { notify("error", "Translation is temporarily unavailable. Please try again later."); return; }
    const targets = segmentsData.filter(s => (s.arabic_text || "").trim().length > 0 && !s.locked);
    if (!targets.length) { notify("error", "No unlocked Arabic text found. Locked lines are skipped."); return; }
    notify("info", "Adding tashkeel to " + targets.length + " unlocked line(s)...");
    const items = targets.map(s => ({ segment_id: s.segment_id, arabic_text: s.arabic_text }));
    const prompt = "You are an Arabic diacritization (tashkeel) engine.\nAdd full, correct Arabic tashkeel (harakat) to each text below.\nSTRICT RULES:\n- Do NOT translate.\n- Do NOT change, add, remove, or reorder any words.\n- Keep punctuation exactly as is.\n- Return ONLY valid JSON array: [{\"segment_id\": \"...\", \"arabic_text\": \"...\"}]\nTexts:\n" + JSON.stringify(items, null, 1);
    try {
        const txt = await geminiTextCall(geminiKey, prompt);
        const arr = JSON.parse(stripFences(txt));
        let done = 0;
        (Array.isArray(arr) ? arr : []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg && item.arabic_text) { seg.arabic_text = item.arabic_text; done++; }
        });
        renderTable();
        notify("success", "Tashkeel added to " + done + " unlocked line(s). Locked lines untouched.");
    } catch (e) {
        notify("error", "Tashkeel failed: " + e.message);
    }
}

function stopRowPreview() {
    if (previewAudio) { try { previewAudio.pause(); } catch (e) {} previewAudio = null; }
    if (previewBtnCurrent) { previewBtnCurrent.textContent = "▶"; previewBtnCurrent = null; }
}
function previewRow(i, btn) {
    if (!currentJobId) { notify("error", "Transcribe or load a project first."); return; }
    if (previewAudio && previewBtnCurrent === btn) { stopRowPreview(); return; }
    stopRowPreview();
    const seg = segmentsData[i];
    let playStart = seg.start, playEnd = seg.end;
    if (!seg.locked && originalSegments.length > 0) {
        const toks = normalizeTokens(seg.text);
        if (toks.length > 0) {
            const cands = findCandidates(toks, buildTokenTimeline(), seg.start);
            if (cands.length > 0) {
                playStart = cands[0].start; playEnd = cands[0].end;
                if (Math.abs(playStart - seg.start) > 0.3 || Math.abs(playEnd - seg.end) > 0.3)
                    notify("info", `Preview plays matched audio ${playStart.toFixed(2)}–${playEnd.toFixed(2)} (row shows ${seg.start}–${seg.end}). Run ✨ Auto-Fix to correct the row.`);
            }
        }
    }
    const a = new Audio(`/api/source/${currentJobId}`);
    previewAudio = a; previewBtnCurrent = btn; btn.textContent = "⏸";
    const startPlaying = () => { try { a.currentTime = Math.max(0, playStart); } catch (e) {} a.play().catch(err => { notify("error", "Preview playback failed: " + err.message); stopRowPreview(); }); };
    if (a.readyState >= 1) startPlaying(); else a.addEventListener("loadedmetadata", startPlaying, { once: true });
    a.addEventListener("timeupdate", () => { if (a.currentTime >= playEnd) stopRowPreview(); });
    a.addEventListener("error", () => { notify("error", "Preview unavailable: source audio not found."); stopRowPreview(); }, { once: true });
}

function secFromStamp(t) { const m = String(t).trim().match(/(\d+):(\d+):(\d+)[,.](\d+)/); if (!m) return 0; return parseInt(m[1]) * 3600 + parseInt(m[2]) * 60 + parseInt(m[3]) + parseInt(m[4]) / 1000; }
function parseSRT(text) { const cues = []; text.replace(/\r/g, "").split(/\n\s*\n/).forEach(b => { const lines = b.split("\n").filter(l => l.trim() !== ""); if (lines.length < 2) return; const ti = lines.findIndex(l => l.includes("-->")); if (ti < 0) return; const p = lines[ti].split("-->"); if (p.length < 2) return; cues.push({ start: secFromStamp(p[0]), end: secFromStamp(p[1]), text: lines.slice(ti + 1).join(" ") }); }); return cues; }
function parseSBV(text) { const cues = []; text.replace(/\r/g, "").split(/\n\s*\n/).forEach(b => { const lines = b.split("\n").filter(l => l.trim() !== ""); if (lines.length < 2) return; const m = lines[0].match(/^([^,]+),([^,]+)$/); if (!m) return; cues.push({ start: secFromStamp(m[1]), end: secFromStamp(m[2]), text: lines.slice(1).join(" ") }); }); return cues; }
// Import a subtitle in the video's original language of this video (see subs_align.py on the server). The words of the subtitle are matched
// with the words of the transcript, so a subtitle of a whole film, or one on another clock, works: only the part that
// belongs to this video is used and the rest is ignored. The subtitle's wording replaces what the AI heard.
function subsText(en, ar) { return window.currentLang === "ar" ? ar : en; }
// A loading panel (the Lisan spinner and a short text) for waits of a few seconds, so the page never looks frozen.
// It blocks clicks while it is shown so the same action cannot be started twice. Always call hideBusy() in a finally.
var _busyCount = 0;
function showBusy(en, ar) {
    _busyCount++;
    var box = document.getElementById("busyOverlay");
    if (!box) {
        box = document.createElement("div"); box.id = "busyOverlay"; box.setAttribute("role", "status");
        box.style.cssText = "position:fixed;inset:0;z-index:99990;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;background:rgba(15,23,42,.45);";
        var card = document.createElement("div");
        card.style.cssText = "background:#fff;color:#1a237e;border-radius:14px;padding:22px 30px;display:flex;flex-direction:column;align-items:center;gap:8px;box-shadow:0 10px 40px rgba(0,0,0,.3);max-width:80vw;text-align:center;";
        var pic = document.createElement("picture");
        var src = document.createElement("source"); src.srcset = "/static/loading-spinner.webp"; src.type = "image/webp";
        var img = document.createElement("img"); img.src = "/static/loading-spinner.gif"; img.alt = ""; img.style.cssText = "width:70px;height:70px;display:block;";
        pic.appendChild(src); pic.appendChild(img);
        var txt = document.createElement("div"); txt.id = "busyOverlayText"; txt.style.cssText = "font-weight:700;font-size:15px;";
        card.appendChild(pic); card.appendChild(txt); box.appendChild(card); document.body.appendChild(box);
    }
    document.getElementById("busyOverlayText").textContent = subsText(en, ar);
    box.style.display = "flex";
}
function hideBusy() {
    _busyCount = Math.max(0, _busyCount - 1);
    var box = document.getElementById("busyOverlay");
    if (box && !_busyCount) box.style.display = "none";
}
const SUBS_REASON_AR = {
    empty: "ملف الترجمة فارغ.",
    too_big: "ملف الترجمة كبير جدًا. يجب أن يكون ملف ترجمة عاديًا لفيلم أو فيديو واحد.",
    no_cues: "لا يبدو هذا ملف ترجمة. اختر ملفًا بصيغة ‎.srt أو ‎.vtt أو ‎.sbv أو ‎.ass.",
    arabic: "هذه الترجمة بالعربية. اختر ترجمة بنفس لغة الفيديو الأصلي.",
    no_match: "لم نجد كلام هذا الفيديو في ملف الترجمة، لذلك لم يتغير شيء. تأكد أنه ترجمة بنفس لغة الفيديو الأصلي."
};
async function importSubs(evt) {
    const f = evt.target.files[0]; evt.target.value = "";
    if (!f) return;
    if (!segmentsData.length) { notify("error", subsText("There are no lines yet. Transcribe your video first, then import the subtitle.", "لا توجد أسطر بعد. فرّغ الفيديو أولًا ثم استورد الترجمة.")); return; }
    let text = "";
    try { text = await LisanDialog.readSubtitle(f); }
    catch (e) { notify("error", subsText("We couldn't read that file.", "تعذّرت قراءة هذا الملف.")); return; }
    const choice = { mode: "auto", add_missed: true };     // always the "Smart" way, no question asked (the choice box is still in dialogs.js)
    notify("info", subsText("Matching the subtitle with your transcript...", "جارٍ مطابقة الترجمة مع النص..."));
    let res, data;
    try {
        res = await fetch("/api/subs/align", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ source_language: currentSourceLanguage, text: text, filename: f.name, mode: choice.mode, add_missed: choice.add_missed, segments: segmentsData }) });
        data = await res.json();
    } catch (e) { notify("error", subsText("The connection failed. Please try again.", "فشل الاتصال. حاول مرة أخرى.")); return; }
    if (!res.ok || !data || !data.ok) {
        const why = (data && data.reason) || "";
        notify("error", window.currentLang === "ar" && SUBS_REASON_AR[why] ? SUBS_REASON_AR[why] : ((data && data.error) || subsText("We couldn't use this subtitle file.", "تعذّر استخدام ملف الترجمة هذا.")));
        return;
    }
    window._subsUndo = JSON.parse(JSON.stringify(segmentsData));
    segmentsData = data.segments;
    segmentsData.sort((a, b) => a.start - b.start);
    renderTable();
    const u = document.getElementById("subsUndoBtn"); if (u) u.classList.remove("hidden");
    const r = data.report || {};
    const en = [], ar = [];
    en.push((r.changed || 0) + " line(s) corrected from the subtitle"); ar.push("صُحّح " + (r.changed || 0) + " سطرًا من الترجمة");
    if (r.split) { en.push(r.split + " extra line(s) made from lines with more than one speaker"); ar.push("أُنشئ " + r.split + " سطرًا إضافيًا من أسطر فيها أكثر من متحدث"); }
    if (r.added) { en.push(r.added + " line(s) the AI hadn't heard were added"); ar.push("أُضيف " + r.added + " سطرًا لم يسمعه الذكاء الاصطناعي"); }
    let msgEn = "Subtitle used: " + en.join(", ") + ".", msgAr = "تم استخدام الترجمة: " + ar.join("، ") + ".";
    if (r.unmatched) { msgEn += " " + r.unmatched + " line(s) found no match and were left as they were."; msgAr += " " + r.unmatched + " سطرًا لم يجد مطابقة فبقي كما هو."; }
    if (r.locked_skipped) { msgEn += " " + r.locked_skipped + " locked line(s) were not touched."; msgAr += " لم تُمَسّ " + r.locked_skipped + " أسطر مقفلة."; }
    if (r.missed && !r.added) { msgEn += " " + r.missed + " subtitle line(s) inside your video had no speech in the transcript and could not be added."; msgAr += " " + r.missed + " سطرًا من الترجمة داخل الفيديو ليس له كلام في النص وتعذّرت إضافته."; }
    if (r.ignored_cues > 0) { msgEn += " " + r.ignored_cues + " subtitle line(s) outside your video were ignored."; msgAr += " تم تجاهل " + r.ignored_cues + " سطرًا من الترجمة خارج الفيديو."; }
    if (r.arabic_stale) { msgEn += " " + r.arabic_stale + " of the corrected line(s) already had an Arabic translation: press Auto Translate to update them."; msgAr += " " + r.arabic_stale + " من الأسطر المصحّحة لها ترجمة عربية سابقة: اضغط الترجمة التلقائية لتحديثها."; }
    notify("success", subsText(msgEn, msgAr));
}
function undoSubs() {
    if (!window._subsUndo) return;
    const run = () => {
        segmentsData = window._subsUndo; window._subsUndo = null;
        renderTable();
        const u = document.getElementById("subsUndoBtn"); if (u) u.classList.add("hidden");
        notify("success", subsText("The subtitle import was undone.", "تم التراجع عن استيراد الترجمة."));
    };
    LisanDialog.confirm(subsText("Undo the subtitle import? Any changes you made to the lines since then will be lost.", "التراجع عن استيراد الترجمة؟ ستضيع أي تعديلات أجريتها على الأسطر منذ ذلك الحين."), { okText: subsText("Undo", "تراجع") }).then(ok => { if (ok) run(); });
}
function fmtSRT(sec) { sec = Math.max(0, sec); const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60), ms = Math.round((sec - Math.floor(sec)) * 1000); return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`; }
function fmtSBV(sec) { sec = Math.max(0, sec); const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60), ms = Math.round((sec - Math.floor(sec)) * 1000); return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(ms).padStart(3, "0")}`; }
function downloadText(filename, text) { const blob = new Blob([text], { type: "text/plain;charset=utf-8" }); const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = filename; document.body.appendChild(a); a.click(); document.body.removeChild(a); URL.revokeObjectURL(a.href); }
function exportSRT() { const rows = segmentsData.slice().sort((a, b) => a.start - b.start); let out = "", n = 0; rows.forEach(s => { const t = (s.arabic_text || "").trim() || (s.text || "").trim(); if (!t) return; n++; out += `${n}\n${fmtSRT(s.start)} --> ${fmtSRT(s.end)}\n${t}\n\n`; }); if (!n) { notify("error", "Nothing to export."); return; } downloadText("dubbed_subtitles.srt", out); notify("success", "SRT exported."); }
function exportSBV() { const rows = segmentsData.slice().sort((a, b) => a.start - b.start); let out = "", n = 0; rows.forEach(s => { const t = (s.arabic_text || "").trim() || (s.text || "").trim(); if (!t) return; n++; out += `${fmtSBV(s.start)},${fmtSBV(s.end)}\n${t}\n\n`; }); if (!n) { notify("error", "Nothing to export."); return; } downloadText("dubbed_subtitles.sbv", out); notify("success", "SBV exported."); }

function shortWaqfMode(mode) {
    return ["auto", "stop", "join"].indexOf(mode) >= 0 ? mode : "auto";
}
function saveProject() {
    downloadText("dubbing_project.json", JSON.stringify({
        app: "ai-dubbing-mvp", version: 1, job_id: currentJobId, source_language: currentSourceLanguage, total_duration: totalDuration, is_video: isVideoUpload,
        segments: segmentsData.map(s => Object.assign({}, s, { waqf: shortWaqfMode(s.waqf) })), original_segments: originalSegments,
        speech_removals: window.LisanSpeechRemoval ? LisanSpeechRemoval.projectData(currentJobId) : [],
        speaker_voices: speakerVoices, speaker_voice_names: speakerVoiceNames,
        speaker_choices: speakerChoices, cloned_by_speaker: clonedBySpeaker
    }, null, 2));
    notify("success", "Project saved to JSON.");
}
function loadProjectFile(evt) {
    const f = evt.target.files[0]; if (!f) return;
    const reader = new FileReader();
    const fileError = () => notify("error", subsText("This project file could not be opened; choose another saved Lisan AI project (.json).", "تعذّر فتح ملف المشروع؛ اختر ملف مشروع محفوظًا آخر من Lisan AI بصيغة .json."));
    reader.onerror = fileError;
    reader.onload = () => {
        try {
            const p = JSON.parse(String(reader.result));
            if (!p || !Array.isArray(p.segments) || p.segments.some(s => !s || typeof s !== "object" || Array.isArray(s))) throw new Error("Bad project file");
            var restoredRemovals = window.LisanSpeechRemoval ? LisanSpeechRemoval.copy(p.speech_removals || []) : [];
            currentSourceLanguage = LisanSource.normalise(p.source_language);
            var originalLanguageSelect = document.getElementById("sourceLanguage");
            if (originalLanguageSelect) originalLanguageSelect.value = currentSourceLanguage;
            segmentsData = p.segments.map(s => ({ segment_id: s.segment_id || ("seg_" + Math.random().toString(36).slice(2, 8)), start: Number(s.start) || 0, end: Number(s.end) || 0, speaker: s.speaker || "Speaker 1", gender: s.gender || "male", emotion: s.emotion || "neutral", text: s.text || "", arabic_text: s.arabic_text || "", locked: !!s.locked, tempo_mode: s.tempo_mode || "excellent", waqf: shortWaqfMode(s.waqf), words: Array.isArray(s.words) ? s.words : [], emotion_set: !!s.emotion_set, acting_ai: typeof s.acting_ai === "string" ? s.acting_ai : "", acting_user: typeof s.acting_user === "string" ? s.acting_user : "", acting_user_note: typeof s.acting_user_note === "string" ? s.acting_user_note : "" }));
            originalSegments = Array.isArray(p.original_segments) ? p.original_segments : [];
            speakerVoices = p.speaker_voices || {};
            speakerVoiceNames = p.speaker_voice_names || {};
            speakerChoices = p.speaker_choices || {};
            clonedBySpeaker = p.cloned_by_speaker || {};
            if (p.job_id) currentJobId = p.job_id;
            if (window.LisanSpeechRemoval && Object.prototype.hasOwnProperty.call(p, "speech_removals")) LisanSpeechRemoval.remember(currentJobId, restoredRemovals);
            if (Number(p.total_duration) > 0) totalDuration = Number(p.total_duration);
            isVideoUpload = !!p.is_video;
            renderTable(); renderSpeakerVoices();
            // Step 1 remains visible for media upload
            ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(id => document.getElementById(id).classList.remove("hidden"));
            document.getElementById("attachMediaSection").classList.remove("hidden");
            projectWasLoaded = true;
            notify("success", "Project loaded. Please upload the matching audio/video file to enable preview, re-speak, and other functions.");
            workspaceHasMedia = false;
            showMediaBanner();
            fetchUsage(); updateBadges();
            validateClonedVoicesAfterLoad();
        } catch (e) { fileError(); }
    };
    try { reader.readAsText(f); } catch (e) { fileError(); }
    evt.target.value = "";
}

// Cloned/custom voices are deleted from the voice account automatically (they're
// meant to be ephemeral). A project saved before that cleanup still points to those
// old voice_ids, so after loading a project we re-check each "cloned" speaker against
// the account's current voice list and clear any that no longer exist — this makes the
// existing "No voice for: ..." check in generateAudio() catch it before generation,
// instead of the server erroring out mid-generation with a raw voice_not_found error.
async function validateClonedVoicesAfterLoad() {
    var speakersWithClone = Object.keys(clonedBySpeaker || {}).filter(function (sp) { return clonedBySpeaker[sp]; });
    if (!speakersWithClone.length) return;
    try {
        var res = await fetch("/api/voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        var data = await res.json();
        if (!data || !Array.isArray(data.voices)) return; // couldn't verify right now — leave assignments as-is
        var validIds = {};
        data.voices.forEach(function (v) { validIds[v.voice_id] = true; });
        var invalidSpeakers = [];
        speakersWithClone.forEach(function (sp) {
            if (!validIds[clonedBySpeaker[sp]]) {
                invalidSpeakers.push(sp);
                delete clonedBySpeaker[sp];
                delete speakerVoices[sp];
                delete speakerVoiceNames[sp];
                delete speakerChoices[sp];
            }
        });
        if (invalidSpeakers.length) {
            if (typeof renderSpeakerVoices === "function") renderSpeakerVoices();
            if (typeof updateBadges === "function") updateBadges();
            notify("error", "🎙️ The cloned voice(s) for " + invalidSpeakers.join(", ") + " are no longer available. Re-clone in Step 3.5 or pick a voice in Step 4 before generating.");
        }
    } catch (e) { /* offline or API hiccup — leave assignments as-is rather than block the user */ }
}


async function attachMedia(input) {
    const file = input.files[0];
    if (!file) return;

    // Same client-side pre-checks startTranscribe() does -- instant feedback
    // instead of uploading a doomed file first and finding out from the
    // server's response. The server enforces these for real (see
    // /api/attach_media in main.py); this just avoids the wasted upload.
    if (file.size > MAX_UPLOAD_BYTES) {
        notify("error", "File too large (" + (file.size / 1048576).toFixed(0) + " MB). The limit is 50 MB — please trim or compress it first.");
        input.value = "";
        return;
    }
    const attachDur = await probeFileDuration(file);
    if (attachDur !== null && attachDur < MIN_DURATION_SEC) {
        notify("error", "This clip is only " + attachDur.toFixed(1) + " seconds long. The minimum is " + MIN_DURATION_SEC + " seconds.");
        input.value = "";
        return;
    }
    if (attachDur !== null && attachDur > MAX_DURATION_SEC) {
        notify("error", "This clip is " + Math.round(attachDur) + " seconds long. The maximum is 30 seconds — please trim it first.");
        input.value = "";
        return;
    }

    const form = new FormData();
    form.append("file", file);
    form.append("source_language", currentSourceLanguage);

    const label = document.getElementById("fileUploadText");
    if (label) {
        const sizeMB = (file.size / (1024 * 1024)).toFixed(1);
        label.textContent = file.name + " (" + sizeMB + " MB)";
    }

    const pf = document.getElementById("progressFill");
    const pt = document.getElementById("progressText");
    if (pf) pf.style.width = "0%";
    if (pt) pt.textContent = "Uploading... 0%";
    document.getElementById("progressSection").classList.remove("hidden");

    try {
        const data = await new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            xhr.open("POST", "/api/attach_media");
            xhr.upload.onprogress = function (e) {
                if (e.lengthComputable && pf && pt) {
                    const pct = Math.round((e.loaded / e.total) * 100);
                    pf.style.width = pct + "%";
                    pt.textContent = "Uploading... " + pct + "%";
                }
            };
            xhr.upload.onload = function () {
                if (pf) pf.style.width = "100%";
                if (pt) pt.textContent = "Processing media...";
            };
            xhr.onload = function () {
                try { resolve(JSON.parse(xhr.responseText)); }
                catch (e) { reject(new Error("Bad server response")); }
            };
            xhr.onerror = function () { reject(new Error("Network error during upload")); };
            xhr.send(form);
        });

        if (data.job_id) {
            currentJobId = data.job_id;
            isVideoUpload = data.is_video;
            workspaceHasMedia = true;
            if (pt) pt.textContent = "Upload complete.";

            // Hide the attach section
            document.getElementById("attachMediaSection").classList.add("hidden");
            // The "no media on server" warning no longer applies now that media is attached
            if (typeof hideMediaBanner === "function") hideMediaBanner();

            // Show success
            notify("success", "Media attached successfully. All functions are now enabled.");

            // Update UI state
            updateBadges();
        } else {
            notify("error", "Failed to attach media: " + (data.error || "Unknown error"));
        }
    } catch (e) {
        notify("error", "Failed to attach media: " + e.message);
    } finally {
        document.getElementById("progressSection").classList.add("hidden");
        input.value = "";
    }
}


async function startTranscribe() {
    const file = document.getElementById("audioFile").files[0];
    if (!file) { notify("error", "Choose an audio or video file."); return; }
    const form = new FormData();
    form.append("file", file);
    currentSourceLanguage = LisanSource.normalise(document.getElementById("sourceLanguage") && document.getElementById("sourceLanguage").value);
    form.append("source_language", currentSourceLanguage);
    form.append("speaker_count", document.getElementById("speakerCount").value);
    form.append("hf_token", document.getElementById("hfToken").value.trim());
    document.getElementById("progressSection").classList.remove("hidden");
    notify("info", "Uploading and starting transcription...");
    const res = await fetch("/api/transcribe", { method: "POST", body: form });
    const data = await res.json();
    currentJobId = data.job_id; originalSegments = [];
    speakerVoices = {}; speakerVoiceNames = {}; speakerChoices = {}; clonedBySpeaker = {};
    voicePools = { male: [], female: [] };
    if (transcribePollTimer) clearInterval(transcribePollTimer);
    transcribePollTimer = setInterval(checkTranscribeProgress, 1000);
}
async function checkTranscribeProgress() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/${currentJobId}`);
    const data = await res.json();
    const fill = document.getElementById("progressFill");
    fill.style.width = data.percent + "%";
    fill.textContent = data.percent + "%" + (data.status_text ? " — " + data.status_text : "");
    if (data.is_video !== undefined) isVideoUpload = data.is_video;
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(transcribePollTimer);
        segmentsData = data.segments;
        segmentsData.forEach(s => { s.start = Number(Number(s.start).toFixed(2)); s.end = Number(Number(s.end).toFixed(2)); s.locked = false; });
        originalSegments = JSON.parse(JSON.stringify(segmentsData));
        totalDuration = data.full_duration || 0;
        let message = "Transcription complete.";
        if (data.detected_speakers > 0) message += ` Detected speakers: ${data.detected_speakers}.`;
        if (data.warning) notify("error", "⚠️ " + data.warning);
        notify("success", message + " Use 🔒 to protect lines from Auto-Fix, Translate and Tashkeel.");
        renderTable(); renderSpeakerVoices();
        ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(id => document.getElementById(id).classList.remove("hidden"));
        updateBadges(); fetchUsage();
    }
    if (data.status === "error") { clearInterval(transcribePollTimer); notify("error", data.error); }
}

function renderTable() {
    const tbody = document.querySelector("#segmentsTable tbody");
    tbody.innerHTML = "";
    segmentsData.forEach((seg, i) => tbody.appendChild(createRow(seg, i)));
    updateBadges();
}
function toggleLock(i) {
    segmentsData[i].locked = !segmentsData[i].locked;
    renderTable();
    notify("info", segmentsData[i].locked ? "Line locked: Auto-Fix, Translate and Tashkeel will skip it." : "Line unlocked.");
}
function insertSegmentAfter(i) {
    const cur = segmentsData[i]; if (!cur) return;
    const next = segmentsData[i + 1];
    let start = cur.end, end = start + 3;
    if (next && next.start > start + 0.5) end = next.start;
    segmentsData.splice(i + 1, 0, { segment_id: "manual_" + Date.now(), start: Number(start.toFixed(2)), end: Number(end.toFixed(2)), speaker: cur.speaker, gender: cur.gender, emotion: cur.emotion, text: "", arabic_text: "", locked: false, tempo_mode: cur.tempo_mode || "excellent" });
    renderTable(); renderSpeakerVoices();
    notify("info", "Manual line inserted. Enter its start and end times manually for precise placement.");
}
// ===== Internal-pause detection (auto-suggest a segment split) =====
// Whisper sometimes groups two natural spoken phrases -- with a real pause
// between them -- into a single segment (its segment boundaries don't
// always land on every silence). A Segment here only has one start/end/
// text, so that internal pause has nowhere to live: the Arabic translation
// gets generated as one continuous line and TTS renders it as one fluent
// utterance stretched across the whole slot, and the pause is gone. This
// looks at the word-level timestamps Whisper already returns per segment
// (segment.words, set in whisper_service.py's transcribe_worker) to find
// a gap between two consecutive words big enough to be a real pause rather
// than normal word-to-word spacing, so the row can offer to split there.
//
// 0.6s -- ordinary fluent speech (including a quick breath or a comma)
// usually has well under 0.5s between words, so this stays clear of that
// and only catches a real, deliberate beat. (Was 0.45s; raised after that
// setting caught too many ordinary breathing/comma pauses in real testing
// and produced far more splits than were actually wanted.) Only used as a
// last resort now, when a segment has no audio-measured pause_gaps at all
// -- see detectInternalPause below for why that's the primary signal.
const INTERNAL_PAUSE_THRESHOLD_SEC = 0.6;

// Decides where to cut a segment, given a real, audio-measured silence
// window for it (gapStart/gapEnd -- ffmpeg's silencedetect, independent of
// Whisper entirely). Returns the index of the last word that belongs
// BEFORE the pause, or -1 if no word clearly does.
//
// Real clips have shown Whisper's own per-word timestamps getting
// unreliable right around a genuine pause, and not in just one direction:
// the last word before a pause can have its END overrun into the silence;
// a word can straddle the ENTIRE pause, starting before it and ending
// after; and a word can have its START bleed backward, landing before the
// pause even though it's actually spoken after it. Patching each of those
// as its own special case doesn't scale -- comparing every word to the
// pause as a whole window, using its MIDPOINT rather than either single
// edge, handles all of them the same way: a word whose midpoint still
// falls inside the real silence is never trusted as being cleanly on
// either side of it, no matter which of its own edges is the one that
// drifted. Once a later word's midpoint is clearly past the pause, the
// boundary can't move any further -- so a bad backward-bled START on a
// word that's actually after the pause can't override a good, earlier
// boundary the way a simpler "word.start < gapStart" check could.
function classifyPauseBoundary(words, gapStart, gapEnd) {
    var idx = -1;
    for (var m = 0; m < words.length - 1; m++) {
        var mid = (words[m].start + words[m].end) / 2;
        if (mid < gapStart) {
            idx = m;
        } else if (mid <= gapEnd) {
            // Straddles the real pause too much to trust either way --
            // don't let it move the boundary, but keep scanning in case
            // a clean "before" word still follows (rare, but cheap to allow).
            continue;
        } else {
            break; // clearly past the pause -- nothing later can be "before" it
        }
    }
    return idx;
}

function detectInternalPause(seg) {
    var words = seg && seg.words;
    if (!words || words.length < 2) return null;
    // If the segment's start/end were hand-edited since transcription, the
    // word timestamps below no longer describe this row reliably -- don't
    // suggest a split from stale data.
    if (Math.abs(words[0].start - seg.start) > 0.5) return null;
    if (Math.abs(words[words.length - 1].end - seg.end) > 0.5) return null;

    // Ground truth first: the backend measures real silence directly from
    // the audio for each segment (seg.pause_gaps, via ffmpeg's
    // silencedetect) -- that's far more trustworthy than anything inferred
    // purely from Whisper's own word timings, which is exactly the part of
    // its output that keeps turning out to be unreliable near a pause (see
    // classifyPauseBoundary above). Only consider gaps that actually fall
    // inside THIS segment's own start/end -- pause_gaps isn't
    // re-partitioned word-by-word when a segment splits (see
    // autoSplitAllPauses), so a stale gap belonging to a sibling piece must
    // never be allowed to trigger another split here.
    var gaps = seg.pause_gaps;
    if (gaps && gaps.length) {
        var widest = null;
        for (var g = 0; g < gaps.length; g++) {
            if (gaps[g].start < seg.start - 0.05 || gaps[g].end > seg.end + 0.05) continue;
            if (!widest || (gaps[g].end - gaps[g].start) > (widest.end - widest.start)) widest = gaps[g];
        }
        if (widest) {
            var idx = classifyPauseBoundary(words, widest.start, widest.end);
            if (idx >= 0 && idx < words.length - 1) {
                return { index: idx, gap: widest.end - widest.start, usedGap: widest };
            }
        }
    }

    // Fallback: no usable audio-measured gap for this segment at all
    // (ffmpeg failed, or nothing it found lines up inside these bounds) --
    // the raw gap between consecutive words is the only signal left.
    //
    // Never use it, though, on a piece that already came out of a previous
    // auto-split (seg._autoSplitChild). Real clip proof of why: a segment
    // with ONE true pause -- "The stewardess said <pause> both pilots." --
    // got correctly cut there using the real measured silence, but the
    // silence was long enough that Whisper's own word timing inside it
    // still showed a big leftover gap between "both" and "pilots." (its
    // recorded word for "both" ends well before the real silence does).
    // That leftover word-timing gap isn't a SECOND real pause -- it's just
    // residue of the exact same measured silence that already produced
    // this split -- but the raw fallback below can't tell the difference
    // and split "both" | "pilots." apart on it anyway. Once ground truth
    // has already explained a segment's silence, only more ground truth
    // (another real, distinct pause_gaps entry) should be allowed to
    // justify splitting it further.
    if (seg._autoSplitChild) return null;
    var best = null;
    for (var k = 0; k < words.length - 1; k++) {
        var gap = words[k + 1].start - words[k].end;
        if (gap >= INTERNAL_PAUSE_THRESHOLD_SEC && (!best || gap > best.gap)) {
            best = { index: k, gap: gap };
        }
    }
    return best;
}

// Runs once, right after a fresh transcription lands (before the user has
// touched anything), and silently splits every line that has a detected
// internal pause -- no button, no manual step. Returns how many splits it
// made, for the "Auto-split N line(s)..." note in the completion toast.
function autoSplitAllPauses() {
    var splitCount = 0;
    var i = 0;
    while (i < segmentsData.length) {
        var seg = segmentsData[i];
        var pause = detectInternalPause(seg);
        // Kept on permanently (console only, no UI, negligible cost) so a
        // wrong split can be diagnosed from a pasted console log alone,
        // without needing a code change first just to capture the data.
        if (seg && seg.words && seg.words.length > 1) {
            try {
                console.log("[pause-detect] seg " + i + " \"" + seg.text + "\" pause=" +
                    JSON.stringify(pause) + " pause_gaps=" + JSON.stringify(seg.pause_gaps || []) +
                    " words=" + JSON.stringify(seg.words.map(function (w) { return { w: (w.word || "").trim(), s: w.start, e: w.end }; })));
            } catch (e) { /* never let logging break the split */ }
        }
        if (!pause) { i++; continue; }
        var words = seg.words;
        var originalEnd = seg.end;
        var firstWords = words.slice(0, pause.index + 1);
        var secondWords = words.slice(pause.index + 1);
        var firstText = firstWords.map(function (w) { return (w.word || "").trim(); }).join(" ").trim();
        var secondText = secondWords.map(function (w) { return (w.word || "").trim(); }).join(" ").trim();
        var newFirstEnd = Number(firstWords[firstWords.length - 1].end.toFixed(2));
        var newSecondStart = Number(secondWords[0].start.toFixed(2));

        // The backend's audio-measured pause_gaps belonged to the WHOLE
        // original segment -- split it between the two new halves by where
        // each gap actually falls, so a leftover gap from further down the
        // line can never be mistaken for another pause inside the (now
        // shorter) first half on a later pass through this same loop.
        // The gap that actually triggered THIS split (pause.usedGap, when
        // the fallback path found it) is explicitly dropped from both sides
        // first and unconditionally -- on a clip where one word's own
        // timestamp overran across the whole pause, that gap could still
        // land inside the new first half's range by the filters below and
        // fire a second, spurious split using the same silence that was
        // just used.
        var allGaps = (seg.pause_gaps || []).filter(function (g) {
            return !(pause.usedGap && g.start === pause.usedGap.start && g.end === pause.usedGap.end);
        });
        var firstGaps = allGaps.filter(function (g) { return g.end <= newFirstEnd + 0.05; });
        var secondGaps = allGaps.filter(function (g) { return g.start >= newSecondStart - 0.05; });

        // Same split-by-position treatment for the VAD suspect-gap flags
        // (seg.suspect_gaps, set by the backend's flag_suspect_word_gaps):
        // each flagged gap belonged to the whole original segment, so it
        // has to follow whichever half its own start/end actually falls
        // into, or a flag could end up attached to a half that no longer
        // contains the words it was about.
        var allSuspects = seg.suspect_gaps || [];
        var firstSuspects = allSuspects.filter(function (g) { return g.end <= newFirstEnd + 0.05; });
        var secondSuspects = allSuspects.filter(function (g) { return g.start >= newSecondStart - 0.05; });

        // Mutate the original row into the first half...
        seg.end = newFirstEnd;
        seg.text = firstText;
        seg.words = firstWords;
        seg.arabic_text = "";
        seg.locked = false;
        seg._autoSplitChild = true; // see the comment on that check in detectInternalPause
        if (firstGaps.length) { seg.pause_gaps = firstGaps; } else { delete seg.pause_gaps; }
        if (firstSuspects.length) { seg.suspect_gaps = firstSuspects; } else { delete seg.suspect_gaps; }

        // ...and insert the second half right after it, using the real
        // measured gap as the boundary so the pause is actually preserved.
        // end stays at the ORIGINAL segment's end (captured before the
        // mutation above), not the last word's own end, so it still lines
        // up with whatever segment (if any) comes right after this one.
        var secondSeg = {
            segment_id: "split_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6),
            start: newSecondStart,
            end: Number(originalEnd.toFixed(2)),
            speaker: seg.speaker, gender: seg.gender, emotion: seg.emotion,
            text: secondText, arabic_text: "", locked: false,
            tempo_mode: seg.tempo_mode || "excellent",
            words: secondWords,
            _autoSplitChild: true, // see the comment on that check in detectInternalPause
        };
        if (secondGaps.length) secondSeg.pause_gaps = secondGaps;
        if (secondSuspects.length) secondSeg.suspect_gaps = secondSuspects;
        segmentsData.splice(i + 1, 0, secondSeg);
        splitCount++;
        // Re-check index i again (don't advance) -- the first half may
        // itself still contain another pause if the original line had
        // more than one. Once it's clean, the loop naturally moves on to
        // the second half at i+1 and checks that too.
    }
    return splitCount;
}

function deleteSegment(i) {
    LisanDialog.confirm("Delete this segment?", { okText: "Delete", danger: true }).then(function (ok) {
        if (!ok) return;
        segmentsData.splice(i, 1); cleanUnusedSpeakerVoices(); renderTable(); renderSpeakerVoices();
    });
}
function cleanUnusedSpeakerVoices() {
    const active = new Set(segmentsData.map(s => s.speaker));
    Object.keys(speakerVoices).forEach(n => { if (!active.has(n)) { delete speakerVoices[n]; delete speakerVoiceNames[n]; delete speakerChoices[n]; delete clonedBySpeaker[n]; } });
}

// ===== Step 1.5 speaker count/names -> Step 2 dropdown options =====
// Pure helper: reads the two Step 1.5 inputs and returns the name list they imply
// (named speakers first, then "Speaker N" for any remaining count). Does NOT look
// at segmentsData, so it's safe to call before or after transcription.
function computeSpeakerNamesFromInputs() {
    var namesRaw = (document.getElementById("speakerNames") || {}).value || "";
    var names = namesRaw.split(",").map(function(s) { return s.trim(); }).filter(Boolean);
    var countRaw = (document.getElementById("speakerCount") || {}).value;
    var count = parseInt(countRaw, 10) || 0;
    var n = Math.max(count, names.length);
    var list = [];
    for (var idx = 0; idx < n; idx++) list.push(names[idx] || ("Speaker " + (idx + 1)));
    return list;
}
// Used to populate the Step 2 Speaker dropdown: the Step 1.5 list, plus any speaker
// name already present in the current segments (covers Load Project, or a count
// smaller than what was actually detected) so no existing value is ever orphaned.
function getSpeakerOptionsList() {
    var list = computeSpeakerNamesFromInputs();
    (segmentsData || []).forEach(function(s) { if (s.speaker && list.indexOf(s.speaker) === -1) list.push(s.speaker); });
    return list.length ? list : ["Speaker 1"];
}
// Called once right after transcription returns. The backend labels segments with
// its own default "Speaker 1", "Speaker 2", ... — this renames those (and only
// those; anything already renamed is left alone) to match the names typed in
// Step 1.5, in order.
function remapDefaultSpeakerLabels() {
    var list = computeSpeakerNamesFromInputs();
    if (!list.length) return;
    (segmentsData || []).forEach(function(s) {
        var m = /^Speaker (\d+)$/.exec(s.speaker || "");
        if (m) {
            var idx = parseInt(m[1], 10) - 1;
            if (list[idx]) s.speaker = list[idx];
        }
    });
    // The gender chosen for each speaker in Step 1.5 goes to all of that speaker's lines.
    (segmentsData || []).forEach(function(s) {
        var idx = list.indexOf(s.speaker);
        if (idx >= 0 && speakerGenderPick[idx]) { s.gender = speakerGenderPick[idx]; speakerGenderByName[s.speaker] = speakerGenderPick[idx]; }
    });
}
var speakerGenderPick = {};      // Step 1.5: position of the speaker -> "male" | "female"
var speakerGenderByName = {};    // speaker name -> gender (from Step 1.5, or changed in the Step 4 table)
var speakerGenderAuto = {};      // names whose gender was detected by Auto-Assign (not chosen by the person)
var speakerAgeByName = {};       // speaker name -> "child" | "young" | "adult" | "senior" (only what the person chose)
var speakerChoiceAuto = {};      // names whose voice was picked by Auto-Assign
var speakerMatchNote = {};       // speaker name -> short plain-language hint shown under the voice
function explicitGender(name) { return !!(speakerGenderByName[name] && !speakerGenderAuto[name]); }
function speakerGenderOf(name) {
    if (speakerGenderByName[name]) return speakerGenderByName[name];
    var male = 0, female = 0;   // a loaded project keeps its genders on the lines
    (segmentsData || []).forEach(function(s) { if (s.speaker === name) { if (s.gender === "female") female++; else male++; } });
    return female > male ? "female" : "male";
}
// Two radio buttons (Male / Female) for one speaker; onPick(gender) is called when the person picks one.
function genderRadios(name, group, onPick, current) {
    var wrap = document.createElement("div");
    wrap.style.cssText = "display:flex;gap:16px;align-items:center;margin-bottom:6px;font-size:13px;";
    var cur = (current !== undefined) ? current : speakerGenderOf(name);     // "" = nothing picked yet
    [["male", subsText("Male", "ذكر")], ["female", subsText("Female", "أنثى")]].forEach(function(p) {
        var label = document.createElement("label");
        label.style.cssText = "display:flex;gap:5px;align-items:center;margin:0;cursor:pointer;font-weight:400;";
        var radio = document.createElement("input");
        radio.type = "radio"; radio.name = group; radio.value = p[0]; radio.checked = (cur === p[0]);
        radio.style.cssText = "width:auto;margin:0;";
        radio.onchange = function() { if (radio.checked) onPick(p[0]); };
        var text = document.createElement("span"); text.textContent = p[1];
        label.appendChild(radio); label.appendChild(text); wrap.appendChild(label);
    });
    return wrap;
}
function renderSpeakerGenderInputs() {
    var box = document.getElementById("speakerGenderBox");
    if (!box) return;
    var names = computeSpeakerNamesFromInputs();
    box.innerHTML = "";
    box.style.display = names.length ? "" : "none";
    if (!names.length) return;
    var head = document.createElement("label");
    head.textContent = subsText("Gender of each speaker", "جنس كل متحدث");
    box.appendChild(head);
    names.forEach(function(nm, idx) {
        var row = document.createElement("div");
        row.style.cssText = "display:flex;gap:10px;align-items:center;margin:6px 0;";
        var lab = document.createElement("span");
        lab.textContent = nm; lab.style.cssText = "min-width:120px;font-weight:600;";
        var radios = genderRadios(nm, "step1Gender_" + idx, function(g) { speakerGenderPick[idx] = g; }, speakerGenderPick[idx] || "");
        radios.style.marginBottom = "0";
        row.appendChild(lab); row.appendChild(radios); box.appendChild(row);
    });
    var note = document.createElement("p");
    note.className = "note";
    note.textContent = subsText("Optional. Leave it empty and Lisan AI will work it out from the voice when you press Auto-Assign. You can change it in Step 4.", "اختياري. اتركه فارغاً وسيحدده Lisan AI من الصوت عند الضغط على التعيين التلقائي. يمكنك تغييره في الخطوة 4.");
    box.appendChild(note);
}
function autoPickVoiceFor(name) {
    var g = speakerGenderOf(name), pool = voicePools[g] || [];
    if (!pool.length) return;
    var used = {};
    Object.keys(speakerVoices).forEach(function(k) { if (k !== name && speakerVoices[k]) used[speakerVoices[k]] = true; });
    var free = pool.map(function(p, i) { return i; }).filter(function(i) { return !used[pool[i].voice_id]; });
    var pick = free.length ? free[Math.floor(Math.random() * free.length)] : Math.floor(Math.random() * pool.length);
    speakerChoices[name] = g + ":" + voiceNumber(pool[pick], pick);
    applyChoice(name);
}
function setSpeakerGender(name, g) {
    speakerGenderByName[name] = g; delete speakerGenderAuto[name];
    (segmentsData || []).forEach(function(s) { if (s.speaker === name) s.gender = g; });
    var m = (speakerChoices[name] || "").match(/^(male|female):/);
    if (m && m[1] !== g) {   // the chosen studio voice is of the other gender: pick one of the right gender
        delete speakerChoices[name]; delete speakerVoices[name]; delete speakerVoiceNames[name];
        autoPickVoiceFor(name);
    }
    scheduleGeneratePrice();
}
// How old the person says (or the match heard) a speaker sounds; used to pick a voice of a similar age.
function ageWordOf(age) {
    return {child: subsText("child", "طفل"), young: subsText("young", "شاب"), adult: subsText("adult", "بالغ"), senior: subsText("older", "كبير في السن")}[age] || "";
}
function ageSelectFor(name) {
    var sel = document.createElement("select");
    sel.style.cssText = "width:auto;margin:0 0 6px 0;font-size:13px;";
    sel.title = subsText("How old this speaker sounds. Used to pick a voice of a similar age.", "كم يبدو عمر هذا المتحدث. يُستخدم لاختيار صوت بعمر مشابه.");
    [["", subsText("Age: detect automatically", "العمر: اكتشاف تلقائي")], ["child", subsText("Age: child", "العمر: طفل")], ["young", subsText("Age: young", "العمر: شاب")],
     ["adult", subsText("Age: adult", "العمر: بالغ")], ["senior", subsText("Age: older", "العمر: كبير في السن")]].forEach(function(p) {
        var o = document.createElement("option"); o.value = p[0]; o.textContent = p[1]; sel.appendChild(o);
    });
    sel.value = speakerAgeByName[name] || "";
    sel.onchange = function() {
        if (sel.value) speakerAgeByName[name] = sel.value; else delete speakerAgeByName[name];
        if (speakerChoiceAuto[name]) {    // the voice was picked by Auto-Assign: pick again with the new age
            delete speakerChoices[name]; delete speakerVoices[name]; delete speakerVoiceNames[name]; delete speakerChoiceAuto[name];
            autoAssignVoices();
        }
    };
    return sel;
}
function matchNoteText(m) {
    if (!m) return "";
    var heard = [ageWordOf(m.age), m.gender === "female" ? subsText("female", "أنثى") : (m.gender === "male" ? subsText("male", "ذكر") : "")].filter(Boolean).join(" ");
    var text = heard ? subsText("Heard: " + heard + " voice. ", "الصوت الأصلي: " + heard + ". ") : "";
    text += m.fit === "rough" ? subsText("No close match in the library. Cloning this speaker will sound closer.", "لا يوجد صوت قريب في المكتبة. استنساخ صوت هذا المتحدث سيكون أقرب.")
                              : subsText("Picked the closest match.", "تم اختيار أقرب صوت.");
    return text;
}
function updateSpeakerName(i, newName) {
    newName = newName.trim() || `Speaker ${i + 1}`;
    const old = segmentsData[i].speaker;
    segmentsData[i].speaker = newName;
    var _other = (segmentsData.filter(function(s, k) { return k !== i && s.speaker === newName; })[0] || {}).gender;
    segmentsData[i].gender = speakerGenderByName[newName] || _other || segmentsData[i].gender;
    if (old !== newName) {
        if (speakerVoices[old] && !speakerVoices[newName]) { speakerVoices[newName] = speakerVoices[old]; speakerVoiceNames[newName] = speakerVoiceNames[old]; speakerChoices[newName] = speakerChoices[old]; clonedBySpeaker[newName] = clonedBySpeaker[old]; }
    }
    cleanUnusedSpeakerVoices(); renderSpeakerVoices();
}

// The voice list may carry its own `order` (the Inworld library puts the voices made for Arabic first); without one the numbering follows the voice id as before.
function voiceSort(a, b) {
    if (typeof a.order === "number" && typeof b.order === "number" && a.order !== b.order) return a.order - b.order;
    return a.voice_id.localeCompare(b.voice_id);
}
// The permanent number of a voice (set by the server and never changed); a list without numbers is numbered by position, as before.
function voiceNumber(voice, i) { return voice && typeof voice.number === "number" ? voice.number : i + 1; }
// Where the voice with this number sits in the pool, or -1 (the voice is gone).
function poolIndexOfNumber(pool, n) {
    for (var k = 0; k < pool.length; k++) { if (voiceNumber(pool[k], k) === n) return k; }
    return -1;
}
// "Male voice 3", plus a short warning when the voice was not made for Arabic (the vowel marks may not be followed).
function voiceOptionText(label, voice, i) {
    return label + " " + voiceNumber(voice, i) + (voice && voice.arabic === false ? " " + subsText("(not made for Arabic)", "(غير مخصص للعربية)") : "");
}
function buildVoicePools(voices) {
    voicePools.male = voices.filter(v => (v.gender || "").toLowerCase() === "male").sort(voiceSort);
    voicePools.female = voices.filter(v => (v.gender || "").toLowerCase() === "female").sort(voiceSort);
}
async function ensureVoicePools() {
    if (voicePools.male.length || voicePools.female.length) return true;
    const key = (document.getElementById("apiKey").value || "").trim();
    if (!key) return false;
    try {
        const res = await fetch("/api/voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ api_key: key }) });
        const data = await res.json();
        if (data.error || !data.voices) return false;
        availableVoices = data.voices;
        buildVoicePools(availableVoices);
        return true;
    } catch (e) { return false; }
}
async function loadVoiceOptions() {
    const ok = await ensureVoicePools();
    if (ok) notify("success", "Voice options loaded. Pick a voice per speaker below.");
    else notify("error", "Could not load voices. Please try again in a moment.");
    renderSpeakerVoices();
}
function applyChoice(name) {
    const ch = speakerChoices[name] || "";
    if (ch === "clone") {
        if (clonedBySpeaker[name]) { speakerVoices[name] = clonedBySpeaker[name]; speakerVoiceNames[name] = "🎙️ Cloned voice"; return; }
    }
    const m = ch.match(/^(male|female):(\d+)$/);
    if (!m) return;
    const g = m[1];
    const pool = voicePools[g] || [];
    if (!pool.length) return;
    const wanted = parseInt(m[2], 10);
    let idx = poolIndexOfNumber(pool, wanted);
    if (idx < 0) {        // that voice no longer exists: the closest number takes its place
        idx = 0;
        pool.forEach((p, k) => { if (Math.abs(voiceNumber(p, k) - wanted) < Math.abs(voiceNumber(pool[idx], idx) - wanted)) idx = k; });
    }
    const usedByOthers = new Set();
    Object.keys(speakerVoices).forEach(s => { if (s !== name && speakerVoices[s]) usedByOthers.add(speakerVoices[s]); });
    let j = idx;
    if (usedByOthers.has(pool[j].voice_id)) {
        let found = -1;
        for (let k = 0; k < pool.length; k++) { if (!usedByOthers.has(pool[k].voice_id)) { found = k; break; } }
        if (found >= 0) j = found;
    }
    speakerVoices[name] = pool[j].voice_id;
    speakerChoices[name] = g + ":" + voiceNumber(pool[j], j);
    speakerVoiceNames[name] = (g === "male" ? "🎲 Male voice " : "🎲 Female voice ") + voiceNumber(pool[j], j);
}
async function renderSpeakerVoices() {
    const tbody = document.querySelector("#speakerVoicesTable tbody");
    if (!tbody) return;
    tbody.innerHTML = "";
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))];
    const hasKey = (document.getElementById("apiKey").value || "").trim().length > 0;
    if (hasKey && !voicePools.male.length && !voicePools.female.length) await ensureVoicePools();
    names.forEach(name => {
        const row = document.createElement("tr");
        const c1 = document.createElement("td"); c1.textContent = name; row.appendChild(c1);
        const c2 = document.createElement("td");
        const sel = document.createElement("select");
        if (clonedBySpeaker[name]) {
            const o = document.createElement("option"); o.value = "clone"; o.textContent = "🎙️ Cloned voice (from video)"; sel.appendChild(o);
        }
        const addGroup = (g, label) => {
            voicePools[g].slice(0, 8).forEach((p, i) => {
                const o = document.createElement("option"); o.value = g + ":" + voiceNumber(p, i); o.textContent = voiceOptionText(label, p, i); sel.appendChild(o);
            });
        };
        addGroup("male", "🎲 Male voice");
        addGroup("female", "🎲 Female voice");
        if (!clonedBySpeaker[name] && !voicePools.male.length && !voicePools.female.length) {
            const o = document.createElement("option"); o.value = ""; o.textContent = "— No voices available yet —"; sel.appendChild(o);
        }
        sel.value = speakerChoices[name] || "";
        sel.onchange = () => { speakerChoices[name] = sel.value; applyChoice(name); renderSpeakerVoices(); };
        c2.appendChild(sel);
        const info = document.createElement("div"); info.className = "note"; info.textContent = speakerVoiceNames[name] || "";
        c2.appendChild(info);
        row.appendChild(c2);
        tbody.appendChild(row);
    });
}
async function autoAssignVoices() {
    const ok = await ensureVoicePools();
    if (!ok) { notify("error", "Voice generation is temporarily unavailable. Please try again later."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))];
    names.forEach(name => {
        if (speakerChoices[name]) { applyChoice(name); return; }
        if (clonedBySpeaker[name]) { speakerChoices[name] = "clone"; applyChoice(name); return; }
        let g = speakerGenderOf(name);
        let pool = voicePools[g];
        if (!pool.length) { g = (g === "male" ? "female" : "male"); pool = voicePools[g]; }
        if (!pool.length) return;
        const usedIds = new Set(Object.values(speakerVoices));
        const freeIdx = pool.map((p, i) => i).filter(i => !usedIds.has(pool[i].voice_id));
        const pick = freeIdx.length ? freeIdx[Math.floor(Math.random() * freeIdx.length)] : Math.floor(Math.random() * pool.length);
        speakerChoices[name] = g + ":" + voiceNumber(pool[pick], pick);
        applyChoice(name);
    });
    renderSpeakerVoices();
    notify("success", "Voices auto-assigned. You can change any speaker's voice in the Step 4 table.");
}

function normalizeTokens(t) { return (t || "").toLowerCase().replace(/[^\w\s']/g, "").split(/\s+/).filter(w => w.length > 0); }
function dice(a, b) { if (a === b) return 1; if (a.length < 2 || b.length < 2) return 0; const mA = {}; let nA = 0; for (let i = 0; i < a.length - 1; i++) { const g = a.substr(i, 2); mA[g] = (mA[g] || 0) + 1; nA++; } let nB = 0, hit = 0; for (let i = 0; i < b.length - 1; i++) { const g = b.substr(i, 2); if (mA[g]) { mA[g]--; hit++; } nB++; } return (2 * hit) / (nA + nB); }
function tokenMatch(a, b) { if (a === b) return true; if (a.length < 4 || b.length < 4) return false; return dice(a, b) >= 0.6; }
function buildTokenTimeline() {
    const tl = [];
    originalSegments.slice().sort((a, b) => a.start - b.start).forEach(o => {
        if (o.words && o.words.length > 0) o.words.slice().sort((a, b) => a.start - b.start).forEach(w => normalizeTokens(w.word).forEach(tok => tl.push({ word: tok, tStart: w.start, tEnd: w.end })));
        else { const toks = normalizeTokens(o.text); const n = toks.length; if (!n) return; const span = o.end - o.start; toks.forEach((w, i) => tl.push({ word: w, tStart: o.start + (i / n) * span, tEnd: o.start + ((i + 1) / n) * span })); }
    });
    return tl;
}
function findCandidates(toks, timeline, currentStart) {
    const cands = [];
    const maxAnchor = Math.min(3, toks.length);
    for (let anchor = 0; anchor < maxAnchor; anchor++) {
        for (let p = 0; p < timeline.length; p++) {
            if (!tokenMatch(timeline[p].word, toks[anchor])) continue;
            let ti = anchor, q = p, drops = 0;
            while (q < timeline.length && ti < toks.length) {
                if (tokenMatch(timeline[q].word, toks[ti])) { ti++; q++; }
                else if (drops < 1 && ti + 1 < toks.length && tokenMatch(timeline[q].word, toks[ti + 1])) { ti += 2; drops++; q++; }
                else q++;
            }
            const score = (ti - anchor - drops) / toks.length;
            if (score < 0.6) continue;
            cands.push({ start: timeline[p].tStart, end: timeline[q - 1].tEnd, score });
        }
    }
    cands.sort((a, b) => (b.score - a.score) || (Math.abs(a.start - currentStart) - Math.abs(b.start - currentStart)));
    return cands;
}
function spansOverlap(aS, aE, bS, bE) { const ov = Math.min(aE, bE) - Math.max(aS, bS); return ov > 0 && ov > 0.2 * Math.min(aE - aS, bE - bS); }
function autoFixTiming() {
    if (!segmentsData.length) { notify("error", "No segments to fix."); return; }
    if (!originalSegments.length) { notify("error", "No original transcription available."); return; }
    const timeline = buildTokenTimeline();
    if (!timeline.length) { notify("error", "Original transcription has no words to match."); return; }
    const maxTime = totalDuration > 0 ? totalDuration : timeline[timeline.length - 1].tEnd;
    const pairs = [];
    segmentsData.forEach((seg, idx) => {
        if (seg.locked) return;
        const toks = normalizeTokens(seg.text);
        if (!toks.length) return;
        findCandidates(toks, timeline, seg.start).forEach(c => {
            const cs = Math.max(0, Math.min(c.start, maxTime));
            pairs.push({ idx, start: cs, end: Math.max(cs + 0.3, Math.min(c.end, maxTime)), score: c.score, dist: Math.abs(c.start - seg.start) });
        });
    });
    pairs.sort((a, b) => (b.score - a.score) || (a.dist - b.dist));
    const claimed = []; segmentsData.forEach(seg => { if (seg.locked) claimed.push({ start: seg.start, end: seg.end }); });
    const newTimes = {}; let fixed = 0;
    pairs.forEach(p => {
        if (newTimes[p.idx] !== undefined) return;
        if (claimed.some(c => spansOverlap(p.start, p.end, c.start, c.end))) return;
        newTimes[p.idx] = { start: p.start, end: p.end }; claimed.push({ start: p.start, end: p.end }); fixed++;
    });
    let locked = 0, kept = 0;
    segmentsData.forEach((seg, idx) => {
        if (seg.locked) { locked++; return; }
        if (newTimes[idx]) { seg.start = Number(newTimes[idx].start.toFixed(2)); seg.end = Number(newTimes[idx].end.toFixed(2)); } else kept++;
    });
    segmentsData.sort((a, b) => a.start - b.start);
    const pre = segmentsData.map(s => ({ start: s.start, end: s.end }));
    for (let i = 0; i < segmentsData.length - 1; i++) {
        const a = segmentsData[i], b = segmentsData[i + 1];
        if (a.end > b.start + 0.001) {
            if (a.locked && b.locked) continue;
            if (a.locked) { b.start = Number(a.end.toFixed(2)); if (b.end <= b.start) b.end = Number((b.start + 0.3).toFixed(2)); }
            else { const room = i > 0 ? segmentsData[i - 1].end : 0; if (b.start - 0.3 >= room) { a.end = Number(b.start.toFixed(2)); a.start = Number(Math.max(0, b.start - 0.3).toFixed(2)); } else { a.start = pre[i].start; a.end = pre[i].end; } }
        }
    }
    segmentsData.forEach(seg => { seg.start = Number(Math.max(0, Math.min(seg.start, maxTime)).toFixed(2)); seg.end = Number(Math.max(seg.start + 0.3, Math.min(seg.end, maxTime)).toFixed(2)); });
    renderTable();
    notify("success", `Auto-Fix: ${fixed} line(s) re-synced, ${kept} kept their times, ${locked} locked.`);
}

async function analyzeSpeakers() {
    if (!segmentsData.length) { notify("error", "No segments found."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))].sort();
    const analysis = names.map(name => {
        const segs = segmentsData.filter(s => (s.speaker || "Speaker 1") === name && (s.text || "").trim());
        const total = segs.reduce((a, s) => a + Math.max(0, s.end - s.start), 0);
        const total_time = Math.round(total * 10) / 10;
        const n = segs.length;
        let status, message;
        if (total_time < 1.0) {
            status = "bad";
            message = `❌ Cannot clone — only ${total_time}s of speech across ${n} line(s). At least 1 second is required. Use a library voice in Step 4 instead.`;
        } else if (total_time < 3.0) {
            status = "warning";
            message = `⚠️ Barely enough (${total_time}s across ${n} line(s)). The clone will likely sound robotic or unstable. A library voice may sound better.`;
        } else if (total_time < 10.0) {
            status = "warning";
            message = `🟡 Acceptable (${total_time}s across ${n} line(s)). Decent clone, but it may not fully capture the speaker's character.`;
        } else if (total_time < 20.0) {
            status = "good";
            message = `✅ Good (${total_time}s across ${n} line(s)). Enough audio for a natural clone that closely matches the original speaker.`;
        } else {
            status = "good";
            message = `🌟 Excellent (${total_time}s across ${n} line(s)). Best possible clone quality — the voice will sound very close to the original.`;
        }
        return { speaker: name, total_time, num_segments: n, status, message };
    });
    const table = document.getElementById("cloneAnalysisTable");
    const thead = table.querySelector("thead");
    if (thead) thead.innerHTML = `<tr><th style="width:50px">Clone?</th><th style="width:150px">Speaker</th><th style="width:140px">Speech Found</th><th>Quality Guidance</th></tr>`;
    const tbody = table.querySelector("tbody");
    tbody.innerHTML = "";
    analysis.forEach(item => {
        const row = document.createElement("tr");
        const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = item.status !== "bad"; cb.dataset.speaker = item.speaker;
        const c0 = document.createElement("td"); c0.appendChild(cb); row.appendChild(c0);
        const c1 = document.createElement("td"); c1.textContent = item.speaker; row.appendChild(c1);
        const c2 = document.createElement("td"); c2.textContent = `${item.total_time}s (${item.num_segments} line${item.num_segments > 1 ? "s" : ""})`; row.appendChild(c2);
        const c3 = document.createElement("td"); c3.textContent = item.message; c3.style.color = item.status === "good" ? "#2e7d32" : (item.status === "warning" ? "#e65100" : "#c62828"); c3.style.fontSize = "0.9em"; row.appendChild(c3);
        tbody.appendChild(row);
    });
    document.getElementById("cloneAnalysisSection").classList.remove("hidden");
    notify("success", "Review the guidance. Speakers marked ❌ are unchecked automatically.");
}
async function confirmCloning() {
    const apiKey = document.getElementById("apiKey").value.trim();
    if (!apiKey) { notify("error", "Voice generation is temporarily unavailable. Please try again later."); return; }
    if (!currentJobId) { notify("error", "Transcribe first."); return; }
    const selected = [];
    document.querySelectorAll("#cloneAnalysisTable input[type=checkbox]").forEach(cb => { if (cb.checked) selected.push(cb.dataset.speaker); });
    if (!selected.length) { notify("error", "Select at least one speaker to clone."); return; }
    notify("info", `Cloning ${selected.length} voice(s)... this may take a few minutes.`);
    try {
        const res = await fetch("/api/clone", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: currentJobId, elevenlabs_api_key: apiKey, segments: segmentsData, speakers_to_clone: selected }) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        const cloned = data.cloned_voices || {};
        window.clonedVoiceIds = [];
        let ok = 0;
        Object.keys(cloned).forEach(speaker => {
            const vid = cloned[speaker];
            if (!vid.startsWith("ERROR")) {
                clonedBySpeaker[speaker] = vid;
                speakerChoices[speaker] = "clone";
                window.clonedVoiceIds.push(vid);
                applyChoice(speaker);
                ok++;
            } else notify("error", speaker + ": " + vid);
        });
        renderSpeakerVoices();
        notify("success", `Voices cloned successfully! ${ok} speaker(s) assigned to their cloned voices.`);
        (data.warnings || []).forEach(w => notify("info", "⚠️ " + w));
    } catch (e) { notify("error", e.message); }
}

// Arabic shows gender in verbs and pronouns. The translator is told each speaker's gender (the one the person chose counts as certain)
// and sees all the lines around each line, so it can tell who is spoken to.
function translateBody(lines, geminiKey) {
    var chosen = {}, heard = {};
    Object.keys(speakerGenderByName || {}).forEach(function (n) {
        if (explicitGender(n)) chosen[n] = speakerGenderByName[n];
        else if (speakerGenderAuto[n] && speakerGenderByName[n]) heard[n] = { gender: speakerGenderByName[n] };
    });
    var body = { job_id: currentJobId || "", source_language: currentSourceLanguage, segments: lines, speaker_genders: chosen, heard_genders: heard,
                 context: segmentsData.map(function (s) { return { segment_id: s.segment_id, start: s.start, end: s.end, speaker: s.speaker || "Speaker 1", text: s.text || "" }; }) };
    if (geminiKey) body.gemini_api_key = geminiKey;
    return body;
}
// What the server heard for the speakers whose gender the person did not choose (kept apart from the person's own choice).
function adoptHeardGenders(data) {
    var g = data && data.speaker_genders; if (!g) return;
    Object.keys(g).forEach(function (n) {
        var x = g[n]; if (!x || !x.gender || explicitGender(n)) return;
        speakerGenderByName[n] = x.gender; speakerGenderAuto[n] = true;
        (segmentsData || []).forEach(function (s) { if ((s.speaker || "Speaker 1") === n) s.gender = x.gender; });
    });
}

async function autoTranslate() {
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!geminiKey) { notify("error", "Translation is temporarily unavailable. Please try again later."); return; }
    const unlocked = segmentsData.filter(s => !s.locked);
    if (!unlocked.length) { notify("error", "All lines are locked — nothing to translate."); return; }
    notify("info", "Translating " + unlocked.length + " unlocked line(s) to Arabic (locked lines skipped)...");
    try {
        const res = await fetch("/api/translate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(translateBody(unlocked, geminiKey)) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        adoptHeardGenders(data);
        let matched = 0;
        (data.translated_segments || []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg) { seg.arabic_text = item.arabic_text || ""; seg.gender_check = item.gender_check === true; if (item.emotion && EMOTIONS.includes(item.emotion)) seg.emotion = item.emotion; matched++; }
        });
        renderTable();
        notify("success", "Translation complete. " + matched + " segments translated. Locked lines untouched.");
        fetchUsage();
    } catch (e) { notify("error", e.message); }
}
async function detectEmotions() {
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!geminiKey) { notify("error", "Translation is temporarily unavailable. Please try again later."); return; }
    if (!currentJobId) { notify("error", "Transcribe first."); return; }
    if (!segmentsData.length) { notify("error", "No segments found."); return; }
    document.getElementById("emotionProgress").classList.remove("hidden");
    notify("info", "Starting emotion detection...");
    try {
        const res = await fetch("/api/detect_emotions", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: currentJobId, segments: segmentsData, gemini_api_key: geminiKey }) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        if (emotionPollTimer) clearInterval(emotionPollTimer);
        emotionPollTimer = setInterval(checkEmotionProgress, 2000);
    } catch (e) { notify("error", e.message); document.getElementById("emotionProgress").classList.add("hidden"); }
}
async function checkEmotionProgress() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/emotions/${currentJobId}`);
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("emotionProgressFill");
    if (typeof data.percent === "number") { fill.style.width = data.percent + "%"; fill.textContent = data.percent + "% — segment " + data.current + "/" + data.total; }
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(emotionPollTimer);
        const emotions = data.emotions || {}; let updated = 0;
        segmentsData.forEach(seg => { if (emotions[seg.segment_id] && EMOTIONS.includes(emotions[seg.segment_id])) { seg.emotion = emotions[seg.segment_id]; updated++; } });
        renderTable();
        notify("success", `Emotion detection complete. ${updated} segments updated.`);
        (data.errors || []).forEach(e => notify("info", "⚠️ " + e));
        document.getElementById("emotionProgress").classList.add("hidden");
        fetchUsage();
    }
    if (data.status === "error") { clearInterval(emotionPollTimer); notify("error", data.error); document.getElementById("emotionProgress").classList.add("hidden"); }
}

function ttsProviderChanged() { updateBadges(); }

async function generateAudio() {
    const provider = document.getElementById("ttsProvider").value;
    const voiceKey = document.getElementById("apiKey").value.trim();
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!voiceKey) { notify("error", "Voice generation is temporarily unavailable. Please try again later."); return; }
    const speakersWithText = [...new Set(segmentsData.filter(s => s.arabic_text.trim()).map(s => s.speaker))];
    const missing = speakersWithText.filter(sp => !speakerVoices[sp]);
    if (missing.length) { notify("error", "No voice for: " + missing.join(", ") + ". Pick voices in Step 4 (or Auto-Assign) first."); return; }
    if (!segmentsData.some(s => s.arabic_text.trim().length > 0)) { notify("error", "Fill at least one Arabic translation."); return; }
    document.getElementById("generateButton").disabled = true;
    document.getElementById("genProgress").classList.remove("hidden");
    notify("info", "Starting Arabic audio generation...");
    const payload = {
        job_id: currentJobId || "",
        segments: segmentsData,
        elevenlabs_api_key: voiceKey,
        gemini_api_key: geminiKey,
        tts_provider: provider,
        gemini_voice: document.getElementById("geminiVoice").value,
        default_voice_id: "",
        speaker_voices: speakerVoices,
        tempo_mode: document.getElementById("tempoMode").value,
        duration_mode: document.getElementById("durationMode").value,
        total_duration: totalDuration,
        cloned_voice_ids: window.clonedVoiceIds || []
    };
    try {
        const res = await fetch("/api/generate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); document.getElementById("generateButton").disabled = false; return; }
        if (generatePollTimer) clearInterval(generatePollTimer);
        generatePollTimer = setInterval(checkGenerateProgress, 1000);
    } catch (e) { notify("error", e.message); document.getElementById("generateButton").disabled = false; }
}
async function checkGenerateProgress() {
    const res = await fetch("/api/progress/generate?job_id=" + encodeURIComponent(currentJobId || ""));
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("genProgressFill");
    if (typeof data.percent === "number") { fill.style.width = data.percent + "%"; fill.textContent = data.percent + "%"; }
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(generatePollTimer);
        document.getElementById("generateButton").disabled = false;
        const r = data.result || {};
        notify("success", window.currentLang === "ar"
                ? "تم توليد الصوت العربي. التكلفة: " + r.credits_charged + " رصيد."
                : "Arabic audio generated. Cost: " + r.credits_charged + " credits.");
        document.getElementById("resultSection").classList.remove("hidden");
        document.getElementById("audioResults").innerHTML = `
            ${resultSummaryHtml(r)}
            <audio controls src="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}"></audio>
            <div class="download-buttons"><a href="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}" download="final_dubbed.mp3">⬇️ Download MP3</a></div>`;
        // Step 7 (lip-sync) stays hidden -- disabled in config.py
        // (LIPSYNC_ENABLED) until a provider proves reliable; see that
        // comment for why. mergeSection (Step 6's "merge into video") is
        // unrelated and still reveals normally.
        if (isVideoUpload) { document.getElementById("mergeSection").classList.remove("hidden"); }
        fetchUsage(); updateBadges();
    }
    if (data.status === "error") { clearInterval(generatePollTimer); document.getElementById("generateButton").disabled = false; notify("error", data.error); }
}
// Progress of the merge: spinner, bar and what the server is doing right now (it reports stages while it works).
function mergeStatusText(t) {
    if (window.currentLang !== "ar") return t;
    var m = /^Rebuilding the background music under the speech: part (\d+) of (\d+)/.exec(t || "");
    if (m) return "جارٍ إعادة بناء الموسيقى الخلفية تحت الكلام: الجزء " + m[1] + " من " + m[2] + ". يستغرق ذلك نحو دقيقة لكل جزء...";
    var map = [["Starting", "جارٍ البدء..."], ["Preparing your dubbed audio", "جارٍ تجهيز الصوت المدبلج..."], ["Preparing the background", "جارٍ تجهيز الصوت الخلفي..."],
        ["Removing the original voices", "جارٍ إزالة الأصوات الأصلية من الخلفية..."], ["Mixing the dubbed voice", "جارٍ دمج الصوت المدبلج مع الخلفية..."],
        ["Building the final video", "جارٍ بناء الفيديو النهائي..."], ["Checking", "جارٍ فحص الفيديو والسعر..."]];
    for (var i = 0; i < map.length; i++) if ((t || "").indexOf(map[i][0]) === 0) return map[i][1];
    return t;
}
function showMergeProgress(text, percent) {
    var box = document.getElementById("mergeProgress");
    if (!box) return;
    box.classList.remove("hidden");
    var fill = document.getElementById("mergeProgressFill"), txt = document.getElementById("mergeProgressText");
    if (fill && fill.style) fill.style.width = Math.max(2, Math.min(100, percent || 0)) + "%";
    if (txt) txt.textContent = mergeStatusText(text);
}
// The price of the merge is shown on the Merge button (and the line under it) before anyone clicks.
window._mergeShownTotal = null;
function showMergeQuote(quote) {
    window._mergeShownTotal = quote.max_total;
    setBadge("badgeMerge", quote.max_total);
    var note = document.getElementById("mergePriceNote");
    if (!note) return;
    note.textContent = quote.music_kept === false
        ? subsText("Merge price: " + quote.max_total + " credits. Some original music may be missing. Ambience matching remains available; review the background after merging.",
                   "سعر الدمج: " + quote.max_total + " رصيداً. قد تغيب بعض الموسيقى الأصلية. تبقى مطابقة الأجواء متاحة؛ راجع الخلفية بعد الدمج.")
        : quote.music_max > 0
        ? subsText("Merge price: up to " + quote.max_total + " credits, including up to " + quote.music_max + " for music inpainting. Only successful repairs are charged.",
                   "سعر الدمج: بحد أقصى " + quote.max_total + " رصيداً، منها حتى " + quote.music_max + " لإصلاح الموسيقى. تُحاسب فقط على الإصلاحات الناجحة.")
        : subsText("Merge price: " + quote.max_total + " credits.", "سعر الدمج: " + quote.max_total + " رصيداً.");
}
function validMergeQuote(quote) {
    return Number.isInteger(quote.max_total) && quote.max_total >= 0 && Number.isInteger(quote.music_max) && quote.music_max >= 0 && quote.music_max <= quote.max_total;
}
var mergeQuoteSerial = 0;
async function refreshMergePrice() {
    var sec = document.getElementById("mergeSection");
    if (!currentJobId || !sec || sec.classList.contains("hidden")) return;
    var serial = ++mergeQuoteSerial, jobId = currentJobId;
    window._mergeQuoteBusy = true; window._mergeShownTotal = null; setBadge("badgeMerge", "…");
    try {
        var res = await fetch("/api/merge_video/quote", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: jobId, keep_music: true, enhance_background: false }) });
        var quote = await res.json();
        if (serial !== mergeQuoteSerial || jobId !== currentJobId) return;
        if (res.ok && validMergeQuote(quote)) showMergeQuote(quote);
        else setBadge("badgeMerge", window._realPricing.mergeCredits);
    } catch (e) { if (serial === mergeQuoteSerial) setBadge("badgeMerge", window._realPricing.mergeCredits); }
    if (serial === mergeQuoteSerial) window._mergeQuoteBusy = false;
}
function hideMergeProgress() { var box = document.getElementById("mergeProgress"); if (box) box.classList.add("hidden"); }
function startMergeProgress(jobId) {
    showMergeProgress("Starting...", 3);
    var stopped = false, busy = false;
    var timer = setInterval(async function() {
        if (stopped || busy) return;
        busy = true;
        try {
            var r = await fetch("/api/progress/merge?job_id=" + encodeURIComponent(jobId));
            var d = await r.json();
            if (!stopped && d && d.status === "processing") showMergeProgress(d.status_text || "Merging...", d.percent || 0);
        } catch (e) {}
        busy = false;
    }, 1500);
    return function() { stopped = true; clearInterval(timer); hideMergeProgress(); };
}
async function mergeVideo() {
    if (!currentJobId) { notify("error", "Please upload your video first."); return; }
    const mergePayload = {job_id:currentJobId, keep_music:true, enhance_background:document.getElementById("enhanceBackground") ? document.getElementById("enhanceBackground").checked : true};
    document.getElementById("mergeButton").disabled = true;
    let stopMergeProgress = function() {};
    try {
        showMergeProgress("Checking your video and the price...", 3);
        if (window.LisanSpeechRemoval) await LisanSpeechRemoval.sync("/api/speech-removals/" + encodeURIComponent(mergePayload.job_id), mergePayload.job_id);
        const quoteResponse = await fetch("/api/merge_video/quote", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(mergePayload) });
        const quote = await quoteResponse.json();
        if (!quoteResponse.ok) throw new Error(quote.error || "Could not check the merge price.");
        if (!validMergeQuote(quote)) throw new Error("Could not verify the merge price.");
        hideMergeProgress();
        // No confirmation box: the price is on the button. Only if the real price is higher than the one that was shown
        // (the audio changed since) is nothing started, and the button shows the new price first.
        const shown = window._mergeShownTotal;
        showMergeQuote(quote);
        if (shown == null || quote.max_total > shown) {
            document.getElementById("mergeButton").disabled = false;
            notify("info", subsText("The merge price is now " + quote.max_total + " credits. Check the price on the button, then click Merge again.", "سعر الدمج الآن " + quote.max_total + " رصيداً. تحقق من السعر على الزر ثم اضغط دمج مرة أخرى."));
            return;
        }
        notify("info", "Merging dubbed audio with video and background music...");
        stopMergeProgress = startMergeProgress(mergePayload.job_id);
        const res = await fetch("/api/merge_video", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(Object.assign({},mergePayload,{accepted_credits:quote.max_total,speech_removal_revision:quote.speech_removal_revision||""})) });
        const data = await res.json();
        stopMergeProgress();
        document.getElementById("mergeButton").disabled = false;
        if (data.error) { notify("error", data.error); return; }
        if (currentJobId !== mergePayload.job_id) { notify("success", "Your previous project's merged video is ready on your Account page."); return; }
        const bgNote = !data.has_background ? "⚠️ No background separation available; dubbed vocals only."
            : data.music_kept === false ? subsText("Some original music could not be restored. Review the background details below.", "تعذّرت استعادة بعض الموسيقى الأصلية. راجع تفاصيل الخلفية أدناه.")
            : data.music_incomplete ? subsText("Some music sections need review. Only successful music repairs were charged.", "تحتاج بعض أجزاء الموسيقى إلى مراجعة. حُسبت تكلفة الإصلاحات الناجحة فقط.")
            : "✅ Background music/sounds mixed with the dubbed vocals.";
        document.getElementById("videoResults").classList.remove("hidden");
        document.getElementById("videoResults").innerHTML = `
            <h4>🎬 Final Dubbed Video:</h4><p class="note">${bgNote}</p>
            <video controls src="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed_video.mp4?cache=${Date.now()}"></video>
            <div class="download-buttons">
                <a href="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed_video.mp4?cache=${Date.now()}" download="final_dubbed_video.mp4">⬇️ Download Dubbed Video (MP4)</a>
                <a class="blue" href="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}" download="final_dubbed.mp3">⬇️ Download Pure Vocals (MP3)</a>
            </div>`;
        if (window.LisanBackground) document.getElementById("videoResults").insertAdjacentHTML("beforeend", window.LisanBackground.html(data.background_report, currentLang));
        notify("success", "Video merged successfully!");
        if (data.watermarked) notify("info", subsText("Free version: your video carries a small semi-transparent Lisan AI logo. Buy credits or subscribe to make videos without it.", "النسخة المجانية: يحمل الفيديو شعار Lisan AI صغيراً شبه شفاف. اشترِ رصيداً أو اشترك لتصنع فيديوهات بدونه."));
    } catch (e) { stopMergeProgress(); hideMergeProgress(); document.getElementById("mergeButton").disabled = false; notify("error", e.message); }
}

async function onLipsyncRefImagesSelected(input) {
    var listEl = document.getElementById("lipsyncRefImagesList");
    if (!input.files || !input.files.length) { if (listEl) listEl.textContent = ""; return; }
    if (!currentJobId) { notify("error", "Please upload your video first."); input.value = ""; return; }
    var files = Array.prototype.slice.call(input.files, 0, 5);
    if (input.files.length > 5) notify("info", "Only the first 5 photos will be used.");
    if (listEl) listEl.textContent = "Uploading " + files.length + " photo(s)...";
    var fd = new FormData();
    fd.append("job_id", currentJobId);
    files.forEach(function (f) { fd.append("files", f); });
    try {
        var res = await fetch("/api/lipsync/reference-images", { method: "POST", body: fd });
        var data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (!res.ok || !data || data.status !== "ok") {
            notify("error", "Reference photo upload failed: " + ((data && data.error) || "Something went wrong on our side. Please try again in a moment."));
            if (listEl) listEl.textContent = "";
            return;
        }
        window._lipsyncRefImageCount = data.count || files.length;
        if (listEl) listEl.textContent = "✅ " + window._lipsyncRefImageCount + " reference photo(s) attached.";
    } catch (e) {
        notify("error", "Reference photo upload failed: " + e.message);
        if (listEl) listEl.textContent = "";
    }
}

function lipsyncIntentKey() { return 'lisan_lipsync_v1:'+currentJobId; }
function lipsyncIntent(payload) {
    let saved;
    try { saved=JSON.parse(localStorage.getItem(lipsyncIntentKey())||'null'); }
    catch(e) { throw new Error(subsText('The earlier lip-sync request could not be restored. Contact support before retrying.','تعذر استعادة طلب مزامنة الشفاه السابق. تواصل مع الدعم قبل المحاولة مرة أخرى.')); }
    if(saved) {
        if(saved.job_id!==payload.job_id||saved.resolution!==payload.resolution)
            throw new Error(subsText('An earlier lip-sync request is unresolved. Restore its settings or contact support.','لم تُحسم نتيجة طلب مزامنة الشفاه السابق. أعد إعداداته السابقة أو تواصل مع الدعم.'));
        return saved;
    }
    let operation_id;
    try { operation_id=shortRegenerationUuid(); }
    catch(e) { throw new Error(subsText('Reload this page before starting lip-sync.','أعد تحميل الصفحة قبل بدء مزامنة الشفاه.')); }
    return Object.assign({},payload,{operation_id});
}
function saveLipsyncIntent(payload) {
    try { localStorage.setItem(lipsyncIntentKey(),JSON.stringify(payload)); }
    catch(e) { throw new Error(subsText('Allow this page to save the request before starting lip-sync.','اسمح لهذه الصفحة بحفظ الطلب قبل بدء مزامنة الشفاه.')); }
}
function finishLipsyncIntent(data) {
    if(!data||data.operation_complete!==true) return;
    try {
        const key=lipsyncIntentKey(),saved=JSON.parse(localStorage.getItem(key)||'null');
        if(saved&&(!data.operation_id||saved.operation_id===data.operation_id)) localStorage.removeItem(key);
    } catch(e) {}
}

async function runLipsync() {
    if (!currentJobId) { notify("error", "Please upload your video first."); return; }
    const btn = document.getElementById("lipsyncButton");
    if ((btn&&btn.disabled)||window._lipsyncSubmitting) return;
    window._lipsyncSubmitting=true;
    if (btn) btn.disabled = true;
    const resultsEl = document.getElementById("lipsyncResults");
    if (resultsEl) { resultsEl.classList.add("hidden"); resultsEl.innerHTML = ""; }
    const progEl = document.getElementById("lipsyncProgress");
    if (progEl) progEl.classList.remove("hidden");
    const fill0 = document.getElementById("lipsyncProgressFill");
    const txt0 = document.getElementById("lipsyncProgressText");
    if (fill0) fill0.style.width = "5%";
    if (txt0) txt0.textContent = "Starting...";
    notify("info", "Starting lip-sync — this re-processes the full video and can take a few minutes...");
    try {
        const payload=lipsyncIntent({job_id:currentJobId,resolution:selectedLipsyncRes()});
        saveLipsyncIntent(payload);
        const res = await fetch("/api/lipsync", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        finishLipsyncIntent(data);
        if (!res.ok || !data || data.status !== "started") {
            const msg = (data && data.error) || "Something went wrong on our side. Please try again in a moment.";
            notify("error", "Lip-sync failed to start: " + msg);
            if (progEl) progEl.classList.add("hidden");
            if (btn) btn.disabled = false;
            if (res.status === 402) openBuyModal();
            return;
        }
        window._lipsyncCost = data.credits_charged || 0;
        if (lipsyncPollTimer) clearInterval(lipsyncPollTimer);
        lipsyncPollTimer = setInterval(checkLipsyncProgress, 1500);
    } catch (e) {
        notify("error", e.message);
        if (progEl) progEl.classList.add("hidden");
        if (btn) btn.disabled = false;
    } finally { window._lipsyncSubmitting=false; }
}

async function checkLipsyncProgress() {
    if (!currentJobId) return;
    try {
        const res = await fetch("/api/progress/lipsync/" + encodeURIComponent(currentJobId) + "?t=" + Date.now());
        const data = await res.json();
        finishLipsyncIntent(data);
        if (!data || data.status === "not_found") return;
        const fill = document.getElementById("lipsyncProgressFill");
        const txt = document.getElementById("lipsyncProgressText");
        const percent = safePercent(data.percent, 5);
        if (fill) fill.style.width = percent + "%";
        if (txt) txt.textContent = percent + "% — " + (data.message || "Processing...");
        if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
            clearInterval(lipsyncPollTimer);
            lipsyncPollTimer = null;
            const btn = document.getElementById("lipsyncButton");
            if (btn) btn.disabled = false;
            if (fill) fill.style.width = "100%";
            if (txt) txt.textContent = "100% — Lip-sync complete.";
            // Hide the whole progress block (loading animation + bar + text)
            // once done -- previously only shown on error, so the loading gif
            // just kept spinning forever above the finished video.
            const progDoneEl = document.getElementById("lipsyncProgress");
            if (progDoneEl) progDoneEl.classList.add("hidden");
            const videoFile = (data.result && data.result.video) || (currentJobId + "_final_lipsync.mp4");
            const costNote = window._lipsyncCost ? (" Cost: " + window._lipsyncCost + " credits.") : "";
            const resultsEl = document.getElementById("lipsyncResults");
            if (resultsEl) {
                resultsEl.classList.remove("hidden");
                resultsEl.innerHTML =
                    '<h4>🎭 Lip-Synced Video:</h4>' +
                    '<video controls src="/api/download/' + encodeURIComponent(videoFile) + '?cache=' + Date.now() + '"></video>' +
                    '<div class="download-buttons"><a href="/api/download/' + encodeURIComponent(videoFile) + '?cache=' + Date.now() + '" download="final_lipsync.mp4">⬇️ Download Lip-Synced Video (MP4)</a></div>';
            }
            notify("success", "Lip-sync complete." + costNote);
            fetchUsage();
            if (typeof updateBadges === "function") updateBadges();
            if (typeof refreshCredits === "function") refreshCredits();
        }
        if (data.status === "error") {
            clearInterval(lipsyncPollTimer);
            lipsyncPollTimer = null;
            const btn = document.getElementById("lipsyncButton");
            if (btn) btn.disabled = false;
            const progEl = document.getElementById("lipsyncProgress");
            if (progEl) progEl.classList.add("hidden");
            notify("error", "Lip-sync failed: " + (data.error || "Unknown error"));
        }
    } catch (e) {
        console.error("Lip-sync progress check failed:", e);
    }
}

async function regenerateLine(i, btn) {
    const seg = segmentsData[i];
    if (!(seg.arabic_text || "").trim()) { notify("error", "This line has no Arabic text yet."); return; }
    const voiceKey = document.getElementById("apiKey").value.trim();
    if (!voiceKey) { notify("error", "Voice generation is temporarily unavailable. Please try again later."); return; }
    const voice_id = speakerVoices[seg.speaker] || "";
    if (!voice_id) { notify("error", "No voice for " + seg.speaker + ". Pick one in Step 4 first."); return; }
    btn.disabled = true; btn.textContent = "⏳";
    notify("info", `Re-speaking line ${i + 1} only...`);
    try {
        const res = await fetch("/api/regenerate_line", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                job_id: currentJobId || "",
                segment: seg,
                segments: segmentsData,
                elevenlabs_api_key: voiceKey,
                voice_id: voice_id,
                tempo_mode: document.getElementById("tempoMode").value,
                duration_mode: document.getElementById("durationMode").value,
                total_duration: totalDuration
            })
        });
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (!res.ok || !data || data.status !== "success") {
            const msg = (data && (data.error || data.detail)) || "Something went wrong on our side. Please try again in a moment.";
            notify("error", "Regenerate failed: " + msg);
            return;
        }
        const usd = lineCostUsd(seg.arabic_text, seg.emotion);
        const cr = Math.max(1, usdToCredits(usd));
        notify("success", `Line ${i + 1} re-spoken. Cost ≈ ${cr} credits. The final audio was rebuilt — play Step 6 at ${seg.start}s to hear it.` + (data.tempo_warning ? " ⚠️ This line was sped up as much as allowed." : ""));
        const au = document.querySelector("#audioResults audio");
        if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        fetchUsage();
    } catch (e) {
        notify("error", e.message);
    } finally {
        btn.disabled = false; btn.textContent = "🔄";
    }
}

function openTimeline() {
    document.getElementById("timelineSection").classList.remove("hidden");
    renderTimeline();
}
function resetTimeline() {
    segmentOffsets = {};
    renderTimeline();
    notify("info", "Offsets reset.");
}
async function confirmTimeline() {
    const offs = {};
    Object.keys(segmentOffsets).forEach(k => { if (Math.abs(segmentOffsets[k]) > 0.001) offs[k] = segmentOffsets[k]; });
    if (!Object.keys(offs).length) { notify("info", "No offsets to apply — drag some blocks first."); return; }
    notify("info", "Rebuilding final audio with your offsets...");
    try {
        const res = await fetch("/api/remix_audio", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ job_id: currentJobId || "", segments: segmentsData, offsets: offs, total_duration: totalDuration, duration_mode: document.getElementById("durationMode").value })
        });
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (!res.ok || !data || data.status !== "success") {
            notify("error", "Remix failed: " + ((data && (data.error || data.detail)) || "Please try again in a moment."));
            return;
        }
        notify("success", "New mix built with " + data.segments_generated + " lines. The Step 6 player now uses it.");
        const au = document.querySelector("#audioResults audio");
        if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
    } catch (e) { notify("error", e.message); }
}

window.addEventListener('DOMContentLoaded', loadRealPricing);

const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;
// A file bigger than MAX_UPLOAD_BYTES (or longer than the duration limit) is
// still accepted up to this size IF the user picks the section to dub in the
// "Choose the part to dub" box (LisanDialog.trim, dialogs.js) -- the server
// cuts that section out and throws the rest away. Must match
// MAX_TRIM_UPLOAD_MB in main.py.
const MAX_TRIM_UPLOAD_BYTES = 300 * 1024 * 1024;
const MAX_DURATION_SEC = 30.5;
const MIN_DURATION_SEC = 4;
const LIPSYNC_MAX_DURATION_SEC = 15;
const CLONE_QUALITY_WARN_SEC = 30;

// Updates the helper note under the lip-sync checkbox in Step 1 as it's
// toggled -- the actual enforcement happens in startTranscribe() below and
// (for real, since JS can't be trusted) server-side in /api/transcribe;
// this is just keeping the visible copy in sync with which range applies.
//
// This note has 3 distinct states (default explainer shown before the
// checkbox is ever touched / checked / unchecked-after-having-been-checked),
// so it can't safely go through the R-array translation path (which only
// ever swaps a leading text node -- the <strong> tags here split the text
// into multiple nodes) or the BANNERS map (a single fixed string per
// language -- this note's text depends on checkbox state, not just
// language, and BANNERS gets blindly re-applied on every DOM mutation
// while in Arabic mode, which would stomp a just-set checked/unchecked
// message back to some fixed text). Instead the current mode is tracked on
// the element itself and re-rendered in the current language from here.
const LIPSYNC_NOTE_TEXT = {
    default: {
        en: 'Checked: the dubbed part can be <strong>4-15 seconds</strong>. Unchecked: <strong>4-30 seconds</strong>. With a longer video you choose which part.',
        ar: 'عند التفعيل: يمكن أن يكون الجزء المدبلج <strong>4-15 ثانية</strong>. بدون تفعيل: <strong>4-30 ثانية</strong>. مع فيديو أطول تختار الجزء المطلوب.'
    },
    checked: {
        en: 'Lip-sync selected: the dubbed part can be <strong>4-15 seconds</strong>. With a longer video you choose which part.',
        ar: 'تم اختيار مزامنة الشفاه: يمكن أن يكون الجزء المدبلج <strong>4-15 ثانية</strong>. مع فيديو أطول تختار الجزء المطلوب.'
    },
    unchecked: {
        en: 'The dubbed part can be <strong>4-30 seconds</strong>. With a longer video you choose which part.',
        ar: 'يمكن أن يكون الجزء المدبلج <strong>4-30 ثانية</strong>. مع فيديو أطول تختار الجزء المطلوب.'
    }
};
function renderLipsyncChoiceNote() {
    const note = document.getElementById("lipsyncChoiceNote");
    if (!note) return;
    const mode = note.dataset.lipsyncNoteMode || "default";
    const lang = (window.currentLang === "ar") ? "ar" : "en";
    note.innerHTML = LIPSYNC_NOTE_TEXT[mode][lang];
}
function onLipsyncChoiceChanged(checkbox) {
    const note = document.getElementById("lipsyncChoiceNote");
    if (!note) return;
    note.dataset.lipsyncNoteMode = (checkbox && checkbox.checked) ? "checked" : "unchecked";
    renderLipsyncChoiceNote();
}

function probeFileDuration(file) {
    return new Promise((resolve) => {
        try {
            const url = URL.createObjectURL(file);
            const v = document.createElement("video");
            v.preload = "metadata";
            v.onloadedmetadata = () => { const d = v.duration; URL.revokeObjectURL(url); resolve(isFinite(d) ? d : null); };
            v.onerror = () => { URL.revokeObjectURL(url); resolve(null); };
            v.src = url;
        } catch (e) { resolve(null); }
    });
}

async function startTranscribe() {
    const file = document.getElementById("audioFile").files[0];
    if (!file) { notify("error", "Choose an audio or video file."); return; }
    if (file.size > MAX_UPLOAD_BYTES) {
        notify("error", "File too large (" + (file.size / 1048576).toFixed(0) + " MB). The limit is 50 MB — please trim or compress it first.");
        return;
    }
    const dur = await probeFileDuration(file);
    if (dur !== null && dur > MAX_DURATION_SEC) {
        notify("error", "This clip is " + Math.round(dur) + " seconds long. The maximum is 30 seconds — please trim it first.");
        return;
    }
    const form = new FormData();
    form.append("file", file);
    currentSourceLanguage = LisanSource.normalise(document.getElementById("sourceLanguage") && document.getElementById("sourceLanguage").value);
    form.append("source_language", currentSourceLanguage);
    form.append("speaker_count", document.getElementById("speakerCount").value);
    form.append("hf_token", document.getElementById("hfToken").value.trim());
    document.getElementById("progressSection").classList.remove("hidden");
    notify("info", "Uploading and starting transcription...");
    const res = await fetch("/api/transcribe", { method: "POST", body: form });
    const data = await res.json();
    currentJobId = data.job_id; originalSegments = [];
    speakerVoices = {}; speakerVoiceNames = {}; speakerChoices = {}; clonedBySpeaker = {};
    voicePools = { male: [], female: [] };
    if (transcribePollTimer) clearInterval(transcribePollTimer);
    transcribePollTimer = setInterval(checkTranscribeProgress, 1000);
}


(function addNumberColumnAndStyleSuggestions() {
    const tr = document.querySelector("#segmentsTable thead tr");
    if (tr && !tr.querySelector("th.numcol")) {
        const th = document.createElement("th");
        th.className = "numcol";
        th.style.width = "36px";
        th.textContent = "#";
        tr.insertBefore(th, tr.firstChild);
    }
    if (!document.getElementById("emotionList")) {
        const dl = document.createElement("datalist");
        dl.id = "emotionList";
        // Includes the extra tags too: this is only an autocomplete list for the free-text tags field.
        EMOTIONS.concat(EXTRA_STYLE_TAGS).slice().sort().forEach(e => {
            const o = document.createElement("option");
            o.value = e;
            dl.appendChild(o);
        });
        ["confident and calm", "anxious and afraid", "calm but firm", "playful and teasing", "tired and sad", "angry but controlled"].forEach(e => {
            const o = document.createElement("option");
            o.value = e;
            dl.appendChild(o);
        });
        document.body.appendChild(dl);
    }
})();


async function checkEmotionProgress() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/emotions/${currentJobId}`);
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("emotionProgressFill");
    if (typeof data.percent === "number") { fill.style.width = data.percent + "%"; fill.textContent = data.percent + "% — segment " + data.current + "/" + data.total; }
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(emotionPollTimer);
        const emotions = data.emotions || {}; let updated = 0;
        segmentsData.forEach(seg => {
            const v = emotions[seg.segment_id];
            if (v && typeof v === "string" && v.trim().length >= 2) { seg.emotion = v.trim().slice(0, 60); updated++; }
        });
        renderTable();
        notify("success", `Emotion detection complete. ${updated} segments updated.`);
        (data.errors || []).forEach(e => notify("info", "⚠️ " + e));
        document.getElementById("emotionProgress").classList.add("hidden");
        fetchUsage();
    }
    if (data.status === "error") { clearInterval(emotionPollTimer); notify("error", data.error); document.getElementById("emotionProgress").classList.add("hidden"); }
}

async function autoTranslate() {
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!geminiKey) { notify("error", "Translation is temporarily unavailable. Please try again later."); return; }
    const unlocked = segmentsData.filter(s => !s.locked);
    if (!unlocked.length) { notify("error", "All lines are locked — nothing to translate."); return; }
    notify("info", "Translating " + unlocked.length + " unlocked line(s) to Arabic (locked lines skipped)...");
    try {
        const res = await fetch("/api/translate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(translateBody(unlocked, geminiKey)) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        adoptHeardGenders(data);
        let matched = 0;
        (data.translated_segments || []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg) {
                seg.arabic_text = item.arabic_text || ""; seg.gender_check = item.gender_check === true;
                if (item.emotion && typeof item.emotion === "string" && item.emotion.trim().length >= 2) seg.emotion = item.emotion.trim().slice(0, 60);
                matched++;
            }
        });
        renderTable();
        notify("success", "Translation complete. " + matched + " segments translated. Locked lines untouched.");
        fetchUsage();
    } catch (e) { notify("error", e.message); }
}

function sanitizeStyle(v) {
    const parts = String(v || "").toLowerCase().split(/[,+\/;]| and /).map(s => s.trim()).filter(Boolean);
    const kept = [];
    // Whitelist: the shared vocabulary plus the extra tags (see EXTRA_STYLE_TAGS above), whichever
    // engine is active, so a manually typed tag is never silently stripped.
    parts.forEach(p => { if ((EMOTIONS.includes(p) || EXTRA_STYLE_TAGS.includes(p)) && !kept.includes(p)) kept.push(p); });
    return kept.join(", ");
}


async function checkEmotionProgress() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/emotions/${currentJobId}`);
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("emotionProgressFill");
    if (typeof data.percent === "number") { fill.style.width = data.percent + "%"; fill.textContent = data.percent + "% — segment " + data.current + "/" + data.total; }
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(emotionPollTimer); emotionPollTimer = null;
        const emotions = data.emotions || {}; let updated = 0;
        segmentsData.forEach(seg => {
            const clean = sanitizeStyle(emotions[seg.segment_id]);
            if (clean && !seg.emotion_set) { seg.emotion = clean; seg.emotion_review = (data.reviews || {})[seg.segment_id]; seg.acting_ai = (data.acting || {})[seg.segment_id] || ""; syncShortActing(seg); updated++; }
        });
        renderTable();
        const keptStyle = (data.skipped || []).length;
        notify("success", _emotionAuto
            ? subsText("Emotions matched to the original voices: " + updated + " line(s) updated." + (keptStyle ? " " + keptStyle + " kept their style (too short or unclear to hear)." : ""),
                       "طابقنا المشاعر مع الأصوات الأصلية: حُدِّث " + updated + " سطر." + (keptStyle ? " واحتفظ " + keptStyle + " سطر بأسلوبه (قصير جدًا أو غير واضح)." : ""))
            : `Emotion detection complete. ${updated} segments updated.` + (keptStyle ? ` ${keptStyle} kept their current style (too short or unclear to hear).` : ""));
        (data.errors || []).forEach(e => notify("info", "⚠️ " + e));
        document.getElementById("emotionProgress").classList.add("hidden");
        fetchUsage();
    }
    if (data.status === "error") { clearInterval(emotionPollTimer); emotionPollTimer = null; notify(_emotionAuto ? "info" : "error", data.error); document.getElementById("emotionProgress").classList.add("hidden"); }
}

async function autoTranslate() {
    const geminiKey = document.getElementById("geminiApiKey").value.trim();
    if (!geminiKey) { notify("error", "Translation is temporarily unavailable. Please try again later."); return; }
    const unlocked = segmentsData.filter(s => !s.locked);
    if (!unlocked.length) { notify("error", "All lines are locked — nothing to translate."); return; }
    notify("info", "Translating " + unlocked.length + " unlocked line(s) to Arabic (locked lines skipped)...");
    try {
        const res = await fetch("/api/translate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(translateBody(unlocked, geminiKey)) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        adoptHeardGenders(data);
        let matched = 0;
        (data.translated_segments || []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg) {
                seg.arabic_text = item.arabic_text || ""; seg.gender_check = item.gender_check === true;
                const clean = sanitizeStyle(item.emotion);
                if (clean) seg.emotion = clean;
                matched++;
            }
        });
        renderTable();
        notify("success", "Translation complete. " + matched + " segments translated. Locked lines untouched.");
        fetchUsage();
    } catch (e) { notify("error", e.message); }
}

async function ensureVoicePools() {
    if (voicePools.male.length || voicePools.female.length) return true;
    try {
        const res = await fetch("/api/voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
        const data = await res.json();
        if (data.error || !data.voices) return false;
        availableVoices = data.voices;
        buildVoicePools(availableVoices);
        return true;
    } catch (e) { return false; }
}
async function loadVoiceOptions() {
    const ok = await ensureVoicePools();
    if (ok) notify("success", "Voice options loaded. Pick a voice per speaker below.");
    else notify("error", "Could not load the voice library. Please try again in a moment.");
    renderSpeakerVoices();
}
async function autoAssignVoices() {
    const ok = await ensureVoicePools();
    if (!ok) { notify("error", "Voice library unavailable. Please try again in a moment."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))];
    names.forEach(name => {
        if (speakerChoices[name]) { applyChoice(name); return; }
        if (clonedBySpeaker[name]) { speakerChoices[name] = "clone"; applyChoice(name); return; }
        let g = speakerGenderOf(name);
        let pool = voicePools[g];
        if (!pool.length) { g = (g === "male" ? "female" : "male"); pool = voicePools[g]; }
        if (!pool.length) return;
        const usedIds = new Set(Object.values(speakerVoices));
        const freeIdx = pool.map((p, i) => i).filter(i => !usedIds.has(pool[i].voice_id));
        const pick = freeIdx.length ? freeIdx[Math.floor(Math.random() * freeIdx.length)] : Math.floor(Math.random() * pool.length);
        speakerChoices[name] = g + ":" + voiceNumber(pool[pick], pick);
        applyChoice(name);
    });
    renderSpeakerVoices();
    notify("success", "Voices auto-assigned. You can change any speaker's voice in the Step 4 table.");
}
async function confirmCloning() {
    if (!currentJobId) { notify("error", "Transcribe first."); return; }
    const allCheckboxes = [...document.querySelectorAll("#cloneAnalysisTable input[type=checkbox]")];
    const selected = [];
    allCheckboxes.forEach(cb => { if (cb.checked) selected.push(cb.dataset.speaker); });
    if (!selected.length) { notify("error", "Select at least one speaker to clone."); return; }

    // Re-clone confirmation (Ali's request, 2026-09-28): re-cloning an
    // already-cloned speaker spends credits/quota/a slot again for no
    // reason if it was an accidental re-click, so ask first. This only
    // catches speakers cloned THIS session (clonedBySpeaker) -- it can't
    // know about a speaker already covered by a saved voice picked from
    // the library, which is a deliberate, different choice made in Step 4.
    const alreadyCloned = selected.filter(sp => clonedBySpeaker[sp]);
    if (alreadyCloned.length) {
        const already = alreadyCloned.length === 1 ? `${alreadyCloned[0]} is` : `${alreadyCloned.join(", ")} are`;
        if (!(await LisanDialog.confirm(`${already} already cloned. Clone again anyway? This creates a new clone and spends credits/quota again.`, { okText: "Clone again" }))) return;
    }

    const btn = document.getElementById("cloneSelectedBtn");
    const spinner = document.getElementById("cloneProgress");
    if (btn) btn.disabled = true;
    if (spinner) spinner.classList.remove("hidden");
    notify("info", `Cloning ${selected.length} voice(s)... this may take a few minutes.`);
    try {
        const res = await fetch("/api/clone", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: currentJobId, segments: segmentsData, speakers_to_clone: selected }) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        const cloned = data.cloned_voices || {};
        window.clonedVoiceIds = [];
        let ok = 0;
        let resultsHtml = "";
        Object.keys(cloned).forEach(speaker => {
            const vid = cloned[speaker];
            if (!vid.startsWith("ERROR")) {
                clonedBySpeaker[speaker] = vid; speakerChoices[speaker] = "clone"; window.clonedVoiceIds.push(vid); applyChoice(speaker); ok++;
                // No download link here (Ali's request, 2026-09-28): the
                // sample was only ever the raw reference clip used to CREATE
                // the clone, not the clone itself, so a download of it never
                // let anyone actually reuse the voice -- it just looked like
                // it did. Real reuse is the saved-voice library (Account >
                // Voices, and the "saved:" options renderSpeakerVoices below
                // adds to Step 4's dropdown), which is the clone itself,
                // still live on the voice engine's own servers.
                resultsHtml += "<div style='display:flex;align-items:center;gap:10px;padding:6px 0;flex-wrap:wrap;'>"
                    + "<span>✅ " + speaker + " cloned.</span>"
                    + "<span class='note'>(Saved to your account -- reuse it for a future project from its voice dropdown, no need to re-clone.)</span>"
                    + "</div>";
            }
            else notify("error", speaker + ": " + vid);
        });
        const resultsBox = document.getElementById("cloneResultsBox");
        if (resultsBox) resultsBox.innerHTML = resultsHtml;
        renderSpeakerVoices();
        notify("success", `Voices cloned successfully! ${ok} speaker(s) assigned to their cloned voices.`);
        (data.warnings || []).forEach(w => notify("info", "⚠️ " + w));
    } catch (e) { notify("error", e.message); }
    finally {
        if (spinner) spinner.classList.add("hidden");
        // Only reactivate the button if some speaker in the table still has
        // no cloned voice -- if everyone's already cloned, leave it
        // disabled (nothing left to do without triggering the confirm()
        // above anyway).
        const stillUncloned = allCheckboxes.some(cb => cb.dataset.speaker && !clonedBySpeaker[cb.dataset.speaker]);
        if (btn) btn.disabled = !stillUncloned;
    }
}
async function autoTranslate() {
    const unlocked = segmentsData.filter(s => !s.locked);
    if (!unlocked.length) { notify("error", "All lines are locked — nothing to translate."); return; }
    notify("info", "Translating " + unlocked.length + " unlocked line(s) to Arabic (locked lines skipped)...");
    showBusy("Translating to Arabic… this takes a few seconds.", "جارٍ الترجمة إلى العربية… يستغرق ذلك بضع ثوانٍ.");
    try {
        const res = await fetch("/api/translate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(translateBody(unlocked)) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        adoptHeardGenders(data);
        let matched = 0;
        (data.translated_segments || []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg) { seg.arabic_text = item.arabic_text || ""; seg.gender_check = item.gender_check === true; const clean = sanitizeStyle(item.emotion); if (clean) seg.emotion = clean; matched++; }
        });
        renderTable();
        notify("success", "Translation complete. " + matched + " segments translated. Locked lines untouched.");
        fetchUsage();
    } catch (e) { notify("error", e.message); } finally { hideBusy(); }
}
// auto: started by itself after the automatic translation (1.110.1); the button then reads "Detect emotions again".
var _emotionAuto = false;
async function detectEmotions(auto) {
    auto = auto === true;
    if (!currentJobId) { if (!auto) notify("error", "Transcribe first."); return false; }
    if (!segmentsData.length) { if (!auto) notify("error", "No segments found."); return false; }
    if (emotionPollTimer) { if (!auto) notify("info", subsText("The emotion check is already running.", "فحص المشاعر قيد التشغيل بالفعل.")); return false; }
    _emotionAuto = auto;
    document.getElementById("emotionProgress").classList.remove("hidden");
    var ept = document.getElementById("emotionProgressText");
    if (ept) { ept.setAttribute("data-i18n", "none"); ept.textContent = subsText("Listening to the original voices to match the emotion… You can already review the Arabic.", "جارٍ الاستماع إلى الأصوات الأصلية لمطابقة المشاعر… يمكنك مراجعة النص العربي في هذه الأثناء."); }
    notify("info", auto ? subsText("Listening to the original voices to match the emotion…", "جارٍ الاستماع إلى الأصوات الأصلية لمطابقة المشاعر…") : "Starting emotion detection...");
    try {
        const res = await fetch("/api/detect_emotions", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: currentJobId, segments: segmentsData }) });
        const data = await res.json();
        if (data.error) { notify(auto ? "info" : "error", data.error); document.getElementById("emotionProgress").classList.add("hidden"); return false; }
        if (emotionPollTimer) clearInterval(emotionPollTimer);
        emotionPollTimer = setInterval(checkEmotionProgress, 2000);
        window._emotionsRun = true; if (window.lisanEmotionLabel) lisanEmotionLabel();
        return true;
    } catch (e) { notify(auto ? "info" : "error", e.message); document.getElementById("emotionProgress").classList.add("hidden"); return false; }
}
async function addTashkeel() {
    const targets = segmentsData.filter(s => (s.arabic_text || "").trim().length > 0 && !s.locked);
    if (!targets.length) { notify("error", "No unlocked Arabic text found. Locked lines are skipped."); return; }
    notify("info", "Adding tashkeel to " + targets.length + " unlocked line(s)...");
    showBusy("Adding tashkeel… this takes a few seconds.", "جارٍ إضافة التشكيل… يستغرق ذلك بضع ثوانٍ.");
    try {
        const res = await fetch("/api/tashkeel", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items: targets.map(s => ({ segment_id: s.segment_id, arabic_text: s.arabic_text })) }) });
        const data = await res.json();
        if (data.error) { notify("error", data.error); return; }
        let done = 0;
        (data.items || []).forEach(item => {
            const seg = segmentsData.find(s => s.segment_id === item.segment_id);
            if (seg && item.arabic_text) { seg.arabic_text = item.arabic_text; done++; }
        });
        renderTable();
        notify("success", "Tashkeel added to " + done + " unlocked line(s). Locked lines untouched.");
    } catch (e) { notify("error", "Tashkeel failed: " + e.message); } finally { hideBusy(); }
}
function shortGeneratePayload() {
    return JSON.parse(JSON.stringify({
        job_id: currentJobId || "", segments: segmentsData.map(s => Object.assign({}, s, { waqf: shortWaqfMode(s.waqf) })),
        tts_provider: document.getElementById("ttsProvider").value,
        gemini_voice: document.getElementById("geminiVoice").value,
        speaker_voices: speakerVoices,
        duration_mode: document.getElementById("durationMode").value,
        total_duration: totalDuration, cloned_voice_ids: window.clonedVoiceIds || []
    }));
}
var generateQuoteTimer = null, generateQuoteSerial = 0, generateQuoteStamp = "";
function scheduleGeneratePrice() {
    var badge = document.getElementById("badgeGenerate");
    if (!badge) return;
    var payload = shortGeneratePayload(), stamp = JSON.stringify(payload);
    if (stamp === generateQuoteStamp) return;
    clearTimeout(generateQuoteTimer);
    generateQuoteStamp = stamp;
    var serial = ++generateQuoteSerial;
    var translated = payload.segments.filter(s => (s.arabic_text || "").trim());
    if (!payload.job_id || !translated.length || translated.some(s => !payload.speaker_voices[s.speaker])) { setBadge("badgeGenerate", "—"); var pn0 = document.getElementById("generatePriceNote"); if (pn0) pn0.textContent = ""; return; }
    setBadge("badgeGenerate", "…");
    generateQuoteTimer = setTimeout(async function() {
        try {
            var response = await fetch("/api/generate/quote", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
            var quote = await response.json();
            if (serial !== generateQuoteSerial || stamp !== JSON.stringify(shortGeneratePayload())) return;
            if (!response.ok || !Number.isInteger(quote.credits) || quote.credits < 1) throw new Error("Unavailable quote");
            setBadge("badgeGenerate", quote.credits);
            var priceNote = document.getElementById("generatePriceNote");
            if (priceNote) {
                var textCredits = Number.isInteger(quote.analysis_credits) ? quote.analysis_credits : 0;
                priceNote.textContent = textCredits > 0 ? subsText("Includes " + textCredits + " credit(s) for the translation, text and voice-matching work already done on this project. Voices: " + (quote.credits - textCredits) + ".", "يشمل " + textCredits + " رصيد مقابل الترجمة والعمل النصي ومطابقة الأصوات الذي تم في هذا المشروع. الأصوات: " + (quote.credits - textCredits) + ".") : "";
            }
        } catch(e) { if(serial === generateQuoteSerial) { setBadge("badgeGenerate", "—"); generateQuoteStamp = ""; } }
    }, 400);
}
function shortRegenerationError(message) {
    const words = {
    "This request ID belongs to different work. Reload the project before starting a new take.": "يخص معرّف هذا الطلب عملاً مختلفاً. أعد تحميل المشروع قبل بدء محاولة جديدة.",
    "This take's audio is no longer available. Nothing was charged again.": "لم يعد صوت هذه المحاولة متاحاً. لم تُخصم أي أرصدة مرة أخرى.",
    "The line could not be re-spoken. Your credits were refunded.": "تعذرت إعادة نطق السطر. أُعيدت أرصدتك.",
    "The line could not be re-spoken. Your refund is pending and will be retried automatically.": "تعذرت إعادة نطق السطر. استعادة رصيدك قيد الانتظار وستتم إعادة محاولتها تلقائياً.",
    "This request's result could not be confirmed. Please contact support before starting another take.": "تعذر تأكيد نتيجة هذا الطلب. يرجى التواصل مع الدعم قبل بدء محاولة أخرى.",
    "This project has reached its re-speaking limit. Please contact support.": "وصل هذا المشروع إلى حد محاولات إعادة النطق. يرجى التواصل مع الدعم.",
    "Credit payments are temporarily paused. Please retry this same request later.": "خصم الأرصدة متوقف مؤقتاً. يرجى إعادة محاولة الطلب نفسه لاحقاً.",
    "This payment request could not be verified. Please contact support.": "تعذر التحقق من طلب الخصم هذا. يرجى التواصل مع الدعم.",
    "This earlier request has no available saved result. Nothing was charged again.": "لا توجد نتيجة محفوظة متاحة لهذا الطلب السابق. لم تُخصم أي أرصدة مرة أخرى.",
    "You do not have enough credits for this line. Add credits, then start a new take.": "رصيدك لا يكفي لهذا السطر. أضف أرصدة ثم ابدأ محاولة جديدة.",
    "Payment could not be confirmed. Retry this same request; no audio generation has started.": "تعذر تأكيد الخصم. أعد محاولة الطلب نفسه؛ لم يبدأ توليد الصوت.",
    "This request needs review. Please contact support before retrying.": "يحتاج هذا الطلب إلى مراجعة. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "The request was interrupted. Please contact support before retrying.": "انقطع الطلب. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "The generated audio could not be confirmed. Please contact support before retrying.": "تعذر تأكيد الصوت المولّد. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "This request could not be saved safely. Please contact support before retrying.": "تعذر حفظ هذا الطلب بأمان. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "This request's saved result could not be read. Please contact support before retrying.": "تعذرت قراءة النتيجة المحفوظة لهذا الطلب. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "We could not save this request safely. Please contact support before retrying.": "تعذر حفظ هذا الطلب بأمان. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.",
    "Retry this line to check the same request. No new take will be started.": "أعد محاولة هذا السطر للتحقق من الطلب نفسه. لن تبدأ محاولة جديدة."
};
    return window.currentLang === "ar" && words[message] ? words[message] : message;
}
// The Step 5.5 / timeline choices that shape the final mix (lines allowed to
// overlap, lines allowed to run into the silent gap, dragged offsets). Every
// request that rebuilds the final audio must carry them, otherwise the rebuilt
// mix silently drops what the user chose earlier. Generate and Apply already
// send the first two through the fetch wrapper further down.
function currentMixSettings() {
    const offsets = {}, dragged = typeof segmentOffsets === "object" && segmentOffsets ? segmentOffsets : {};
    Object.keys(dragged).forEach(k => { if (Math.abs(dragged[k]) > 0.001) offsets[k] = dragged[k]; });
    return {
        overlap_allowed: Object.assign({}, window.overlapAllowed || {}),
        dead_space_allowed: Object.assign({}, window.deadSpaceAllowed || {}),
        offsets: offsets
    };
}
function shortRegenerationKey(payload) {
    return "lisan_regenerate_v1:" + payload.job_id + ":" + payload.segment.segment_id;
}
function shortRegenerationUuid() {
    const source = window.crypto;
    if (!source) throw new Error(subsText("Please reload this page before re-speaking the line.", "يرجى إعادة تحميل الصفحة قبل إعادة نطق السطر."));
    if (typeof source.randomUUID === "function") return source.randomUUID();
    const bytes = source.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
    return hex.slice(0,8) + "-" + hex.slice(8,12) + "-" + hex.slice(12,16) + "-" + hex.slice(16,20) + "-" + hex.slice(20);
}
function shortRegenerationWork(value) {
    if (Array.isArray(value)) return value.map(shortRegenerationWork);
    if (value && typeof value === "object") {
        const sorted = {};
        Object.keys(value).sort().forEach(key => { sorted[key] = shortRegenerationWork(value[key]); });
        return sorted;
    }
    return value;
}
function shortRegenerationRequest(payload) {
    const key = shortRegenerationKey(payload);
    let saved;
    try { saved = JSON.parse(localStorage.getItem(key) || "null"); }
    catch (e) { throw new Error(subsText("This request could not be restored. Please contact support before retrying.", "تعذر استعادة هذا الطلب. يرجى التواصل مع الدعم قبل المحاولة مرة أخرى.")); }
    if (saved) {
        const work = Object.assign({}, saved);
        delete work.operation_id; delete work.accepted_credits;
        // Mix choices (overlap / silent gap / offsets) do not change the paid take, so a changed
        // checkbox must not block retrying an unresolved request; the saved request keeps its own.
        const mixOnly = Object.assign({}, payload);
        ["overlap_allowed", "dead_space_allowed", "offsets"].forEach(key => { delete work[key]; delete mixOnly[key]; });
        if (JSON.stringify(shortRegenerationWork(work)) !== JSON.stringify(shortRegenerationWork(mixOnly)))
            throw new Error(subsText("A previous request for this line is unresolved. Restore its text and settings before retrying, or contact support.", "لم تُحسم نتيجة الطلب السابق لهذا السطر. أعد نصه وإعداداته السابقة قبل المحاولة، أو تواصل مع الدعم."));
        return saved;
    }
    return Object.assign({}, payload, { operation_id: shortRegenerationUuid() });
}
function saveShortRegeneration(payload) {
    try { localStorage.setItem(shortRegenerationKey(payload), JSON.stringify(payload)); }
    catch (e) { throw new Error(subsText("Please allow this page to save the request before re-speaking the line.", "يرجى السماح لهذه الصفحة بحفظ الطلب قبل إعادة نطق السطر.")); }
}
function finishShortRegeneration(payload) {
    try { localStorage.removeItem(shortRegenerationKey(payload)); } catch (e) {}
}

async function quoteShortPrice(endpoint, payload) {
    const res = await fetch(endpoint, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const quote = await res.json();
    if (!res.ok || quote.error || !Number.isInteger(quote.credits) || quote.credits < 1)
        throw new Error(quote.error || subsText("The price is unavailable. Please try again.", "السعر غير متاح. حاول مرة أخرى."));
    payload.accepted_credits = quote.credits;
    return quote;
}

async function generateAudio() {
    const speakersWithText = [...new Set(segmentsData.filter(s => s.arabic_text.trim()).map(s => s.speaker))];
    const missing = speakersWithText.filter(sp => !speakerVoices[sp]);
    if (missing.length) { notify("error", "No voice for: " + missing.join(", ") + ". Pick voices in Step 4 (or Auto-Assign) first."); return; }
    if (!segmentsData.some(s => s.arabic_text.trim().length > 0)) { notify("error", "Fill at least one Arabic translation."); return; }
    const button = document.getElementById("generateButton");
    if (button.disabled) return;
    button.disabled = true;
    // Snapshot the click's exact text and voice choices before checking its server price.
    const payload = shortGeneratePayload();
    let started = false;
    try {
        const quote = await quoteShortPrice("/api/generate/quote", payload);
        setBadge("badgeGenerate", quote.credits);
        document.getElementById("genProgress").classList.remove("hidden");
        notify("info", subsText("Generating Arabic audio. Cost: ", "جارٍ توليد الصوت العربي. التكلفة: ") + quote.credits + subsText(" credits.", " رصيد."));
        const res = await fetch("/api/generate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
        const data = await res.json();
        if (!res.ok || data.error) throw new Error(data.error || "Audio generation could not be started.");
        started = true;
        if (generatePollTimer) clearInterval(generatePollTimer);
        generatePollTimer = setInterval(checkGenerateProgress, 1000);
    } catch (e) { notify("error", e.message); }
    finally {
        if (!started) { button.disabled = false; document.getElementById("genProgress").classList.add("hidden"); }
    }
}
async function regenerateLine(i, btn, betterActing) {
    if (btn.disabled) return;
    const seg = segmentsData[i];
    if (!(seg.arabic_text || "").trim()) { notify("error", "This line has no Arabic text yet."); return; }
    const voice_id = speakerVoices[seg.speaker] || "";
    if (!voice_id) { notify("error", "No voice for " + seg.speaker + ". Pick one in Step 4 first."); return; }
    btn.disabled = true; btn.textContent = "⏳";
    let payload = null, busyKey = null;
    try {
        payload = JSON.parse(JSON.stringify({
            job_id: currentJobId || "", segment: Object.assign({}, seg, { waqf: shortWaqfMode(seg.waqf) }),
            segments: segmentsData.map(s => Object.assign({}, s, { waqf: shortWaqfMode(s.waqf) })),
            voice_id: voice_id, tempo_mode: seg.tempo_mode || "excellent", better_acting: !!betterActing,
            duration_mode: document.getElementById("durationMode").value, total_duration: totalDuration,
            ...currentMixSettings()
        }));
        busyKey = shortRegenerationKey(payload);
        window._shortRegenerationBusy = window._shortRegenerationBusy || {};
        if (window._shortRegenerationBusy[busyKey]) { busyKey = null; return; }
        window._shortRegenerationBusy[busyKey] = true;
        payload = shortRegenerationRequest(payload);
        // An unresolved click keeps its accepted price and ID across reloads.
        if (!Number.isInteger(payload.accepted_credits)) await quoteShortPrice("/api/regenerate_line/quote", payload);
        saveShortRegeneration(payload);
        notify("info", `Re-speaking line ${i + 1} only...`);
        const res = await fetch("/api/regenerate_line", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (data && data.operation_complete === true) finishShortRegeneration(payload);
        if (!res.ok || !data || data.status !== "success") {
            notify("error", subsText("Regenerate failed: ", "فشلت إعادة النطق: ") + shortRegenerationError((data && (data.error || data.detail)) || "Retry this line to check the same request. No new take will be started."));
            return;
        }
        finishShortRegeneration(payload);
        const cr = data.credits_charged;
        // film-like acting (1.111.0): say whether the line was acted like the original or kept its voice
        if (data.acting === "seed") notify("success", subsText("Line " + (i + 1) + " was acted again like the original actor, in the same voice.", "أُعيد أداء السطر " + (i + 1) + " كما أدّاه الممثل الأصلي، بالصوت نفسه."));
        else if (betterActing || data.acting) notify("info", subsText("Line " + (i + 1) + " kept its current voice: the new acting was not exact enough (a word was missing or mispronounced, or it did not fit the time).", "احتفظ السطر " + (i + 1) + " بصوته الحالي: الأداء الجديد لم يكن دقيقاً بما يكفي (كلمة ناقصة أو نطق خاطئ، أو لم يناسب الوقت)."));
        if (typeof refreshCredits === "function") refreshCredits();
        notify("success", window.currentLang === "ar"
            ? `تمت إعادة توليد السطر ${i + 1}. التكلفة: ${cr} رصيد. تم تحديث الصوت النهائي؛ استمع إليه في الخطوة 6 عند ${seg.start} ثانية.` + (data.tempo_warning ? " ⚠️ تمت زيادة سرعة هذا السطر ضمن الحد المسموح." : "")
            : `Line ${i + 1} re-spoken. Cost: ${cr} credits. The final audio was rebuilt — play Step 6 at ${seg.start}s to hear it.` + (data.tempo_warning ? " ⚠️ This line was sped up as much as allowed." : ""));
        // Keep the timeline's Arabic-audio-duration overlay in sync: a bulk
        // Generate refreshes window._lineDurations via checkGenerateProgress,
        // but re-speaking a single line here never did, so the overlay kept
        // showing the stale (or no) duration after changing this line's Time
        // Stretch setting and re-speaking it. Update it here and force a
        // redraw so the change is visible immediately.
        if (data.stretched_duration) {
            window._lineDurations = window._lineDurations || {};
            window._lineDurations[seg.segment_id] = data.stretched_duration;
        }
        if (typeof renderTimeline === "function") renderTimeline();
        // Keep the Step 5.5 table's "needs attention" marking in sync with what
        // actually happened to this line and to the mix as a whole -- the mark
        // clears itself the moment these flags say the issue is gone.
        var _vln = (window._volumeLines || []).find(function (v) { return v.segment_id === seg.segment_id; });
        if (_vln) _vln.tempo_warning = !!data.tempo_warning;
        if (_vln && data.line) {
            // fresh take -> fresh measured loudness; slider returns to the auto-matched level for this line
            _vln.orig_db = data.line.orig_db; _vln.dub_db = data.line.dub_db; _vln.auto_gain_db = data.line.auto_gain_db;
            window._volumeGains = window._volumeGains || {};
            window._volumeGains[seg.segment_id] = Number(data.line.auto_gain_db) || 0;
        }
        if (data.mix && Array.isArray(data.mix.trimmed_segment_ids)) {
            var _trimmedNow = {};
            data.mix.trimmed_segment_ids.forEach(function (sid) { _trimmedNow[sid] = true; });
            (window._volumeLines || []).forEach(function (ln) { ln.trimmed = !!_trimmedNow[ln.segment_id]; });
        }
        if (typeof window.buildVolumeTable === "function") window.buildVolumeTable(window._volumeLines || []);
        const au = document.querySelector("#audioResults audio");
        if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        fetchUsage();
    } catch (e) {
        notify("error", e.message);
    } finally {
        if (busyKey && window._shortRegenerationBusy) delete window._shortRegenerationBusy[busyKey];
        btn.disabled = false; btn.textContent = betterActing ? "🎭" : "🔄";
    }
}

// Pure editing action for the Step 5.5 Time Stretch dropdown: re-warps this
// line's ALREADY-GENERATED audio to the newly picked setting instantly — no
// new TTS call, no ElevenLabs credits spent, unlike regenerateLine() above
// (which re-speaks the line from scratch and is for when the text, emotion,
// voice, or the Step 2 time span itself changes). Silently does nothing if
// the line hasn't been generated yet, so picking a setting ahead of time
// doesn't produce a confusing error.
async function restretchLine(seg) {
    if (!seg || !(seg.arabic_text || "").trim()) return;
    try {
        const res = await fetch("/api/restretch_line", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                job_id: currentJobId || "",
                segment: seg,
                segments: segmentsData,
                tempo_mode: seg.tempo_mode || "excellent",
                duration_mode: document.getElementById("durationMode").value,
                total_duration: totalDuration,
                ...currentMixSettings()
            })
        });
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (!data || data.status !== "success") {
            if (data && data.error && data.error !== "not_generated") notify("error", "Speed adjustment failed: " + data.error);
            return;
        }
        if (data.stretched_duration) {
            window._lineDurations = window._lineDurations || {};
            window._lineDurations[seg.segment_id] = data.stretched_duration;
        }
        if (typeof renderTimeline === "function") renderTimeline();
        if (window.VOL_NODES && window.VOL_NODES[seg.segment_id]) {
            try { window.VOL_NODES[seg.segment_id].a.pause(); } catch (e) {}
            delete window.VOL_NODES[seg.segment_id];
        }
        // Same needs-attention sync as regenerateLine() -- keeps the Step 5.5
        // table's warning mark accurate (and auto-clearing) after a pure
        // Time Stretch re-warp too, not just a full re-speak.
        var _vln2 = (window._volumeLines || []).find(function (v) { return v.segment_id === seg.segment_id; });
        if (_vln2) _vln2.tempo_warning = !!data.tempo_warning;
        if (_vln2 && data.line) {
            // speed change alters the measured level slightly; keep the user's gain, refresh the numbers
            _vln2.orig_db = data.line.orig_db; _vln2.dub_db = data.line.dub_db; _vln2.auto_gain_db = data.line.auto_gain_db;
        }
        if (data.mix && Array.isArray(data.mix.trimmed_segment_ids)) {
            var _trimmedNow2 = {};
            data.mix.trimmed_segment_ids.forEach(function (sid) { _trimmedNow2[sid] = true; });
            (window._volumeLines || []).forEach(function (ln) { ln.trimmed = !!_trimmedNow2[ln.segment_id]; });
        }
        if (typeof window.buildVolumeTable === "function") window.buildVolumeTable(window._volumeLines || []);
        const au = document.querySelector("#audioResults audio");
        if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        const idx = segmentsData.indexOf(seg);
        notify("success", `Line ${idx + 1} speed adjusted.` + (data.tempo_warning ? " ⚠️ This line was sped up as much as allowed." : ""));
    } catch (e) {
        // Quiet auto-apply on a dropdown change — don't nag on a network hiccup.
    }
}


async function startTranscribe() {
    const file = document.getElementById("audioFile").files[0];
    if (!file) { notify("error", "Choose an audio or video file first."); return; }
    const consentBox = document.getElementById("voiceConsentCheckbox");
    if (consentBox && !consentBox.checked) {
        notify("error", "Please check the voice-rights consent box in Step 1 before starting.");
        consentBox.scrollIntoView({ behavior: "smooth", block: "center" });
        return;
    }
    if (file.size > MAX_TRIM_UPLOAD_BYTES) {
        notify("error", "File too large (" + (file.size / 1048576).toFixed(0) + " MB). The limit is " + (MAX_TRIM_UPLOAD_BYTES / 1048576) + " MB — please compress it or cut it shorter first.");
        return;
    }
    const lipsyncBox = document.getElementById("lipsyncWantedCheckbox");
    const lipsyncWanted = !!(lipsyncBox && lipsyncBox.checked);
    // Whole seconds, matching the server (LIPSYNC_MAX_SEC / NO_LIPSYNC_MAX_SEC).
    const maxDur = lipsyncWanted ? LIPSYNC_MAX_DURATION_SEC : Math.floor(MAX_DURATION_SEC);
    const dur = await probeFileDuration(file);
    if (dur !== null && dur < MIN_DURATION_SEC) {
        notify("error", "This clip is only " + dur.toFixed(1) + " seconds long. The minimum is " + MIN_DURATION_SEC + " seconds.");
        return;
    }
    // Too long, or too big for a direct upload: instead of turning the user
    // away, let them pick the section to dub (the server cuts it out).
    let trimStart = -1, trimEnd = -1;
    const tooLong = dur !== null && dur > maxDur;
    const tooBig = file.size > MAX_UPLOAD_BYTES;
    if (tooLong || tooBig) {
        const pick = await LisanDialog.trim(file, {
            duration: dur, maxSec: maxDur, minSec: MIN_DURATION_SEC,
            reason: tooLong ? "long" : "size",
            sizeMB: file.size / 1048576, capMB: MAX_UPLOAD_BYTES / 1048576, longDub: tooLong
        });
        if (pick && pick.longDub) { lisanHandOffToLongDub(file); return; }
        if (!pick) return;
        trimStart = pick.start; trimEnd = pick.end;
    }
    const effDur = trimStart >= 0 ? (trimEnd - trimStart) : dur;
    // Not a blocker -- cloning can still run on a shorter clip, it just may
    // not sound as convincing (ElevenLabs' own guidance: ~30s of clean
    // audio is where they've seen consistently good results). Worth
    // telling the user up front rather than only after they've spent
    // credits on a clone that doesn't sound like the speaker.
    if (effDur !== null && effDur < CLONE_QUALITY_WARN_SEC) {
        notify("info", "Heads up: this clip is under " + CLONE_QUALITY_WARN_SEC + " seconds. Voice cloning can still run, but a longer clip usually sounds more convincing.");
    }
    // Blank field -> 0, which whisper_service.py already treats as "no
    // hint, auto-detect" (both in the diarization call and in the "only
    // found fewer than requested" warning, which only fires when
    // speaker_count is truthy). Defaulting a blank field to 2 here used to
    // silently turn "I didn't specify a count" into "I specifically asked
    // for 2", which is what produced a confusing warning for a 1-speaker
    // video nobody actually requested 2 speakers for.
    const speakerCount = parseInt(document.getElementById("speakerCount").value, 10) || 0;
    const form = new FormData();
    form.append("file", file);
    currentSourceLanguage = LisanSource.normalise(document.getElementById("sourceLanguage") && document.getElementById("sourceLanguage").value);
    form.append("source_language", currentSourceLanguage);
    form.append("speaker_count", speakerCount);
    form.append("voice_consent", "true");
    form.append("lipsync", lipsyncWanted ? "true" : "false");
    // remembered for this job: Step 7 (lip-sync) is only shown when it was chosen in Step 1
    window._lipsyncWantedAtUpload = lipsyncWanted;
    if (trimStart >= 0) {
        form.append("trim_start", String(trimStart));
        form.append("trim_end", String(trimEnd));
    }
    const pf = document.getElementById("progressFill");
    const pt = document.getElementById("progressText");
    document.getElementById("progressSection").classList.remove("hidden");
    if (pf) pf.style.width = "0%";
    if (pt) pt.textContent = "Uploading... 0%";
    notify("info", "Uploading and starting transcription...");
    try {
        const data = await new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            xhr.open("POST", "/api/transcribe");
            xhr.upload.onprogress = function (e) {
                if (e.lengthComputable && pf && pt) {
                    const pct = Math.round((e.loaded / e.total) * 100);
                    pf.style.width = pct + "%";
                    pt.textContent = "Uploading... " + pct + "%";
                }
            };
            xhr.upload.onload = function () {
                if (pf) pf.style.width = "100%";
                if (pt) pt.textContent = "Upload complete. Starting...";
            };
            xhr.onload = function () {
                try { resolve(JSON.parse(xhr.responseText)); }
                catch (e) { reject(new Error("Bad server response")); }
            };
            xhr.onerror = function () { reject(new Error("Network error during upload")); };
            xhr.send(form);
        });
        // The server refused the upload (too long / too big / can't cut the
        // chosen section / out of credits ...): say why instead of polling a
        // job that doesn't exist.
        if (!data || !data.job_id) {
            const why = data && (data.error || (typeof data.detail === "string" ? data.detail : ""));
            notify("error", why || "The upload was not accepted. Please try again.");
            document.getElementById("progressSection").classList.add("hidden");
            return;
        }
        currentJobId = data.job_id; originalSegments = [];
        speakerVoices = {}; speakerVoiceNames = {}; speakerChoices = {}; clonedBySpeaker = {};
        voicePools = { male: [], female: [] };
        if (pt) pt.textContent = "Upload complete. Starting...";
        if (transcribePollTimer) clearInterval(transcribePollTimer);
        transcribePollTimer = setInterval(checkTranscribeProgress, 1000);
    } catch (e) {
        notify("error", "Transcribe failed: " + e.message);
    }
}

// --- Progress bar text restoration ---
const _origCheckTranscribe = checkTranscribeProgress;
checkTranscribeProgress = async function() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/${currentJobId}`);
    const data = await res.json();
    const fill = document.getElementById("progressFill");
    const txt = document.getElementById("progressText");
    if (fill && txt) {
        fill.style.width = data.percent + "%";
        txt.textContent = data.percent + "%" + (data.status_text ? " — " + data.status_text : "");
    }
    if (data.is_video !== undefined) isVideoUpload = data.is_video;
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(transcribePollTimer);
        segmentsData = data.segments;
        segmentsData.forEach(s => { s.start = Number(Number(s.start).toFixed(2)); s.end = Number(Number(s.end).toFixed(2)); s.locked = false; });
        originalSegments = JSON.parse(JSON.stringify(segmentsData));
        totalDuration = data.full_duration || 0;
        let message = "Transcription complete.";
        if (data.detected_speakers > 0) message += ` Detected speakers: ${data.detected_speakers}.`;
        if (data.warning) notify("error", "⚠️ " + data.warning);
        notify("success", message + " Use 🔒 to protect lines from Auto-Fix, Translate and Tashkeel.");
        renderTable(); renderSpeakerVoices();
        ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(id => document.getElementById(id).classList.remove("hidden"));
        updateBadges(); fetchUsage();
    }
    if (data.status === "error") { clearInterval(transcribePollTimer); notify("error", data.error); }
};

const _origCheckGen = checkGenerateProgress;
checkGenerateProgress = async function() {
    const res = await fetch("/api/progress/generate?job_id=" + encodeURIComponent(currentJobId || ""));
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("genProgressFill");
    const txt = document.getElementById("genProgressText");
    if (fill && txt && typeof data.percent === "number") {
        fill.style.width = data.percent + "%";
        txt.textContent = data.percent + "%";
    }
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(generatePollTimer);
        document.getElementById("generateButton").disabled = false;
        const r = data.result || {};
        notify("success", "Arabic audio generated and merged.");
        document.getElementById("resultSection").classList.remove("hidden");
        document.getElementById("audioResults").innerHTML = `
            ${resultSummaryHtml(r)}
            <audio controls src="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}"></audio>
            <div class="download-buttons"><a href="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}" download="final_dubbed.mp3">⬇️ Download MP3</a></div>`;
        // Step 7 (lip-sync) stays hidden -- disabled in config.py
        // (LIPSYNC_ENABLED) until a provider proves reliable; see that
        // comment for why. mergeSection (Step 6's "merge into video") is
        // unrelated and still reveals normally.
        if (isVideoUpload) { document.getElementById("mergeSection").classList.remove("hidden"); }
        fetchUsage(); updateBadges();
    }
    if (data.status === "error") { clearInterval(generatePollTimer); document.getElementById("generateButton").disabled = false; notify("error", data.error); }
};


// --- Fix clone analysis table population ---
async function analyzeSpeakers() {
    if (!segmentsData.length) { notify("error", "No segments found."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))].sort();
    const analysis = names.map(name => {
        const segs = segmentsData.filter(s => (s.speaker || "Speaker 1") === name && (s.text || "").trim());
        const total = segs.reduce((a, s) => a + Math.max(0, s.end - s.start), 0);
        const total_time = Math.round(total * 10) / 10;
        const n = segs.length;
        let status, message;
        if (total_time < 1.0) { status = "bad"; message = `❌ Cannot clone — only ${total_time}s of speech across ${n} line(s). At least 1 second is required. Use a library voice in Step 4 instead.`; }
        else if (total_time < 3.0) { status = "warning"; message = `⚠️ Barely enough (${total_time}s across ${n} line(s)). The clone will likely sound robotic. A library voice may sound better.`; }
        else if (total_time < 10.0) { status = "warning"; message = `🟡 Acceptable (${total_time}s across ${n} line(s)). Decent clone, but may not fully capture the speaker's character.`; }
        else if (total_time < 20.0) { status = "good"; message = `✅ Good (${total_time}s across ${n} line(s)). Enough audio for a natural clone.`; }
        else { status = "good"; message = `🌟 Excellent (${total_time}s across ${n} line(s)). Best possible clone quality.`; }
        return { speaker: name, total_time, num_segments: n, status, message };
    });
    const tbody = document.querySelector("#cloneAnalysisTable tbody");
    tbody.innerHTML = "";
    analysis.forEach(item => {
        const row = document.createElement("tr");
        const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = item.status !== "bad"; cb.dataset.speaker = item.speaker;
        const c0 = document.createElement("td"); c0.appendChild(cb); row.appendChild(c0);
        const c1 = document.createElement("td"); c1.textContent = item.speaker; row.appendChild(c1);
        const c2 = document.createElement("td"); c2.textContent = `${item.total_time}s (${item.num_segments} line${item.num_segments > 1 ? "s" : ""})`; row.appendChild(c2);
        const c3 = document.createElement("td"); c3.textContent = item.message; c3.style.color = item.status === "good" ? "#059669" : (item.status === "warning" ? "#d97706" : "#dc2626"); c3.style.fontSize = "0.9em"; row.appendChild(c3);
        tbody.appendChild(row);
    });
    document.getElementById("cloneAnalysisSection").classList.remove("hidden");
    notify("success", "Review the guidance. Speakers marked ❌ are unchecked automatically.");
}


// ===== FIXED: Progress text (no double bar) =====
const _origCheckTranscribe2 = checkTranscribeProgress;
checkTranscribeProgress = async function() {
    if (!currentJobId) return;
    const res = await fetch(`/api/progress/${currentJobId}`);
    const data = await res.json();
    const fill = document.getElementById("progressFill");
    const txt = document.getElementById("progressText");
    if (fill) fill.style.width = (data.percent || 0) + "%";
    if (txt) txt.textContent = (data.percent || 0) + "%" + (data.status_text ? " — " + data.status_text : "") + "... please wait";
    if (data.is_video !== undefined) isVideoUpload = data.is_video;
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(transcribePollTimer);
        segmentsData = data.segments;
        segmentsData.forEach(s => { s.start = Number(Number(s.start).toFixed(2)); s.end = Number(Number(s.end).toFixed(2)); s.locked = false; });
        originalSegments = JSON.parse(JSON.stringify(segmentsData));
        totalDuration = data.full_duration || 0;
        let message = "Transcription complete.";
        if (data.detected_speakers > 0) message += ` Detected speakers: ${data.detected_speakers}.`;
        if (data.warning) notify("error", "⚠️ " + data.warning);
        notify("success", message + " Use 🔒 to protect lines from Auto-Fix, Translate and Tashkeel.");
        renderTable(); renderSpeakerVoices();
        ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(id => document.getElementById(id).classList.remove("hidden"));
        updateBadges(); fetchUsage();
    }
    if (data.status === "error") { clearInterval(transcribePollTimer); notify("error", data.error); }
};

const _origCheckGen2 = checkGenerateProgress;
checkGenerateProgress = async function() {
    const res = await fetch("/api/progress/generate?job_id=" + encodeURIComponent(currentJobId || ""));
    const data = await res.json();
    if (!data || data.status === "not_found") return;
    const fill = document.getElementById("genProgressFill");
    const txt = document.getElementById("genProgressText");
    if (fill && typeof data.percent === "number") fill.style.width = data.percent + "%";
    if (txt && typeof data.percent === "number") txt.textContent = data.percent + "% — generating audio... please wait";
    if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
        clearInterval(generatePollTimer);
        document.getElementById("generateButton").disabled = false;
        const r = data.result || {};
        notify("success", "Arabic audio generated and merged.");
        document.getElementById("resultSection").classList.remove("hidden");
        document.getElementById("audioResults").innerHTML = `
            ${resultSummaryHtml(r)}
            <audio controls src="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}"></audio>
            <div class="download-buttons"><a href="/api/download/${encodeURIComponent(currentJobId || "")}_final_dubbed.mp3?cache=${Date.now()}" download="final_dubbed.mp3">⬇️ Download MP3</a></div>`;
        // Step 7 (lip-sync) stays hidden -- disabled in config.py
        // (LIPSYNC_ENABLED) until a provider proves reliable; see that
        // comment for why. mergeSection (Step 6's "merge into video") is
        // unrelated and still reveals normally.
        if (isVideoUpload) { document.getElementById("mergeSection").classList.remove("hidden"); }
        fetchUsage(); updateBadges();
    }
    if (data.status === "error") { clearInterval(generatePollTimer); document.getElementById("generateButton").disabled = false; notify("error", data.error); }
};


// ===== FIXED: Remove duplicate # column injection =====
(function removeDuplicateNumCol() {
    const tr = document.querySelector("#segmentsTable thead tr");
    if (!tr) return;
    const ths = tr.querySelectorAll("th");
    // If first two THs both say "#", remove the second one (injected by old code)
    if (ths.length >= 2 && ths[0].textContent.trim() === "#" && ths[1].textContent.trim() === "#") {
        ths[1].remove();
    }
})();

// ===== FIXED: Clone analysis table (frontend-computed, always populates) =====
async function analyzeSpeakers() {
    if (!segmentsData.length) { notify("error", "No segments found."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))].sort();
    const analysis = names.map(name => {
        const segs = segmentsData.filter(s => (s.speaker || "Speaker 1") === name && (s.text || "").trim());
        const total = segs.reduce((a, s) => a + Math.max(0, s.end - s.start), 0);
        const total_time = Math.round(total * 10) / 10;
        const n = segs.length;
        let status, message;
        if (total_time < 1.0) { status = "bad"; message = `❌ Cannot clone — only ${total_time}s across ${n} line(s). Need ≥1s. Use a library voice in Step 4.`; }
        else if (total_time < 3.0) { status = "warning"; message = `⚠️ Barely enough (${total_time}s, ${n} line(s)). Clone may sound robotic.`; }
        else if (total_time < 10.0) { status = "warning"; message = `🟡 Acceptable (${total_time}s, ${n} line(s)). Decent clone.`; }
        else if (total_time < 20.0) { status = "good"; message = `✅ Good (${total_time}s, ${n} line(s)). Natural clone expected.`; }
        else { status = "good"; message = `🌟 Excellent (${total_time}s, ${n} line(s)). Best quality clone.`; }
        return { speaker: name, total_time, num_segments: n, status, message };
    });
    const tbody = document.querySelector("#cloneAnalysisTable tbody");
    tbody.innerHTML = "";
    analysis.forEach(item => {
        const row = document.createElement("tr");
        const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = item.status !== "bad"; cb.dataset.speaker = item.speaker;
        const c0 = document.createElement("td"); c0.style.textAlign = "center"; c0.appendChild(cb); row.appendChild(c0);
        const c1 = document.createElement("td"); c1.textContent = item.speaker; row.appendChild(c1);
        const c2 = document.createElement("td"); c2.textContent = `${item.total_time}s (${item.num_segments} line${item.num_segments > 1 ? "s" : ""})`; row.appendChild(c2);
        const c3 = document.createElement("td"); c3.textContent = item.message; c3.style.color = item.status === "good" ? "#059669" : (item.status === "warning" ? "#d97706" : "#dc2626"); c3.style.fontSize = "0.9em"; row.appendChild(c3);
        tbody.appendChild(row);
    });
    document.getElementById("cloneAnalysisSection").classList.remove("hidden");
    notify("success", "Review the guidance below. Speakers marked ❌ are unchecked automatically.");
}


// ===== FIX: Step 4 speaker voices table population =====
async function renderSpeakerVoices() {
    const tbody = document.querySelector("#speakerVoicesTable tbody");
    if (!tbody) return;
    tbody.innerHTML = "";
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))];
    if (!names.length) return;
    const hasPools = voicePools.male.length > 0 || voicePools.female.length > 0;
    if (!hasPools) await ensureVoicePools();
    names.forEach(name => {
        const row = document.createElement("tr");
        const c1 = document.createElement("td"); c1.textContent = name; c1.style.fontWeight = "600"; row.appendChild(c1);
        const c2 = document.createElement("td");
        const sel = document.createElement("select");
        sel.style.width = "100%";
        // Cloned voice option
        if (clonedBySpeaker[name]) {
            const o = document.createElement("option"); o.value = "clone"; o.textContent = "🎙️ Cloned voice (from video)"; sel.appendChild(o);
        }
        // Male voices
        const addGroup = (g, label) => {
            (voicePools[g] || []).slice(0, 8).forEach((p, i) => {
                const o = document.createElement("option"); o.value = g + ":" + voiceNumber(p, i); o.textContent = voiceOptionText(label, p, i); sel.appendChild(o);
            });
        };
        addGroup("male", "🎲 Male voice");
        addGroup("female", "🎲 Female voice");
        // Fallback if no pools loaded
        if (!clonedBySpeaker[name] && !voicePools.male.length && !voicePools.female.length) {
            const o = document.createElement("option"); o.value = ""; o.textContent = "— Loading voices… —"; sel.appendChild(o);
        }
        sel.value = speakerChoices[name] || "";
        sel.onchange = () => { speakerChoices[name] = sel.value; applyChoice(name); renderSpeakerVoices(); };
        c2.appendChild(sel);
        // Show current assignment
        const info = document.createElement("div");
        info.style.cssText = "font-size:12px;color:#6b7280;margin-top:4px;";
        info.textContent = speakerVoiceNames[name] || "";
        c2.appendChild(info);
        row.appendChild(c2);
        tbody.appendChild(row);
    });
}

// ===== FIX: Ensure voice pools load properly =====
async function ensureVoicePools() {
    if (voicePools.male.length || voicePools.female.length) return true;
    try {
        const res = await fetch("/api/voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
        const data = await res.json();
        if (data.error || !data.voices) return false;
        availableVoices = data.voices;
        buildVoicePools(availableVoices);
        return true;
    } catch (e) { return false; }
}

async function loadVoiceOptions() {
    const ok = await ensureVoicePools();
    if (ok) { notify("success", "Voice options loaded. Pick a voice per speaker below."); renderSpeakerVoices(); }
    else notify("error", "Could not load the voice library. Please try again in a moment.");
}

async function autoAssignVoices() {
    const ok = await ensureVoicePools();
    if (!ok) { notify("error", "Voice library unavailable. Please try again in a moment."); return; }
    const names = [...new Set(segmentsData.map(s => s.speaker || "Speaker 1"))];
    names.forEach(name => {
        if (speakerChoices[name]) { applyChoice(name); return; }
        if (clonedBySpeaker[name]) { speakerChoices[name] = "clone"; applyChoice(name); return; }
        let g = speakerGenderOf(name);
        let pool = voicePools[g];
        if (!pool.length) { g = (g === "male" ? "female" : "male"); pool = voicePools[g]; }
        if (!pool.length) return;
        const usedIds = new Set(Object.values(speakerVoices));
        const freeIdx = pool.map((p, i) => i).filter(i => !usedIds.has(pool[i].voice_id));
        const pick = freeIdx.length ? freeIdx[Math.floor(Math.random() * freeIdx.length)] : Math.floor(Math.random() * pool.length);
        speakerChoices[name] = g + ":" + voiceNumber(pool[pick], pick);
        applyChoice(name);
    });
    renderSpeakerVoices();
    notify("success", "Voices auto-assigned. You can change any speaker's voice in the Step 4 table.");
}

// ===== USER HEADER =====
(function loadUserInfo() {
    fetch("/api/user/info").then(function(r) { if (!r.ok) throw new Error("Account unavailable"); return r.json(); }).then(function(data) {
        var nameEl = document.getElementById("userName");
        var credEl = document.getElementById("creditsDisplay");
        var credNum = document.getElementById("creditsNum");
        if (nameEl) nameEl.textContent = data.name || "";
        if (!data.is_guest && credEl && credNum) {
            credNum.textContent = Number.isFinite(data.credits) && data.credits >= 0 ? data.credits : "…";
            credEl.style.display = "inline-block";
        }
        window.LIPSYNC_ENABLED = !!data.lipsync_enabled;
        notifyLogForUser(data.uid || data.name || data.email || "", data.login_id);
        if (typeof placeNotifyHistoryUI === "function") placeNotifyHistoryUI();
        if (window.hideAppGate) window.hideAppGate();
    }).catch(function() { if (window.hideAppGate) window.hideAppGate(); });
})();





// ===== FILE UPLOAD LABEL =====
function onFileSelected(input) {
    var label = document.getElementById("fileUploadText");
    var step15 = document.getElementById("step1_5Card");
    var consentSection = document.getElementById("voiceConsentSection");
    var consentBox = document.getElementById("voiceConsentCheckbox");
    if (input.files && input.files[0]) {
        var f = input.files[0];
        var sizeMB = (f.size / (1024 * 1024)).toFixed(1);
        var fullText = f.name + " (" + sizeMB + " MB)";
        label.textContent = fullText;
        label.title = fullText; // full name on hover -- text may be truncated visually
        if (step15) step15.classList.remove("hidden");
        // Only show the consent checkbox once there's actually a file to
        // certify about. New upload -- require fresh consent for it. If a
        // previous upload in this same page session was already certified
        // and locked (see onVoiceConsentChanged), re-enable and uncheck it
        // here so it can't be silently carried over to a different file.
        if (consentSection) consentSection.classList.remove("hidden");
        if (consentBox) { consentBox.checked = false; consentBox.disabled = false; }
    } else {
        label.textContent = "Upload Media";
        label.title = "";
        if (consentSection) consentSection.classList.add("hidden");
        if (consentBox) { consentBox.checked = false; consentBox.disabled = false; }
    }
}

// Once checked, lock the voice-rights checkbox so it can't be casually
// unchecked afterward -- the certification was made for this specific
// upload. onFileSelected (above) re-enables and resets it the moment a
// new file is chosen, so the next upload needs its own fresh consent.
function onVoiceConsentChanged(checkbox) {
    if (checkbox && checkbox.checked) checkbox.disabled = true;
}

// ===== USER HEADER =====
(function loadUserInfo() {
    fetch("/api/user/info").then(function(r) { if (!r.ok) throw new Error("Account unavailable"); return r.json(); }).then(function(data) {
        var nameEl = document.getElementById("userName");
        var credEl = document.getElementById("creditsDisplay");
        var credNum = document.getElementById("creditsNum");
        if (nameEl) nameEl.textContent = data.name || "";
        if (!data.is_guest && credEl && credNum) {
            credNum.textContent = Number.isFinite(data.credits) && data.credits >= 0 ? data.credits : "…";
            credEl.style.display = "inline-block";
        }
        window.LIPSYNC_ENABLED = !!data.lipsync_enabled;
        notifyLogForUser(data.uid || data.name || data.email || "", data.login_id);
        if (typeof placeNotifyHistoryUI === "function") placeNotifyHistoryUI();
        if (window.hideAppGate) window.hideAppGate();
    }).catch(function() { if (window.hideAppGate) window.hideAppGate(); });
})();

function doLogout() {
    try { sessionStorage.removeItem(NOTIFY_LOG_KEY); sessionStorage.removeItem(NOTIFY_LOG_OWNER_KEY); } catch (e) {}
    fetch("/api/logout", { method: "POST" }).then(function() {
        // Also clear Supabase session if available
        if (typeof window.supabase !== "undefined" && window.__SUPABASE_URL) {
            try {
                var sb = window.supabase.createClient(window.__SUPABASE_URL, window.__SUPABASE_KEY || "");
                sb.auth.signOut();
            } catch(e) {}
        }
        window.location.href = "/login";
    }).catch(function() {
        window.location.href = "/login";
    });
}

function refreshCredits() {
    fetch("/api/user/info").then(function(r) { if (!r.ok) throw new Error("Account unavailable"); return r.json(); }).then(function(data) {
        var credNum = document.getElementById("creditsNum");
        if (credNum && !data.is_guest) credNum.textContent = Number.isFinite(data.credits) && data.credits >= 0 ? data.credits : "…";
    }).catch(function() {});
}

// ===== AUDIOSR TOGGLE — send preference with generate =====
var _origGenerateAudio = generateAudio;
generateAudio = function() {
    var enhance = document.getElementById("enhanceBackground");
    window._enhanceBackground = enhance ? enhance.checked : false;
    _origGenerateAudio();
};

// ===== FIXED TABLE ROW (locked = yellow, alternating) =====
function shortWaqfLabels(wrap) {
    wrap.title = subsText("How the voice ends this line: Auto decides from the punctuation and the pause after it; Stop ends it as a full stop; Join lets it flow into the next line. The text itself is never changed.", "كيف ينطق الصوت نهاية السطر: تلقائي يقرّر من علامات الترقيم والوقفة بعده؛ وقف ينهيه كوقفة تامة؛ وصل يتركه متصلاً بالسطر التالي. النص نفسه لا يتغيّر.");
    var title = subsText("Line ending", "نهاية السطر");
    wrap.querySelector("span").textContent = title;
    var select = wrap.querySelector("select"); select.setAttribute("aria-label", title);
    [["Auto", "تلقائي"], ["Stop", "وقف"], ["Join", "وصل"]].forEach(function(o, i) { select.options[i].textContent = subsText(o[0], o[1]); });
}
function updateShortWaqfLabels() {
    document.querySelectorAll("#segmentsTable .sd-waqf").forEach(shortWaqfLabels);
}
// "How it is said" (1.110.0). seg.acting_ai: the note the AI heard in the original voice (emotion detection); seg.acting_user /
// seg.acting_user_note: the customer's own direction and the short English note made from it (/api/acting_note). seg.acting is
// what the voice gets (the server checks it again): the customer's note, else the AI's while the style was not changed by hand.
function shortActingView(seg) {
    if (seg.acting_user && seg.acting_user_note) return { acting_text: seg.acting_user, acting_by: "you", acting_note: seg.acting_user_note };
    if (seg.acting_ai && !seg.emotion_set) return { acting_text: seg.acting_ai, acting_by: "ai", acting_note: seg.acting_ai };
    return { acting_text: "", acting_by: "", acting_note: "" };
}
function syncShortActing(seg) { seg.acting = shortActingView(seg).acting_note || ""; }
function shortWaqfPicker(parent, seg) {
    var wrap = document.createElement("label"); wrap.className = "sd-waqf";
    var title = document.createElement("span"), select = document.createElement("select");
    ["auto", "stop", "join"].forEach(function(value) { var option = document.createElement("option"); option.value = value; select.appendChild(option); });
    seg.waqf = shortWaqfMode(seg.waqf); select.value = seg.waqf;
    select.onchange = function() { seg.waqf = shortWaqfMode(select.value); updateBadges(); };
    wrap.appendChild(title); wrap.appendChild(select); shortWaqfLabels(wrap); parent.appendChild(wrap);
}
function createRow(seg, i) {
    var row = document.createElement("tr");
    if (seg.locked) row.className = "locked";
    if (!seg.locked) {
        var groupIdx = 0;
        for (var j = 1; j <= i; j++) { if (segmentsData[j].speaker !== segmentsData[j - 1].speaker) groupIdx++; }
        // Was row.style.background = "#ffffff"/"#f8fafc" directly -- an
        // inline style that stayed pure white even in dark mode, since dark
        // mode works by retinting CSS variables and an inline style can't
        // see those. A class the stylesheet controls (styles.css's
        // ".seg-row-b", using the same --muted-surface variable as the
        // table header) re-themes along with everything else instead.
        if (groupIdx % 2 !== 0) row.className = "seg-row-b";
    }
    var mk = function(tag) { return document.createElement(tag); };
    var numCell = mk("td"); numCell.style.textAlign = "center"; numCell.style.color = "#607d8b"; numCell.style.fontWeight = "600"; numCell.textContent = i + 1;
    // Backend's VAD cross-check (vad_utils.flag_suspect_word_gaps) found a
    // word-to-word gap inside this line that Whisper's own timestamps call
    // empty, but real voice-activity data says otherwise -- surface it so
    // the word timing gets a manual look before it silently sets a wrong
    // duration for a paid TTS generation. Never auto-fixed, just flagged.
    if (seg.suspect_gaps && seg.suspect_gaps.length) {
        var warn = mk("span");
        warn.textContent = " ⚠️";
        warn.style.cursor = "help";
        warn.title = seg.suspect_gaps.map(function(g) { return g.reason; }).join("\n\n");
        numCell.appendChild(warn);
    }
    row.appendChild(numCell);
    var startCell = mk("td"); var si = mk("input"); si.type = "number"; si.step = "0.01"; si.value = seg.start; si.onchange = function() { segmentsData[i].start = parseFloat(si.value) || 0; updateBadges(); }; startCell.appendChild(si); row.appendChild(startCell);
    var endCell = mk("td"); var ei = mk("input"); ei.type = "number"; ei.step = "0.01"; ei.value = seg.end; ei.onchange = function() { segmentsData[i].end = parseFloat(ei.value) || 0; updateBadges(); }; endCell.appendChild(ei); row.appendChild(endCell);
    var spCell = mk("td"); var spS = mk("select"); spS.style.width = "100%";
    getSpeakerOptionsList().forEach(function(nm) { var o = mk("option"); o.value = nm; o.textContent = nm; o.selected = (seg.speaker === nm); spS.appendChild(o); });
    spS.onchange = function() { updateSpeakerName(i, spS.value); };
    spCell.appendChild(spS); row.appendChild(spCell);
    var eCell = mk("td");
    var eWrap = mk("div"); eWrap.style.cssText = "display:flex;gap:3px;align-items:center;";
    var eS = mk("select"); eS.style.width = "auto"; eS.style.minWidth = "60px"; eS.style.flex = "none";
    var blank = mk("option"); blank.value = ""; blank.textContent = "＋"; eS.appendChild(blank);
    // The extra tags are offered here only when the second voice engine is active
    // (window._realPricing.voiceEngine, from /api/pricing). Typing any tag by hand always works.
    var _engineEmotionTags = (window._realPricing && window._realPricing.voiceEngine === "v2") ? EMOTIONS.concat(EXTRA_STYLE_TAGS) : EMOTIONS;
    _engineEmotionTags.slice().sort().forEach(function(v) { var o = mk("option"); o.value = v; o.textContent = v; eS.appendChild(o); });
    ["confident, calm", "anxious, afraid", "calm, firm", "playful, teasing", "tired, sad", "angry, controlled"].forEach(function(v) { var o = mk("option"); o.value = v; o.textContent = v; eS.appendChild(o); });
    eS.onchange = function() {
        if (!eS.value) return;
        var merged = (seg.emotion ? seg.emotion + ", " : "") + eS.value;
        var clean = sanitizeStyle(merged) || "neutral";
        seg.emotion = clean; seg.emotion_set = true; eI.value = clean; eS.selectedIndex = 0; updateBadges();
    };
    var eI = mk("input"); eI.type = "text"; eI.list = "emotionList"; eI.value = seg.emotion || "neutral"; eI.placeholder = "tags…"; eI.style.flex = "1"; eI.style.minWidth = "80px";
    eI.onchange = function() {
        var clean = sanitizeStyle(eI.value) || "neutral";
        if (clean !== eI.value.trim()) notify("info", "Only the supported style words were kept. Style: '" + clean + "'.");
        eI.value = clean; seg.emotion = clean; seg.emotion_set = true; updateBadges();
    };
    eWrap.appendChild(eS); eWrap.appendChild(eI); eCell.appendChild(eWrap);
    var checkStyle = mk("button"); checkStyle.type = "button"; checkStyle.className = "action-btn";
    checkStyle.textContent = subsText("Check from audio", "فحص بالصوت");
    checkStyle.onclick = async function() {
        checkStyle.disabled = true;
        try {
            var response = await fetch("/api/emotion/review", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({job_id:currentJobId,segment_id:seg.segment_id,start:seg.start,end:seg.end,emotion:seg.emotion})});
            var result = await response.json(); if (!response.ok) throw new Error(result.error || "Style check failed");
            if (!result.fallback) { notify("info", subsText("The style could not be heard clearly in this clip (too short or unclear), so the current style was kept.", "لم يتبيّن الأسلوب بوضوح من هذا المقطع (قصير جدًا أو غير واضح)، لذلك أُبقي الأسلوب الحالي.")); return; }
            var yes = await LisanDialog.confirm(subsText("Suggested style: ", "الأسلوب المقترح: ") + result.fallback + "\n" + result.reason + "\n" + subsText("Apply?", "هل تريد تطبيقه؟"));
            if (yes) { seg.emotion = result.fallback; seg.emotion_set = true; eI.value = seg.emotion; styleChanged(); updateBadges(); }
        } catch(ex) { notify("error",ex.message); } finally { checkStyle.disabled = false; }
    }; eCell.appendChild(checkStyle);
    // "How it is said" (1.110.0): the AI's acting note (heard in the original voice) or the customer's own direction.
    syncShortActing(seg);
    var actingField = window.LisanActing ? LisanActing.field({ lang: window.currentLang === "ar" ? "ar" : "en", view: shortActingView(seg),
        save: async function (text) {
            var response = await fetch("/api/acting_note", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ job_id: currentJobId || "", text: text, english: seg.text || "", arabic: seg.arabic_text || "" }) });
            var data = await response.json().catch(function () { return {}; });
            if (!response.ok) { var failure = new Error(data.error || ""); failure.code = data.code; throw failure; }
            if (data.acting) { seg.acting_user = data.acting_text || text; seg.acting_user_note = data.acting; }
            else { delete seg.acting_user; delete seg.acting_user_note; }
            syncShortActing(seg); updateBadges();
            return shortActingView(seg);
        } }) : null;
    if (actingField) eCell.appendChild(actingField.el);
    var styleChanged = function () { syncShortActing(seg); if (actingField) actingField.set(shortActingView(seg)); };
    eS.addEventListener("change", styleChanged); eI.addEventListener("change", styleChanged);
    row.appendChild(eCell);
    var enCell = mk("td"); var enT = mk("textarea"); enT.value = seg.text; enT.onchange = function() { segmentsData[i].text = enT.value; seg.acting_ai = ""; styleChanged(); updateBadges(); }; enCell.appendChild(enT); row.appendChild(enCell);
    var arCell = mk("td"); var arT = mk("textarea"); arT.dir = "rtl"; arT.value = seg.arabic_text; arT.onchange = function() {
        segmentsData[i].arabic_text = arT.value; updateBadges();
        if (segmentsData[i].gender_check) { segmentsData[i].gender_check = false; var gb0 = arCell.querySelector(".gender-check"); if (gb0) gb0.remove(); }
        if (typeof buildVolumeTable === "function") buildVolumeTable(window._volumeLines || []);
    }; arCell.appendChild(arT);
    if (seg.gender_check) {     // the Arabic had to guess a gender: look at it once, fix it or confirm it
        var gb = mk("button"); gb.type = "button"; gb.className = "action-btn gender-check";
        gb.textContent = subsText("Check gender", "راجع الجنس");
        gb.title = subsText("The Arabic here had to guess a gender (who speaks or who is addressed was unclear). Fix the Arabic or the speaker's gender, then click to confirm.",
                            "اضطررنا إلى تخمين الجنس في هذه الترجمة (المتحدث أو المخاطَب غير واضح). صحّح الترجمة أو جنس المتحدث ثم اضغط للتأكيد.");
        gb.onclick = function () { segmentsData[i].gender_check = false; gb.remove(); };
        arCell.appendChild(gb);
    }
    shortWaqfPicker(arCell, seg); row.appendChild(arCell);
    var aCell = mk("td");
    var pb = mk("button"); pb.className = "action-btn green"; pb.textContent = "▶"; pb.title = "Play original audio"; pb.onclick = function() { previewRow(i, pb); };
    var rb = mk("button"); rb.className = "action-btn orange"; rb.textContent = "🔄"; rb.title = "Re-speak this line only"; rb.onclick = function() { regenerateLine(i, rb); };
    // "Improve the acting" (1.111.0): the line is spoken again like the original actor, in the same voice, checked word by word
    var ab = mk("button"); ab.className = "action-btn"; ab.textContent = "🎭"; ab.setAttribute("data-i18n", "none");
    ab.title = subsText("Improve the acting: speak this line again like the original actor, in the same voice (checked word by word)", "حسّن الأداء التمثيلي: يُنطق هذا السطر من جديد كما أدّاه الممثل الأصلي، بالصوت نفسه (مع مراجعة الكلمات)");
    ab.onclick = function() { regenerateLine(i, ab, true); };
    var ib = mk("button"); ib.className = "action-btn"; ib.textContent = "Insert"; ib.onclick = function() { insertSegmentAfter(i); };
    var db = mk("button"); db.className = "action-btn red"; db.textContent = "Delete"; db.onclick = function() { deleteSegment(i); };
    var lb = mk("button"); lb.className = "action-btn"; lb.textContent = seg.locked ? "🔒" : "🔓"; lb.title = seg.locked ? "Locked" : "Lock this line"; lb.onclick = function() { toggleLock(i); };
    aCell.appendChild(pb); aCell.appendChild(rb); aCell.appendChild(ab); aCell.appendChild(ib); aCell.appendChild(db); aCell.appendChild(lb);
    if (window.LisanSpeechRemoval) LisanSpeechRemoval.button(aCell, function () { openShortSpeechRemoval(seg, i); }, typeof currentLang === "string" ? currentLang : "en", "action-btn");
    // No manual "Split" button here -- detected pauses are split
    // automatically right after transcription (see autoSplitAllPauses),
    // before the row is ever rendered.
    row.appendChild(aCell);
    return row;
}

// ===== CLONE ANALYSIS (frontend-computed) =====
async function analyzeSpeakers() {
    if (!segmentsData.length) { notify("error", "No segments found."); return; }
    var names = [];
    var seen = {};
    segmentsData.forEach(function(s) { var n = s.speaker || "Speaker 1"; if (!seen[n]) { seen[n] = true; names.push(n); } });
    names.sort();
    var analysis = names.map(function(name) {
        var segs = segmentsData.filter(function(s) { return (s.speaker || "Speaker 1") === name && (s.text || "").trim(); });
        var total = segs.reduce(function(a, s) { return a + Math.max(0, s.end - s.start); }, 0);
        var total_time = Math.round(total * 10) / 10;
        var n = segs.length;
        var status, message;
        if (total_time < 1.0) { status = "bad"; message = "❌ Cannot clone — only " + total_time + "s across " + n + " line(s). Need ≥1s."; }
        else if (total_time < 3.0) { status = "warning"; message = "⚠️ Barely enough (" + total_time + "s, " + n + " line(s)). Clone may sound robotic."; }
        else if (total_time < 10.0) { status = "warning"; message = "🟡 Acceptable (" + total_time + "s, " + n + " line(s)). Decent clone."; }
        else if (total_time < 20.0) { status = "good"; message = "✅ Good (" + total_time + "s, " + n + " line(s)). Natural clone expected."; }
        else { status = "good"; message = "🌟 Excellent (" + total_time + "s, " + n + " line(s)). Best quality clone."; }
        return { speaker: name, total_time: total_time, num_segments: n, status: status, message: message };
    });
    var tbody = document.querySelector("#cloneAnalysisTable tbody");
    tbody.innerHTML = "";
    analysis.forEach(function(item) {
        var row = document.createElement("tr");
        var cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = item.status !== "bad"; cb.dataset.speaker = item.speaker;
        var c0 = document.createElement("td"); c0.style.textAlign = "center"; c0.appendChild(cb); row.appendChild(c0);
        var c1 = document.createElement("td"); c1.textContent = item.speaker; row.appendChild(c1);
        var c2 = document.createElement("td"); c2.textContent = item.total_time + "s (" + item.num_segments + " line" + (item.num_segments > 1 ? "s" : "") + ")"; row.appendChild(c2);
        var c3 = document.createElement("td"); c3.textContent = item.message; c3.style.color = item.status === "good" ? "#059669" : (item.status === "warning" ? "#d97706" : "#dc2626"); c3.style.fontSize = "0.9em"; row.appendChild(c3);
        tbody.appendChild(row);
    });
    document.getElementById("cloneAnalysisSection").classList.remove("hidden");
    notify("success", "Review the guidance below. Speakers marked ❌ are unchecked automatically.");
}

// ===== SPEAKER VOICES TABLE =====
async function renderSpeakerVoices() {
    var tbody = document.querySelector("#speakerVoicesTable tbody");
    if (!tbody) return;
    var names = [];
    var seen = {};
    segmentsData.forEach(function(s) { var n = s.speaker || "Speaker 1"; if (!seen[n]) { seen[n] = true; names.push(n); } });
    if (!names.length) { tbody.innerHTML = ""; return; }
    var hasPools = voicePools.male.length > 0 || voicePools.female.length > 0;
    if (!hasPools) await ensureVoicePools();
    // Clear right here, immediately before building rows -- NOT at the top
    // of the function (that was the actual bug: this function is async and
    // can be re-entered while an earlier call is still awaiting
    // ensureVoicePools() just above; two overlapping calls each clearing at
    // the top but appending afterward could both end up appending their own
    // full row set to the same <tbody>, doubling every speaker's row).
    // Clearing immediately before this synchronous loop means clear+fill
    // always happens as one uninterrupted unit, so whichever call gets here
    // last always leaves a single, clean set of rows -- confirmed via a full
    // read of this function's call sites, several of which fire close
    // enough together (renderTable(); renderSpeakerVoices(); pairs, an
    // onchange handler that calls this again, etc.) to race under the old
    // clear-before-await ordering.
    tbody.innerHTML = "";
    names.forEach(function(name) {
        var row = document.createElement("tr");
        // Cell 0 must hold exactly the speaker's name: the patches that add custom / cloned / saved voices find a row by it.
        var c1 = document.createElement("td"); c1.textContent = name; c1.style.fontWeight = "600"; row.appendChild(c1);
        var c2 = document.createElement("td");
        c2.appendChild(genderRadios(name, "spkGender_" + names.indexOf(name), function(g) { setSpeakerGender(name, g); renderSpeakerVoices(); }));
        var sel = document.createElement("select"); sel.style.width = "100%";
        var ageSel = ageSelectFor(name);
        if (clonedBySpeaker[name]) { var o = document.createElement("option"); o.value = "clone"; o.textContent = "🎙️ Cloned voice (from video)"; sel.appendChild(o); }
        var addGroup = function(g, label) {
            // No cap here — list every voice in the pool (used to stop at 8
            // per gender, which silently hid the rest of the account's
            // voices from this dropdown even though Browse Voice Library
            // could show them all).
            (voicePools[g] || []).forEach(function(p, i) {
                var o = document.createElement("option"); o.value = g + ":" + voiceNumber(p, i); o.textContent = voiceOptionText(label, p, i); sel.appendChild(o);
            });
        };
        if (speakerGenderOf(name) === "female") { addGroup("female", "🎲 Female voice"); addGroup("male", "🎲 Male voice"); }
        else { addGroup("male", "🎲 Male voice"); addGroup("female", "🎲 Female voice"); }
        if (!clonedBySpeaker[name] && !voicePools.male.length && !voicePools.female.length) {
            var o = document.createElement("option"); o.value = ""; o.textContent = "— Loading voices… —"; sel.appendChild(o);
        }
        sel.value = speakerChoices[name] || "";
        sel.onchange = function() { speakerChoices[name] = sel.value; delete speakerChoiceAuto[name]; delete speakerMatchNote[name]; applyChoice(name); renderSpeakerVoices(); };
        c2.appendChild(ageSel);
        c2.appendChild(sel);
        var info = document.createElement("div");
        info.style.cssText = "font-size:12px;color:#6b7280;margin-top:4px;";
        info.textContent = speakerVoiceNames[name] || "";
        c2.appendChild(info);
        if (speakerMatchNote[name] && speakerChoiceAuto[name]) {
            var hint = document.createElement("div");
            hint.style.cssText = "font-size:12px;color:#6b7280;margin-top:2px;";
            hint.textContent = speakerMatchNote[name];
            c2.appendChild(hint);
        }
        row.appendChild(c2);
        tbody.appendChild(row);
    });
    scheduleGeneratePrice();
}

async function ensureVoicePools() {
    if (voicePools.male.length || voicePools.female.length) return true;
    try {
        var res = await fetch("/api/voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
        var data = await res.json();
        if (data.error || !data.voices) return false;
        availableVoices = data.voices;
        buildVoicePools(availableVoices);
        return true;
    } catch (e) { return false; }
}

async function loadVoiceOptions() {
    var ok = await ensureVoicePools();
    if (ok) { notify("success", "Voice options loaded. Pick a voice per speaker below."); renderSpeakerVoices(); }
    else notify("error", "Could not load the voice library.");
}

async function autoAssignVoices() {
    var ok = await ensureVoicePools();
    if (!ok) { notify("error", "Voice library unavailable."); return; }
    var names = [];
    var seen = {};
    segmentsData.forEach(function(s) { var n = s.speaker || "Speaker 1"; if (!seen[n]) { seen[n] = true; names.push(n); } });
    var todo = [];
    names.forEach(function(name) {
        if (speakerChoices[name]) { applyChoice(name); return; }
        if (clonedBySpeaker[name]) { speakerChoices[name] = "clone"; applyChoice(name); return; }
        todo.push(name);
    });
    var match = todo.length ? await matchSpeakerVoices(todo, names) : null;
    var rough = 0;
    todo.forEach(function(name) {
        var m = match && match.speakers ? match.speakers[name] : null;
        if (m && m.gender && !explicitGender(name)) {        // what the voice sounds like; the person's own choice is never overridden
            speakerGenderByName[name] = m.gender; speakerGenderAuto[name] = true;
            (segmentsData || []).forEach(function(s) { if ((s.speaker || "Speaker 1") === name) s.gender = m.gender; });
        }
        var choice = m ? choiceForVoiceId(m.best) : "";
        if (choice) {
            speakerChoices[name] = choice; speakerChoiceAuto[name] = true; speakerMatchNote[name] = matchNoteText(m);
            if (m.fit === "rough") rough++;
            applyChoice(name);
            return;
        }
        randomVoiceChoice(name);
    });
    renderSpeakerVoices();
    notify("success", match ? subsText("Voices matched to your speakers. Change any speaker's voice in the Step 4 table.", "تمت مطابقة الأصوات مع المتحدثين. يمكنك تغيير صوت أي متحدث في جدول الخطوة 4.")
                            : "Voices auto-assigned. Change any speaker's voice in the Step 4 table.");
    if (typeof updateBadges === "function") updateBadges();
    if (rough) notify("info", subsText("For " + rough + " speaker(s) the library has no close match. Cloning their voice will sound closer.", "لا يوجد في المكتبة صوت قريب لـ " + rough + " من المتحدثين. استنساخ أصواتهم سيكون أقرب."));
}

// The old way, still used when matching is unavailable: a random unused voice of the speaker's gender.
function randomVoiceChoice(name) {
    var g = speakerGenderOf(name);
    var pool = voicePools[g];
    if (!pool.length) { g = (g === "male" ? "female" : "male"); pool = voicePools[g]; }
    if (!pool.length) return;
    var usedIds = {};
    Object.values(speakerVoices).forEach(function(v) { usedIds[v] = true; });
    var freeIdx = pool.map(function(p, i) { return i; }).filter(function(i) { return !usedIds[pool[i].voice_id]; });
    var pick = freeIdx.length ? freeIdx[Math.floor(Math.random() * freeIdx.length)] : Math.floor(Math.random() * pool.length);
    speakerChoices[name] = g + ":" + voiceNumber(pool[pick], pick);
    applyChoice(name);
}

function choiceForVoiceId(voiceId) {
    if (!voiceId) return "";
    var found = "";
    ["male", "female"].forEach(function(g) {
        var i = (voicePools[g] || []).findIndex(function(v) { return v.voice_id === voiceId; });
        if (i >= 0 && !found) found = g + ":" + voiceNumber(voicePools[g][i], i);
    });
    return found;
}

// Ask the server which library voices fit these speakers (age, pitch, tone). Returns null on any problem.
async function matchSpeakerVoices(todo, names) {
    try {
        if (typeof currentJobId === "undefined" || !currentJobId || typeof fetch !== "function") return null;
        var taken = [];
        names.forEach(function(n) { if (todo.indexOf(n) < 0 && speakerVoices[n]) taken.push(speakerVoices[n]); });
        var body = {
            job_id: currentJobId,
            speakers: todo.map(function(n) { return {name: n, gender: explicitGender(n) ? speakerGenderByName[n] : "", age: speakerAgeByName[n] || ""}; }),
            segments: (segmentsData || []).filter(function(s) { return todo.indexOf(s.speaker || "Speaker 1") >= 0 && isFinite(+s.start) && isFinite(+s.end) && +s.end > +s.start; })
                .map(function(s) { return {speaker: s.speaker || "Speaker 1", start: +s.start, end: +s.end}; }),
            taken: taken, listen: true
        };
        if (typeof showBusy === "function") showBusy("Matching voices to your speakers...", "جارٍ مطابقة الأصوات مع المتحدثين...");
        try {
            var res = await fetch("/api/voices/match", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
            if (!res.ok) return null;
            var data = await res.json();
            return data && data.speakers ? data : null;
        } finally {
            if (typeof hideBusy === "function") hideBusy();
        }
    } catch (e) { return null; }
}

// ===== VOICE LIBRARY BROWSER (preview the SAME voices offered in the Step 4 =====
// dropdown below — this used to search ElevenLabs' external shared-voice
// marketplace with its own filters, which is a different, much smaller pool
// than the account voices the dropdown lists. Now both read from the same
// ensureVoicePools()/availableVoices data (from /api/voices), so the two
// lists can never drift apart again.
var vlPage = 0;

function toggleVoiceLibraryBrowser() {
    var el = document.getElementById("voiceLibraryBrowser");
    if (!el) return;
    var wasHidden = el.classList.contains("hidden");
    el.classList.toggle("hidden");
    if (wasHidden) {
        vlPage = 0;
        searchVoiceLibrary(0);
    } else {
        stopPreview();
    }
}

function maskedVoiceList() {
    // Builds ONE ordered, name-masked list using the exact same voicePools
    // (and the exact same "Male voice N" / "Female voice N" numbering) that
    // the Step 4 dropdown's addGroup() uses — so voice #N shown here in
    // Browse is always the same voice as option #N in the dropdown, and the
    // real account voice name is never shown in Browse.
    var out = [];
    (voicePools.male || []).forEach(function (v, i) {
        out.push({ label: voiceOptionText("🎲 Male voice", v, i), preview_url: v.preview_url || "", age: v.age || "", use_case: v.use_case || "" });
    });
    (voicePools.female || []).forEach(function (v, i) {
        out.push({ label: voiceOptionText("🎲 Female voice", v, i), preview_url: v.preview_url || "", age: v.age || "", use_case: v.use_case || "" });
    });
    return out;
}

async function searchVoiceLibrary(page) {
    var box = document.getElementById("vlResults");
    var pager = document.getElementById("vlPager");
    if (!box) return;
    stopPreview();
    box.innerHTML = "<p class='note'>Loading voices...</p>";
    if (pager) pager.innerHTML = "";
    try {
        var ok = await ensureVoicePools();
        var list = maskedVoiceList();
        if (!ok || !list.length) { box.innerHTML = "<p class='note'>Could not load voices right now. Please try again.</p>"; return; }
        vlPage = page || 0;
        var pageSize = 6;
        var start = vlPage * pageSize;
        var pageVoices = list.slice(start, start + pageSize);
        if (!pageVoices.length) { box.innerHTML = "<p class='note'>No voices found.</p>"; return; }
        var html = "<div style='display:grid;grid-template-columns:repeat(3,1fr);gap:10px;'>";
        pageVoices.forEach(function (v) {
            var desc = [v.age, v.use_case].filter(Boolean).join(", ");
            html += "<div class='vl-card' style='display:flex;flex-direction:column;align-items:center;gap:6px;padding:10px;border-radius:8px;text-align:center;'>"
                + "<button type='button' class='btn-sm' onclick='playPreview(" + JSON.stringify(v.preview_url || "") + ", this)'" + (v.preview_url ? "" : " disabled") + " style='min-width:40px;'>▶</button>"
                + "<div><strong>" + v.label + "</strong>" + (desc ? "<br><span class='note' style='font-size:11px;'>" + desc + "</span>" : "") + "</div>"
                + "</div>";
        });
        html += "</div>";
        box.innerHTML = html;
        var hasPrev = vlPage > 0;
        var hasNext = start + pageSize < list.length;
        var nav = "";
        if (hasPrev) nav += "<a href='javascript:void(0)' onclick='searchVoiceLibrary(" + (vlPage - 1) + ")'>← Prev 6</a>&nbsp;&nbsp;";
        if (hasNext) nav += "<a href='javascript:void(0)' onclick='searchVoiceLibrary(" + (vlPage + 1) + ")'>Next 6 →</a>";
        if (pager) pager.innerHTML = nav;
    } catch (e) { box.innerHTML = "<p class='note'>Could not load voices right now. Please try again.</p>"; }
}

function stopPreview() {
    var audio = document.getElementById("vlPreviewAudio");
    if (audio && !audio.paused) audio.pause();
    if (vlCurrentPreviewBtn) { vlCurrentPreviewBtn.textContent = "▶"; vlCurrentPreviewBtn = null; }
}

var vlCurrentPreviewBtn = null;
function playPreview(url, btn) {
    if (!url) return;
    var audio = document.getElementById("vlPreviewAudio");
    if (!audio) {
        audio = document.createElement("audio");
        audio.id = "vlPreviewAudio";
        audio.style.display = "none";
        document.body.appendChild(audio);
        audio.addEventListener("ended", function () { if (vlCurrentPreviewBtn) vlCurrentPreviewBtn.textContent = "▶"; vlCurrentPreviewBtn = null; });
    }
    if (audio.src === url && !audio.paused) { stopPreview(); return; }
    if (vlCurrentPreviewBtn && vlCurrentPreviewBtn !== btn) vlCurrentPreviewBtn.textContent = "▶";
    audio.src = url;
    audio.play();
    btn.textContent = "⏸";
    vlCurrentPreviewBtn = btn;
}

// ===== TIMELINE WITH RULER + OVERLAP PREVENTION =====
// ---- timeline extent: the clip plus a spare zone after its end -------------------------------
// The timeline is drawn a little longer than the clip, so a last line whose Arabic audio is longer than
// its slot can be seen running past the end of the clip (that part is cut in the final video).
function timelineClip() {
    return totalDuration > 0 ? totalDuration : Math.max.apply(null, segmentsData.map(function (s) { return s.end; }).concat([1]));
}
function computeTimelineSpan() {
    var clip = timelineClip(), over = 0;
    segmentsData.forEach(function (s) {
        if (!(s.arabic_text || "").trim()) return;
        var off = segmentOffsets[s.segment_id] || 0;
        var eng = sourceLineDuration(s);
        var ar = (window._lineDurations || {})[s.segment_id] || 0;
        over = Math.max(over, s.start + off + Math.max(eng, ar, s.end - s.start) - clip);
    });
    var extra = Math.max(3, clip * 0.06, over > 0 ? over + 0.5 : 0);
    return clip + Math.min(extra, Math.max(3, clip * 0.5));
}
function timelineSpan() { return (window._tlSpan > 0) ? window._tlSpan : timelineClip(); }

function renderTimeline() {
    var wrap = document.getElementById("timelineWrap");
    if (!wrap) return;
    wrap.innerHTML = "";
    if (!segmentsData.length) return;
    var clip = timelineClip();
    var total = computeTimelineSpan();
    window._tlSpan = total; window._tlClip = clip;
    var W = wrap.clientWidth || 900;
    var scale = W / total;
    var ruler = document.createElement("div");
    ruler.style.cssText = "position:relative;height:24px;border-bottom:1px solid #475569;background:#0f172a;";
    ruler.className = "tl-ruler";
    var step = total <= 10 ? 1 : total <= 30 ? 5 : total <= 120 ? 10 : total <= 600 ? 30 : 60;
    for (var t = 0; t <= total; t += step) {
        var mark = document.createElement("div");
        mark.style.cssText = "position:absolute;left:" + (t * scale) + "px;top:0;height:100%;border-left:1px solid #475569;";
        var label = document.createElement("span");
        label.textContent = t + "s";
        label.style.cssText = "position:absolute;left:3px;top:3px;color:#94a3b8;font-size:10px;white-space:nowrap;";
        mark.appendChild(label);
        ruler.appendChild(mark);
    }
    wrap.appendChild(ruler);
    var speakers = [];
    var sSeen = {};
    segmentsData.forEach(function(s) { var n = s.speaker || "Speaker 1"; if (!sSeen[n]) { sSeen[n] = true; speakers.push(n); } });
    // How long a line really occupies on the timeline: its English estimate, or its generated Arabic audio when that
    // is SHORTER (the rest of the block is silence, so the next line may start right after the Arabic ends). An Arabic
    // line that is longer than its block keeps the English estimate, as before.
    function effTime(sg) {
        var e = sourceLineDuration(sg);
        var d = ((window._lineDurations || {})[sg.segment_id]) || 0;
        return Math.max(8 / scale, (d > 0 && d < e) ? d : e);
    }
    // Amber outline: the line was moved more than 1 s from where the original was spoken (it may look off against the speaker's mouth).
    function shiftHint(bx, o, lineNo) {
        var far = Math.abs(o) > 1.0;
        bx.style.outline = far ? "2px solid #f59e0b" : "";
        bx.style.outlineOffset = far ? "-2px" : "";
        bx.title = "Line " + lineNo + ": drag to shift" + (far ? " (moved " + Math.abs(o).toFixed(1) + " s from the original - may not match the speaker's mouth)" : "");
    }
    speakers.forEach(function(spk, li) {
        var lane = document.createElement("div");
        lane.style.cssText = "position:relative;height:34px;border-bottom:1px solid #334155;background:" + (li % 2 === 0 ? "#1e293b" : "#1a2332") + ";";
        var lab = document.createElement("span");
        lab.textContent = spk;
        lab.style.cssText = "position:absolute;left:4px;top:9px;color:#64748b;font-size:11px;z-index:5;pointer-events:none;";
        lane.appendChild(lab);
        segmentsData.forEach(function(seg, i) {
            if ((seg.speaker || "Speaker 1") !== spk || !(seg.arabic_text || "").trim()) return;
            var off = segmentOffsets[seg.segment_id] || 0;
            var box = document.createElement("div");
            var left = Math.max(0, (seg.start + off) * scale);
            var engLen = (seg.text || "").length;
            var width = Math.max(8, sourceLineDuration(seg) * scale);
            box.style.cssText = "position:absolute;left:" + left + "px;top:4px;width:" + width + "px;height:26px;background:#42a5f5;border-radius:4px;cursor:grab;color:#fff;font-size:10px;line-height:26px;text-align:center;overflow:hidden;white-space:nowrap;";
            box.title = "Line " + (i + 1) + ": drag to shift (" + engLen + " original characters)";
            box.textContent = (i + 1) + (off ? " (" + (off > 0 ? "+" : "") + Math.round(off * 1000) + "ms)" : "");
            if (Math.abs(off) > 1.0) shiftHint(box, off, i + 1);
            box.onmousedown = function(ev) {
                if (ev.button !== 0) return;
                ev.preventDefault();
                var startX = ev.clientX;
                var startOff = off;
                // A block is as wide as its English text takes to say (chars / ENGLISH_CHARS_PER_SEC),
                // not as long as its slot, so neighbours in the same lane can already overlap on screen
                // before anything is dragged. The limits below are worked out ONCE, at the moment of the
                // grab, and the block is then simply held inside them while the mouse moves:
                //  - free space next to a neighbour: the block cannot enter it (solid);
                //  - already overlapping a neighbour: the block may move inside the overlap, but its
                //    start never crosses the neighbour's start (the order of the lines is kept);
                //  - the grab position itself is always allowed, so nothing ever jumps when it is picked up.
                // (The old version re-checked every neighbour on every mouse move and snapped the block to
                // the far side of any neighbour it overlapped, after the edge limits had been applied. That
                // made blocks jump seconds at a time, land in the cut zone, and stay there.)
                var widthTime = effTime(seg);
                var startPos = seg.start + startOff;
                var lo = -Infinity, hi = Infinity;
                segmentsData.forEach(function(nb, idx) {
                    if (idx === i || (nb.speaker || "Speaker 1") !== spk || !(nb.arabic_text || "").trim()) return;
                    var nbStart = nb.start + (segmentOffsets[nb.segment_id] || 0);
                    var nbWidthTime = effTime(nb);
                    var nbEnd = nbStart + nbWidthTime;
                    if (nbStart > startPos || (nbStart === startPos && idx > i)) {                // neighbour on the right (the order of the lines is kept)
                        var freeHi = nbStart - widthTime - seg.start;
                        hi = Math.min(hi, freeHi >= startOff ? freeHi : Math.max(nbStart - 0.05 - seg.start, startOff));
                    } else {                                                             // neighbour on the left
                        var freeLo = nbEnd - seg.start;
                        lo = Math.max(lo, freeLo <= startOff ? freeLo : Math.min(nbStart + 0.05 - seg.start, startOff));
                    }
                });
                lo = Math.min(lo, startOff); hi = Math.max(hi, startOff);
                // edge limits: max 2 s from the original start, inside the timeline, never starting in the cut zone
                var gLo = Math.max(-2, -seg.start);
                var gHi = Math.min(2, total - widthTime - seg.start, clip - 0.3 - seg.start);
                gLo = Math.min(gLo, startOff); gHi = Math.max(gHi, startOff);
                window._tlDragging = true;
                var move = function(e2) {
                    if (e2.buttons === 0) { up(); return; }           // the button was released outside the page
                    var no = startOff + (e2.clientX - startX) / scale;
                    no = Math.min(Math.max(no, lo), hi);
                    no = Math.min(Math.max(no, gLo), gHi);
                    segmentOffsets[seg.segment_id] = no;
                    box.style.left = Math.max(0, (seg.start + no) * scale) + "px";
                    box.textContent = (i + 1) + " (" + (no > 0 ? "+" : "") + Math.round(no * 1000) + "ms)";
                    shiftHint(box, no, i + 1);
                };
                var up = function() {
                    document.removeEventListener("mousemove", move);
                    document.removeEventListener("mouseup", up);
                    window._tlDragging = false;
                    renderTimeline();
                };
                document.addEventListener("mousemove", move);
                document.addEventListener("mouseup", up);
            };
            lane.appendChild(box);
        });
        wrap.appendChild(lane);
    });
}

// ===== SAFE PROGRESS MESSAGES — does NOT replace real progress =====
var transcribeLastPercent = 0;
var generateLastPercent = 0;
var transcribeLastUpdate = Date.now();
var generateLastUpdate = Date.now();

var friendlyWaitMessages = [
    "The system is processing audio carefully. Please keep this page open.",
    "Speaker detection and vocal separation are the slowest steps.",
    "If the percentage is moving, everything is fine.",
    "High-quality processing takes longer, but gives better results.",
    "Please do not refresh the page while processing.",
    "Still working — waiting for the next processing update.",
    "Some steps may stay at one percentage for a while, especially speaker detection.",
    "Thank you for your patience — processing is continuing."
];

var friendlyMsgIndex = 0;
var friendlyTimer = null;

function ensureFriendlyLine(progressTextId) {
    var main = document.getElementById(progressTextId);
    if (!main) return null;

    var id = progressTextId + "_friendly";
    var existing = document.getElementById(id);
    if (existing) return existing;

    var p = document.createElement("p");
    p.id = id;
    p.style.cssText = "text-align:center;font-size:12px;color:#9ca3af;margin-top:4px;min-height:18px;";
    p.textContent = friendlyWaitMessages[0];

    main.insertAdjacentElement("afterend", p);
    return p;
}

function startFriendlyMessages(progressTextId) {
    var friendly = ensureFriendlyLine(progressTextId);
    if (!friendly) return;

    if (friendlyTimer) clearInterval(friendlyTimer);

    friendlyMsgIndex = 0;
    friendly.textContent = friendlyWaitMessages[0];

    friendlyTimer = setInterval(function () {
        friendlyMsgIndex = (friendlyMsgIndex + 1) % friendlyWaitMessages.length;
        friendly.textContent = friendlyWaitMessages[friendlyMsgIndex];
    }, 60000); // every 1 minute, as requested
}

function stopFriendlyMessages(progressTextId) {
    if (friendlyTimer) {
        clearInterval(friendlyTimer);
        friendlyTimer = null;
    }
    var el = document.getElementById(progressTextId + "_friendly");
    if (el) el.remove();
}

function safePercent(value, fallback) {
    var n = Number(value);
    if (isNaN(n)) return fallback || 0;
    return Math.max(fallback || 0, Math.min(100, n));
}

// ===== SAFE TRANSCRIBE PROGRESS OVERRIDE =====
checkTranscribeProgress = async function () {
    if (!currentJobId) return;

    try {
        var res = await fetch("/api/progress/" + currentJobId + "?t=" + Date.now());
        var data = await res.json();

        var fill = document.getElementById("progressFill");
        var txt = document.getElementById("progressText");

        var percent = safePercent(data.percent, transcribeLastPercent);
        if (percent >= transcribeLastPercent) {
            transcribeLastPercent = percent;
        }
        transcribeLastUpdate = Date.now();

        if (fill) fill.style.width = transcribeLastPercent + "%";

        var statusText = data.status_text || data.message || data.status || "Processing...";
        if (txt) {
            txt.textContent =
                transcribeLastPercent + "% — " + statusText;
        }

        if (data.status === "processing") {
            startFriendlyMessages("progressText");
        }

        if (data.is_video !== undefined) {
            isVideoUpload = data.is_video;
        }

        if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
            stopFriendlyMessages("progressText");
            clearInterval(transcribePollTimer);

            if (fill) fill.style.width = "100%";
            if (txt) txt.textContent = "100% — Transcription complete.";

            segmentsData = data.segments || [];
            segmentsData.forEach(function (s) {
                s.start = Number(Number(s.start).toFixed(2));
                s.end = Number(Number(s.end).toFixed(2));
                s.locked = false;
                s.tempo_mode = s.tempo_mode || "excellent";
            });
            remapDefaultSpeakerLabels();
            var autoSplitCount = autoSplitAllPauses();

            originalSegments = JSON.parse(JSON.stringify(segmentsData));
            totalDuration = data.full_duration || 0;

            var message = "Transcription complete.";
            if (data.detected_speakers > 0) {
                message += " Detected speakers: " + data.detected_speakers + ".";
            }
            if (autoSplitCount > 0) {
                message += " Auto-split " + autoSplitCount + " line" + (autoSplitCount > 1 ? "s" : "") + " at detected pause" + (autoSplitCount > 1 ? "s" : "") + ".";
            }

            if (data.warning) notify("error", "⚠️ " + data.warning);
            notify("success", message);

            renderTable();
            renderSpeakerVoices();

            ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(function (id) {
                var el = document.getElementById(id);
                if (el) el.classList.remove("hidden");
            });

            updateBadges();
            fetchUsage();
        }

        if (data.status === "error") {
            stopFriendlyMessages("progressText");
            clearInterval(transcribePollTimer);
            if (txt) txt.textContent = "Error — " + friendly(data.error || "Unknown error");
            notify("error", data.error || "Transcription failed.");
        }

    } catch (e) {
        var txt = document.getElementById("progressText");
        if (txt) {
            txt.textContent = transcribeLastPercent + "% — Still waiting for server response...";
        }
        console.error("Progress check failed:", e);
    }
};

// ===== SAFE GENERATE PROGRESS OVERRIDE =====
checkGenerateProgress = async function () {
    try {
        var res = await fetch("/api/progress/generate?t=" + Date.now() + "&job_id=" + encodeURIComponent(currentJobId || ""));
        var data = await res.json();

        if (!data || data.status === "not_found") return;

        var fill = document.getElementById("genProgressFill");
        var txt = document.getElementById("genProgressText");

        var percent = safePercent(data.percent, generateLastPercent);
        if (percent >= generateLastPercent) {
            generateLastPercent = percent;
        }
        generateLastUpdate = Date.now();

        if (fill) fill.style.width = generateLastPercent + "%";

        var statusText = data.status_text || data.message || data.status || "Generating...";
        if (txt) {
            txt.textContent = generateLastPercent + "% — " + statusText;
        }

        if (data.status === "processing") {
            startFriendlyMessages("genProgressText");
        }

        if (data.source_language) currentSourceLanguage = LisanSource.normalise(data.source_language);
    if (shortLanguageMismatch(data)) return;
    if (data.status === "done") {
            stopFriendlyMessages("genProgressText");
            clearInterval(generatePollTimer);
			generatePollTimer = null;
            generateLastPercent = 0;

            if (fill) fill.style.width = "100%";
            if (txt) txt.textContent = "100% — Audio generation complete.";

            var btn = document.getElementById("generateButton");
            if (btn) btn.disabled = false;

            var r = data.result || {};
            generateQuoteStamp = "";
            scheduleGeneratePrice();
            notify("success", window.currentLang === "ar"
                ? "تم توليد الصوت العربي. التكلفة: " + r.credits_charged + " رصيد."
                : "Arabic audio generated. Cost: " + r.credits_charged + " credits.");

            document.getElementById("resultSection").classList.remove("hidden");
            document.getElementById("audioResults").innerHTML =
                resultSummaryHtml(r) +
                '<audio controls src="/api/download/' + encodeURIComponent(currentJobId || "") + '_final_dubbed.mp3?cache=' + Date.now() + '"></audio>' +
                '<div class="download-buttons"><a href="/api/download/' + encodeURIComponent(currentJobId || "") + '_final_dubbed.mp3?cache=' + Date.now() + '" download="final_dubbed.mp3">⬇️ Download MP3</a></div>';

            if (isVideoUpload) {
                document.getElementById("mergeSection").classList.remove("hidden");
                // Step 7 (lip-sync) only reveals once the backend says the
                // feature is actually turned on (LIPSYNC_ENABLED in
                // config.py) -- window.LIPSYNC_ENABLED is set from
                // /api/user/info's lipsync_enabled field on page load.
                // ...and only when the user chose lip-sync in Step 1 (the choice made at upload time;
                // falls back to the checkbox if this page never saw the upload, e.g. after a reload)
                var _lsChoice = (typeof window._lipsyncWantedAtUpload === "boolean") ? window._lipsyncWantedAtUpload
                    : !!(document.getElementById("lipsyncWantedCheckbox") || {}).checked;
                if (window.LIPSYNC_ENABLED && _lsChoice) {
                    var lsSection = document.getElementById("lipsyncSection");
                    if (lsSection) lsSection.classList.remove("hidden");
                }
            }

            fetchUsage();
            updateBadges();
            if (typeof refreshCredits === "function") refreshCredits();
        }

        if (data.status === "error") {
            stopFriendlyMessages("genProgressText");
            clearInterval(generatePollTimer);
			generatePollTimer = null;
            generateLastPercent = 0;

            var btn2 = document.getElementById("generateButton");
            if (btn2) btn2.disabled = false;

            if (txt) txt.textContent = "Error — " + friendly(data.error || "Unknown error");
            notify("error", data.error || "Audio generation failed.");
        }

    } catch (e) {
        var txt = document.getElementById("genProgressText");
        if (txt) {
            txt.textContent = generateLastPercent + "% — Still waiting for server response...";
        }
        console.error("Generate progress check failed:", e);
    }
};


// ===== ADD-ON: yellow original-start markers (wraps renderTimeline, deletes nothing) =====
(function () {
    if (typeof renderTimeline !== "function") return;
    var _baseRenderTimeline = renderTimeline;
    renderTimeline = function () {
        _baseRenderTimeline();
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData.length) return;
        var total = timelineSpan();
        var W = wrap.clientWidth || 900;
        var scale = W / total;
        var band = document.createElement("div");
        band.style.cssText = "position:relative;height:18px;background:#d4e157;border-radius:8px 8px 0 0;";
        wrap.insertBefore(band, wrap.firstChild);
        var overlay = document.createElement("div");
        overlay.style.cssText = "position:absolute;left:0;right:0;top:18px;bottom:0;pointer-events:none;z-index:6;";
        segmentsData.forEach(function (seg, i) {
            var x = seg.start * scale;
            var line = document.createElement("div");
            line.style.cssText = "position:absolute;left:" + x + "px;top:0;bottom:0;width:1px;background:rgba(212,225,87,0.8);";
            overlay.appendChild(line);
            var num = document.createElement("div");
            num.textContent = (i + 1);
            num.title = "Line " + (i + 1) + " — original start: " + seg.start + "s";
            num.style.cssText = "position:absolute;left:" + x + "px;top:-18px;transform:translateX(-50%);color:#1a1a2e;font-size:10px;font-weight:700;line-height:18px;padding:0 2px;";
            overlay.appendChild(num);
        });
        wrap.appendChild(overlay);
    };
})();

// ===== ADD-ON: New-project reset (second video starts clean) =====
function resetWorkspace() {
    // Stop any running pollers / friendly messages
    try { clearInterval(transcribePollTimer); } catch (e) {}
    try { clearInterval(generatePollTimer); } catch (e) {}
    if (typeof stopFriendlyMessages === "function") {
        stopFriendlyMessages("progressText");
        stopFriendlyMessages("genProgressText");
    }

    // Clear all job data
    segmentsData = [];
    originalSegments = [];
    totalDuration = 0;
    currentJobId = null;
    segmentOffsets = {};
    speakerChoices = {};
    speakerVoices = {};
    speakerVoiceNames = {};
    clonedBySpeaker = {};
    isVideoUpload = false;
    var cloneBtnReset = document.getElementById("cloneSelectedBtn");
    if (cloneBtnReset) cloneBtnReset.disabled = false;
    var cloneSpinnerReset = document.getElementById("cloneProgress");
    if (cloneSpinnerReset) cloneSpinnerReset.classList.add("hidden");
    // NOTE: voicePools / availableVoices are kept on purpose —
    // they are your account-level studio library, not job data.

    // Hide all result/edit sections
    ["editorSection", "voicesSection", "cloneAnalysisSection", "speakerVoicesSection",
     "generateSection", "resultSection", "timelineSection", "mergeSection", "lipsyncSection"]
        .forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.classList.add("hidden");
        });

    // Clear tables and results
    var tb = document.querySelector("#segmentsTable tbody"); if (tb) tb.innerHTML = "";
    var cb = document.querySelector("#cloneAnalysisTable tbody"); if (cb) cb.innerHTML = "";
    var vb = document.querySelector("#speakerVoicesTable tbody"); if (vb) vb.innerHTML = "";
    var ar = document.getElementById("audioResults"); if (ar) ar.innerHTML = "";
    // Step 7's reference-photo picker is per-job (uploaded against a
    // job_id) -- clear it so leftover photos from a previous job never get
    // silently carried into a new one.
    var lriInput = document.getElementById("lipsyncRefImages"); if (lriInput) lriInput.value = "";
    var lriList = document.getElementById("lipsyncRefImagesList"); if (lriList) lriList.textContent = "";
    window._lipsyncRefImageCount = 0;
    var vr = document.getElementById("videoResults");
    if (vr) { vr.innerHTML = ""; vr.classList.add("hidden"); }
    var tw = document.getElementById("timelineWrap"); if (tw) tw.innerHTML = "";

    // Reset progress bars
    var pf = document.getElementById("progressFill"); if (pf) pf.style.width = "0%";
    var pt = document.getElementById("progressText"); if (pt) pt.textContent = "Starting...";
    var ps = document.getElementById("progressSection"); if (ps) ps.classList.add("hidden");
    var gf = document.getElementById("genProgressFill"); if (gf) gf.style.width = "0%";
    var gt = document.getElementById("genProgressText"); if (gt) gt.textContent = "Starting...";
    var gp = document.getElementById("genProgress"); if (gp) gp.classList.add("hidden");
    var ep = document.getElementById("emotionProgress"); if (ep) ep.classList.add("hidden");

    // Reset speaker count/names + badges, and hide Step 1.5 until a new file is chosen
    var sc = document.getElementById("speakerCount"); if (sc) sc.value = "";
    var sn = document.getElementById("speakerNames"); if (sn) sn.value = "";
    speakerGenderPick = {}; speakerGenderByName = {}; speakerGenderAuto = {}; speakerAgeByName = {}; speakerChoiceAuto = {}; speakerMatchNote = {}; renderSpeakerGenderInputs();
    window._mergeShownTotal = null; window._mergeQuoteBusy = false; mergeQuoteSerial++;
    var s15 = document.getElementById("step1_5Card"); if (s15) s15.classList.add("hidden");
    if (typeof updateBadges === "function") updateBadges();
}

// When a NEW file is chosen: warn if a project exists, then reset
(function () {
    if (typeof onFileSelected !== "function") return;
    var _origOnFile = onFileSelected;
    onFileSelected = function (input) {
        if (input.files && input.files[0]) {
            if (projectWasLoaded && !workspaceHasMedia) { attachMedia(input); return; }
            if (segmentsData.length) {
                // Custom (async) dialog: finish the file selection from the
                // answer instead of returning a boolean synchronously.
                LisanDialog.confirm("Choosing a new file will clear the current project (segments, translations, voices). Continue?", { okText: "Continue" }).then(function (ok) {
                    if (!ok) {
                        input.value = "";
                        var fl = document.getElementById("fileUploadText");
                        if (fl) fl.textContent = "Upload Media";
                        return;
                    }
                    resetWorkspace();
                    _origOnFile(input);
                });
                return;
            }
            resetWorkspace();
        }
        _origOnFile(input);
    };
})();

// "Dub Another Video" button injected into Step 6 (fixDub() below relocates it
// into the video download row, next to the two download links, once a video
// has actually been merged; for audio-only results it stays at the end here).
(function () {
    var target = document.getElementById("resultSection");
    if (!target) return;
    var btn = document.createElement("button");
    btn.className = "blue";
    btn.style.marginTop = "16px";
    btn.textContent = "🆕 Dub Another Video";
    btn.onclick = function () {
        resetWorkspace();
        var fi = document.getElementById("audioFile"); if (fi) fi.value = "";
        var fl = document.getElementById("fileUploadText"); if (fl) fl.textContent = "Upload Media";
        window.scrollTo({ top: 0, behavior: "smooth" });
        notify("info", "Workspace cleared. Upload your next video in Step 1.");
    };
    target.appendChild(btn);
})();

// ===== ADD-ON: download protection, safe reset, loaded-project media guard =====
var workspaceHasMedia = true;
var projectWasLoaded = false;
var resultsExist = false;
var resultsDownloaded = false;

function resetFileLabel() {
    var fl = document.getElementById("fileUploadText");
    if (fl) fl.textContent = "Upload Media";
}

// Returns a Promise<boolean> (custom Lisan dialog instead of the browser's
// confirm(), which was synchronous) -- callers must wait for it.
async function confirmResetSafe() {
    if (resultsExist && !resultsDownloaded) {
        if (!(await LisanDialog.confirm("⚠️ You generated audio/video for this project.\n\nIt's saved to your Account page (30 days with a subscription, 48 hours otherwise), but this editing session (segments, translations, voice choices) will be lost if you continue.\n\nDid you download or note everything you need from this session?", { okText: "Continue", type: "warning" }))) return false;
    }
    if (segmentsData.length) {
        if (!(await LisanDialog.confirm("This clears the current project (segments, translations, voices).\nTip: use 💾 Save Project first if you want to keep it.\n\nContinue?", { okText: "Continue" }))) return false;
    }
    return true;
}

// Detect: results appeared / a download link was clicked
(function () {
    var rs = document.getElementById("resultSection");
    if (rs && typeof MutationObserver !== "undefined") {
        new MutationObserver(function () {
            if (!rs.classList.contains("hidden")) { resultsExist = true; resultsDownloaded = false; }
        }).observe(rs, { attributes: true, attributeFilter: ["class"] });
    }
    document.addEventListener("click", function (e) {
        var t = e.target;
        var a = (t && t.closest) ? t.closest('a[href*="/api/download/"]') : null;
        if (a) resultsDownloaded = true;
    }, true);
})();

// Warn when closing tab / pressing back / reloading with undownloaded results (or mid-generation)
window.addEventListener("beforeunload", function (e) {
    var generating = false;
    try { generating = !!generatePollTimer; } catch (err) {}
    if (window._internalNav && !window._forceWarn) return;
    if ((resultsExist && !resultsDownloaded) || generating) { e.preventDefault(); e.returnValue = ""; return ""; }
});

// Yellow banner for loaded projects (no media on server)
function showMediaBanner() {
    var ed = document.getElementById("editorSection");
    if (!ed) return;
    var b = document.getElementById("noMediaBanner");
    if (!b) {
        b = document.createElement("div");
        b.id = "noMediaBanner";
        b.style.cssText = "margin:0 0 12px;padding:10px 14px;background:#fef3c7;border:1px solid #fbbf24;border-radius:10px;font-size:13px;color:#92400e;";
        b.innerHTML = "📼 <strong>Loaded project:</strong> the original audio/video is not on the server (files are temporary). Preview ▶, re-speak 🔄, emotion detection, auto-fix and video merge are disabled. You can still edit text, translate, add tashkeel, export SRT/SBV and generate the Arabic MP3.";
        ed.insertBefore(b, ed.children[1] || null);
    }
    b.style.display = "block";
}
function hideMediaBanner() {
    var b = document.getElementById("noMediaBanner");
    if (b) b.style.display = "none";
}

// Guard media-dependent actions when the workspace has no media on server
["previewRow", "regenerateLine", "detectEmotions", "autoFixTiming", "mergeVideo"].forEach(function (name) {
    if (typeof window[name] === "function") {
        var orig = window[name];
        window[name] = function () {
            if (!workspaceHasMedia) {
                notify("error", "📼 Loaded projects have no media on the server. Preview, re-speak, emotions, auto-fix and merge need a fresh upload. Editing, translate, tashkeel, SRT export and Generate still work.");
                return;
            }
            return orig.apply(this, arguments);
        };
    }
});

// loadProjectFile marks the workspace as media-less only after a project is read successfully.

// Reset also restores media flag + hides banner + clears result flags
(function () {
    if (typeof resetWorkspace !== "function") return;
    var orig = resetWorkspace;
    resetWorkspace = function () {
        orig();
        workspaceHasMedia = true;
        resultsExist = false;
        resultsDownloaded = false;
        hideMediaBanner();
        try { localStorage.removeItem("lisan_workspace_v1"); } catch (e) {}   // "start over" must not come back after a reload
    };
})();

// File selection: single safe confirm (download warning + project warning), no double dialogs
(function () {
    if (typeof onFileSelected !== "function") return;
    var prev = onFileSelected;
    onFileSelected = function (input) {
        if (input.files && input.files[0]) {
            // If project was loaded, route to attachMedia instead
            if (projectWasLoaded && !workspaceHasMedia) {
                attachMedia(input);
                return;
            }
            confirmResetSafe().then(function (ok) {
                if (!ok) { input.value = ""; resetFileLabel(); return; }
                resetWorkspace(); // clears segments so the inner wrapper won't ask twice
                prev(input);
            });
            return;
        }
        prev(input);
    };
})();

// "Dub Another Video" button: same safe confirm before wiping
(function () {
    var btns = document.querySelectorAll("#resultSection button");
    for (var i = 0; i < btns.length; i++) {
        if (btns[i].textContent.indexOf("Dub Another Video") > -1) {
            btns[i].onclick = function () {
                confirmResetSafe().then(function (ok) {
                    if (!ok) return;
                    resetWorkspace();
                    var fi = document.getElementById("audioFile"); if (fi) fi.value = "";
                    resetFileLabel();
                    window.scrollTo({ top: 0, behavior: "smooth" });
                    notify("info", "Workspace cleared. Upload your next video in Step 1.");
                });
            };
        }
    }
})();

// ===== ADD-ON: Buy credits modal, post-purchase refresh, balance guards =====
(function injectBuyUI() {
    var bar = document.getElementById("userBar");
    if (!bar || document.getElementById("buyModal")) return;
    // 1.128.0: no separate "Buy" button; the credits in the header open the buy window (Ali)
    var badge = document.getElementById("creditsDisplay");
    if (badge) {
        badge.style.cursor = "pointer";
        badge.setAttribute("role", "button");
        badge.setAttribute("tabindex", "0");
        badge.title = window.currentLang === "ar" ? "شراء رصيد" : "Buy credits";
        badge.onclick = function () { openBuyModal(); };
        badge.onkeydown = function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openBuyModal(); } };
    }

    var modal = document.createElement("div");
    modal.id = "buyModal";
    modal.style.cssText = "display:none;position:fixed;inset:0;background:rgba(15,23,42,0.55);z-index:200;align-items:center;justify-content:center;";
    modal.innerHTML = '<div style="background:#fff;border-radius:16px;padding:28px;width:340px;max-width:92vw;box-shadow:0 20px 60px rgba(0,0,0,0.3);">' +
        '<h3 id="buyModalTitle" style="color:#1a237e;margin-bottom:4px;">Buy Credits</h3>' +
        '<p id="buyModalSubtitle" style="font-size:12px;color:#6b7280;margin-bottom:16px;">100 credits = $1.00 · Credits never expire · Secure payment by Stripe · Credits come back automatically if a job fails</p>' +
        '<div id="buyPacks" style="display:flex;flex-direction:column;gap:10px;"></div>' +
        '<button id="buyCancelBtn" onclick="closeBuyModal()" style="margin-top:16px;width:100%;padding:10px;border-radius:10px;border:1px solid #e5e7eb;background:#f3f4f6;color:#6b7280;font-weight:600;cursor:pointer;font-family:inherit;">Cancel</button>' +
        '</div>';
    document.body.appendChild(modal);
})();

function openBuyModal() {
    var modal = document.getElementById("buyModal");
    var wrap = document.getElementById("buyPacks");
    var isAr = window.currentLang === "ar";
    var creditsWord = isAr ? "رصيد" : "credits";
    wrap.innerHTML = '<p style="font-size:13px;color:#6b7280;">' + (isAr ? "جارٍ تحميل الباقات..." : "Loading packs...") + '</p>';
    modal.style.display = "flex";
    Promise.all([
        fetch("/api/billing/packs").then(function (r) { return r.json(); }),
        // Need this too, purely to find out if the user already has an
        // active subscription -- /api/billing/packs is also used by the
        // logged-out landing page, so it can't carry per-user state itself.
        fetch("/api/user/info").then(function (r) { return r.json(); }).catch(function () { return {}; })
    ]).then(function (results) {
        var data = results[0];
        var userInfo = results[1] || {};
        var alreadySubscribed = userInfo.subscription_status === "active";
        // 1.107.0: "about N minutes of long dub" next to the credits (the server's own estimate, see main.py _long_dub_per_min)
        var ldPerMin = parseFloat(data.longDubPerMin) || 0;
        var ldMin = function (c) {
            var m = ldPerMin > 0 ? Math.floor((parseInt(c || 0, 10) || 0) / ldPerMin) : 0;
            if (m < 1) return "";
            return isAr ? ("نحو " + m + " " + ((m >= 3 && m <= 10) ? "دقائق" : "دقيقة") + " من الدبلجة الطويلة*") : ("about " + m + " min of long dub*");
        };
        // Subscriber state for the tier tiles: which tier they're on, whether
        // the subscription is cancelled (ends at period end), and whether a
        // downgrade is already scheduled for the next renewal.
        var subCanceling = alreadySubscribed && !!userInfo.subscription_cancel_at_period_end;
        var curKey = String(userInfo.subscription_plan_key || "").toLowerCase();
        var pendKey = String(userInfo.subscription_pending_plan_key || "").toLowerCase();
        var periodEndText = buyBoxDate(userInfo.subscription_current_period_end);
        var curPlan = null;
        (data.subscriptionPlans || []).forEach(function (pp) { if (String(pp.key || "").toLowerCase() === curKey) curPlan = pp; });
        var curPrice = curPlan ? parseFloat(curPlan.price_usd || 0) : 0;
        wrap.innerHTML = "";
        // Subscription tiles -- one per tier from admin's Subscription
        // Tiers table (data.subscriptionPlans), wired to /api/billing/
        // subscribe's plan_key param (added 2026-09-27). This used to
        // render ONE tile from the old flat subscription fields, which
        // ignored plan_key entirely -- every subscribe click here charged
        // whatever was in that single legacy plan regardless of what a
        // user might have picked. pricing.html's renderSubs() is the
        // public /pricing page's parallel implementation of this same
        // tier list -- kept in sync by hand (same reasoning as EMOTIONS
        // elsewhere in this file: no shared build step between the two).
        var plans = data.subscriptionPlans || [];
        if (plans.length) {
            plans.forEach(function (p) {
                var slots = parseInt(p.voice_slots || 0, 10);
                var credits = parseInt(p.credits_per_month || 0, 10);
                var price = parseFloat(p.price_usd || 0);
                // clones_per_month is blank/null in admin when a tier has no
                // separate monthly cloning cap set (see main.py's
                // _get_subscription_plan) -- only show this line once a real
                // positive number is configured.
                var clonesRaw = p.clones_per_month;
                var clones = (clonesRaw !== null && clonesRaw !== undefined && clonesRaw !== "") ? parseInt(clonesRaw, 10) : 0;
                var sb = document.createElement("button");
                // What this tile does for THIS user:
                //   new            -> not subscribed: normal checkout
                //   current        -> their own tier: disabled, marked
                //   current_keep   -> their own tier while a downgrade is scheduled: cancels that schedule
                //   scheduled      -> the tier they scheduled to switch to: disabled
                //   upgrade        -> higher price: switch now, prorated difference charged
                //   downgrade      -> lower price: switch at the next renewal
                //   locked_pending -> other tiers while a change is already scheduled: disabled
                //   locked_cancelled -> everything while the subscription is cancelled: disabled
                var pkey = String(p.key || "").toLowerCase();
                var state = "new";
                if (alreadySubscribed) {
                    if (subCanceling) state = "locked_cancelled";
                    else if (pkey === curKey) state = pendKey ? "current_keep" : "current";
                    else if (pendKey) state = (pkey === pendKey) ? "scheduled" : "locked_pending";
                    else state = (price > curPrice) ? "upgrade" : "downgrade";
                }
                var tileDisabled = (state === "current" || state === "scheduled" || state === "locked_pending" || state === "locked_cancelled");
                var tileMuted = tileDisabled;
                if (tileDisabled) {
                    // Deactivated, not hidden -- so it's clear why it can't be picked.
                    sb.disabled = true;
                    sb.style.cssText = "display:flex;flex-direction:column;gap:2px;align-items:flex-start;padding:12px 14px;border-radius:10px;border:2px solid #e5e7eb;background:#f3f4f6;cursor:not-allowed;font-family:inherit;text-align:left;opacity:0.75;";
                } else {
                    sb.style.cssText = "display:flex;flex-direction:column;gap:2px;align-items:flex-start;padding:12px 14px;border-radius:10px;border:2px solid #7c3aed;background:#faf5ff;cursor:pointer;font-family:inherit;text-align:left;";
                }
                var noteHtml;
                if (state === "new") {
                    noteHtml = '<span style="font-size:11px;color:#7c3aed;">' + (isAr ? "يمكنك إلغاء الاشتراك في أي وقت" : "Cancel any time") + '</span>';
                } else if (state === "current") {
                    noteHtml = '<span style="font-size:11px;color:#059669;">' + (isAr ? "✓ باقتك الحالية" : "✓ Your current plan") + '</span>';
                } else if (state === "current_keep") {
                    noteHtml = '<span style="font-size:11px;color:#7c3aed;">' + (isAr ? "✓ باقتك الحالية — اختر هذه الباقة لإلغاء التغيير المجدول" : "✓ Your current plan — choose it to cancel the scheduled change") + '</span>';
                } else if (state === "scheduled") {
                    noteHtml = '<span style="font-size:11px;color:#059669;">' + (isAr ? "مجدولة" : "Scheduled") + (periodEndText ? (isAr ? " — تبدأ في " : " — starts on ") + periodEndText : "") + '</span>';
                } else if (state === "locked_pending") {
                    noteHtml = '<span style="font-size:11px;color:#6b7280;">' + (isAr ? "هناك تغيير مجدول بالفعل — ألغِه أولًا باختيار باقتك الحالية" : "A plan change is already scheduled — cancel it first by choosing your current plan") + '</span>';
                } else if (state === "locked_cancelled") {
                    noteHtml = '<span style="font-size:11px;color:#059669;">' + (isAr ? "اشتراكك ملغى — جدّده من " : "Your subscription is cancelled — renew it from your ") + '<a href="/account#subscription" style="color:#059669;">' + (isAr ? "صفحة الحساب" : "Account page") + '</a></span>';
                } else if (state === "upgrade") {
                    noteHtml = '<span style="font-size:11px;color:#7c3aed;">' + (isAr ? "⬆ ترقية الآن — تدفع الفرق النسبي فقط" : "⬆ Upgrade now — you only pay the prorated difference") + '</span>';
                } else {
                    noteHtml = '<span style="font-size:11px;color:#7c3aed;">' + (isAr ? "⬇ التحويل عند التجديد القادم" : "⬇ Switches at your next renewal") + (periodEndText ? " (" + periodEndText + ")" : "") + '</span>';
                }
                sb.innerHTML =
                    '<span style="display:flex;justify-content:space-between;width:100%;">' +
                        '<span style="font-weight:700;color:' + (tileMuted ? "#6b7280" : "#5b21b6") + ';">🔁 ' + p.name + '</span>' +
                        '<span style="font-weight:800;color:' + (tileMuted ? "#9ca3af" : "#7c3aed") + ';">$' + price.toFixed(2) + (isAr ? "/شهر" : "/mo") + '</span>' +
                    '</span>' +
                    '<span style="font-size:12px;color:#6b7280;">' + credits.toLocaleString() + ' ' + creditsWord + (isAr ? " شهريًا" : " every month") + (ldMin(credits) ? ' (' + ldMin(credits) + ')' : '') + ' · ' + slots + (isAr ? " مكان صوت" : (slots === 1 ? " voice slot" : " voice slots")) + (clones > 0 ? (' · ' + clones + (isAr ? " استنساخ/شهر" : (clones === 1 ? " clone/mo" : " clones/mo"))) : '') + ((parseFloat(p.storage_gb || 0) > 0) ? (' · ' + (Math.round(parseFloat(p.storage_gb) * 10) / 10) + (isAr ? " جيجابايت تخزين" : " GB storage")) : '') + '</span>' +
                    noteHtml;
                if (!tileDisabled) {
                    sb.onmouseenter = function () { sb.style.borderColor = "#5b21b6"; };
                    sb.onmouseleave = function () { sb.style.borderColor = "#7c3aed"; };
                    if (state === "new") {
                        sb.onclick = function () { subscribeMonthly(p.key, sb); };
                    } else {
                        sb.onclick = function () {
                            changeSubscriptionPlan(p, state, { credits: credits, price: price, periodEndText: periodEndText, pendingName: userInfo.subscription_pending_plan_name || "" }, sb);
                        };
                    }
                }
                wrap.appendChild(sb);
            });
            var divider = document.createElement("p");
            divider.style.cssText = "font-size:11px;color:#9ca3af;margin:2px 0 0;";
            divider.textContent = isAr ? "أو باقة رصيد لمرة واحدة (تخزين الملفات 48 ساعة، 100 ميغابايت):" : "Or a one-time pack (48-hour file storage, 100 MB):";
            wrap.appendChild(divider);
        }
        // Loop over whatever pack keys the admin panel actually defines,
        // instead of a fixed ["starter","standard","pro","business"] list —
        // that hardcoded list silently hid any pack with a different key
        // (including a 5th pack) even though it existed on the backend.
        Object.keys(data.packs || {}).forEach(function (key) {
            var p = data.packs[key];
            if (!p) return;
            var b = document.createElement("button");
            b.style.cssText = "display:flex;justify-content:space-between;align-items:center;padding:12px 14px;border-radius:10px;border:2px solid #e5e7eb;background:#fff;cursor:pointer;font-family:inherit;";
            b.innerHTML = '<span style="font-weight:700;color:#1a237e;">' + p.credits.toLocaleString() + ' ' + creditsWord +
                (ldMin(p.credits) ? '<br><span style="font-weight:400;font-size:12px;color:#6b7280;">' + ldMin(p.credits) + '</span>' : '') +
                '</span><span style="font-weight:800;color:#059669;">$' + p.amount_usd.toFixed(2) + '</span>';
            b.onmouseenter = function () { b.style.borderColor = "#42a5f5"; };
            b.onmouseleave = function () { b.style.borderColor = "#e5e7eb"; };
            b.onclick = function () { buyPack(key, b); };
            wrap.appendChild(b);
        });
        if (ldPerMin > 0) {
            var ldNote = document.createElement("p");
            ldNote.style.cssText = "font-size:11px;color:#9ca3af;margin:4px 0 0;";
            ldNote.textContent = isAr ? "* دقائق الدبلجة الطويلة تقدير لفيديو مدته 10 دقائق بمتحدثَين ودون مزامنة الشفاه. ويظهر لك السعر الدقيق دائماً قبل الدفع."
                                      : "* Minutes of long dub are an estimate for a 10-minute video with 2 speakers, without lip-sync. Your exact price is always shown before you pay.";
            wrap.appendChild(ldNote);
        }
    }).catch(function () { wrap.innerHTML = '<p style="color:#dc2626;font-size:13px;">' + (isAr ? "تعذّر تحميل الباقات." : "Could not load packs.") + '</p>'; });
}

function closeBuyModal() { document.getElementById("buyModal").style.display = "none"; }

function settingsErrorMessage(reason) {
    var fallback = subsText("This change could not be confirmed. Please try again.", "تعذّر تأكيد هذا التغيير. يُرجى المحاولة مرة أخرى.");
    if (typeof reason !== "string" || !reason.trim() || /HTTP\s*\d{3}|Traceback|Exception|Unexpected token|JSON|undefined|null|stripe|supabase|gemini|inworld|elevenlabs|fal[ ._-]?ai|openai|anthropic|api[ _-]?key|\/api\/|Server error|fetch/i.test(reason)) return fallback;
    return reason;
}
async function settingsResponse(response) {
    var data;
    try { data = await response.json(); } catch (e) { throw new Error(settingsErrorMessage()); }
    if (!response.ok || !data || typeof data !== "object" || Array.isArray(data) || data.ok === false || data.error)
        throw new Error(settingsErrorMessage(data && (data.error || data.detail)));
    return data;
}

function buyPack(key, btn) {
    btn.disabled = true; btn.style.opacity = "0.6";
    fetch("/api/billing/checkout", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pack: key })
    }).then(settingsResponse).then(function (data) {
        if (typeof data.url !== "string" || !data.url) throw new Error(settingsErrorMessage());
        window.location.href = data.url;
    }).catch(function (e) { notify("error", settingsErrorMessage(e.message)); btn.disabled = false; btn.style.opacity = "1"; });
}

// Long local date for the Buy box ("28 September 2026"); "" when unknown.
function buyBoxDate(iso) {
    if (!iso) return "";
    try {
        var s = String(iso);
        if (!/(Z|[+-]\d\d:?\d\d)$/.test(s)) s += "Z";
        var d = new Date(s);
        if (isNaN(d.getTime())) return "";
        return d.toLocaleDateString(window.currentLang === "ar" ? "ar" : undefined, { year: "numeric", month: "long", day: "numeric" });
    } catch (e) { return ""; }
}

// Switch an existing subscriber's tier (Buy box). state is "upgrade" (starts
// now, prorated difference charged), "downgrade" (starts at the next renewal)
// or "current_keep" (cancels a scheduled downgrade). Backend:
// /api/billing/change_plan. Always asks first, with what will happen spelled out.
function changeSubscriptionPlan(plan, state, info, btn) {
    var isAr = window.currentLang === "ar";
    var name = plan.name;
    var priceTxt = "$" + info.price.toFixed(2);
    var creditsTxt = info.credits.toLocaleString();
    var msg, okText, title, danger = false;
    if (state === "upgrade") {
        title = isAr ? "ترقية الاشتراك" : "Upgrade subscription";
        okText = isAr ? "ترقية الآن" : "Upgrade now";
        msg = isAr
            ? "الترقية إلى باقة " + name + "؟\n\nسيتم خصم الفرق النسبي عن المدة المتبقية من فترة الفوترة الحالية فورًا، ويتحول رصيدك الشهري إلى " + creditsTxt + " فورًا. وابتداءً من التجديد القادم ستدفع " + priceTxt + " شهريًا."
            : "Upgrade to " + name + "?\n\nYou'll be charged the prorated difference for the rest of this billing period right away, and your monthly credits switch to " + creditsTxt + " immediately. From your next renewal you'll pay " + priceTxt + "/month.";
    } else if (state === "downgrade") {
        title = isAr ? "تغيير الباقة" : "Change plan";
        okText = isAr ? "جدولة التغيير" : "Schedule the change";
        msg = isAr
            ? "التحويل إلى باقة " + name + " عند التجديد القادم" + (info.periodEndText ? " بتاريخ " + info.periodEndText : "") + "؟\n\nتحتفظ بباقتك ورصيدك الحاليين حتى ذلك الحين. بعدها ستدفع " + priceTxt + " شهريًا وتحصل على " + creditsTxt + " رصيد كل شهر."
            : "Switch to " + name + " at your next renewal" + (info.periodEndText ? " on " + info.periodEndText : "") + "?\n\nYou keep your current plan and credits until then. Afterwards you'll pay " + priceTxt + "/month and receive " + creditsTxt + " credits every month.";
    } else {
        title = isAr ? "الإبقاء على الباقة" : "Keep your plan";
        okText = isAr ? "الإبقاء على باقتي" : "Keep my plan";
        msg = isAr
            ? "الإبقاء على باقتك الحالية؟ سيتم إلغاء التغيير المجدول" + (info.pendingName ? " إلى باقة " + info.pendingName : "") + "."
            : "Keep your current plan? The scheduled change" + (info.pendingName ? " to " + info.pendingName : "") + " will be cancelled.";
    }
    LisanDialog.confirm(msg, { title: title, okText: okText, danger: danger }).then(function (ok) {
        if (!ok) return;
        btn.disabled = true; btn.style.opacity = "0.6";
        fetch("/api/billing/change_plan?plan_key=" + encodeURIComponent(plan.key), { method: "POST" })
            .then(settingsResponse)
            .then(function (d) {
                if (d.ok !== true || !["upgraded", "scheduled", "reverted"].includes(d.mode)) {
                    btn.disabled = false; btn.style.opacity = "1";
                    LisanDialog.alert(settingsErrorMessage(d.error), { type: "error" });
                    return;
                }
                var done;
                if (d.mode === "upgraded") {
                    done = isAr ? "تمت الترقية إلى باقة " + (d.plan || name) + ". تم تحديث رصيدك." : "You're now on " + (d.plan || name) + ". Your credits have been updated.";
                } else if (d.mode === "scheduled") {
                    var when = buyBoxDate(d.effective);
                    done = isAr ? "تم. ستتحول إلى باقة " + (d.plan || name) + " عند التجديد القادم" + (when ? " (" + when + ")" : "") + "."
                                : "Done. You'll switch to " + (d.plan || name) + " at your next renewal" + (when ? " (" + when + ")" : "") + ".";
                } else {
                    done = isAr ? "تم. ستبقى على باقتك الحالية." : "Done. You'll stay on your current plan.";
                }
                closeBuyModal();
                if (typeof refreshCredits === "function") { try { refreshCredits(); } catch (e) {} }
                LisanDialog.alert(done, { type: "success" });
            })
            .catch(function (e) {
                btn.disabled = false; btn.style.opacity = "1";
                LisanDialog.alert(e.message, { type: "error" });
            });
    });
}

function subscribeMonthly(planKey, btn) {
    btn.disabled = true; btn.style.opacity = "0.6";
    fetch("/api/billing/subscribe?plan_key=" + encodeURIComponent(planKey), { method: "POST" })
        .then(settingsResponse).then(function (data) {
            if (typeof data.url !== "string" || !data.url) throw new Error(settingsErrorMessage());
            window.location.href = data.url;
        }).catch(function (e) { notify("error", settingsErrorMessage(e.message)); btn.disabled = false; btn.style.opacity = "1"; });
}

// Returning from Stripe success
if (window.location.hash.indexOf("credits-purchased") > -1) {
    setTimeout(function () {
        notify("info", subsText("Checking your payment status…", "جارٍ التحقق من حالة الدفع…"));
        refreshCredits();
        history.replaceState(null, "", "/app");
    }, 800);
}

// Returning from Stripe subscription checkout success. Unlike the one-time
// "credits-purchased" hash above, this deliberately does NOT call
// /api/billing/sync -- that endpoint only reconciles one-time payment-mode
// sessions (see billing_sync's "mode" == "subscription" skip); a
// subscription's credits are granted by the stripe_webhook's invoice.paid
// handler instead, which can take a few seconds longer than the redirect
// itself, hence the longer delay before refreshing the badge.
if (window.location.hash.indexOf("subscription-active") > -1) {
    setTimeout(function () {
        notify("info", subsText("Checking your subscription status…", "جارٍ التحقق من حالة الاشتراك…"));
        refreshCredits();
        history.replaceState(null, "", "/app");
    }, 2500);
}

// Refresh badge after transcription completes (deduction happens server-side)
(function () {
    if (typeof checkTranscribeProgress !== "function") return;
    var orig = checkTranscribeProgress;
    checkTranscribeProgress = async function () {
        var before = segmentsData ? segmentsData.length : 0;
        await orig();
        if (segmentsData.length && before === 0) refreshCredits();
    };
})();

// Frontend balance guards (server enforces too)
(function () {
    function guard(fnName, min, msg) {
        if (typeof window[fnName] !== "function") return;
        var orig = window[fnName];
        window[fnName] = function () {
            fetch("/api/user/info").then(function (r) { return r.json(); }).then(function (d) {
                if (!d.is_guest && typeof d.credits === "number" && d.credits < min) {
                    notify("error", msg + " (balance: " + d.credits + ")");
                    openBuyModal();
                    return;
                }
                orig();
            }).catch(function () { orig(); });
        };
    }
    guard("startTranscribe", 0, "Not enough credits — transcription costs 3 credits.");
    guard("mergeVideo", 1, "Not enough credits — merging costs 1 credit.");
    guard("runLipsync", 1, "Not enough credits — lip-sync is billed per second of video.");
})();

// ===== ADD-ON: guard voice cloning on loaded projects (no media on server) =====
(function () {
    if (typeof confirmCloning !== "function") return;
    var orig = confirmCloning;
    confirmCloning = function () {
        if (!workspaceHasMedia) {
            notify("error", "📼 Voice cloning needs the original audio on the server, and loaded projects have none. Either re-upload the same video in Step 1, or skip cloning and pick studio library voices in Step 4.");
            return;
        }
        return orig.apply(this, arguments);
    };
})();

// ===== ADD-ON: block reset during generation + tell server about abandoned jobs =====
(function () {
    var origConfirm = confirmResetSafe;
    confirmResetSafe = function () {
        var generating = false;
        try { generating = !!generatePollTimer; } catch (e) {}
        if (generating) {
            notify("error", "⏳ Audio generation is still running. Wait for it to finish before starting a new video — switching now could mix the two audios.");
            return Promise.resolve(false);
        }
        return origConfirm();
    };
})();

(function () {
    var origReset = resetWorkspace;
    resetWorkspace = function () {
        try {
            if (currentJobId) fetch("/api/abandon/" + currentJobId, { method: "POST" }).catch(function () {});
        } catch (e) {}
        origReset();
    };
})();

// ===== ADD-ON: webhook-independent credit sync =====
(function () {
    function syncCredits() {
        fetch("/api/billing/sync").then(settingsResponse).then(function (d) {
            if (d && d.added_sessions_credits) {
                notify("success", "💰 " + d.added_sessions_credits + " credits from your purchase have been added.");
            }
            refreshCredits();
        }).catch(function () {});
    }
    if (window.location.hash.indexOf("credits-purchased") > -1) {
        setTimeout(syncCredits, 600);
    }
    var _origOpenBuy = window.openBuyModal;
    if (typeof _origOpenBuy === "function") {
        window.openBuyModal = function () { syncCredits(); return _origOpenBuy(); };
    }
})();

// ===== ADD-ON: visible credit sync + manual trigger =====
(function () {
    window.syncCreditsNow = function () {
        fetch("/api/billing/sync").then(settingsResponse).then(function (d) {
            console.log("[sync]", d);
            if (d && d.error) { notify("error", "We couldn't update your credits: " + d.error); return; }
            if (d && d.added_sessions_credits) {
                notify("success", "💰 " + d.added_sessions_credits + " credits added from your purchase(s).");
            } else if (d && d.sessions_seen === 0) {
                notify("info", "We couldn't find any new payments on your account.");
            }
            refreshCredits();
        }).catch(function (e) { notify("error", "We couldn't update your credits: " + e.message); });
    };
    if (window.location.hash.indexOf("credits-purchased") > -1) {
        setTimeout(window.syncCreditsNow, 1200);
    }
    var _ob = window.openBuyModal;
    if (typeof _ob === "function") {
        window.openBuyModal = function () { window.syncCreditsNow(); return _ob(); };
    }
})();

// ===== ADD-ON: direct fulfillment via checkout session id + visible sync =====
(function () {
    var m = window.location.search.match(/[?&]sid=([^&]+)/);
    var sid = m ? decodeURIComponent(m[1]) : "";
    function fulfill(s) {
        fetch("/api/billing/fulfill", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sid: s })
        }).then(settingsResponse).then(function (d) {
            console.log("[fulfill]", d);
            if (d && d.added) {
                notify("success", "💰 " + d.added + " credits added from your purchase.");
                refreshCredits();
            } else if (d && d.error) {
                notify("error", "We couldn't update your credits: " + d.error);
            }
        }).catch(function (e) { console.error("[fulfill]", e); });
    }
    if (sid) setTimeout(function () { fulfill(sid); }, 900);

    window.syncCreditsNow = function () {
        fetch("/api/billing/sync").then(settingsResponse).then(function (d) {
            console.log("[sync]", d);
            if (d && d.error) { notify("error", "We couldn't update your credits: " + d.error); return; }
            if (d && d.added_sessions_credits) {
                notify("success", "💰 " + d.added_sessions_credits + " credits added from your purchase.");
            } else if (d && d.sessions_seen === 0) {
                notify("info", "We couldn't find any new payments on your account.");
            }
            refreshCredits();
        }).catch(function (e) { notify("error", "We couldn't update your credits: " + e.message); });
    };
    var _ob = window.openBuyModal;
    if (typeof _ob === "function") {
        window.openBuyModal = function () { window.syncCreditsNow(); return _ob(); };
    }
})();

// ===== POLISH PASS: favicon, meta, subtitles, empty states, mobile wraps =====
(function () {
    // Favicon + meta description (no HTML edits needed)
    var fl = document.createElement("link");
    fl.rel = "icon"; fl.type = "image/png"; fl.href = "/logo.png";
    document.head.appendChild(fl);
    if (!document.querySelector('meta[name="description"]')) {
        var m = document.createElement("meta");
        m.name = "description";
        m.content = "Lisan AI — automatic video dubbing into Arabic with voice cloning, emotions and lip-timed audio.";
        document.head.appendChild(m);
    }

    // Notify safety net: panel visible while it has cards, hidden when empty
    if (typeof notify === "function") {
        var _n = notify;
        notify = function (type, msg) {
            _n(type, msg);
            var p = document.getElementById("notifyPanel");
            if (p) {
                p.style.display = "flex";
                setTimeout(function () {
                    if (!p.children.length) p.style.display = "none";
                }, 10500);
            }
        };
    }

    // NOTE: this used to force-hide the Lip-Sync card at page load via an
    // inline style (c.style.display = "none"), from back when Step 7 was
    // a disabled/placeholder feature with no working backend yet. That
    // inline style overrides classList-based show/hide regardless of CSS
    // specificity or !important, so once VEED Lip-Sync 2.0 shipped and the
    // real reveal logic started doing lipsyncSection.classList.remove
    // ("hidden") on job completion, this leftover block silently kept
    // re-hiding the card on every page load anyway -- classList no longer
    // had "hidden", but the inline style from here still did. That's the
    // actual cause of "Step 7 never appears even after the job finishes".
    // Removed now that lip-sync is a real, working feature.

    // Wrap every table in a horizontal scroll container (mobile)
    document.querySelectorAll("table").forEach(function (t) {
        if (t.parentElement && t.parentElement.classList.contains("table-wrap")) return;
        var w = document.createElement("div");
        w.className = "table-wrap";
        t.parentNode.insertBefore(w, t);
        w.appendChild(t);
    });

    // One-line subtitles under each step title
    var SUBS = {
        editorSection: "Fix timings, edit text, translate, and protect lines with 🔒.",
        voicesSection: "Optional: clone each speaker's own voice from the video.",
        cloneAnalysisSection: "See how much clean speech each speaker has before cloning.",
        speakerVoicesSection: "Assign a cloned or studio voice to every speaker.",
        generateSection: "Generate the final Arabic audio with emotions and exact timing."
    };
    Object.keys(SUBS).forEach(function (id) {
        var sec = document.getElementById(id);
        if (!sec || sec.querySelector(".step-sub")) return;
        var h = sec.querySelector("h3");
        if (!h) return;
        var p = document.createElement("p");
        p.className = "step-sub";
        p.textContent = SUBS[id];
        h.insertAdjacentElement("afterend", p);
    });

    // Friendly empty states for the three tables
    function ensureEmptyState(tableId, text) {
        var tb = document.querySelector("#" + tableId + " tbody");
        if (!tb) return;
        var update = function () {
            var hasRows = tb.querySelectorAll("tr").length > 0;
            var es = document.getElementById(tableId + "_empty");
            if (!hasRows && !es) {
                var wrap = tb.closest(".table-wrap") || tb.parentNode;
                es = document.createElement("div");
                es.id = tableId + "_empty";
                es.className = "empty-state";
                es.textContent = text;
                wrap.appendChild(es);
            } else if (hasRows && es) {
                es.remove();
            }
        };
        new MutationObserver(update).observe(tb, { childList: true });
        update();
    }
    ensureEmptyState("segmentsTable", "No segments yet — upload a video in Step 1 and press Start.");
    ensureEmptyState("speakerVoicesTable", "Voice assignments will appear here after transcription.");
    ensureEmptyState("cloneAnalysisTable", "Clone analysis will appear here after Step 3.");

    // Credits badge tooltip
    var cb = document.getElementById("creditsDisplay");
})();

// ===== STEP 5.5: VOLUME MATCH & PER-LINE MIX =====
window.VOL_NODES = {};
window._volumeGains = window._volumeGains || {};
window._volumeLines = window._volumeLines || [];
var volOrigAudio = null;

(function injectVolumeCard() {
    if (document.getElementById("volumeSection")) return;
    var res = document.getElementById("resultSection");
    if (!res) return;
    var card = document.createElement("div");
    card.className = "card hidden";
    card.id = "volumeSection";
    card.innerHTML = '<h3>Step 5.5: Volume Match & Per-Line Mix</h3>' +
        '<p class="note" id="volumeMatchNote" data-tip-src>Each slider shows the loudness (in dB) of that Arabic line. It starts at the level measured from the original speaker\'s voice (see <strong>Original level</strong>), not at zero. Play ▶ a dubbed line, move the slider to make it louder or quieter (live preview), then apply to rebuild the final MP3. Generating again resets the sliders to the original levels.</p>' +
        '<div class="table-wrap"><table id="volumeTable"><thead><tr><th>#</th><th>Speaker</th><th>Line</th><th>▶ Orig</th><th>🔊 Dub</th><th>Auto</th><th style="min-width:130px">Volume</th><th></th></tr></thead><tbody></tbody></table></div>' +
        '<button id="applyVolumesBtn" class="green">🔊 Apply changes & rebuild MP3<span class="badge" id="badgeApplyVolumes"></span></button> ' +
        '<button id="resetVolumesBtn" class="blue">↺ Reset All Sliders</button>';
    res.parentNode.insertBefore(card, res);
    document.getElementById("applyVolumesBtn").onclick = applyVolumes;
    document.getElementById("resetVolumesBtn").onclick = function () {
        window._volumeGains = {};
        buildVolumeTable(window._volumeLines || []);
        notify("info", "Sliders reset to auto-matched values. Press Apply to rebuild.");
    };
})();

function volCtx() { if (!window._volCtx) window._volCtx = new (window.AudioContext || window.webkitAudioContext)(); return window._volCtx; }
function linGain(db) { return Math.pow(10, (db || 0) / 20); }
function stopVolDubAll() { Object.keys(window.VOL_NODES).forEach(function (k) { try { window.VOL_NODES[k].a.pause(); } catch (e) {} }); }

function playOrigLine(line) {
    stopVolDubAll();
    if (volOrigAudio) { volOrigAudio.pause(); volOrigAudio = null; }
    if (typeof stopPreview === "function") stopPreview();
    var a = new Audio("/api/source/" + currentJobId);
    volOrigAudio = a;
    a.addEventListener("loadedmetadata", function () { a.currentTime = Math.max(0, line.start); a.play().catch(function (e) { notify("error", "Preview failed: " + e.message); }); }, { once: true });
    a.addEventListener("timeupdate", function () { if (a.currentTime >= line.end) a.pause(); });
}

function playDubLine(line) {
    if (volOrigAudio) { volOrigAudio.pause(); volOrigAudio = null; }
    if (typeof stopPreview === "function") stopPreview();
    var node = window.VOL_NODES[line.segment_id];
    if (!node) {
        var a = new Audio("/api/segment_audio/" + currentJobId + "/" + line.segment_id);
        var ctx = volCtx();
        var src = ctx.createMediaElementSource(a);
        var g = ctx.createGain();
        src.connect(g); g.connect(ctx.destination);
        node = { a: a, g: g };
        window.VOL_NODES[line.segment_id] = node;
    }
    node.g.gain.value = linGain((window._volumeGains || {})[line.segment_id] || 0);
    try { volCtx().resume(); } catch (e) {}
    if (node.a.paused) node.a.play(); else node.a.pause();
}

function onVolSlider(sid, val) {
    window._volumeGains = window._volumeGains || {};
    window._volumeGains[sid] = val;
    var node = window.VOL_NODES[sid];
    if (node) node.g.gain.value = linGain(val);
    var lab = document.getElementById("vollab_" + sid);
    if (lab) lab.textContent = (val > 0 ? "+" : "") + val.toFixed(1) + " dB";
    var btn = document.getElementById("applyVolumesBtn");
    if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
}

function buildVolumeTable(lines) {
    var tbody = document.querySelector("#volumeTable tbody");
    if (!tbody) return;
    tbody.innerHTML = "";
    (lines || []).forEach(function (ln, i) {
        var seg = segmentsData.find(function (s) { return s.segment_id === ln.segment_id; }) || {};
        var tr = document.createElement("tr");
        function td(html) { var c = document.createElement("td"); c.innerHTML = html; tr.appendChild(c); return c; }
        td(String(i + 1));
        td(ln.speaker || seg.speaker || "");
        var full = (seg.arabic_text || seg.text || "");
        td('<span title="' + full.replace(/"/g, "'") + '">' + full.replace(/&/g, "&amp;").replace(/</g, "&lt;") + '</span>');
        var c1 = document.createElement("td");
        var b1 = document.createElement("button"); b1.className = "action-btn green"; b1.textContent = "▶"; b1.title = "Play original line";
        b1.onclick = function () { playOrigLine(ln); }; c1.appendChild(b1); tr.appendChild(c1);
        var c2 = document.createElement("td");
        var b2 = document.createElement("button"); b2.className = "action-btn blue"; b2.textContent = "🔊"; b2.title = "Play dubbed line (with slider trim)";
        b2.onclick = function () { playDubLine(ln); }; c2.appendChild(b2); tr.appendChild(c2);
        td((ln.auto_gain_db > 0 ? "+" : "") + ln.auto_gain_db + " dB");
        var c3 = document.createElement("td");
        var cur = (window._volumeGains || {})[ln.segment_id] || 0;
        var rg = document.createElement("input"); rg.type = "range"; rg.min = "-6"; rg.max = "6"; rg.step = "0.5"; rg.value = cur;
        rg.oninput = function () { onVolSlider(ln.segment_id, parseFloat(rg.value)); };
        c3.appendChild(rg); tr.appendChild(c3);
        td('<span id="vollab_' + ln.segment_id + '">' + (cur > 0 ? "+" : "") + cur.toFixed(1) + ' dB</span>');
        tbody.appendChild(tr);
    });
}

function showVolumeSection(lines) {
    window._volumeLines = lines;
    window._volumeGains = window._volumeGains || {};
    buildVolumeTable(lines);
    var el = document.getElementById("volumeSection");
    if (el) el.classList.remove("hidden");
}

async function applyVolumes() {
    if (!currentJobId) { notify("error", "Please upload your video first."); return; }
    var btn = document.getElementById("applyVolumesBtn");
    btn.disabled = true; btn.textContent = "⏳ Rebuilding...";
    var offs = {};
    Object.keys(segmentOffsets).forEach(function (k) { if (Math.abs(segmentOffsets[k]) > 0.001) offs[k] = segmentOffsets[k]; });
    try {
        var res = await fetch("/api/remix_audio", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                job_id: currentJobId, segments: segmentsData, offsets: offs,
                gains: window._volumeGains || {}, total_duration: totalDuration,
                duration_mode: document.getElementById("durationMode").value
            })
        });
        var data = await res.json();
        if (!res.ok || !data || data.status !== "success") {
            notify("error", "Rebuild failed: " + ((data && (data.error || data.detail)) || "Please try again in a moment."));
            return;
        }
        notify("success", "Volumes applied — final MP3 rebuilt with your per-line trim.");
        var au = document.querySelector("#audioResults audio");
        if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        btn.textContent = "🔊 Apply changes & rebuild MP3";
    } catch (e) { notify("error", e.message); }
    finally { btn.disabled = false; }
}

// Populate the table when generation finishes
(function () {
    if (typeof checkGenerateProgress !== "function") return;
    var orig = checkGenerateProgress;
    checkGenerateProgress = async function () {
        await orig();
        try {
            var r = await fetch("/api/progress/generate?t=" + Date.now() + "&job_id=" + encodeURIComponent(currentJobId || ""));
            var d = await r.json();
            if (d && d.status === "done" && d.result && Array.isArray(d.result.lines) && d.result.lines.length) {
                var sig = currentJobId + ":" + d.result.lines.length;
                if (window._volBuiltFor !== sig) {
                    window._volBuiltFor = sig;
                    showVolumeSection(d.result.lines);
                }
            }
        } catch (e) {}
    };
})();

// Reset hides & clears the volume section too
(function () {
    if (typeof resetWorkspace !== "function") return;
    var orig = resetWorkspace;
    resetWorkspace = function () {
        orig();
        window._volumeLines = [];
        window._volumeGains = {};
        stopVolDubAll();
        if (volOrigAudio) { volOrigAudio.pause(); volOrigAudio = null; }
        var vs = document.getElementById("volumeSection");
        if (vs) vs.classList.add("hidden");
    };
})();

// ===== STEP 5.5 v2: sliders default to matched volume + master trim =====
(function () {
    function clampG(v) { return Math.max(-12, Math.min(12, v)); }
    window.masterTrimValue = function () {
        var el = document.getElementById("masterTrim");
        return el ? (parseFloat(el.value) || 0) : 0;
    };
    function ensureMaster() {
        var card = document.getElementById("volumeSection");
        if (!card) return;
        if (!document.getElementById("masterTrimWrap")) {
            var wrap = document.createElement("div");
            wrap.id = "masterTrimWrap";
            wrap.style.cssText = "display:flex;align-items:center;gap:10px;margin:12px 0 4px;flex-wrap:wrap;";
            wrap.innerHTML = '<strong style="font-size:13px;">🎚️ Master volume:</strong>' +
                '<input type="range" id="masterTrim" min="-12" max="12" step="0.5" value="0" style="width:220px;">' +
                '<span id="masterTrimLab" style="min-width:64px;">+0.0 dB</span>';
            var tw = card.querySelector(".table-wrap");
            if (tw) card.insertBefore(wrap, tw); else card.appendChild(wrap);
            document.getElementById("masterTrim").oninput = function () {
                var v = parseFloat(this.value) || 0;
                document.getElementById("masterTrimLab").textContent = (v > 0 ? "+" : "") + v.toFixed(1) + " dB";
                Object.keys(window.VOL_NODES || {}).forEach(function (sid) {
                    var base = (window._volumeGains || {})[sid] || 0;
                    window.VOL_NODES[sid].g.gain.value = Math.pow(10, (base + v) / 20);
                });
                var btn = document.getElementById("applyVolumesBtn");
                if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
            };
        }
        var ab = document.getElementById("applyVolumesBtn");
        if (ab) ab.onclick = function () { window.applyVolumesV2(); };
        var rb = document.getElementById("resetVolumesBtn");
        if (rb) rb.onclick = function () { window.resetVolumesV2(); };
    }
    window.resetVolumesV2 = function () {
        window._volumeGains = {};
        (window._volumeLines || []).forEach(function (ln) {
            window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0);
        });
        if (typeof buildVolumeTable === "function") buildVolumeTable(window._volumeLines || []);
        document.querySelectorAll("#volumeTable input[type=range]").forEach(function (rg) { rg.min = -12; rg.max = 12; });
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; document.getElementById("masterTrimLab").textContent = "+0.0 dB"; }
        notify("info", "Sliders reset to the auto-matched volumes.");
    };
    window.applyVolumesV2 = function () {
        if (!currentJobId) { notify("error", "Please upload your video first."); return; }
        var btn = document.getElementById("applyVolumesBtn");
        var m = window.masterTrimValue();
        var gains = {};
        Object.keys(window._volumeGains || {}).forEach(function (sid) {
            gains[sid] = clampG((window._volumeGains[sid] || 0) + m);
        });
        btn.disabled = true; btn.textContent = "⏳ Rebuilding...";
        var offs = {};
        Object.keys(segmentOffsets).forEach(function (k) { if (Math.abs(segmentOffsets[k]) > 0.001) offs[k] = segmentOffsets[k]; });
        fetch("/api/remix_audio", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ job_id: currentJobId, segments: segmentsData, offsets: offs, gains: gains, total_duration: totalDuration, duration_mode: document.getElementById("durationMode").value })
        }).then(settingsResponse).then(function (data) {
            if (!data || data.status !== "success") { notify("error", "Rebuild failed: " + ((data && (data.error || data.detail)) || "server error")); return; }
            Object.keys(gains).forEach(function (sid) { window._volumeGains[sid] = gains[sid]; });
            if (typeof buildVolumeTable === "function") buildVolumeTable(window._volumeLines || []);
            document.querySelectorAll("#volumeTable input[type=range]").forEach(function (rg) { rg.min = -12; rg.max = 12; });
            var mt = document.getElementById("masterTrim");
            if (mt) { mt.value = 0; document.getElementById("masterTrimLab").textContent = "+0.0 dB"; }
            notify("success", "Volumes applied — final MP3 rebuilt with your mix.");
            var au = document.querySelector("#audioResults audio");
            if (au) { au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        }).catch(function (e) { notify("error", e.message); }).finally(function () {
            btn.disabled = false; btn.textContent = "🔊 Apply changes & rebuild MP3";
        });
    };
    var _oldShow = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        window._volumeGains = {};
        (lines || []).forEach(function (ln) {
            window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0);
        });
        if (typeof _oldShow === "function") _oldShow(lines);
        document.querySelectorAll("#volumeTable input[type=range]").forEach(function (rg) { rg.min = -12; rg.max = 12; });
        ensureMaster();
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; document.getElementById("masterTrimLab").textContent = "+0.0 dB"; }
    };
    window.onVolSlider = function (sid, val) {
        window._volumeGains = window._volumeGains || {};
        window._volumeGains[sid] = val;
        var node = (window.VOL_NODES || {})[sid];
        if (node) node.g.gain.value = Math.pow(10, (val + window.masterTrimValue()) / 20);
        var lab = document.getElementById("vollab_" + sid);
        if (lab) lab.textContent = (val > 0 ? "+" : "") + val.toFixed(1) + " dB";
        var btn = document.getElementById("applyVolumesBtn");
        if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    };
    var _oldPlayDub = window.playDubLine;
    window.playDubLine = function (line) {
        var r = _oldPlayDub(line);
        var node = (window.VOL_NODES || {})[line.segment_id];
        if (node) node.g.gain.value = Math.pow(10, (((window._volumeGains || {})[line.segment_id] || 0) + window.masterTrimValue()) / 20);
        return r;
    };
})();


// ===== V3: custom voices, usage button, volume-table fixes =====
(function () {
    // Hide "Load Voice Options" (voices auto-load with the table now)
    document.querySelectorAll("button").forEach(function (b) {
        if (/Load Voice Options/i.test(b.textContent)) b.style.display = "none";
    });
    // Usage button removed from the user bar -- clicking the user's own
    // name (#userName, now an <a href="/account"> in index.html) opens the
    // Account page instead. See the "Help & Usage open in NEW tabs" click
    // delegation further down, which already opens href="/account" links
    // in a new tab and keeps working unchanged for this link too.
    // Custom voice upload box in Step 4
    var sv = document.getElementById("speakerVoicesSection");
    if (sv && !document.getElementById("customVoiceBox")) {
        var box = document.createElement("div");
        box.id = "customVoiceBox";
        box.className = "note";
        box.style.marginTop = "12px";
        box.innerHTML = '<span id="customVoiceNote"><strong>📤 Use your own voice clip:</strong> pick a speaker and upload an MP3/WAV clip (max 20 s) where that person speaks most of the time. The clip is not analyzed — the dominant voice in it is copied, so music or other voices in it will reduce quality.</span><br>' +
            '<select id="cvSpeaker" style="width:auto;min-width:140px;margin:8px 6px 0 0;"></select>' +
            '<input type="file" id="cvFile" accept=".mp3,.wav,audio/mpeg,audio/wav" style="display:none;"><label for="cvFile" id="cvFileLabel" class="file-upload-area" style="margin-top:8px;margin-right:14px;cursor:pointer;">Choose File</label>' +
            '<button class="purple" id="cvUpload" style="margin-top:8px;">Upload as this speaker\'s voice<span class="badge" id="badgeCvUpload"></span></button>' +
            '<span id="cvStatus" style="margin-left:10px;font-size:12px;color:#6b7280;"></span>';
        sv.appendChild(box);
        document.getElementById("cvUpload").onclick = window.uploadCustomVoice;
        if (typeof updateBadges === "function") updateBadges();
    }
    window.uploadCustomVoice = function () {
        var f = document.getElementById("cvFile").files[0];
        var sp = document.getElementById("cvSpeaker").value;
        var st = document.getElementById("cvStatus");
        if (!f) { notify("error", "Choose an MP3 or WAV clip first."); return; }
        if (!/\.(mp3|wav)$/i.test(f.name)) { notify("error", "Only MP3 or WAV files are allowed."); return; }
        var probe = new Audio(URL.createObjectURL(f));
        probe.onloadedmetadata = function () {
            if (probe.duration > 20.5) { notify("error", "Clip is " + Math.round(probe.duration) + "s — the limit is 20 seconds."); return; }
            var form = new FormData();
            form.append("file", f); form.append("source_language", currentSourceLanguage); form.append("speaker", sp); form.append("job_id", currentJobId || "");
            st.textContent = "Uploading & creating voice...";
            fetch("/api/upload_custom_voice", { method: "POST", body: form })
                .then(settingsResponse)
                .then(function (d) {
                    st.textContent = "";
                    if (typeof d.voice_id !== "string" || !d.voice_id) throw new Error(settingsErrorMessage());
                    clonedBySpeaker[sp] = d.voice_id;
                    speakerChoices[sp] = "clone";
                    applyChoice(sp);
                    renderSpeakerVoices();
                    notify("success", "Custom voice created and assigned to " + sp + ".");
                }).catch(function (e) { st.textContent = ""; notify("error", e.message); });
        };
        probe.onerror = function () { notify("error", "Could not read that audio file."); };
    };
    function refreshCvSpeakers() {
        var sel = document.getElementById("cvSpeaker");
        if (!sel) return;
        var names = [];
        segmentsData.forEach(function (s) { if (names.indexOf(s.speaker) < 0) names.push(s.speaker); });
        sel.innerHTML = "";
        names.forEach(function (n) { var o = document.createElement("option"); o.value = n; o.textContent = n; sel.appendChild(o); });
    }
    if (typeof renderSpeakerVoices === "function") {
        var _rsv = renderSpeakerVoices;
        renderSpeakerVoices = function () { var r = _rsv.apply(this, arguments); refreshCvSpeakers(); return r; };
    }
})();

// ===== V3 volume table: icons, reset-to-match, master behaviour & position =====
(function () {
    function clampG(v) { return Math.max(-12, Math.min(12, v)); }
    window._masterPrev = 0;
    var volOrigAudio2 = null, volOrigBtn = null;

    function stopAllVol(btnExcept) {
        Object.keys(window.VOL_NODES || {}).forEach(function (k) {
            var n = window.VOL_NODES[k];
            try { n.a.pause(); } catch (e) {}
            if (n.btn && n.btn !== btnExcept) n.btn.textContent = "▶";
        });
        if (volOrigAudio2) { try { volOrigAudio2.pause(); } catch (e) {} }
        if (volOrigBtn && volOrigBtn !== btnExcept) volOrigBtn.textContent = "▶";
    }

    window.playOrigLine = function (line, btn) {
        if (volOrigAudio2 && volOrigBtn === btn) {
            volOrigAudio2.pause(); volOrigAudio2 = null; volOrigBtn = null; btn.textContent = "▶"; return;
        }
        stopAllVol(btn);
        if (volOrigBtn) volOrigBtn.textContent = "▶";
        var a = new Audio("/api/source/" + currentJobId + "?t=" + Date.now());
        volOrigAudio2 = a; volOrigBtn = btn; btn.textContent = "⏸";
        a.addEventListener("loadedmetadata", function () { a.currentTime = Math.max(0, line.start); a.play().catch(function () { btn.textContent = "▶"; }); }, { once: true });
        a.addEventListener("timeupdate", function () {
            if (a.currentTime >= line.end) { a.pause(); btn.textContent = "▶"; volOrigAudio2 = null; volOrigBtn = null; }
        });
    };

    window.playDubLine = function (line, btn) {
        var node = (window.VOL_NODES || {})[line.segment_id];
        if (node && node.btn === btn && !node.a.paused) { node.a.pause(); btn.textContent = "▶"; return; }
        stopAllVol(btn);
        if (!node) {
            var a = new Audio("/api/segment_audio/" + currentJobId + "/" + line.segment_id + "?t=" + Date.now());
            var ctx = (window._volCtx || (window._volCtx = new (window.AudioContext || window.webkitAudioContext)()));
            var src = ctx.createMediaElementSource(a);
            var g = ctx.createGain();
            src.connect(g); g.connect(ctx.destination);
            node = { a: a, g: g, btn: btn };
            window.VOL_NODES[line.segment_id] = node;
        }
        node.btn = btn;
        node.g.gain.value = Math.pow(10, ((window._volumeGains || {})[line.segment_id] || 0) / 20);
        try { window._volCtx.resume(); } catch (e) {}
        node.a.play();
        btn.textContent = "⏸";
        node.a.onended = function () { btn.textContent = "▶"; };
    };

    window.buildVolumeTable = function (lines) {
        var tbody = document.querySelector("#volumeTable tbody");
        if (!tbody) return;
        tbody.innerHTML = "";
        (lines || []).forEach(function (ln, i) {
            var seg = segmentsData.find(function (s) { return s.segment_id === ln.segment_id; }) || {};
            var tr = document.createElement("tr");
            function td(html) { var c = document.createElement("td"); c.innerHTML = html; tr.appendChild(c); return c; }
            td(String(i + 1));
            td(ln.speaker || seg.speaker || "");
            var full = (seg.arabic_text || seg.text || "");
            td('<span title="' + full.replace(/"/g, "'") + '">' + full.replace(/&/g, "&amp;").replace(/</g, "&lt;") + '</span>');
            var c1 = document.createElement("td");
            var b1 = document.createElement("button"); b1.className = "action-btn green"; b1.textContent = "▶"; b1.title = "Play original line";
            b1.onclick = function () { window.playOrigLine(ln, b1); }; c1.appendChild(b1); tr.appendChild(c1);
            var c2 = document.createElement("td");
            var b2 = document.createElement("button"); b2.className = "action-btn green"; b2.textContent = "▶"; b2.title = "Play dubbed line (with slider trim)";
            b2.onclick = function () { window.playDubLine(ln, b2); }; c2.appendChild(b2); tr.appendChild(c2);
            td((ln.auto_gain_db > 0 ? "+" : "") + ln.auto_gain_db + " dB");
            var c3 = document.createElement("td");
            var cur = (window._volumeGains || {})[ln.segment_id] || 0;
            var rg = document.createElement("input"); rg.type = "range"; rg.min = -12; rg.max = 12; rg.step = 0.5; rg.value = cur;
            rg.oninput = function () { window.onVolSlider(ln.segment_id, parseFloat(rg.value)); };
            c3.appendChild(rg); tr.appendChild(c3);
            td('<span id="vollab_' + ln.segment_id + '">' + (cur > 0 ? "+" : "") + cur.toFixed(1) + ' dB</span>');
            tbody.appendChild(tr);
        });
    };

    window.onVolSlider = function (sid, val) {
        window._volumeGains = window._volumeGains || {};
        window._volumeGains[sid] = val;
        var node = (window.VOL_NODES || {})[sid];
        if (node) node.g.gain.value = Math.pow(10, val / 20);
        var lab = document.getElementById("vollab_" + sid);
        if (lab) lab.textContent = (val > 0 ? "+" : "") + val.toFixed(1) + " dB";
        var btn = document.getElementById("applyVolumesBtn");
        if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    };

    function placeMaster() {
        var card = document.getElementById("volumeSection");
        if (!card) return;
        var wrap = document.getElementById("masterTrimWrap");
        if (!wrap) {
            wrap = document.createElement("div");
            wrap.id = "masterTrimWrap";
            wrap.style.cssText = "display:flex;align-items:center;gap:10px;justify-content:flex-end;margin:10px 0 2px;";
            wrap.innerHTML = '<strong style="font-size:13px;">🎚️ Master:</strong>' +
                '<input type="range" id="masterTrim" min="-12" max="12" step="0.5" value="0" style="width:200px;">' +
                '<span id="masterTrimLab" style="min-width:60px;">+0.0 dB</span>';
            var tw = card.querySelector(".table-wrap");
            if (tw) card.insertBefore(wrap, tw); else card.appendChild(wrap);
        }
        wrap.style.justifyContent = "flex-end";
        document.getElementById("masterTrim").oninput = function () {
            var m = parseFloat(this.value) || 0;
            var delta = m - (window._masterPrev || 0);
            window._masterPrev = m;
            document.getElementById("masterTrimLab").textContent = (m > 0 ? "+" : "") + m.toFixed(1) + " dB";
            if (Math.abs(delta) < 0.001) return;
            (window._volumeLines || []).forEach(function (ln) {
                var g = clampG(((window._volumeGains || {})[ln.segment_id] || 0) + delta);
                window._volumeGains[ln.segment_id] = g;
                var node = (window.VOL_NODES || {})[ln.segment_id];
                if (node) node.g.gain.value = Math.pow(10, g / 20);
            });
            window.buildVolumeTable(window._volumeLines || []);
            var btn = document.getElementById("applyVolumesBtn");
            if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
        };
    }

    var _oldShow3 = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        window._volumeGains = {};
        (lines || []).forEach(function (ln) { window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0); });
        window._masterPrev = 0;
        if (typeof _oldShow3 === "function") _oldShow3(lines);
        placeMaster();
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; var lb = document.getElementById("masterTrimLab"); if (lb) lb.textContent = "+0.0 dB"; }
    };

    window.resetVolumesV2 = function () {
        window._volumeGains = {};
        (window._volumeLines || []).forEach(function (ln) { window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0); });
        window._masterPrev = 0;
        window.buildVolumeTable(window._volumeLines || []);
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; var lb = document.getElementById("masterTrimLab"); if (lb) lb.textContent = "+0.0 dB"; }
        Object.keys(window.VOL_NODES || {}).forEach(function (sid) {
            var n = window.VOL_NODES[sid];
            if (n) n.g.gain.value = Math.pow(10, ((window._volumeGains[sid] || 0)) / 20);
        });
        notify("info", "Sliders restored to the measured original-matched volumes.");
    };

    window.applyVolumesV2 = function () {
        if (!currentJobId) { notify("error", "Please upload your video first."); return; }
        var btn = document.getElementById("applyVolumesBtn");
        var gains = {};
        Object.keys(window._volumeGains || {}).forEach(function (sid) { gains[sid] = clampG(window._volumeGains[sid] || 0); });
        btn.disabled = true; btn.textContent = "⏳ Rebuilding...";
        var offs = {};
        Object.keys(segmentOffsets).forEach(function (k) { if (Math.abs(segmentOffsets[k]) > 0.001) offs[k] = segmentOffsets[k]; });
        fetch("/api/remix_audio", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ job_id: currentJobId, segments: segmentsData, offsets: offs, gains: gains, total_duration: totalDuration, duration_mode: document.getElementById("durationMode").value })
        }).then(settingsResponse).then(function (data) {
            if (!data || data.status !== "success") { notify("error", "Rebuild failed: " + ((data && (data.error || data.detail)) || "server error")); return; }
            var cuts = (data.duration_cuts || 0);
            notify("success", "Final MP3 rebuilt" + (cuts > 0 ? " — " + cuts + " line(s) still trimmed." : " — no lines were trimmed."));
            // Refresh the Step 5.5 table's needs-attention marks from this rebuild's
            // real result -- a line's mark clears itself the instant it's no longer
            // in trimmed_segment_ids (e.g. the user allowed dead space / overlap, or
            // loosened Time Stretch, and this rebuild fixed it).
            if (Array.isArray(data.trimmed_segment_ids)) {
                var _trimmedNow3 = {};
                data.trimmed_segment_ids.forEach(function (sid) { _trimmedNow3[sid] = true; });
                (window._volumeLines || []).forEach(function (ln) { ln.trimmed = !!_trimmedNow3[ln.segment_id]; });
                if (typeof window.buildVolumeTable === "function") window.buildVolumeTable(window._volumeLines || []);
            }
            var au = document.querySelector("#audioResults audio");
            if (au) { au.pause(); au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
            btn.textContent = "🔊 Apply changes & rebuild MP3";
        }).catch(function (e) { notify("error", e.message); })
          .finally(function () { btn.disabled = false; });
    };

    // After re-speaking a line, drop its cached audio so the table plays the new take
    if (typeof regenerateLine === "function") {
        var _rg = regenerateLine;
        regenerateLine = function (i, btn) {
            var seg = segmentsData[i];
            var p = _rg.apply(this, arguments);
            if (seg && window.VOL_NODES && window.VOL_NODES[seg.segment_id]) {
                try { window.VOL_NODES[seg.segment_id].a.pause(); } catch (e) {}
                delete window.VOL_NODES[seg.segment_id];
            }
            return p;
        };
    }
})();

// ===== FIX: custom voice button (late binding) + robust upload + voice GC =====
(function () {
    function bind() {
        var b = document.getElementById("cvUpload");
        if (b) b.onclick = function () { if (typeof window.uploadCustomVoice === "function") window.uploadCustomVoice(); };
    }
    bind();
    new MutationObserver(bind).observe(document.body, { childList: true, subtree: true });
})();

window.uploadCustomVoice = function () {
    var fEl = document.getElementById("cvFile");
    var spEl = document.getElementById("cvSpeaker");
    var st = document.getElementById("cvStatus");
    if (!fEl || !spEl) { notify("error", "Custom voice box not ready — refresh the page."); return; }
    var f = fEl.files[0];
    var sp = spEl.value || "Speaker 1";
    if (!f) { notify("error", "Choose an MP3 or WAV clip first."); return; }
    if (!/\.(mp3|wav)$/i.test(f.name)) { notify("error", "Only MP3 or WAV files are allowed."); return; }
    var probe = new Audio(URL.createObjectURL(f));
    probe.onloadedmetadata = function () {
        if (probe.duration > 20.5) { notify("error", "Clip is " + Math.round(probe.duration) + "s — the limit is 20 seconds."); return; }
        var form = new FormData();
        form.append("file", f); form.append("source_language", currentSourceLanguage); form.append("speaker", sp); form.append("job_id", currentJobId || "");
        if (st) st.textContent = "Uploading & creating voice...";
        function tryUrl(url, fallback) {
            fetch(url, { method: "POST", body: form.clone ? form : form })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (out) {
                    if (!out.ok || !out.d || out.d.ok === false || out.d.error || !out.d.voice_id) {
                        if (fallback) { tryUrl(fallback, null); return; }
                        if (st) st.textContent = "";
                        notify("error", settingsErrorMessage(out.d && (out.d.error || out.d.detail)));
                        return;
                    }
                    if (st) st.textContent = "";
                    clonedBySpeaker[sp] = out.d.voice_id;
                    speakerChoices[sp] = "clone";
                    applyChoice(sp);
                    renderSpeakerVoices();
                    notify("success", "Custom voice created and assigned to " + sp + ".");
                })
                .catch(function (e) {
                    if (fallback) { tryUrl(fallback, null); return; }
                    if (st) st.textContent = "";
                    notify("error", "Upload failed: " + e.message);
                });
        }
        tryUrl("/api/upload_custom_voice", "/api/upload_custom_voice2");
    };
    probe.onerror = function () { notify("error", "Could not read that audio file."); };
};

window.cleanOldClones = function () {
    LisanDialog.confirm("Delete all your old cloned voices, except the ones this project is using right now?", { okText: "Delete", danger: true }).then(function (ok) {
        if (!ok) return;
        var keep = Object.values(clonedBySpeaker || {}).concat(window.clonedVoiceIds || []);
        fetch("/api/cleanup_voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keep: keep, job_id: currentJobId }) })
            .then(settingsResponse)
            .then(function (d) { if ((d.errors || []).length || !Number.isInteger(d.deleted)) throw new Error(settingsErrorMessage("Some voices could not be removed. Please try again later.")); notify("success", "🧹 Removed " + (d.deleted || 0) + " old cloned voice(s)." + ((d.errors || []).length ? " (" + d.errors.length + " errors)" : "")); })
            .catch(function (e) { notify("error", e.message); });
    });
};


// Auto garbage-collect after every cloning run (keep only current clones)
(function () {
    if (typeof confirmCloning !== "function") return;
    var orig = confirmCloning;
    confirmCloning = function () {
        var p = orig.apply(this, arguments);
        Promise.resolve(p).then(function () {
            var keep = Object.values(clonedBySpeaker || {}).concat(window.clonedVoiceIds || []);
            if (keep.length) fetch("/api/cleanup_voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keep: keep, job_id: currentJobId }) }).catch(function () {});
        });
        return p;
    };
})();

// ===== I18N v2: safe key-tagging, RTL, translated notifications, control repairs =====
(function () {
    var P = [
        ["Step 1: Upload Audio or Video", "الخطوة 1: رفع الصوت أو الفيديو"],
        ["Step 2: Edit Segments", "الخطوة 2: تحرير المقاطع"],
        ["Step 3: Voice Cloning Setup", "الخطوة 3: إعداد استنساخ الصوت"],
        ["Step 3.5: Choose Which Speakers to Clone", "الخطوة 3.5: اختيار المتحدثين للاستنساخ"],
        ["Step 4: Speaker Voices", "الخطوة 4: أصوات المتحدثين"],
        ["Step 5: Generate Arabic Audio", "الخطوة 5: توليد الصوت العربي"],
        ["Step 5.5: Volume Match & Per-Line Mix", "الخطوة 5.5: مطابقة مستوى الصوت ومزج كل سطر"],
        ["Step 6: Final Result", "الخطوة 6: النتيجة النهائية"],
        ["Start", "ابدأ"],
        ["Auto Translate to Arabic", "ترجمة تلقائية إلى العربية"],
        ["The price on Translate, Tashkeel and Detect Emotions is not charged now. It is added to the price of Generate Arabic Audio.", "السعر على أزرار الترجمة والتشكيل واكتشاف المشاعر لا يُخصم الآن، بل يُضاف إلى سعر توليد الصوت العربي."],
        // The 17 pairs below were previously written WITHOUT the emoji that
        // actually prefixes each button/link in the live DOM. Matching for
        // buttons/links/labels/headers requires the text to *start with* the
        // English key (see tagAll()'s `indexOf(...) === 0` check below), so
        // any mismatched emoji silently broke translation for all of these --
        // they just never got tagged at all. Keeping the emoji on both sides
        // of each pair also keeps the button looking the same after the
        // switch, the same way the pre-existing "➕ Buy" pair already did.
        ["🔤 Add Tashkeel Only", "🔤 إضافة التشكيل فقط"],
        ["Detect Emotions from Voice", "كشف المشاعر من الصوت"],
        ["✨ Auto-Fix Timing", "✨ إصلاح التوقيت تلقائيًا"],
        ["📥 Import SRT/SBV", "📥 استيراد SRT/SBV"],
        ["↩ Undo subtitle", "↩ تراجع عن الترجمة"],
        ["💾 Save Project", "💾 حفظ المشروع"],
        ["📂 Load Project", "📂 تحميل المشروع"],
        ["Prepare Voice Cloning", "تحضير استنساخ الصوت"],
        ["Clone Selected Voices", "استنساخ الأصوات المحددة"],
        ["🎲 Auto-Assign All", "🎲 تعيين تلقائي للكل"],
        ["Generate Arabic Audio", "توليد الصوت العربي"],
        ["🎬 Merge Audio into Video", "🎬 دمج الصوت في الفيديو"],
        ["✅ Confirm Changes & Rebuild MP3", "✅ تأكيد التغييرات وإعادة بناء MP3"],
        ["↩️ Reset Offsets", "↩️ إصفار الإزاحات"],
        ["🎚️ Fine-Tune Timeline", "🎚️ ضبط الخط الزمني"],
        ["🆕 Dub Another Video", "🆕 دبلجة فيديو آخر"],
        ["Log Out", "تسجيل الخروج"],
        ["⬇️ Download MP3", "⬇️ تنزيل MP3"],
        ["⬇️ Download Dubbed Video (MP4)", "⬇️ تنزيل الفيديو المدبلج (MP4)"],
        ["⬇️ Download Pure Vocals (MP3)", "⬇️ تنزيل الصوت فقط (MP3)"],
        ["🔊 Apply changes & rebuild MP3", "🔊 تطبيق التغييرات وإعادة بناء MP3"],
        ["↺ Reset All Sliders", "↺ إعادة تعيين كل المنزلقات"],
        ["Upload as this speaker's voice", "رفعه كصوت لهذا المتحدث"],
        ["🧹 Clean old cloned voices", "🧹 تنظيف الأصوات المستنسخة القديمة"],
        ["➕ Buy", "➕ شراء"],
        // Second pass: Step 1.5 header, a batch of buttons/labels that had no
        // entry at all yet, and the Contact Us modal's controls.
        ["Step 1.5: Speaker Setup", "الخطوة 1.5: إعداد المتحدثين"],
        ["Choose Media File", "اختيار ملف الوسائط"],
        ["📤 SRT", "📤 تصدير SRT"],
        ["📤 SBV", "📤 تصدير SBV"],
        ["🔄 Load Voice Options", "🔄 تحميل خيارات الأصوات"],
        ["🌐 Browse Voice Library", "🌐 استعراض مكتبة الأصوات"],
        ["Number of speakers", "عدد المتحدثين"],
        ["Speaker names (comma separated, optional)", "أسماء المتحدثين (مفصولة بفواصل، اختياري)"],
        ["Final Duration Mode", "نمط المدة النهائية"],
        ["Choose File", "اختيار ملف"],
        ["⬇ Download voice sample", "⬇ تنزيل نموذج الصوت"],
        ["(This is just the reference clip -- your cloned voice itself is already saved to your account. The clip is not kept after this session; download it now if you want a copy.)", "(هذا مجرد مقطع مرجعي -- صوتك المستنسخ نفسه محفوظ بالفعل في حسابك. لن يتم الاحتفاظ بهذا المقطع بعد انتهاء هذه الجلسة؛ نزّله الآن إذا كنت تريد الاحتفاظ بنسخة منه.)"],
        ["Contact Us", "اتصل بنا"],
        ["Name (optional)", "الاسم (اختياري)"],
        ["Email", "البريد الإلكتروني"],
        ["Message", "الرسالة"],
        ["Send Message", "إرسال الرسالة"],
        // Step 7: Lip-Sync (VEED Lip Sync 2.0 via fal.ai)
        ["Step 7: Lip-Sync", "الخطوة 7: مزامنة الشفاه"],
        ["🎭 Lip-Sync Video", "🎭 مزامنة الشفاه"]
    ];
    // Any note/paragraph whose text is broken up by inline tags (<strong>,
    // <br>, <a>) is handled here via a full innerHTML swap, not through the
    // R-array fragment-replace mechanism below -- el.firstChild for such an
    // element is only the small leading text node before the first inline
    // tag, so an R-array .replace() can only ever touch that leading
    // fragment and can never reach text that comes after an inline tag.
    // That structural limit existed before any of these entries were added;
    // it isn't something a later wording edit broke.
    var BANNERS = {
        tempFileWarning: {
            // Retention is now two-tier (subscribers: 30 days, pay-once/free:
            // 48 hours -- see account.html and privacy.html), so this can't
            // just say "30 days" for everyone anymore. Worded to be accurate
            // either way without needing to know the viewer's subscription
            // status at text-set time.
            en: '⚠️ <strong>Important:</strong> Your uploaded source file and any in-progress editing are temporary and can be lost if you close this page or your session ends. Once you generate a result, it\'s saved to your <a href="/account" style="color:#92400e;">Account</a> page — 30 days with an active <a href="/account#subscription" style="color:#92400e;">subscription</a>, or 48 hours otherwise — download it any time from there.',
            ar: '⚠️ <strong>مهم:</strong> ملفك المصدر المرفوع وأي تحرير جارٍ مؤقتان وقد يُفقدان عند إغلاق هذه الصفحة أو انتهاء الجلسة. بعد توليد النتيجة، تُحفظ في صفحة <a href="/account" style="color:#92400e;">حسابك</a> — 30 يومًا مع <a href="/account#subscription" style="color:#92400e;">اشتراك</a> فعّال، أو 48 ساعة بخلاف ذلك — نزّلها في أي وقت من هناك.'
        },
        actingHint: {
            en: '🎭 Not happy with how a line is acted? Press 🎭 on that line in Step 2: it is spoken again like the original actor, in the same voice. Only that line is charged.',
            ar: '🎭 لم يعجبك أداء سطر ما؟ اضغط 🎭 على ذلك السطر في الخطوة 2: يُنطق من جديد كما أدّاه الممثل الأصلي، بالصوت نفسه. لا يُحسب إلا ذلك السطر.'
        },
        resultSavedBanner: {
            en: '✅ This result is saved to your <a href="/account" style="color:#92400e;">Account</a> page — 30 days with an active <a href="/account#subscription" style="color:#92400e;">subscription</a>, or 48 hours otherwise. Your uploaded source file is still temporary — download or keep editing before you close this session.',
            ar: '✅ تم حفظ هذه النتيجة في صفحة <a href="/account" style="color:#92400e;">حسابك</a> — 30 يومًا مع <a href="/account#subscription" style="color:#92400e;">اشتراك</a> فعّال، أو 48 ساعة بخلاف ذلك. ملفك المصدر المرفوع لا يزال مؤقتًا — نزّله أو استمر في التحرير قبل إغلاق هذه الجلسة.'
        },
        noTrainNote: {
            en: '🔒 We never use your media to train AI models, and you can delete your files any time from your <a href="/account">Account</a> page.',
            ar: '🔒 لا نستخدم وسائطك لتدريب نماذج الذكاء الاصطناعي، ويمكنك حذف ملفاتك في أي وقت من صفحة <a href="/account">الحساب</a>.'
        },
        step1SupportsNote: {
            // Text updated for the lip-sync duration split (v1.7.0) -- this
            // BANNERS entry was left on the old pre-checkbox wording until
            // now, so Arabic mode was showing a stale "60 seconds max"
            // translation that no longer matched the real limits.
            en: 'Supports: MP3, WAV, MP4, AVI, MKV, MOV, WEBM.<br>Each dub covers <strong>4-30 seconds</strong> (<strong>4-15 seconds</strong> if lip-sync is selected below). Longer video, or a file over 50 MB (up to <strong>300 MB</strong>)? You\'ll be asked to choose the part to dub.',
            ar: 'يدعم: MP3, WAV, MP4, AVI, MKV, MOV, WEBM.<br>تغطي كل دبلجة <strong>4-30 ثانية</strong> (<strong>4-15 ثانية</strong> إذا تم اختيار مزامنة الشفاه أدناه). فيديو أطول، أو ملف أكبر من 50 ميجابايت (حتى <strong>300 ميجابايت</strong>)؟ سيُطلب منك اختيار الجزء المراد دبلجته.'
        },
        step1CreditsNote: {
            en: '💡 Credits are how you pay on Lisan AI: <strong>100 credits = $1.00</strong> (1 credit = $0.01).<br>Every button shows its price before you click it. Text steps (translation, vowel marks, style detection, voice matching) are added to the price of <strong>Generate Arabic Audio</strong>.',
            ar: '💡 الائتمانات هي وسيلة الدفع في Lisan AI: <strong>100 ائتمان = 1.00 دولار</strong> (الائتمان الواحد = 0.01 دولار).<br>كل زر يعرض سعره قبل أن تضغط عليه. خطوات النص (الترجمة وعلامات التشكيل وكشف الأسلوب ومطابقة الأصوات) تُضاف إلى سعر <strong>توليد الصوت العربي</strong>.'
        },
        attachMediaNote: {
            en: '📼 <strong>Project loaded.</strong> Upload the matching original audio/video file to enable preview, re-speak, emotion detection, auto-fix, and video merge.',
            ar: '📼 <strong>تم تحميل المشروع.</strong> ارفع ملف الصوت أو الفيديو الأصلي المطابق لتفعيل المعاينة، وإعادة النطق، وكشف المشاعر، والإصلاح التلقائي، ودمج الفيديو.'
        },
        volumeMatchNote: {
            en: 'Each slider shows the loudness (in dB) of that Arabic line. It starts at the level measured from the original speaker\'s voice (see <strong>Original level</strong>), not at zero. Play ▶ a dubbed line, move the slider to make it louder or quieter (live preview), then apply to rebuild the final MP3. Generating again resets the sliders to the original levels.',
            ar: 'يعرض كل منزلق مستوى صوت السطر العربي بالديسيبل. يبدأ من المستوى المقاس في صوت المتحدث الأصلي (انظر عمود <strong>Original level</strong>) وليس من الصفر. شغّل ▶ السطر المدبلج، وحرّك المنزلق لرفع الصوت أو خفضه (مع معاينة مباشرة)، ثم طبّق لإعادة بناء ملف MP3 النهائي. تكرار توليد الصوت يعيد المنزلقات إلى المستويات الأصلية.'
        },
        customVoiceNote: {
            // This note lives inside the same box as a <select>, <input> and
            // <button> that JS populates/binds separately (speaker dropdown,
            // file picker, upload button). Translating the whole box via
            // innerHTML would wipe the select's options and detach the
            // button's click handler on every language toggle, so only this
            // wrapped span is swapped -- the interactive controls next to it
            // are never touched.
            en: '<strong>📤 Use your own voice clip:</strong> pick a speaker and upload an MP3/WAV clip (max 20 s) where that person speaks most of the time. The clip is not analyzed — the dominant voice in it is copied, so music or other voices in it will reduce quality.',
            ar: '<strong>📤 استخدم مقطع صوتك الخاص:</strong> اختر متحدثًا وارفع مقطع MP3/WAV (بحد أقصى 20 ثانية) يتحدث فيه ذلك الشخص معظم الوقت. المقطع لا يُحلَّل — يُنسخ الصوت الغالب فيه، لذا فإن وجود موسيقى أو أصوات أخرى فيه سيقلل الجودة.'
        },
        lipsyncAlphaChoiceNote: {
            en: '⚠️ <strong>Alpha version:</strong> lip-sync is still experimental and may show unexpected results — the picture may change, or the mouth movements may not match the Arabic well. You use it at your own responsibility.',
            ar: '⚠️ <strong>نسخة ألفا:</strong> مزامنة الشفاه ما زالت تجريبية وقد تظهر نتائج غير متوقعة — فقد تتغير الصورة أو لا تتطابق حركة الشفاه مع العربية جيدًا. تستخدمها على مسؤوليتك الخاصة.'
        },
        lipsyncAlphaNote: {
            en: '⚠️ <strong>Alpha version:</strong> lip-sync is still experimental and may show unexpected results — the picture may change, or the mouth movements may not match the Arabic well. You use it at your own responsibility.',
            ar: '⚠️ <strong>نسخة ألفا:</strong> مزامنة الشفاه ما زالت تجريبية وقد تظهر نتائج غير متوقعة — فقد تتغير الصورة أو لا تتطابق حركة الشفاه مع العربية جيدًا. تستخدمها على مسؤوليتك الخاصة.'
        },
        lipsyncNote: {
            // Contains an inline <strong id="lipsyncRateNote"> that
            // updateBadges() overwrites with the real per-second rate --
            // going through BANNERS (full innerHTML swap) rather than the
            // R-array (which only ever touches a leading text node) so the
            // embedded tag survives the swap; both language variants keep
            // the exact same id inside so getElementById keeps finding it.
            en: 'Matches the mouth movements in your video to the new Arabic audio, using advanced AI. This re-processes your final dubbed video and costs <strong id="lipsyncRateNote">10</strong> credits per second of video.',
            ar: 'تُطابق حركة الشفاه في فيديوك مع الصوت العربي الجديد، باستخدام ذكاء اصطناعي متقدم. تُعيد هذه الخطوة معالجة فيديوك المدبلج النهائي بالكامل وتكلّف <strong id="lipsyncRateNote">10</strong> رصيد لكل ثانية من الفيديو.'
        }
    };
    // Plain textContent swaps for elements tagAll() never reaches: table
    // <th> headers (th is deliberately excluded from tagAll's selector --
    // see the note above it) and <option> labels (<select> children aren't
    // scanned either). Keyed by id, applied the same way BANNERS is below.
    var TABLE_TXT = {
        thNum: { en: "#", ar: "#" },
        thStart: { en: "Start", ar: "البداية" },
        thEnd: { en: "End", ar: "النهاية" },
        thSpeaker: { en: "Speaker", ar: "المتحدث" },
        thGender: { en: "Gender", ar: "الجنس" },
        thStyle: { en: "Style / Emotion", ar: "الأسلوب / المشاعر" },
        thEnglish: { en: "English", ar: "الإنجليزية" },
        thArabic: { en: "Arabic", ar: "العربية" },
        thActions: { en: "Actions", ar: "الإجراءات" },
        thCloneQ: { en: "Clone?", ar: "استنساخ؟" },
        thCloneSpeaker: { en: "Speaker", ar: "المتحدث" },
        thSpeechFound: { en: "Speech Found", ar: "الكلام المتوفر" },
        thQualityGuidance: { en: "Quality Guidance", ar: "إرشادات الجودة" },
        thVoiceTableSpeaker: { en: "Speaker", ar: "المتحدث" },
        thVoiceTableVoice: { en: "Voice", ar: "الصوت" },
        optExactDuration: { en: "Exact input duration", ar: "مدة الإدخال بالضبط" },
        optExtendDuration: { en: "Extend duration", ar: "تمديد المدة" },
        creditsWord: { en: "credits", ar: "رصيد" },
        // "➕ Buy" credits modal (excluded from tagAll() via #buyModal, so it
        // needs its own id-keyed entries here instead).
        buyModalTitle: { en: "Buy Credits", ar: "شراء الرصيد" },
        buyModalSubtitle: {
            en: "100 credits = $1.00 · Credits never expire · Secure payment by Stripe · Credits come back automatically if a job fails",
            ar: "100 رصيد = 1.00 دولار · الرصيد لا تنتهي صلاحيته · دفع آمن عبر Stripe · يُعاد الرصيد تلقائيًا إذا فشلت المهمة"
        },
        buyCancelBtn: { en: "Cancel", ar: "إلغاء" }
    };
    // R-array keys below are now the FULL exact text of each plain (no
    // inline-tag) note, not a short prefix. Earlier, several keys were only
    // the first few words of a longer sentence (e.g. "Pick a voice for each
    // speaker" as the key for a full multi-clause note) -- .replace() only
    // swaps that matched fragment, so the rest of the original English
    // sentence was left in place right after the Arabic text, showing both
    // languages at once. Matching the full sentence makes the swap total.
    var R = [
        ["Tell us how many speakers are in the file, and optionally their names. This fills the Speaker dropdown in Step 2.", "أخبرنا بعدد المتحدثين في الملف، وأسمائهم اختياريًا. هذا يملأ قائمة المتحدثين في الخطوة 2."],
        ['If you give fewer names than the number of speakers, the rest are labeled "Speaker 3", "Speaker 4", etc.', "إذا أعطيت أسماءً أقل من عدد المتحدثين، يُسمّى الباقون “متحدث 3”، “متحدث 4”، وهكذا."],
        ["Cloning copies each speaker's own voice from the video. Optional — you can also pick studio library voices in Step 4.", "ينسخ الاستنساخ صوت كل متحدث من الفيديو. اختياري — يمكنك اختيار أصوات المكتبة في الخطوة 4."],
        ["Review the available audio for each speaker. Uncheck any speaker you want to skip.", "راجع الصوت المتوفر لكل متحدث. أزل التحديد عن أي متحدث تريد تخطي استنساخه."],
        ["Pick a voice for each speaker. Cloned voices come from your video; numbered voices are high-quality studio library voices. Two speakers never share the same numbered voice.", "اختر صوتًا لكل متحدث. الأصوات المستنسخة من الفيديو؛ والأصوات المرقمة من مكتبة الاستوديو. لا يشترك متحدثان في نفس الصوت المرقّم."],
        ["Listen to ready-made Arabic voices below. To use one, select it from the dropdown in the table.", "استمع إلى أصوات عربية جاهزة أدناه. لاستخدام أحدها، اخترْه من القائمة المنسدلة في الجدول."],
        ["👉 Select a voice for each speaker from the dropdown below.", "👉 اختر صوتًا لكل متحدث من القائمة المنسدلة أدناه."],
        ["💡 Voice generation supports emotions and cloned voices. Costs are shown in credits (100 credits = $1).", "💡 يدعم توليد الصوت المشاعر والأصوات المستنسخة. تُعرض التكلفة بالائتمانات (100 ائتمان = 1 دولار)."],
        ["Play to listen, move the red marker to choose a moment, and drag a line to adjust its timing; apply your changes when finished.", "شغّل للاستماع، وحرّك المؤشر الأحمر لاختيار اللحظة، واسحب السطر لضبط توقيته؛ ثم طبّق التغييرات عند الانتهاء."],
        ["Combines the dubbed Arabic audio with the original background music and video.", "يدمج الصوت العربي المدبلج مع موسيقى الخلفية الأصلية والفيديو."],
        ["Questions, feedback, or need help? Send us a message and we'll get back to you by email.", "أسئلة أو ملاحظات أو تحتاج مساعدة؟ أرسل لنا رسالة وسنرد عليك بالبريد الإلكتروني."],
        ["Removes low rumble and adds clarity to the voice. Instant, with no AI processing.", "يزيل الضجيج المنخفض ويضيف وضوحًا للصوت. فوري ودون معالجة بالذكاء الاصطناعي."],
        ["✨ Enhance Background Audio", "✨ تحسين جودة الصوت الخلفي"],
        ["Show Arabic audio length overlay", "إظهار طبقة مدة الصوت العربي"],
        // "Upload Media" is a <span>, which tagAll() always matches against R
        // (only H3/BUTTON/A/LABEL use P) -- it was mistakenly added to P in
        // an earlier pass, so it was never actually being looked up and never
        // translated. Belongs here instead.
        ["Upload Media", "ارفع الوسائط"],
        // Third pass: the one-line subtitles injected under each step
        // heading (the SUBS object further down), and the Step 6 timeline
        // legend (three short labels next to color swatches -- each is the
        // *entire* text of its <span>, so a plain R-array match is safe here
        // even though the swatch markup comes before the label in the DOM).
        ["Fix timings, edit text, translate, and protect lines with 🔒.", "أصلح التوقيت، حرّر النص، ترجم، واحمِ الأسطر بـ 🔒."],
        ["Optional: clone each speaker's own voice from the video.", "اختياري: استنسخ صوت كل متحدث من الفيديو."],
        ["See how much clean speech each speaker has before cloning.", "اطّلع على مقدار الكلام الواضح المتوفر لكل متحدث قبل الاستنساخ."],
        ["Assign a cloned or studio voice to every speaker.", "عيّن صوتًا مستنسخًا أو من الاستوديو لكل متحدث."],
        ["Generate the final Arabic audio with emotions and exact timing.", "ولّد الصوت العربي النهائي بالمشاعر والتوقيت الدقيق."],
        ["kept", "محتفظ به"],
        ["faded / trimmed", "تلاشٍ / تقليم"],
        ["overlap allowed", "يُسمح بالتداخل"],
        ["Arabic audio length", "مدة الصوت العربي"],
        ["Arabic audio runs past its slot", "الصوت العربي يتجاوز مدته"],
        ["blue after the green = silence (Arabic ends early)", "الأزرق بعد الأخضر = صمت (الصوت العربي ينتهي مبكرًا)"],
        ["moved over 1 s from the original", "أُزيح أكثر من ثانية عن الأصل"],
        ["Also generate a lip-synced video", "أنشئ أيضًا فيديو بمزامنة الشفاه"],
        ["I hereby certify that I have all necessary rights or consents to upload and translate this audio/video, which could result in the cloning of the associated voices.", "أقرّ بأنني أملك جميع الحقوق أو الموافقات اللازمة لرفع هذا الملف الصوتي أو المرئي وترجمته، وهو ما قد يؤدي إلى استنساخ الأصوات المرتبطة به."],
        ["Upload up to 5 clear photos of the speaker(s)' faces to help the AI keep their exact appearance. Not required.", "ارفع حتى 5 صور واضحة لوجوه المتحدثين لمساعدة الذكاء الاصطناعي على الحفاظ على مظهرهم الدقيق. غير مطلوب."]
    ];
    var N = [
        ["Transcription complete.", "اكتملت التفريغة."],
        ["Arabic audio generated and merged.", "تم توليد الصوت العربي ودمجه."],
        ["Video merged successfully!", "تم دمج الفيديو بنجاح!"],
        ["Voices cloned successfully!", "تم استنساخ الأصوات بنجاح!"],
        ["Project saved to JSON.", "تم حفظ المشروع."],
        ["Project loaded.", "تم تحميل المشروع."],
        ["SRT exported.", "تم تصدير SRT."],
        ["SBV exported.", "تم تصدير SBV."],
        ["Translation complete.", "اكتملت الترجمة."],
        ["Emotion detection complete.", "اكتمل كشف المشاعر."],
        ["Voices auto-assigned.", "تم تعيين الأصوات تلقائيًا."],
        ["Voice options loaded.", "تم تحميل خيارات الأصوات."],
        ["Volumes applied", "طُبقت مستويات الصوت"],
        ["Sliders reset", "أعيد تعيين المنزلقات"],
        ["Removed", "تمت إزالة"],
        ["Custom voice created and assigned to", "تم إنشاء صوت مخصص وتعيينه إلى"],
        ["Not enough credits", "الرصيد غير كافٍ"],
        ["Insufficient credits", "الرصيد غير كافٍ"],
        // Suffixes for the three balance-guard messages above -- each one
        // chains after the "Not enough credits" prefix match fires first,
        // so both halves end up translated in sequence.
        [" — transcription costs 3 credits.", " — تكلفة النسخ 3 أرصدة."],
        [" — generation costs 1 credit per ~60 characters.", " — تكلفة التوليد رصيد واحد لكل ~60 حرفًا."],
        [" — merging costs 1 credit.", " — تكلفة الدمج رصيد واحد."],
        [" — lip-sync is billed per second of video.", " — تُحتسب مزامنة الشفاه لكل ثانية من الفيديو."],
        ["Upload failed:", "فشل الرفع:"],
        ["Rebuild failed:", "فشل إعادة البناء:"],
        // The specific "X failed: " entries below must stay ABOVE the
        // generic "failed:" catch-all right after them -- this array is
        // matched top-to-bottom and each match mutates the string in place,
        // so if the generic entry fired first it would translate just
        // "failed:" and leave the rest of the message (the "X" part) in
        // English, out of order (e.g. "Tashkeel فشل:" instead of "فشل
        // التشكيل:"). Discovered when a simulation of the exact runtime
        // algorithm against real message text caught it before it shipped.
        ["Tashkeel failed: ", "فشل التشكيل: "],
        ["Preview failed: ", "فشلت المعاينة: "],
        ["Remix failed: ", "فشل إعادة المزج: "],
        ["Speed adjustment failed: ", "فشل ضبط السرعة: "],
        ["Transcribe failed: ", "فشل التفريغ: "],
        ["Regenerate failed: ", "فشلت إعادة التوليد: "],
        ["We couldn't update your credits: ", "تعذّر تحديث رصيدك: "],
        ["Lip-sync failed to start: ", "فشل بدء مزامنة الشفاه: "],
        ["Lip-sync failed: ", "فشلت مزامنة الشفاه: "],
        ["failed:", "فشل:"],
        ["Workspace cleared.", "تم مسح مساحة العمل."],
        ["Uploading and starting transcription...", "جارٍ الرفع وبدء التفريغة..."],
        // ===== Batch 4: remaining untranslated notify() messages =====
        // Built and verified by simulating this exact array + the runtime's
        // sequential indexOf/replace algorithm against real message text
        // (with sample values standing in for variables) before insertion,
        // specifically to catch ordering collisions like the one above.
        // Long-before-short pairs come first where one key is a substring
        // of another (otherwise the short one would partially consume the
        // long one's match before the long entry gets its turn).
        ["Could not load the voice library. Please try again in a moment.", "تعذّر تحميل مكتبة الأصوات. يُرجى المحاولة بعد قليل."],
        ["Could not load the voice library.", "تعذّر تحميل مكتبة الأصوات."],
        ["Voice library unavailable. Please try again in a moment.", "مكتبة الأصوات غير متاحة. يُرجى المحاولة بعد قليل."],
        ["Voice library unavailable.", "مكتبة الأصوات غير متاحة."],
        ["Translation is temporarily unavailable. Please try again later.", "الترجمة غير متاحة مؤقتًا. يُرجى المحاولة لاحقًا."],
        ["No unlocked Arabic text found. Locked lines are skipped.", "لم يُعثر على نص عربي غير مقفل. الأسطر المقفلة تُستثنى."],
        ["Transcribe or load a project first.", "فرّغ الملف صوتيًا أو حمّل مشروعًا أولاً."],
        ["Preview unavailable: source audio not found.", "المعاينة غير متاحة: الصوت المصدر غير موجود."],
        ["No cues found in subtitle file.", "لم يُعثر على أسطر في ملف الترجمة."],
        ["Nothing to export.", "لا يوجد شيء للتصدير."],
        ["Media attached successfully. All functions are now enabled.", "أُرفقت الوسائط بنجاح. جميع الوظائف مفعّلة الآن."],
        ["Choose an audio or video file first.", "اختر ملف صوت أو فيديو أولاً."],
        ["Choose an audio or video file.", "اختر ملف صوت أو فيديو."],
        ["Line locked: Auto-Fix, Translate and Tashkeel will skip it.", "السطر مقفل: سيتخطاه الإصلاح التلقائي والترجمة والتشكيل."],
        ["Line unlocked.", "السطر غير مقفل."],
        ["Remove speech", "إزالة الكلام"],
        ["Select a section where original speech is still audible.", "حدد مقطعًا لا يزال فيه الكلام الأصلي مسموعًا."],
        ["Manual line inserted. Enter its start and end times manually for precise placement.", "أُدرج سطر يدوي. أدخل وقت البداية والنهاية يدوياً لتحديد موضعه بدقة."],
        ["Could not load voices. Please try again in a moment.", "تعذّر تحميل الأصوات. يُرجى المحاولة بعد قليل."],
        ["Voice generation is temporarily unavailable. Please try again later.", "خدمة توليد الصوت غير متاحة مؤقتًا. يُرجى المحاولة لاحقًا."],
        ["No segments to fix.", "لا توجد مقاطع لإصلاحها."],
        ["No original transcription available.", "لا يوجد تفريغ أصلي متاح."],
        ["Original transcription has no words to match.", "التفريغ الأصلي لا يحتوي كلمات للمطابقة."],
        ["No segments found.", "لم يُعثر على مقاطع."],
        ["Review the guidance below. Speakers marked ❌ are unchecked automatically.", "راجع الإرشادات أدناه. المتحدثون المعلّمون بـ ❌ يُلغى تحديدهم تلقائيًا."],
        ["Review the guidance. Speakers marked ❌ are unchecked automatically.", "راجع الإرشادات. المتحدثون المعلّمون بـ ❌ يُلغى تحديدهم تلقائيًا."],
        ["Transcribe first.", "فرّغ الملف صوتيًا أولاً."],
        ["Select at least one speaker to clone.", "اختر متحدثًا واحدًا على الأقل للاستنساخ."],
        ["All lines are locked — nothing to translate.", "جميع الأسطر مقفلة — لا شيء للترجمة."],
        ["Starting emotion detection...", "جارٍ بدء كشف المشاعر..."],
        ["Fill at least one Arabic translation.", "املأ ترجمة عربية واحدة على الأقل."],
        ["Starting Arabic audio generation...", "جارٍ بدء توليد الصوت العربي..."],
        ["Please upload your video first.", "يرجى رفع الفيديو أولاً."],
        ["Merging dubbed audio with video and background music...", "جارٍ دمج الصوت المدبلج مع الفيديو وموسيقى الخلفية..."],
        ["Starting lip-sync — this re-processes the full video and can take a few minutes...", "جارٍ بدء مزامنة الشفاه — تُعاد معالجة الفيديو الكامل وقد يستغرق ذلك بضع دقائق..."],
        ["Lip-sync complete.", "اكتملت مزامنة الشفاه."],
        ["This line has no Arabic text yet.", "هذا السطر لا يحتوي نصًا عربيًا بعد."],
        ["Offsets reset.", "أُعيدت الإزاحات."],
        ["No offsets to apply — drag some blocks first.", "لا توجد إزاحات لتطبيقها — اسحب بعض الكتل أولاً."],
        ["Rebuilding final audio with your offsets...", "جارٍ إعادة بناء الصوت النهائي بإزاحاتك..."],
        ["Choose an MP3 or WAV clip first.", "اختر مقطع MP3 أو WAV أولاً."],
        ["Only MP3 or WAV files are allowed.", "يُسمح فقط بملفات MP3 أو WAV."],
        ["Could not read that audio file.", "تعذّر قراءة ملف الصوت هذا."],
        ["Custom voice box not ready — refresh the page.", "صندوق الصوت المخصص غير جاهز — أعد تحميل الصفحة."],
        ["Custom voice box not ready - refresh the page.", "صندوق الصوت المخصص غير جاهز - أعد تحميل الصفحة."],
        ["Something went wrong on our side. Please try again in a moment.", "حدث خطأ من جانبنا. يُرجى المحاولة مرة أخرى بعد قليل."],
        [" If it keeps happening, please contact support.", " إذا استمرت المشكلة، يُرجى التواصل مع الدعم."],
        [" If it keeps happening, contact support and mention reference ", " إذا استمرت المشكلة، تواصل مع الدعم واذكر الرقم المرجعي "],
        ["Custom voice created. The cloned voice stays in the dropdown.", "أُنشئ الصوت المخصص. يبقى الصوت المستنسخ في القائمة المنسدلة."],
        ["All lines unlocked.", "جميع الأسطر غير مقفلة."],
        ["All lines locked.", "جميع الأسطر مقفلة."],
        ["Restored your session. Reconnecting to your last job on the server...", "استُعيدت جلستك. جارٍ إعادة الاتصال بآخر مهمة على الخادم..."],
        ["Restored your previous session from this browser. Re-upload the original file to enable preview/clone/merge.", "استُعيدت جلستك السابقة من هذا المتصفح. أعد رفع الملف الأصلي لتفعيل المعاينة/الاستنساخ/الدمج."],
        ["Restored your previous session from this browser. Checking whether your original file is still on the server...", "استُعيدت جلستك السابقة من هذا المتصفح. جارٍ التحقق من وجود ملفك الأصلي على الخادم..."],
        ["Your last media is no longer on the server (it is kept for about 6 hours). Choose the original file again to continue; your text and settings are kept.", "وسائطك الأخيرة لم تعد موجودة على الخادم (تُحفظ لنحو 6 ساعات). اختر الملف الأصلي مرة أخرى للمتابعة؛ نصوصك وإعداداتك محفوظة."],
        ["Your session is back, including the original file.", "عادت جلستك، بما في ذلك الملف الأصلي."],
        ["Your last media is no longer on the server (it is kept for about 6 hours). Re-upload the original file to continue.", "وسائطك الأخيرة لم تعد موجودة على الخادم (تُحفظ لنحو 6 ساعات). أعد رفع الملف الأصلي للمتابعة."],
        ["📼 Loaded projects have no media on the server. Preview, re-speak, emotions, auto-fix and merge need a fresh upload. Editing, translate, tashkeel, SRT export and Generate still work.", "📼 المشاريع المحمّلة لا تحتوي وسائط على الخادم. المعاينة وإعادة النطق وكشف المشاعر والإصلاح التلقائي والدمج تحتاج رفعًا جديدًا. التحرير والترجمة والتشكيل وتصدير SRT والتوليد تعمل كالمعتاد."],
        ["🎉 Payment complete! Your credits have been added.", "🎉 اكتمل الدفع! أُضيف رصيدك."],
        ["📼 Voice cloning needs the original audio on the server, and loaded projects have none. Either re-upload the same video in Step 1, or skip cloning and pick studio library voices in Step 4.", "📼 يحتاج استنساخ الصوت إلى الصوت الأصلي على الخادم، والمشاريع المحمّلة لا تحتوي عليه. إمّا أعد رفع نفس الفيديو في الخطوة 1، أو تخطَّ الاستنساخ واختر أصواتًا من مكتبة الاستوديو في الخطوة 4."],
        ["⏳ Audio generation is still running. Wait for it to finish before starting a new video — switching now could mix the two audios.", "⏳ توليد الصوت لا يزال قيد التشغيل. انتظر حتى ينتهي قبل بدء فيديو جديد — التبديل الآن قد يخلط الصوتين."],
        ["We couldn't find any new payments on your account.", "لم نعثر على أي مدفوعات جديدة في حسابك."],
        ["Transcription failed.", "فشل التفريغ."],
        ["Audio generation failed.", "فشل توليد الصوت."],
        ["Preview playback failed: ", "فشل تشغيل المعاينة: "],
        ["Adding tashkeel to ", "جارٍ إضافة التشكيل إلى "],
        ["Tashkeel added to ", "أُضيف التشكيل إلى "],
        ["🎙️ The cloned voice(s) for ", "🎙️ الصوت (الأصوات) المستنسخة لـ "],
        ["Failed to attach media: ", "فشل إرفاق الوسائط: "],
        ["Load failed: ", "فشل التحميل: "],
        ["Auto-Fix: ", "الإصلاح التلقائي: "],
        ["Subtitle import: ", "استيراد الترجمة: "],
        ["Cloning ", "جارٍ استنساخ "],
        ["Re-speaking line ", "جارٍ إعادة نطق السطر "],
        ["New mix built with ", "بُني مزيج جديد بـ "],
        ["Translating ", "جارٍ الترجمة "],
        ["No voice for: ", "لا يوجد صوت لـ: "],
        ["No voice for ", "لا يوجد صوت لـ "],
        ["This clip is ", "مدة هذا المقطع تبلغ "],
        ["File too large (", "الملف كبير جدًا ("],
        ["Only the supported style words were kept. Style: '", "أُبقيت كلمات النمط المدعومة فقط. النمط: '"],
        ["Clip is ", "مدة المقطع تبلغ "],
        ["Final MP3 rebuilt", "أُعيد بناء MP3 النهائي"],
        ["Voice cleanup isn't available right now. Please try again later.", "تنظيف الأصوات غير متاح حاليًا. يُرجى المحاولة لاحقًا."],
        ["Preview plays matched audio ", "تعرض المعاينة الصوت المطابق "],
        ["(row shows ", "(الصف يعرض "],
        [" (balance: ", " (الرصيد: "],
        [" Cost: ", " التكلفة: "],
        [" credits.", " رصيد."],
        [" speaker(s) assigned to their cloned voices.", " متحدثًا تم تعيين صوته المستنسخ."],
        [" segments translated. Locked lines untouched.", " مقطعًا مُترجَمًا. الأسطر المقفلة لم تُمس."],
        [" segments updated.", " مقطعًا مُحدَّثًا."],
        [" You can change any speaker's voice in the Step 4 table.", " يمكنك تغيير صوت أي متحدث من جدول الخطوة 4."],
        [" Change any speaker's voice in the Step 4 table.", " غيّر صوت أي متحدث من جدول الخطوة 4."],
        [" Pick a voice per speaker below.", " اختر صوتًا لكل متحدث أدناه."],
        [" — final MP3 rebuilt with your per-line trim.", " — أُعيد بناء ملف MP3 النهائي بضبطك لكل سطر."],
        [" — final MP3 rebuilt with your mix.", " — أُعيد بناء ملف MP3 النهائي بمزيجك."],
        [" to auto-matched values. Press Apply to rebuild.", " إلى القيم المطابقة تلقائيًا. اضغط تطبيق لإعادة البناء."],
        [" to the auto-matched volumes.", " إلى مستويات الصوت المطابقة تلقائيًا."],
        ["Sliders restored to the measured original-matched volumes.", "أُعيدت المنزلقات إلى المستويات المقاسة المطابقة للأصل."],
        [" old cloned voice(s).", " صوتًا مستنسخًا قديمًا."],
        [" cloned voice(s) from your account.", " صوتًا مستنسخًا من حسابك."],
        [" errors)", " أخطاء)"],
        [" unlocked line(s)...", " سطرًا غير مقفل..."],
        [" unlocked line(s). Locked lines untouched.", " سطرًا غير مقفل. الأسطر المقفلة لم تُمس."],
        [" Use 🔒 to protect lines from Auto-Fix, Translate and Tashkeel.", " استخدم 🔒 لحماية الأسطر من الإصلاح التلقائي والترجمة والتشكيل."],
        [" unlocked line(s) to Arabic (locked lines skipped)...", " سطرًا غير مقفل إلى العربية (الأسطر المقفلة مستثناة)..."],
        [". Pick voices in Step 4 (or Auto-Assign) first.", ". اختر أصواتًا في الخطوة 4 (أو التعيين التلقائي) أولاً."],
        [". Pick one in Step 4 first.", ". اختر صوتًا في الخطوة 4 أولاً."],
        [" seconds long. The maximum is 30 seconds — please trim it first.", " ثانية. الحد الأقصى 30 ثانية — يرجى تقليمه أولاً."],
        ["This clip is only ", "مدة هذا المقطع فقط "],
        [" seconds long. The minimum is ", " ثانية. الحد الأدنى "],
        ["For a lip-synced clip, the limit is ", "بالنسبة لمقطع بمزامنة الشفاه، الحد الأقصى هو "],
        [" seconds — please trim it first.", " ثانية — يرجى تقليمه أولاً."],
        ["Heads up: this clip is under ", "تنبيه: مدة هذا المقطع أقل من "],
        [" seconds. Voice cloning can still run, but a longer clip usually sounds more convincing.", " ثانية. لا يزال بإمكان استنساخ الصوت العمل، لكن المقطع الأطول عادةً ما يبدو أكثر إقناعًا."],
        ["Also generate a lip-synced video", "أنشئ أيضًا فيديو بمزامنة الشفاه"],
        ["Lip-sync selected: clip must be ", "تم اختيار مزامنة الشفاه: يجب أن تكون مدة المقطع "],
        ["Clip must be ", "يجب أن تكون مدة المقطع "],
        [" MB). The limit is 50 MB — please trim or compress it first.", " ميجابايت). الحد الأقصى 50 ميجابايت — يرجى تقليمه أو ضغطه أولاً."],
        [" ⚠️ This line was sped up as much as allowed.", " ⚠️ سُرِّع هذا السطر إلى أقصى حد مسموح."],
        [" lines. The Step 6 player now uses it.", " أسطر. مشغّل الخطوة 6 يستخدمه الآن."],
        [" only...", " فقط..."],
        [" voice(s)... this may take a few minutes.", " صوت... قد يستغرق هذا بضع دقائق."],
        ["s — the limit is 20 seconds.", " ثانية — الحد الأقصى 20 ثانية."],
        ["s - the limit is 20 seconds.", " ثانية - الحد الأقصى 20 ثانية."],
        [" — no lines were trimmed.", " — لم يُقلَّم أي سطر."],
        [" line(s) still trimmed.", " سطرًا لا يزال مقلَّمًا."],
        [" Please upload the matching audio/video file to enable preview, re-speak, and other functions.", " يرجى رفع ملف الصوت/الفيديو المطابق لتفعيل المعاينة وإعادة النطق والوظائف الأخرى."],
        [" Upload your next video in Step 1.", " ارفع الفيديو التالي في الخطوة 1."],
        [" Original media is not on the server — media features are disabled (see the yellow notice).", " الوسائط الأصلية غير موجودة على الخادم — ميزات الوسائط معطّلة (انظر التنبيه الأصفر)."],
        [" credits from your purchase have been added.", " ائتمانًا أُضيف من مشترياتك."],
        [" credits added from your purchase(s).", " ائتمانًا أُضيف من مشترياتك."],
        [" credits added from your purchase.", " ائتمانًا أُضيف من مشترياتك."],
        [". Run ✨ Auto-Fix to correct the row.", ". استخدم ✨ الإصلاح التلقائي لتصحيح هذا السطر."],
        ["Use ➕ Buy to get a pack.", "استخدم ➕ شراء للحصول على باقة."],
        ["Use ➕ Buy.", "استخدم ➕ شراء."],
        ["Click your credits at the top of the page to top up.", "اضغط على رصيدك أعلى الصفحة لشحنه."],
        ["Click your credits at the top of the page to top up, then try again.", "اضغط على رصيدك أعلى الصفحة لشحنه، ثم حاول مرة أخرى."],
        ["Click your credits at the top of the page to buy credits.", "اضغط على رصيدك أعلى الصفحة لشراء رصيد."],
        [" are no longer available. Re-clone in Step 3.5 or pick a voice in Step 4 before generating.", " لم تعد متاحة. أعد الاستنساخ في الخطوة 3.5 أو اختر صوتًا في الخطوة 4 قبل التوليد."],
        ["re-spoken. Cost ≈ ", "أُعيد نطقه. التكلفة ≈ "],
        [" credits. The final audio was rebuilt — play Step 6 at ", " رصيد. أُعيد بناء الصوت النهائي — شغّل الخطوة 6 عند "],
        ["s to hear it.", " ث للاستماع إليه."],
        ["speed adjusted.", "تم ضبط السرعة."],
        ["Line ", "السطر "],
    ];

    function tagAll() {
        // "th" was removed from this selector: the segments table's <th>Start</th>
        // time-column header was matching the same P-array entry as the big
        // green "Start" button (both are plain "Start" text on a control tag),
        // so the header was incorrectly getting the button's imperative "ابدأ"
        // translation. No table headers are translated for now.
        document.querySelectorAll("h3, button, a, p, .note, span, label").forEach(function (el) {
            if (el.dataset && el.dataset.i18n) return;
            if (el.closest && (el.closest("#notifyPanel") || el.closest("#buyModal"))) return;
            if (el.id && BANNERS[el.id]) return;
            var base = (el.textContent || "").trim();
            if (!base) return;
            var isCtl = /^(H3|BUTTON|A|LABEL)$/.test(el.tagName);
            var list = isCtl ? P : R;
            for (var i = 0; i < list.length; i++) {
                var hit = isCtl ? base.indexOf(list[i][0]) === 0 : base.indexOf(list[i][0]) > -1;
                if (!hit) continue;
                if (!isCtl && el.querySelector && el.querySelector("select, input, button, audio, video")) return;
                el.dataset.i18n = String(i);
                el.dataset.i18nKind = isCtl ? "p" : "r";
                el.dataset.i18nEn = (el.firstChild && el.firstChild.nodeType === 3) ? el.firstChild.nodeValue : el.innerHTML;
                return;
            }
        });
    }

    function applyLang(lang) {
        try {
            window.currentLang = lang;
            localStorage.setItem("lisan_lang", lang);
            tagAll();
            document.querySelectorAll("[data-i18n]").forEach(function (el) {
                try {
                    var kind = el.dataset.i18nKind;
                    var entry = (kind === "p" ? P : R)[parseInt(el.dataset.i18n, 10)];
                    if (!entry) return;
                    var en = el.dataset.i18nEn;
                    var hasText = el.firstChild && el.firstChild.nodeType === 3;
                    if (lang === "ar") {
                        var ar = (kind === "p") ? entry[1] + " " : en.replace(entry[0], entry[1]);
                        if (hasText) el.firstChild.nodeValue = ar; else el.innerHTML = ar;
                    } else {
                        if (hasText) el.firstChild.nodeValue = en; else el.innerHTML = en;
                    }
                } catch (e) {}
            });
            // Direct-swap the two retention banners (see BANNERS above) --
            // bypasses the R-array fragment-replace path entirely.
            Object.keys(BANNERS).forEach(function (id) {
                var el = document.getElementById(id);
                // 1.129.1: no alpha note while lip-sync runs on Eleven Lipsync (see mode_switch.js)
                if (el) el.innerHTML = (window.__lipAlpha === false && /Alpha/.test(id)) ? "" : BANNERS[id][lang === "ar" ? "ar" : "en"];
            });
            // Table headers, dropdown option labels and the "credits" word
            // next to the balance (see TABLE_TXT above) -- plain text, no
            // inline tags, so textContent is enough and safer than innerHTML.
            Object.keys(TABLE_TXT).forEach(function (id) {
                var el = document.getElementById(id);
                if (el) el.textContent = TABLE_TXT[id][lang === "ar" ? "ar" : "en"];
            });
            // Tooltips: attribute text, not element text, so neither tagAll()
            // nor TABLE_TXT reaches these -- set directly here.
            var userNameLink = document.getElementById("userName");
            if (userNameLink) userNameLink.title = (lang === "ar") ? "عرض حسابك" : "View your account";
            var appContactBtn = document.getElementById("appContactIconBtn");
            if (appContactBtn) {
                var contactTitle = (lang === "ar") ? "اتصل بنا" : "Contact Us";
                appContactBtn.title = contactTitle;
                appContactBtn.setAttribute("aria-label", contactTitle);
            }
            document.body.classList.toggle("lang-ar", lang === "ar");
            document.documentElement.lang = (lang === "ar") ? "ar" : "en";
            var lb = document.getElementById("langBtn");
            if (lb) lb.textContent = (lang === "en") ? "🌐 عربي" : "🌐 English";
            // Subtitle and Help/FAQ link: previously the Arabic version was
            // just appended after the always-visible English text, so both
            // showed at once in Arabic mode. Now each pair is mutually
            // exclusive -- exactly one language shows at a time.
            var subEn = document.getElementById("subtitleEn");
            if (subEn) subEn.style.display = (lang === "ar") ? "none" : "";
            var subAr = document.getElementById("subtitleAr");
            if (subAr) subAr.style.display = (lang === "ar") ? "" : "none";
            var longEn = document.getElementById("longEnPart");
            if (longEn) longEn.style.display = (lang === "ar") ? "none" : "";
            var longAr = document.getElementById("longArPart");
            if (longAr) longAr.style.display = (lang === "ar") ? "" : "none";
            var helpEn = document.getElementById("helpEnPart");
            if (helpEn) helpEn.style.display = (lang === "ar") ? "none" : "";
            var helpAr = document.getElementById("helpArPart");
            if (helpAr) helpAr.style.display = (lang === "ar") ? "" : "none";
            // Mobile-block overlay text (see #mobileBlockOverlay in index.html)
            var mbEn = document.getElementById("mobileBlockEn");
            if (mbEn) mbEn.style.display = (lang === "ar") ? "none" : "";
            var mbAr = document.getElementById("mobileBlockAr");
            if (mbAr) mbAr.style.display = (lang === "ar") ? "" : "none";
            var mbdEn = document.getElementById("mobileBlockDismissEn");
            if (mbdEn) mbdEn.style.display = (lang === "ar") ? "none" : "";
            var mbdAr = document.getElementById("mobileBlockDismissAr");
            if (mbdAr) mbdAr.style.display = (lang === "ar") ? "" : "none";
            // Re-render the lip-sync duration note (checkbox-state-dependent,
            // handled outside the R-array/BANNERS paths -- see the comment
            // by renderLipsyncChoiceNote()'s definition).
            if (typeof renderLipsyncChoiceNote === "function") renderLipsyncChoiceNote();
            if (typeof renderLipsyncRes === "function") renderLipsyncRes();
            updateShortWaqfLabels();
            // the language swap above puts the banner's own placeholder rate back: show the real one again
            if (typeof updateBadges === "function") updateBadges();
        } catch (e) { console.error("applyLang:", e); }
    }
    window.applyLang = applyLang;

    // Translated notifications
    if (typeof notify === "function" && !window._notifyWrapped) {
        window._notifyWrapped = true;
        var _n = notify;
        notify = function (type, msg) {
            if (window.currentLang === "ar") {
                var s = String(msg);
                for (var i = 0; i < N.length; i++) {
                    if (s.indexOf(N[i][0]) > -1) s = s.replace(N[i][0], N[i][1]);
                }
                msg = s;
            }
            return _n(type, msg);
        };
    }

    // Repair the custom-voice box if an earlier bug wiped its controls
    function repairCvBox() {
        var box = document.getElementById("customVoiceBox");
        if (!box || document.getElementById("cvSpeaker")) return;
        box.innerHTML = '<span id="customVoiceNote"><strong>📤 Use your own voice clip:</strong> pick a speaker and upload an MP3/WAV clip (max 20 s) where that person speaks most of the time. The clip is not analyzed — the dominant voice in it is copied, so music or other voices in it will reduce quality.</span><br>' +
            '<select id="cvSpeaker" style="width:auto;min-width:140px;margin:8px 6px 0 0;"></select>' +
            '<input type="file" id="cvFile" accept=".mp3,.wav,audio/mpeg,audio/wav" style="display:none;"><label for="cvFile" id="cvFileLabel" class="file-upload-area" style="margin-top:8px;margin-right:14px;cursor:pointer;">Choose File</label>' +
            '<button class="purple" id="cvUpload" style="margin-top:8px;">Upload as this speaker\'s voice<span class="badge" id="badgeCvUpload"></span></button> ' +
            '<button class="red" id="cvClean" style="margin-top:8px;">🧹 Clean old cloned voices</button>' +
            '<span id="cvStatus" style="margin-left:10px;font-size:12px;color:#6b7280;"></span>';
        bindCv();
        if (typeof updateBadges === "function") updateBadges();
    }
    function bindCv() {
        var u = document.getElementById("cvUpload");
        if (u) u.onclick = function () { if (typeof window.uploadCustomVoice === "function") window.uploadCustomVoice(); };
        var c = document.getElementById("cvClean");
        if (c) c.onclick = function () { if (typeof window.cleanOldClones === "function") window.cleanOldClones(); };
    }

    // 🧹 now removes ALL app-created clones (they must be ephemeral)
    window.cleanOldClones = function () {
        LisanDialog.confirm("Delete all your cloned voices (including this project's)? Cloning again will re-create only what you need.", { okText: "Delete", danger: true }).then(function (ok) {
            if (!ok) return;
            // wipe_samples: true -- this is an explicit, user-confirmed "delete
            // everything" action (unlike the silent after-every-clone sweep in
            // confirmCloning's wrapper below, which must NOT wipe samples -- see
            // main.py's /api/cleanup_voices docstring for why).
            fetch("/api/cleanup_voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keep: [], job_id: currentJobId, wipe_samples: true }) })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, st: r.status, d: d }; }); })
                .then(function (out) {
                    if (!out.ok || !out.d || out.d.ok === false || out.d.error || (out.d.errors || []).length || !Number.isInteger(out.d.deleted)) { notify("error", settingsErrorMessage(out.d && out.d.error) || "Voice cleanup could not be confirmed."); return; }
                    notify("success", "🧹 Removed " + (out.d.deleted || 0) + " cloned voice(s) from your account.");
                })
                .catch(function (e) { notify("error", e.message); });
        });
    };

    // Auto garbage-collect clones whenever the workspace resets (new video = fresh voices)
    if (typeof resetWorkspace === "function" && !window._gcWrapped) {
        window._gcWrapped = true;
        var _rw = resetWorkspace;
        resetWorkspace = function () {
            var r = _rw.apply(this, arguments);
            // wipe_samples: true -- a real "starting fresh" moment (new
            // video), same reasoning as cleanOldClones above.
            fetch("/api/cleanup_voices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keep: [], job_id: currentJobId, wipe_samples: true }) }).catch(function () {});
            return r;
        };
    }

    // Language button (create or reuse)
    (function () {
        var bar = document.getElementById("userBar");
        var lb = document.getElementById("langBtn");
        if (!lb && bar && bar.children[1]) {
            lb = document.createElement("button");
            lb.id = "langBtn"; lb.className = "btn-logout";
            bar.children[1].insertBefore(lb, bar.children[1].firstElementChild);
        }
        if (lb) lb.onclick = function () { applyLang(window.currentLang === "en" ? "ar" : "en"); };
    })();

    // ===== Dark mode toggle (persisted in localStorage "lisan_dark_mode",
    // same pattern as "lisan_lang" above). account.html has its own small
    // copy of this same logic since it doesn't load app.js. =====
    function applyDarkMode(on) {
        try {
            document.body.classList.toggle("dark", !!on);
            localStorage.setItem("lisan_dark_mode", on ? "1" : "0");
            var db = document.getElementById("darkModeBtn");
            if (db) db.textContent = on ? "☀️" : "🌙";
        } catch (e) { /* ignore -- localStorage unavailable, dark mode just won't persist */ }
    }
    window.applyDarkMode = applyDarkMode;

    // Dark mode button (create or reuse) -- same insertion pattern as the
    // language button just above, so it lands right next to it in #userBar.
    (function () {
        var bar = document.getElementById("userBar");
        var db = document.getElementById("darkModeBtn");
        if (!db && bar && bar.children[1]) {
            db = document.createElement("button");
            db.id = "darkModeBtn"; db.className = "btn-logout";
            db.title = "Toggle dark mode";
            bar.children[1].insertBefore(db, bar.children[1].firstElementChild);
        }
        if (db) db.onclick = function () { applyDarkMode(!document.body.classList.contains("dark")); };
    })();

    var t = null;
    new MutationObserver(function () {
        clearTimeout(t);
        t = setTimeout(function () {
            repairCvBox();
            bindCv();
            if (window.currentLang === "ar") applyLang("ar");
        }, 400);
    }).observe(document.body, { childList: true, subtree: true });

    repairCvBox();
    bindCv();
    applyLang(localStorage.getItem("lisan_lang") || "en");
    applyDarkMode(localStorage.getItem("lisan_dark_mode") !== "0");     // dark by default; light only when the person chose it
})();

// ===== No clean button: voice cleanup is automatic only =====
(function () {
    function dropClean() { var b = document.getElementById("cvClean"); if (b) b.remove(); }
    dropClean();
    new MutationObserver(dropClean).observe(document.body, { childList: true, subtree: true });
})();

// ===== RESTORE PATCH: fixes master-slider, icons, load-voices hide, master side =====
(function () {
    // 1) FIX: master slider must move every line slider (the bug was window.volumeGains vs window._volumeGains)
    function clampG(v) { return Math.max(-12, Math.min(12, v)); }

    // Re-bind master input to the CORRECT handler every time it appears
    function bindMaster() {
        var mt = document.getElementById("masterTrim");
        if (!mt || mt.dataset.bound === "1") return;
        mt.dataset.bound = "1";
        mt.oninput = function () {
            var m = parseFloat(mt.value) || 0;
            var lab = document.getElementById("masterTrimLab");
            if (lab) lab.textContent = (m > 0 ? "+" : "") + m.toFixed(1) + " dB";
            // Shift EVERY line slider by the master delta
            var prev = window._masterPrev || 0;
            var delta = m - prev;
            window._masterPrev = m;
            if (Math.abs(delta) < 0.001) return;
            (window._volumeLines || []).forEach(function (ln) {
                var g = clampG(((window._volumeGains || {})[ln.segment_id] || 0) + delta);
                window._volumeGains[ln.segment_id] = g;
                var node = (window.VOL_NODES || {})[ln.segment_id];
                if (node) node.g.gain.value = Math.pow(10, g / 20);
            });
            if (typeof buildVolumeTable === "function") buildVolumeTable(window._volumeLines || []);
            var btn = document.getElementById("applyVolumesBtn");
            if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
        };
    }

    // 2) FIX: per-line slider handler (correct variable name)
    window.onVolSlider = function (sid, val) {
        window._volumeGains = window._volumeGains || {};
        window._volumeGains[sid] = val;
        var node = (window.VOL_NODES || {})[sid];
        if (node) node.g.gain.value = Math.pow(10, (val + (window._masterPrev || 0)) / 20);
        var lab = document.getElementById("vollab_" + sid);
        if (lab) lab.textContent = (val > 0 ? "+" : "") + val.toFixed(1) + " dB";
        var btn = document.getElementById("applyVolumesBtn");
        if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    };

    // 3) FIX: Step 5.5 table — green ▶ icons in BOTH columns, sliders start at matched value
    window.buildVolumeTable = function (lines) {
        var tbody = document.querySelector("#volumeTable tbody");
        if (!tbody) return;
        tbody.innerHTML = "";
        (lines || []).forEach(function (ln, i) {
            var seg = segmentsData.find(function (s) { return s.segment_id === ln.segment_id; }) || {};
            var tr = document.createElement("tr");
            function td(html) { var c = document.createElement("td"); c.innerHTML = html; tr.appendChild(c); return c; }
            td(String(i + 1));
            td(ln.speaker || seg.speaker || "");
            var full = (seg.arabic_text || seg.text || "");
            td('<span title="' + full.replace(/"/g, "'") + '">' + full.replace(/&/g, "&amp;").replace(/</g, "&lt;") + "</span>");
            var c1 = document.createElement("td");
            var b1 = document.createElement("button"); b1.className = "action-btn green"; b1.textContent = "▶"; b1.title = "Play original line";
            b1.onclick = function () { window.playOrigLine(ln, b1); }; c1.appendChild(b1); tr.appendChild(c1);
            var c2 = document.createElement("td");
            var b2 = document.createElement("button"); b2.className = "action-btn green"; b2.textContent = "▶"; b2.title = "Play dubbed line (with slider trim)";
            b2.onclick = function () { window.playDubLine(ln, b2); }; c2.appendChild(b2); tr.appendChild(c2);
            td((ln.auto_gain_db > 0 ? "+" : "") + ln.auto_gain_db + " dB");
            var c3 = document.createElement("td");
            var cur = (window._volumeGains || {})[ln.segment_id] || 0;
            var rg = document.createElement("input"); rg.type = "range"; rg.min = "-12"; rg.max = "12"; rg.step = "0.5"; rg.value = cur;
            rg.oninput = function () { window.onVolSlider(ln.segment_id, parseFloat(rg.value)); };
            c3.appendChild(rg); tr.appendChild(c3);
            td('<span id="vollab_' + ln.segment_id + '">' + (cur > 0 ? "+" : "") + cur.toFixed(1) + " dB</span>");
            tbody.appendChild(tr);
        });
    };

    // showVolumeSection: seed sliders with matched values, place master on the LEFT, bind it
    var _oldShow = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        window._volumeGains = {};
        window._masterPrev = 0;
        (lines || []).forEach(function (ln) {
            window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0);
        });
        if (typeof _oldShow === "function") _oldShow(lines);
        else if (typeof buildVolumeTable === "function") buildVolumeTable(lines);
        window._volumeLines = lines;
        // Master on the LEFT
        var card = document.getElementById("volumeSection");
        if (card && !document.getElementById("masterTrimWrap")) {
            var wrap = document.createElement("div");
            wrap.id = "masterTrimWrap";
            wrap.style.cssText = "display:flex;align-items:center;gap:10px;justify-content:flex-start;margin:10px 0 2px;";
            wrap.innerHTML = '<strong style="font-size:13px;">🎚️ Master:</strong>' +
                '<input type="range" id="masterTrim" min="-12" max="12" step="0.5" value="0" style="width:200px;">' +
                '<span id="masterTrimLab" style="min-width:60px;">+0.0 dB</span>';
            var tw = card.querySelector(".table-wrap");
            if (tw) card.insertBefore(wrap, tw); else card.appendChild(wrap);
        }
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; mt.dataset.bound = "0"; var lb = document.getElementById("masterTrimLab"); if (lb) lb.textContent = "+0.0 dB"; }
        bindMaster();
    };

    // 4) FIX: keep "Load Voice Options" hidden permanently
    function hideLoadVoices() {
        document.querySelectorAll("button").forEach(function (b) {
            if (/Load Voice Options/i.test(b.textContent)) b.style.display = "none";
        });
    }
    hideLoadVoices();
    new MutationObserver(hideLoadVoices).observe(document.body, { childList: true, subtree: true });

    // Re-bind master whenever DOM changes
    new MutationObserver(bindMaster).observe(document.body, { childList: true, subtree: true });
})();

// ===== CUSTOM VOICE v2: appears in speaker dropdown + label =====
(function () {
    window._customVoiceNames = window._customVoiceNames || {};
    function fixCustomLabels() {
        Object.keys(window._customVoiceNames || {}).forEach(function (name) {
            document.querySelectorAll("#speakerVoicesTable tbody tr").forEach(function (row) {
                if ((row.cells[0] || {}).textContent !== name) return;
                var opt = row.querySelector('select option[value="clone"]');
                if (opt) opt.textContent = window._customVoiceNames[name];
                var info = row.querySelector("div.note, div[style*='font-size: 12px']");
                if (info && speakerChoices[name] === "clone") info.textContent = window._customVoiceNames[name];
            });
        });
    }
    if (typeof renderSpeakerVoices === "function" && !window._rsvWrapped2) {
        window._rsvWrapped2 = true;
        var _rsv = renderSpeakerVoices;
        renderSpeakerVoices = function () {
            var p = _rsv.apply(this, arguments);
            Promise.resolve(p).then(fixCustomLabels);
            return p;
        };
    }
    window.uploadCustomVoice = function () {
        var fEl = document.getElementById("cvFile"), spEl = document.getElementById("cvSpeaker"), st = document.getElementById("cvStatus");
        if (!fEl || !spEl) { notify("error", "Custom voice box not ready — refresh the page."); return; }
        var f = fEl.files[0], sp = spEl.value || "Speaker 1";
        if (!f) { notify("error", "Choose an MP3 or WAV clip first."); return; }
        if (!/\.(mp3|wav)$/i.test(f.name)) { notify("error", "Only MP3 or WAV files are allowed."); return; }
        var probe = new Audio(URL.createObjectURL(f));
        probe.onloadedmetadata = function () {
            if (probe.duration > 20.5) { notify("error", "Clip is " + Math.round(probe.duration) + "s — the limit is 20 seconds."); return; }
            var form = new FormData();
            form.append("file", f); form.append("source_language", currentSourceLanguage); form.append("speaker", sp); form.append("job_id", currentJobId || "");
            if (st) st.textContent = "Uploading & creating voice...";
            fetch("/api/upload_custom_voice", { method: "POST", body: form })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (out) {
                    if (st) st.textContent = "";
                    if (!out.ok || !out.d || out.d.ok === false || out.d.error || !out.d.voice_id) { notify("error", settingsErrorMessage(out.d && (out.d.error || out.d.detail))); return; }
                    window._customVoiceNames[sp] = "📤 Custom voice (" + sp + ")";
                    clonedBySpeaker[sp] = out.d.voice_id;
                    speakerChoices[sp] = "clone";
                    speakerVoices[sp] = out.d.voice_id;
                    speakerVoiceNames[sp] = window._customVoiceNames[sp];
                    window.clonedVoiceIds = window.clonedVoiceIds || [];
                    window.clonedVoiceIds.push(out.d.voice_id);
                    renderSpeakerVoices();
                    notify("success", "Custom voice created and assigned to " + sp + ".");
                })
                .catch(function (e) { if (st) st.textContent = ""; notify("error", "Upload failed: " + e.message); });
        };
        probe.onerror = function () { notify("error", "Could not read that audio file."); };
    };
})();

// ===== RESTORE v2: Step 5.5 buttons + master slider on the LEFT =====
(function () {
    function clampG(v) { return Math.max(-12, Math.min(12, v)); }
    function bindMaster() {
        var mt = document.getElementById("masterTrim");
        if (!mt || mt.dataset.bound === "1") return;
        mt.dataset.bound = "1";
        mt.oninput = function () {
            var m = parseFloat(mt.value) || 0;
            var lab = document.getElementById("masterTrimLab");
            if (lab) lab.textContent = (m > 0 ? "+" : "") + m.toFixed(1) + " dB";
            var delta = m - (window._masterPrev || 0);
            window._masterPrev = m;
            if (Math.abs(delta) < 0.001) return;
            (window._volumeLines || []).forEach(function (ln) {
                var g = clampG(((window._volumeGains || {})[ln.segment_id] || 0) + delta);
                window._volumeGains[ln.segment_id] = g;
                var node = (window.VOL_NODES || {})[ln.segment_id];
                if (node) node.g.gain.value = Math.pow(10, g / 20);
            });
            if (typeof window.buildVolumeTable === "function") window.buildVolumeTable(window._volumeLines || []);
            var btn = document.getElementById("applyVolumesBtn");
            if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
        };
    }
    window.onVolSlider = function (sid, val) {
        window._volumeGains = window._volumeGains || {};
        window._volumeGains[sid] = val;
        var node = (window.VOL_NODES || {})[sid];
        if (node) node.g.gain.value = Math.pow(10, (val + (window._masterPrev || 0)) / 20);
        var lab = document.getElementById("vollab_" + sid);
        if (lab) lab.textContent = (val > 0 ? "+" : "") + val.toFixed(1) + " dB";
        var btn = document.getElementById("applyVolumesBtn");
        if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    };
    window.buildVolumeTable = function (lines) {
        var tbody = document.querySelector("#volumeTable tbody");
        if (!tbody) return;
        tbody.innerHTML = "";
        (lines || []).forEach(function (ln, i) {
            var seg = segmentsData.find(function (s) { return s.segment_id === ln.segment_id; }) || {};
            var tr = document.createElement("tr");
            function td(html) { var c = document.createElement("td"); c.innerHTML = html; tr.appendChild(c); return c; }
            td(String(i + 1));
            td(ln.speaker || seg.speaker || "");
            var full = (seg.arabic_text || seg.text || "");
            td('<span title="' + full.replace(/"/g, "'") + '">' + full.replace(/&/g, "&amp;").replace(/</g, "&lt;") + "</span>");
            var c1 = document.createElement("td");
            var b1 = document.createElement("button"); b1.className = "action-btn green"; b1.textContent = "▶"; b1.title = "Play original line";
            b1.onclick = function () { if (window.playOrigLine) window.playOrigLine(ln, b1); }; c1.appendChild(b1); tr.appendChild(c1);
            var c2 = document.createElement("td");
            var b2 = document.createElement("button"); b2.className = "action-btn green"; b2.textContent = "▶"; b2.title = "Play dubbed line";
            b2.onclick = function () { if (window.playDubLine) window.playDubLine(ln, b2); }; c2.appendChild(b2); tr.appendChild(c2);
            td((ln.auto_gain_db > 0 ? "+" : "") + ln.auto_gain_db + " dB");
            var c3 = document.createElement("td");
            var cur = (window._volumeGains || {})[ln.segment_id] || 0;
            var rg = document.createElement("input"); rg.type = "range"; rg.min = "-12"; rg.max = "12"; rg.step = "0.5"; rg.value = cur;
            rg.oninput = function () { window.onVolSlider(ln.segment_id, parseFloat(rg.value)); };
            c3.appendChild(rg); tr.appendChild(c3);
            td('<span id="vollab_' + ln.segment_id + '">' + (cur > 0 ? "+" : "") + cur.toFixed(1) + " dB</span>");
            tbody.appendChild(tr);
        });
    };
    var _oldShow = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        window._volumeGains = {}; window._masterPrev = 0;
        (lines || []).forEach(function (ln) { window._volumeGains[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0); });
        window._volumeLines = lines;
        if (typeof _oldShow === "function") _oldShow(lines);
        else window.buildVolumeTable(lines);
        var card = document.getElementById("volumeSection");
        if (card && !document.getElementById("masterTrimWrap")) {
            var wrap = document.createElement("div");
            wrap.id = "masterTrimWrap";
            wrap.style.cssText = "display:flex;align-items:center;gap:10px;justify-content:flex-start;margin:10px 0 2px;";
            wrap.innerHTML = '<strong style="font-size:13px;">🎚️ Master:</strong>' +
                '<input type="range" id="masterTrim" min="-12" max="12" step="0.5" value="0" style="width:200px;">' +
                '<span id="masterTrimLab" style="min-width:60px;">+0.0 dB</span>';
            var tw = card.querySelector(".table-wrap");
            if (tw) card.insertBefore(wrap, tw); else card.appendChild(wrap);
        }
        var mt = document.getElementById("masterTrim");
        if (mt) { mt.value = 0; mt.dataset.bound = "0"; var lb = document.getElementById("masterTrimLab"); if (lb) lb.textContent = "+0.0 dB"; }
        bindMaster();
    };
    function hideLoadVoices() {
        document.querySelectorAll("button").forEach(function (b) {
            if (/Load Voice Options/i.test(b.textContent)) b.style.display = "none";
        });
    }
    hideLoadVoices();
    new MutationObserver(hideLoadVoices).observe(document.body, { childList: true, subtree: true });
    new MutationObserver(bindMaster).observe(document.body, { childList: true, subtree: true });
})();
// ===== LIVE CREDITS v2 (notify hook) =====
// Calls refreshCredits() once whenever notify("success", ...) fires.
// No polling, no per-tick spam. Idempotent.
(function () {
    if (typeof window.notify !== "function") return;
    if (window._notifyCreditsHooked) return;
    window._notifyCreditsHooked = true;
    var _origNotify = window.notify;
    window.notify = function (type, msg) {
        try {
            if (type === "success" && typeof window.refreshCredits === "function") {
                setTimeout(window.refreshCredits, 50);  // defer so UI isn't blocked
            }
        } catch (e) {}
        return _origNotify.apply(this, arguments);
    };
})();

// ===== OVERLAP CONTROL v2: single flag-aware fade engine + UI updates =====
(function () {
    window.overlapAllowed = window.overlapAllowed || {};
    window.deadSpaceAllowed = window.deadSpaceAllowed || {};
    window.customBySpeaker = window.customBySpeaker || {};

    // send overlap flags with remix/generate requests
    if (!window._fetchOvWrap2) {
        window._fetchOvWrap2 = true;
        var _fetch = window.fetch;
        window.fetch = function (url, opts) {
            try {
                var u = String(url);
                if (opts && opts.body && typeof opts.body === "string" &&
                    (u.indexOf("/api/remix_audio") > -1 || u.indexOf("/api/generate") > -1)) {
                    var obj = JSON.parse(opts.body);
                    if (obj && typeof obj === "object") {
                        obj.overlap_allowed = window.overlapAllowed || {};
                        obj.dead_space_allowed = window.deadSpaceAllowed || {};
                        opts = Object.assign({}, opts, { body: JSON.stringify(obj) });
                    }
                }
            } catch (e) {}
            return _fetch.call(this, url, opts);
        };
    }

    // custom voice stays separate from the video clone (working — kept as-is)
    window.uploadCustomVoice = function () {
        var fEl = document.getElementById("cvFile"), spEl = document.getElementById("cvSpeaker"), st = document.getElementById("cvStatus");
        if (!fEl || !spEl) { notify("error", "Custom voice box not ready - refresh the page."); return; }
        var f = fEl.files[0], sp = spEl.value || "Speaker 1";
        if (!f) { notify("error", "Choose an MP3 or WAV clip first."); return; }
        if (!/\.(mp3|wav)$/i.test(f.name)) { notify("error", "Only MP3 or WAV files are allowed."); return; }
        var probe = new Audio(URL.createObjectURL(f));
        probe.onloadedmetadata = function () {
            if (probe.duration > 20.5) { notify("error", "Clip is " + Math.round(probe.duration) + "s - the limit is 20 seconds."); return; }
            var form = new FormData();
            form.append("file", f); form.append("source_language", currentSourceLanguage); form.append("speaker", sp); form.append("job_id", currentJobId || "");
            if (st) st.textContent = "Uploading & creating voice...";
            fetch("/api/upload_custom_voice", { method: "POST", body: form })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (out) {
                    if (st) st.textContent = "";
                    if (!out.ok || !out.d || out.d.ok === false || out.d.error || !out.d.voice_id) { notify("error", settingsErrorMessage(out.d && (out.d.error || out.d.detail))); return; }
                    window.customBySpeaker[sp] = out.d.voice_id;
                    window.clonedVoiceIds = window.clonedVoiceIds || [];
                    window.clonedVoiceIds.push(out.d.voice_id);
                    speakerChoices[sp] = "custom";
                    speakerVoices[sp] = out.d.voice_id;
                    speakerVoiceNames[sp] = "\uD83D\uDCE4 Custom voice";
                    renderSpeakerVoices();
                    notify("success", "Custom voice created. The cloned voice stays in the dropdown.");
                })
                .catch(function (err) { if (st) st.textContent = ""; notify("error", "Upload failed: " + err.message); });
        };
        probe.onerror = function () { notify("error", "Could not read that audio file."); };
    };
    if (typeof applyChoice === "function" && !window._acWrap7) {
        window._acWrap7 = true;
        var _ac = applyChoice;
        applyChoice = function (name) {
            if ((speakerChoices[name] || "") === "custom" && window.customBySpeaker[name]) {
                speakerVoices[name] = window.customBySpeaker[name];
                speakerVoiceNames[name] = "\uD83D\uDCE4 Custom voice";
                return;
            }
            return _ac.apply(this, arguments);
        };
    }
    if (typeof renderSpeakerVoices === "function" && !window._rsvWrap7) {
        window._rsvWrap7 = true;
        var _rsv = renderSpeakerVoices;
        renderSpeakerVoices = function () {
            var p = _rsv.apply(this, arguments);
            var done = function () {
                document.querySelectorAll("#speakerVoicesTable tbody tr").forEach(function (row) {
                    var name = (row.cells[0] || {}).textContent || "";
                    var sel = row.querySelector("select");
                    if (!sel || !window.customBySpeaker[name]) return;
                    if (!sel.querySelector('option[value="custom"]')) {
                        var o = document.createElement("option");
                        o.value = "custom";
                        o.textContent = "\uD83D\uDCE4 Custom voice (" + name + ")";
                        var co = sel.querySelector('option[value="clone"]');
                        if (co) co.insertAdjacentElement("afterend", o); else sel.appendChild(o);
                    }
                    sel.value = speakerChoices[name] || sel.value;
                });
            };
            if (p && p.then) p.then(done); else done();
            return p;
        };
    }

    // Step 2 header: lock / unlock ALL lines icon
    function injectLockAll() {
        var sec = document.getElementById("editorSection");
        if (!sec || document.getElementById("lockAllBtn")) return;
        var h = sec.querySelector("h3");
        if (!h) return;
        var b = document.createElement("button");
        b.id = "lockAllBtn"; b.className = "action-btn"; b.textContent = "\uD83D\uDD13";
        b.title = "Lock / unlock ALL lines";
        b.style.marginLeft = "8px";
        b.onclick = function () {
            var allLocked = segmentsData.length > 0 && segmentsData.every(function (s) { return s.locked; });
            segmentsData.forEach(function (s) { s.locked = !allLocked; });
            b.textContent = allLocked ? "\uD83D\uDD13" : "\uD83D\uDD12";
            renderTable();
            notify("info", allLocked ? "All lines unlocked." : "All lines locked.");
        };
        h.appendChild(b);
    }
    injectLockAll();
    new MutationObserver(injectLockAll).observe(document.body, { childList: true, subtree: true });

    // Step 6: hide Fine-Tune button, timeline always visible with results
    function syncTimelineVisibility() {
        document.querySelectorAll("button").forEach(function (b) {
            if (/fine-?tune timeline/i.test(b.textContent || "")) b.style.display = "none";
        });
        var rs = document.getElementById("resultSection");
        var ts = document.getElementById("timelineSection");
        if (rs && ts && !rs.classList.contains("hidden") && ts.classList.contains("hidden")) {
            ts.classList.remove("hidden");
            if (typeof renderTimeline === "function") renderTimeline();
        }
    }
    syncTimelineVisibility();
    new MutationObserver(syncTimelineVisibility).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });

    // Step 5.5 table: No-overlap checkbox as 4th column
    window.buildVolumeTable = function (lines) {
        var thead = document.querySelector("#volumeTable thead");
        if (thead && !thead.dataset.v7) {
            thead.dataset.v7 = "1";
            thead.innerHTML = "<tr><th>#</th><th>Speaker</th><th>Line</th><th title='Unchecked = this line may be talked over; lines overlapping it are NOT faded'>No overlap</th><th title='Checked = let this line run into the silent gap before the next line (or, for the last line, to the end of the audio) instead of fading at its own original end'>Use silent gap</th><th title='How much this line may be sped up or slowed down to fit its slot'>Speed adjustment</th><th>\u25B6 Orig</th><th>\uD83D\uDD0A Dub</th><th>Original level</th><th style='min-width:130px'>Dub volume</th><th></th></tr>";
        }
        var tbody = document.querySelector("#volumeTable tbody");
        if (!tbody) return;
        tbody.innerHTML = "";
        (lines || []).forEach(function (ln, i) {
            var seg = segmentsData.find(function (s) { return s.segment_id === ln.segment_id; }) || {};
            var tr = document.createElement("tr");
            // Needs-attention mark: driven straight off this line's current data,
            // so it disappears on its own the next time this table is rebuilt
            // (after Apply/Regenerate/Time-Stretch) once ln.trimmed and
            // ln.tempo_warning are both no longer true -- no separate clear step.
            var needsAttention = !!(ln.trimmed || ln.tempo_warning);
            var warnMsg = ln.trimmed
                ? "This line's Arabic audio is cut short in the final mix \u2014 it doesn't fit its slot even at the fastest speed. Try a higher Speed adjustment, allow overlap or use the silent gap for it, or shorten the line."
                : "This line needed the maximum Speed adjustment to fit its slot.";
            if (needsAttention) { tr.style.background = "rgba(245,158,11,0.14)"; tr.title = warnMsg; }
            function td(html) { var c = document.createElement("td"); c.innerHTML = html; tr.appendChild(c); return c; }
            td((needsAttention ? '<span title="' + warnMsg.replace(/"/g, "'") + '" style="margin-right:4px;">\u26A0\uFE0F</span>' : "") + String(i + 1));
            td(ln.speaker || seg.speaker || "");
            var full = (seg.arabic_text || seg.text || "");
            td('<span title="' + full.replace(/"/g, "'") + '">' + full.replace(/&/g, "&amp;").replace(/</g, "&lt;") + "</span>");
            var cN = document.createElement("td");
            var cb = document.createElement("input"); cb.type = "checkbox";
            cb.checked = !window.overlapAllowed[ln.segment_id];
            cb.title = "Checked = protected (intruders get faded). Uncheck = allow talk-over without fading.";
            cb.onchange = function () {
                if (cb.checked) delete window.overlapAllowed[ln.segment_id];
                else window.overlapAllowed[ln.segment_id] = true;
                if (typeof renderTimeline === "function") renderTimeline();
                var btn = document.getElementById("applyVolumesBtn");
                if (btn) btn.textContent = "\uD83D\uDD0A Apply changes & rebuild MP3 \u2022";
            };
            cN.appendChild(cb); tr.appendChild(cN);
            var cD = document.createElement("td");
            var cbD = document.createElement("input"); cbD.type = "checkbox";
            cbD.checked = !!window.deadSpaceAllowed[ln.segment_id];
            cbD.title = "Checked = let this line run into the silent gap before the next line (or, for the last line, to the end of the audio) instead of fading at its own original end.";
            cbD.onchange = function () {
                if (cbD.checked) window.deadSpaceAllowed[ln.segment_id] = true;
                else delete window.deadSpaceAllowed[ln.segment_id];
                if (typeof renderTimeline === "function") renderTimeline();
                var btn = document.getElementById("applyVolumesBtn");
                if (btn) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
            };
            cD.appendChild(cbD); tr.appendChild(cD);
            var cT = document.createElement("td");
            var selT = document.createElement("select");
            selT.title = "How much this line's Arabic audio may be sped up or slowed down to fit its slot.";
            [["excellent", "Excellent (Recommended)"], ["good", "Good"], ["maximum", "Maximum"]].forEach(function (opt) {
                var o = document.createElement("option"); o.value = opt[0]; o.textContent = opt[1]; selT.appendChild(o);
            });
            selT.value = seg.tempo_mode || "excellent";
            selT.onchange = function () {
                seg.tempo_mode = selT.value;
                selT.disabled = true;
                Promise.resolve(restretchLine(seg)).then(function () { selT.disabled = false; }, function () { selT.disabled = false; });
            };
            cT.appendChild(selT); tr.appendChild(cT);
            var c1 = document.createElement("td");
            var b1 = document.createElement("button"); b1.className = "action-btn green"; b1.textContent = "\u25B6"; b1.title = "Play original line";
            b1.onclick = function () { if (window.playOrigLine) window.playOrigLine(ln, b1); }; c1.appendChild(b1); tr.appendChild(c1);
            var c2 = document.createElement("td");
            var b2 = document.createElement("button"); b2.className = "action-btn green"; b2.textContent = "\u25B6"; b2.title = "Play dubbed line";
            b2.onclick = function () { if (window.playDubLine) window.playDubLine(ln, b2); }; c2.appendChild(b2); tr.appendChild(c2);
            td((ln.auto_gain_db > 0 ? "+" : "") + ln.auto_gain_db + " dB");
            var c3 = document.createElement("td");
            var cur = (window._volumeGains || {})[ln.segment_id] || 0;
            var rg = document.createElement("input"); rg.type = "range"; rg.min = "-12"; rg.max = "12"; rg.step = "0.5"; rg.value = cur;
            rg.oninput = function () { window.onVolSlider(ln.segment_id, parseFloat(rg.value)); };
            c3.appendChild(rg); tr.appendChild(c3);
            td('<span id="vollab_' + ln.segment_id + '">' + (cur > 0 ? "+" : "") + cur.toFixed(1) + " dB</span>");
            tbody.appendChild(tr);
        });
    };

    // THE single fade engine: glued to blocks, live during drag, honors overlap flags
    // DISABLED: this predates draw9() below (v4), which draws the same
    // cross-speaker fade indicator but correctly SKIPS same-speaker
    // neighbors (`if ((q.speaker...) === (seg.speaker...)) return;`). This
    // function never had that check, so it was flagging a line as
    // "faded/trimmed" just because another line by the SAME speaker started
    // after it -- not an actual overlap between two different speakers.
    // It also drew its fade box as a free-floating child of the LANE (not
    // clipped to the block, unlike draw9's), which is why it could render
    // on top of the green Arabic-audio-length overlay. Left as a no-op
    // rather than deleted, since schedule7/the renderTimeline wrap and the
    // (unrelated, still-needed) checkGenerateProgress wrap further below
    // both still reference it.
    var pending7 = false;
    function schedule7() { if (pending7) return; pending7 = true; requestAnimationFrame(function () { pending7 = false; draw7(); }); }
    function draw7() {
        return;
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData.length) return;
        wrap.querySelectorAll(".segFadeOv, .fadeOv7").forEach(function (f) { f.remove(); });
        Array.prototype.forEach.call(wrap.querySelectorAll("div"), function (d) {
            var bg = (d.style.background || "") + (d.style.backgroundImage || "");
            if (bg.indexOf("f59e0b") > -1 && d.style.pointerEvents === "none") d.remove();
        });
        var total = totalDuration > 0 ? totalDuration : Math.max.apply(null, segmentsData.map(function (s) { return s.end; }).concat([1]));
        var scale = (wrap.clientWidth || 900) / total;
        var act = segmentsData.filter(function (s) { return (s.arabic_text || "").trim(); });
        var divs = wrap.querySelectorAll("div");
        for (var bi = 0; bi < divs.length; bi++) {
            var b = divs[bi];
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") === -1 || st.indexOf("grab") === -1) continue;
            var num = parseInt(b.textContent, 10);
            if (!num || num < 1 || num > segmentsData.length) continue;
            var seg = segmentsData[num - 1];
            if (!seg || !(seg.arabic_text || "").trim()) continue;
            b.style.boxShadow = window.overlapAllowed[seg.segment_id] ? "inset 0 0 0 2px #22c55e" : "";
            var cs = seg.start + (segmentOffsets[seg.segment_id] || 0);
            var slot = seg.end - seg.start;
            var audioEnd = cs + Math.max((window._lineDurations || {})[seg.segment_id] || 0, slot);
            var boundary = total;
            act.forEach(function (q) {
                if (q.segment_id === seg.segment_id) return;
                if (window.overlapAllowed[q.segment_id]) return;
                var qs = q.start + (segmentOffsets[q.segment_id] || 0);
                if (qs > cs + 0.0001 && qs < boundary) boundary = qs;
            });
            var fadeFrom = boundary - 0.005;
            var ov = audioEnd - fadeFrom;
            var lane = b.parentElement; if (!lane) continue;
            var f = document.createElement("div");
            f.className = "fadeOv7";
            f.style.position = "absolute";
            f.style.top = b.offsetTop + "px";
            f.style.height = b.offsetHeight + "px";
            if (ov <= 0.02) f.style.display = "none";
            f.style.left = (b.offsetLeft + Math.max(0, (fadeFrom - cs) * scale)) + "px";
            f.style.width = Math.max(3, (Math.min(audioEnd, total) - fadeFrom) * scale) + "px";
            f.style.background = "repeating-linear-gradient(45deg,#f59e0b,#f59e0b 4px,#d97706 4px,#d97706 8px)";
            f.style.opacity = "0.9";
            f.style.borderRadius = "0 4px 4px 0";
            f.style.pointerEvents = "none";
            f.style.zIndex = "4";
            f.title = "Faded/trimmed in the final mix";
            lane.appendChild(f);
            if (!b.dataset.fadeHook7) {
                b.dataset.fadeHook7 = "1";
                new MutationObserver(schedule7).observe(b, { attributes: true, attributeFilter: ["style"] });
            }
        }
        if (!document.getElementById("timelineLegendFinal")) {
            var leg = document.createElement("div");
            leg.id = "timelineLegendFinal";
            leg.style.cssText = "display:flex;gap:16px;justify-content:flex-end;align-items:center;margin-top:6px;font-size:11px;color:#64748b;";
            leg.innerHTML = '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:#42a5f5;border-radius:3px;display:inline-block;"></span>kept</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:repeating-linear-gradient(45deg,#f59e0b,#f59e0b 3px,#d97706 3px,#d97706 6px);border-radius:3px;display:inline-block;"></span>faded / trimmed</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;border:2px solid #22c55e;border-radius:3px;display:inline-block;"></span>overlap allowed</span>';
            wrap.parentNode.insertBefore(leg, wrap.nextSibling);
        }
    }
    if (typeof renderTimeline === "function" && !window._fadeV7) {
        window._fadeV7 = true;
        var _rt7 = renderTimeline;
        renderTimeline = function () { var r = _rt7.apply(this, arguments); draw7(); return r; };
    }
    if (typeof checkGenerateProgress === "function" && !window._durWrap7) {
        window._durWrap7 = true;
        var _cg7 = checkGenerateProgress;
        checkGenerateProgress = async function () {
            await _cg7.apply(this, arguments);
            try {
                var r = await fetch("/api/progress/generate?t=" + Date.now() + "&job_id=" + encodeURIComponent(currentJobId || ""));
                var d = await r.json();
                if (d && d.status === "done" && d.result && Array.isArray(d.result.lines)) {
                    window._lineDurations = window._lineDurations || {};
                    d.result.lines.forEach(function (ln) { if (ln && ln.duration) window._lineDurations[ln.segment_id] = ln.duration; });
                }
            } catch (e) {}
        };
    }
})();

// ===== UI UPDATE v3 =====
(function () {
    window.addEventListener("click", function (e) { var a = e.target && e.target.closest ? e.target.closest('a[href^="/"]') : null; if (a) window._internalNav = true; }, true);
    if (typeof window.doLogout === "function" && !window._dlW3) { window._dlW3 = true; var _dl = window.doLogout; window.doLogout = function () { window._forceWarn = true; return _dl.apply(this, arguments); }; }
    function fixStep2() {
        document.querySelectorAll("button, a").forEach(function (b) {
            var tx = (b.textContent || "").trim();
            if (/^(⬇️?\s*)?(Export\s+)?(SRT|SBV)$/i.test(tx)) b.style.display = "none";
            if (/Import SRT\/SBV/i.test(tx)) b.textContent = "Import Eng. Subtitle";
        });
    }
    function fixLockAll() {
        document.querySelectorAll("#lockAllBtn2").forEach(function (b) { if (!b.closest("#segmentsTable thead")) b.remove(); });
        var thr = document.querySelector("#segmentsTable thead tr");
        if (!thr || document.querySelector("#segmentsTable thead #lockAllBtn2")) return;
        var ths = thr.querySelectorAll("th"), target = null;
        ths.forEach(function (th) { if (/actions/i.test(th.textContent || "")) target = th; });
        if (!target && ths.length) target = ths[ths.length - 1];
        if (!target) return;
        var b = document.createElement("button");
        b.id = "lockAllBtn2"; b.className = "action-btn"; b.textContent = "🔓"; b.title = "Lock / unlock ALL lines"; b.style.marginLeft = "6px";
        b.onclick = function () { var all = segmentsData.length > 0 && segmentsData.every(function (s) { return s.locked; }); segmentsData.forEach(function (s) { s.locked = !all; }); b.textContent = all ? "🔓" : "🔒"; renderTable(); notify("info", all ? "All lines unlocked." : "All lines locked."); };
        target.appendChild(b);
    }
    function fixVolume() {
        var thr = document.querySelector("#volumeTable thead tr");
        if (thr && !thr.dataset.v9) { thr.dataset.v9 = "1"; thr.innerHTML = "<th>#</th><th>Speaker</th><th>Line</th><th title='Unchecked = this line may be talked over; intruders are NOT faded'>No overlap</th><th title='Checked = let this line run into the silent gap before the next line (or, for the last line, to the end of the audio) instead of fading at its own original end'>Use silent gap</th><th title='How much this line may be sped up or slowed down to fit its slot'>Speed adjustment</th><th>▶ Orig</th><th>🔊 Dub</th><th>Original level</th><th style='min-width:130px'>Dub volume</th><th></th>"; }
        document.querySelectorAll("#volumeSection strong, #volumeSection span").forEach(function (el) { if (/Master trim/i.test(el.textContent || "")) el.textContent = (el.textContent || "").replace(/Master trim[^\(:]*/i, "Master volume"); });
    }
    function fixStep6() {
        document.querySelectorAll("button").forEach(function (b) {
            if (/Fine-?Tune Timeline/i.test((b.textContent || "").trim())) {
                var p = document.createElement("p"); p.className = "step-sub"; p.style.cssText = "font-weight:600;margin:10px 0 4px;"; p.textContent = "Fine-Tune Timeline";
                b.parentNode.insertBefore(p, b); b.remove();
            }
        });
        var rs = document.getElementById("resultSection"), ts = document.getElementById("timelineSection");
        // This runs 300 ms after ANY change anywhere on the page, and drawing the timeline is itself a change
        // on the page, so redrawing it unconditionally kept the timeline rebuilding itself every ~0.3 s (which
        // also destroyed the block being dragged). It is only redrawn now when what it shows has changed.
        if (rs && ts && !rs.classList.contains("hidden")) { ts.classList.remove("hidden"); if (typeof renderTimeline === "function" && !(window._tlUpToDate && window._tlUpToDate())) renderTimeline(); }
    }
    function fixDub() {
        var btn = null;
        document.querySelectorAll("#resultSection button, #mergeSection button, #videoResults button, #videoResults a").forEach(function (b) { if (/Dub Another Video/i.test(b.textContent || "")) btn = b; });
        if (!btn) {
            // The button lives inside the result area that is rebuilt after a merge and wiped by "Dub Another Video",
            // so it can be gone while results are showing. Make a fresh one whenever results are on screen.
            var rsx = document.getElementById("resultSection");
            if (!rsx || rsx.classList.contains("hidden")) return;
            btn = document.createElement("button");
            btn.className = "blue";
            btn.style.marginTop = "16px";
            btn.textContent = "\uD83C\uDD95 Dub Another Video";
            btn.onclick = function () {
                confirmResetSafe().then(function (ok) {
                    if (!ok) return;
                    resetWorkspace();
                    var fi = document.getElementById("audioFile"); if (fi) fi.value = "";
                    resetFileLabel();
                    window.scrollTo({ top: 0, behavior: "smooth" });
                    notify("info", "Workspace cleared. Upload your next video in Step 1.");
                });
            };
            rsx.appendChild(btn);
        }
        if (!btn) return;
        if (btn.style.background.indexOf("237, 108, 2") === -1 && btn.style.cssText.indexOf("#ed6c02") === -1) btn.style.cssText += ";background:#ed6c02;border-color:#ed6c02;color:#fff;font-weight:700;";
        var row = document.querySelector("#videoResults .download-buttons");
        if (row && btn.parentNode !== row) {
            var sep = document.createElement("span");
            sep.style.cssText = "width:1px;align-self:stretch;background:#cbd5e1;margin:0 12px;";
            row.style.display = "flex"; row.style.alignItems = "center";
            row.appendChild(sep); row.appendChild(btn);
            btn.style.marginLeft = "auto";
        }
    }
    // ---- autosave / restore session ----
    var SAVE_KEY = "lisan_workspace_v1";
    function saveWs() {
        try {
            if (!segmentsData.length) return;
            if (!window._lisanUid) return;      // do not keep anything on this browser before we know whose work it is
            localStorage.setItem(SAVE_KEY, JSON.stringify({
                uid: window._lisanUid,
                currentJobId: currentJobId, totalDuration: totalDuration, isVideoUpload: isVideoUpload,
                speech_removals: window.LisanSpeechRemoval ? LisanSpeechRemoval.projectData(currentJobId) : [],
                segments: segmentsData, originalSegments: originalSegments,
                speakerVoices: speakerVoices, speakerVoiceNames: speakerVoiceNames,
                speakerChoices: speakerChoices, clonedBySpeaker: clonedBySpeaker,
                customBySpeaker: window.customBySpeaker || {}, segmentOffsets: segmentOffsets,
                lipsyncWanted: window._lipsyncWantedAtUpload
            }));
        } catch (e) {}
    }
    function applyRestore(d) {
        segmentsData = d.segments; originalSegments = d.originalSegments || [];
        currentJobId = d.currentJobId || null; totalDuration = d.totalDuration || 0; isVideoUpload = !!d.isVideoUpload;
        if (window.LisanSpeechRemoval && Object.prototype.hasOwnProperty.call(d, "speech_removals")) LisanSpeechRemoval.remember(currentJobId, d.speech_removals || []);
        speakerVoices = d.speakerVoices || {}; speakerVoiceNames = d.speakerVoiceNames || {};
        speakerChoices = d.speakerChoices || {}; clonedBySpeaker = d.clonedBySpeaker || {};
        window.customBySpeaker = d.customBySpeaker || {}; segmentOffsets = d.segmentOffsets || {};
        if (typeof d.lipsyncWanted === "boolean") window._lipsyncWantedAtUpload = d.lipsyncWanted;
        renderTable(); if (typeof renderSpeakerVoices === "function") renderSpeakerVoices();
        ["editorSection", "voicesSection", "speakerVoicesSection", "generateSection"].forEach(function (id) { var el = document.getElementById(id); if (el) el.classList.remove("hidden"); });
        notify("info", "Restored your previous session from this browser. Checking whether your original file is still on the server...");
        // the server decides whether the original media is still there (see probeAndRevive below)
        if (typeof window._reviveProbe === "function") window._reviveProbe();
    }
    function restoreWs() {
        // Who is signed in? Needed both to tag what we save and to refuse another account's saved work.
        fetch("/api/user/info", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (u) {
            var uid = (u && !u.is_guest && u.uid) ? String(u.uid) : "";
            window._lisanUid = uid;
            if (!uid) return;
            try {
                if (segmentsData.length) return;
                var raw = localStorage.getItem(SAVE_KEY);
                if (!raw) return;
                var d = JSON.parse(raw);
                if (!d || !Array.isArray(d.segments) || !d.segments.length) return;
                // saved by a different account on this browser: never show it, and delete it
                if (d.uid && String(d.uid) !== uid) { localStorage.removeItem(SAVE_KEY); return; }
                applyRestore(d);
            } catch (e) {}
        }).catch(function () {});
    }
    setInterval(saveWs, 4000);
    window.addEventListener("beforeunload", saveWs);
    if (typeof window.renderTable === "function" && !window._saveWrapped) { window._saveWrapped = true; var _rt0 = window.renderTable; window.renderTable = function () { var r = _rt0.apply(this, arguments); saveWs(); return r; }; }
    setTimeout(restoreWs, 600);
    // ---- Step 2 edits flow to 5.5 + timeline, dragged positions preserved ----
    var prevStarts = {};
    function snap() { segmentsData.forEach(function (s) { prevStarts[s.segment_id] = s.start; }); }
    function onChg(e) {
        var inp = e.target;
        if (!inp || !inp.closest || !inp.closest("#segmentsTable")) return;
        var tr = inp.closest("tr"); if (!tr || !tr.parentNode) return;
        var i = Array.prototype.indexOf.call(tr.parentNode.children, tr);
        var seg = segmentsData[i]; if (!seg) return;
        var cell = inp.closest("td");
        var ci = cell ? Array.prototype.indexOf.call(tr.children, cell) : -1;
        if (ci === 2) { var prev = prevStarts[seg.segment_id]; if (typeof prev === "number") { var dlt = seg.start - prev; if (Math.abs(dlt) > 0.0001) segmentOffsets[seg.segment_id] = (segmentOffsets[seg.segment_id] || 0) - dlt; } }
        prevStarts[seg.segment_id] = seg.start;
        if (typeof renderTimeline === "function") renderTimeline();
        if (window._volumeLines && window._volumeLines.length && typeof window.buildVolumeTable === "function") window.buildVolumeTable(window._volumeLines);
        saveWs();
    }
    document.addEventListener("change", onChg, true);
    snap();
    // ---- FADE v8: fade is the block's own striped tail; cross-speaker only ----
    // DISABLED: draw9() below (v4, "fixed widths") replaced this with an
    // equivalent cross-speaker fade tail on a FIXED-width block. Both used to
    // run on every renderTimeline() AND both kept writing their own formula
    // into the block's own style.width -- draw8 grows the block to the real
    // audio duration, draw9 sizes it to the original text length. Since each
    // one's write is a mutation the other's MutationObserver (hook8/hook9)
    // is watching, they kept re-triggering each other forever: the block
    // (and the green Arabic-audio-length overlay, which reads the block's
    // live width) flickered between the two widths. Left as a no-op rather
    // than deleted, since sched8/hook8/the renderTimeline wrap below still
    // reference draw8() -- this keeps all of that harmless without touching
    // the unrelated fixStep2/fixLockAll/fixVolume/etc. in this same IIFE.
    function draw8() {
        return;
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData.length) return;
        wrap.querySelectorAll(".fadeFinal").forEach(function (f) { f.remove(); });
        Array.prototype.forEach.call(wrap.querySelectorAll("div"), function (d) {
            var st = d.getAttribute("style") || "";
            if (st.indexOf("repeating-linear-gradient") > -1 && !d.classList.contains("fadeFinal") && !(d.parentNode && (d.parentNode.getAttribute("style") || "").indexOf("cursor") > -1)) d.remove();
        });
        var total = totalDuration > 0 ? totalDuration : Math.max.apply(null, segmentsData.map(function (s) { return s.end; }).concat([1]));
        var scale = (wrap.clientWidth || 900) / total;
        var act = segmentsData.filter(function (s) { return (s.arabic_text || "").trim(); });
        var divs = wrap.querySelectorAll("div");
        for (var bi = 0; bi < divs.length; bi++) {
            var b = divs[bi];
            var bst = b.getAttribute("style") || "";
            if (bst.indexOf("cursor") === -1 || bst.indexOf("grab") === -1) continue;
            var num = parseInt(b.textContent, 10);
            if (!num || num < 1 || num > segmentsData.length) continue;
            var seg = segmentsData[num - 1];
            if (!seg || !(seg.arabic_text || "").trim()) continue;
            var off = segmentOffsets[seg.segment_id] || 0;
            var cs = seg.start + off;
            var slot = seg.end - seg.start;
            var dur = Math.max((window._lineDurations || {})[seg.segment_id] || 0, slot);
            var cap = Infinity;
            act.forEach(function (q) { if (q.segment_id !== seg.segment_id && (q.speaker || "Speaker 1") === (seg.speaker || "Speaker 1")) { var qs = q.start + (segmentOffsets[q.segment_id] || 0); if (qs > cs + 0.0001 && qs < cap) cap = qs; } });
            var visEnd = Math.min(cs + dur, cap);
            var limit = Infinity;
            act.forEach(function (q) {
                if (q.segment_id === seg.segment_id) return;
                if ((q.speaker || "Speaker 1") === (seg.speaker || "Speaker 1")) return;
                if (window.overlapAllowed && window.overlapAllowed[q.segment_id]) return;
                var qs = q.start + (segmentOffsets[q.segment_id] || 0);
                if (qs > cs + 0.0001 && qs < limit) limit = qs;
            });
            var blockWPx = Math.max(8, (visEnd - cs) * scale);
            var wStr = blockWPx + "px";
            if (b.style.width !== wStr) b.style.width = wStr;
            var want = (window.overlapAllowed && window.overlapAllowed[seg.segment_id]) ? "inset 0 0 0 2px #22c55e" : "";
            if (b.style.boxShadow !== want) b.style.boxShadow = want;
            if (limit === Infinity || cs + dur <= limit + 0.02) continue;
            var fadeLeftPx = Math.max(0, (limit - cs) * scale);
            if (fadeLeftPx >= blockWPx - 2) continue;
            var f = document.createElement("div");
            f.className = "fadeFinal";
            f.style.cssText = "position:absolute;top:0;height:100%;left:" + fadeLeftPx + "px;width:" + (blockWPx - fadeLeftPx) + "px;background:repeating-linear-gradient(45deg,#f59e0b,#f59e0b 4px,#d97706 4px,#d97706 8px);opacity:0.9;border-radius:0 4px 4px 0;pointer-events:none;";
            f.title = "Faded/trimmed in the final mix (runs into the next other-speaker line)";
            b.appendChild(f);
        }
        if (!document.getElementById("timelineLegendFinal")) {
            var leg = document.createElement("div");
            leg.id = "timelineLegendFinal";
            leg.style.cssText = "display:flex;gap:16px;justify-content:flex-end;align-items:center;margin-top:6px;font-size:11px;color:#64748b;";
            leg.innerHTML = '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:#42a5f5;border-radius:3px;display:inline-block;"></span>kept</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:repeating-linear-gradient(45deg,#f59e0b,#f59e0b 3px,#d97706 3px,#d97706 6px);border-radius:3px;display:inline-block;"></span>faded / trimmed</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;border:2px solid #22c55e;border-radius:3px;display:inline-block;"></span>overlap allowed</span>';
            wrap.parentNode.insertBefore(leg, wrap.nextSibling);
        }
    }
    var pend8 = false;
    function sched8() { if (pend8) return; pend8 = true; requestAnimationFrame(function () { pend8 = false; draw8(); }); }
    function hook8() {
        // DISABLED alongside draw8() above -- see that function's comment.
        // Left as a no-op (never installs the observer) rather than deleted,
        // since it's still called from the renderTimeline wrap below and
        // from the 300ms document-body watchdog further down.
        return;
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || typeof MutationObserver === "undefined") return;
        wrap.querySelectorAll("div").forEach(function (b) {
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") > -1 && st.indexOf("grab") > -1 && !b.dataset.hook8) { b.dataset.hook8 = "1"; new MutationObserver(sched8).observe(b, { attributes: true, attributeFilter: ["style"] }); }
        });
    }
    if (typeof renderTimeline === "function" && !window._fadeV8) {
        window._fadeV8 = true;
        var _rt8 = renderTimeline;
        renderTimeline = function () { var r = _rt8.apply(this, arguments); draw8(); hook8(); return r; };
    }
    function runAll() { fixStep2(); fixLockAll(); fixVolume(); fixStep6(); fixDub(); }
    runAll();
    var tmo = null;
    new MutationObserver(function () { clearTimeout(tmo); tmo = setTimeout(function () { runAll(); hook8(); }, 300); }).observe(document.body, { childList: true, subtree: true });
})();

// ===== UI UPDATE v4: pure collision timeline (fixed widths, connected fades only) =====
(function () {
    if (window._uiV4) return; window._uiV4 = true;
    function draw9() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData.length) return;
        var total = timelineSpan();
        var scale = (wrap.clientWidth || 900) / total;
        var act = segmentsData.filter(function (s) { return (s.arabic_text || "").trim(); });
        var divs = wrap.querySelectorAll("div");
        for (var bi = 0; bi < divs.length; bi++) {
            var b = divs[bi];
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") === -1 || st.indexOf("grab") === -1) continue;
            var num = parseInt(b.textContent, 10);
            if (!num || num < 1 || num > segmentsData.length) continue;
            var seg = segmentsData[num - 1];
            if (!seg || !(seg.arabic_text || "").trim()) continue;
            var off = segmentOffsets[seg.segment_id] || 0;
            var cs = seg.start + off;
            var slot = seg.end - seg.start;
            // Block width follows the English line length (same formula as the base
            // renderTimeline), not the Step 2 table's timespan -- this IIFE runs last
            // among the fade-overlay wrappers, so its own width assertion is what
            // actually sticks; keep `slot` below for the audio-duration/collision math,
            // which is about real time positions and is unaffected by visual width.
            var engLen = (seg.text || "").length;
            var slotPx = Math.max(8, sourceLineDuration(seg) * scale);
            var wStr = slotPx + "px";
            if (b.style.width !== wStr) b.style.width = wStr;
            var want = (window.overlapAllowed && window.overlapAllowed[seg.segment_id]) ? "inset 0 0 0 2px #22c55e" : "";
            if (b.style.boxShadow !== want) b.style.boxShadow = want;
            var dur = Math.max((window._lineDurations || {})[seg.segment_id] || 0, slot);
            var limit = Infinity;
            act.forEach(function (q) {
                if (q.segment_id === seg.segment_id) return;
                if ((q.speaker || "Speaker 1") === (seg.speaker || "Speaker 1")) return;
                if (window.overlapAllowed && window.overlapAllowed[q.segment_id]) return;
                var qs = q.start + (segmentOffsets[q.segment_id] || 0);
                if (qs > cs + 0.0001 && qs < limit) limit = qs;
            });
            // The striped tail is kept and updated in place: deleting and re-creating it on every mouse move
            // during a drag was a burst of page changes each frame, and every one of them woke up all the
            // page-wide watchers.
            var oldFade = b.querySelector(".fadeFinal");
            if (limit === Infinity || cs + dur <= limit + 0.02) { if (oldFade) oldFade.remove(); continue; }
            var fadeLeft = Math.max(0, (limit - cs) * scale);
            if (fadeLeft >= slotPx - 2) { if (oldFade) oldFade.remove(); continue; }
            if (oldFade) {
                var fl = fadeLeft + "px", fw = (slotPx - fadeLeft) + "px";
                if (oldFade.style.left !== fl) oldFade.style.left = fl;
                if (oldFade.style.width !== fw) oldFade.style.width = fw;
                continue;
            }
            var f = document.createElement("div");
            f.className = "fadeFinal";
            f.style.cssText = "position:absolute;top:0;height:100%;left:" + fadeLeft + "px;width:" + (slotPx - fadeLeft) + "px;background:repeating-linear-gradient(45deg,#f59e0b,#f59e0b 4px,#d97706 4px,#d97706 8px);opacity:0.9;border-radius:0 4px 4px 0;pointer-events:none;";
            f.title = "Faded/trimmed in the final mix (runs into the next other-speaker line)";
            b.appendChild(f);
        }
        if (!document.getElementById("timelineLegendFinal")) {
            var leg = document.createElement("div");
            leg.id = "timelineLegendFinal";
            leg.style.cssText = "display:flex;gap:16px;justify-content:flex-end;align-items:center;margin-top:6px;font-size:11px;color:#64748b;";
            leg.innerHTML = '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:#42a5f5;border-radius:3px;display:inline-block;"></span>kept</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:repeating-linear-gradient(45deg,#f59e0b,#f59e0b 3px,#d97706 3px,#d97706 6px);border-radius:3px;display:inline-block;"></span>faded / trimmed</span><span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;border:2px solid #22c55e;border-radius:3px;display:inline-block;"></span>overlap allowed</span>';
            wrap.parentNode.insertBefore(leg, wrap.nextSibling);
        }
    }
    var pend = false;
    function sched9() { if (pend) return; pend = true; requestAnimationFrame(function () { pend = false; draw9(); }); }
    function hook9() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || typeof MutationObserver === "undefined") return;
        wrap.querySelectorAll("div").forEach(function (b) {
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") > -1 && st.indexOf("grab") > -1 && !b.dataset.hook9) {
                b.dataset.hook9 = "1";
                new MutationObserver(sched9).observe(b, { attributes: true, attributeFilter: ["style"] });
            }
        });
    }
    if (typeof renderTimeline === "function") {
        var _rt = renderTimeline;
        renderTimeline = function () { var r = _rt.apply(this, arguments); draw9(); hook9(); return r; };
    }
})();

// ===== UI UPDATE v5: remove stray lock-all button beside Step 2 title, keep the header one =====
(function () {
    if (window._uiV5) return; window._uiV5 = true;
    function isStrayLock(b) {
        if (!b || b.tagName !== "BUTTON") return false;
        if (b.closest("#segmentsTable thead")) return false;           // keep the header one
        var id = (b.id || "") + " " + (b.className || "");
        var tx = (b.textContent || "").trim();
        var ti = (b.title || "");
        return (/lockAll/i.test(id)) || ((tx === "\uD83D\uDD13" || tx === "\uD83D\uDD12") && /lock/i.test(ti) && !b.classList.contains("action-btn"));
    }
    function killStray() {
        document.querySelectorAll("button").forEach(function (b) { if (isStrayLock(b)) b.remove(); });
    }
    // Block the old injector at the door: swallow buttons appended to the Step 2 heading
    function shieldHeading() {
        var h = document.querySelector("#editorSection h3");
        if (h && !h._lockShield) {
            h._lockShield = true;
            var orig = h.appendChild.bind(h);
            h.appendChild = function (n) { if (n && n.tagName === "BUTTON") return n; return orig(n); };
        }
    }
    killStray(); shieldHeading();
    var rounds = 0;
    var iv = setInterval(function () { killStray(); shieldHeading(); if (++rounds > 30) clearInterval(iv); }, 1200);
    new MutationObserver(function () { killStray(); }).observe(document.body, { childList: true, subtree: true });
})();

// ===== UI UPDATE v6: clear saved workspace on logout (fresh start after proper logout) =====
(function () {
    if (window._uiV6) return; window._uiV6 = true;
    var KEYS = ["lisan_workspace_v1"];
    function clearWs() {
        try { KEYS.forEach(function (k) { localStorage.removeItem(k); }); } catch (e) {}
    }
    // Wrap doLogout whenever it exists
    function wrapLogout() {
        if (typeof window.doLogout === "function" && !window.doLogout._v6) {
            var orig = window.doLogout;
            window.doLogout = function () { clearWs(); return orig.apply(this, arguments); };
            window.doLogout._v6 = true;
        }
    }
    wrapLogout();
    var iv = setInterval(function () { wrapLogout(); }, 1500);
    setTimeout(function () { clearInterval(iv); }, 30000);
    // Fallback 1: catch logout clicks even if they bypass doLogout
    document.addEventListener("click", function (e) {
        var el = e.target && e.target.closest ? e.target.closest("button, a") : null;
        if (!el) return;
        var tx = (el.textContent || "").trim().toLowerCase();
        var id = (el.id || "").toLowerCase();
        if (id.indexOf("logout") > -1 || /log ?out|sign ?out|تسجيل الخروج/.test(tx)) clearWs();
    }, true);
    // Fallback 2: catch direct calls to the logout API
    if (!window._fetchV6) {
        window._fetchV6 = true;
        var _f = window.fetch;
        window.fetch = function (url, opts) {
            try { if (String(url).indexOf("/api/logout") > -1) clearWs(); } catch (e) {}
            return _f.apply(this, arguments);
        };
    }
})();

// ===== UI UPDATE v7: no leave-popup inside profile, Help/Usage in new tabs, server-revive restore =====
(function () {
    if (window._uiV7) return; window._uiV7 = true;

    // If a saved job exists, restore should wait for the server probe before claiming media is gone
    try {
        var raw = localStorage.getItem("lisan_workspace_v1");
        if (raw && JSON.parse(raw).currentJobId) window._revivePending = true;
    } catch (e) {}

    // 1) beforeunload gatekeeper (capture phase runs before older listeners)
    window.addEventListener("beforeunload", function (e) {
        var generating = false;
        try { generating = !!window.generatePollTimer || !!window._mergeRunning || !!window._mergePollTimer; } catch (err) {}
        var internal = window._internalNav && !window._forceWarn;
        if ((internal && !generating) || (!generating && !window._forceWarn)) { e.stopImmediatePropagation(); return; }
        e.returnValue = "";
    }, true);
    document.addEventListener("click", function (e) {
        var a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
        if (a) { var h = a.getAttribute("href") || ""; if (h.charAt(0) === "/" && h.indexOf("//") !== 0) window._internalNav = true; }
    }, true);

    // 2) Help & Usage open in NEW tabs: the working page never unloads
    document.addEventListener("click", function (e) {
        var el = e.target && e.target.closest ? e.target.closest("a,button") : null;
        if (!el) return;
        var href = (el.getAttribute && el.getAttribute("href")) || "";
        var tx = (el.textContent || "").trim();
        var target = null;
        if (href === "/help") target = "/help";
        else if (href === "/account" || /usage|account|النقاط|الاستخدام/i.test(tx)) target = "/account";
        if (!target) return;
        if (el.tagName === "A" && el.getAttribute("target") === "_blank") return;
        e.preventDefault(); e.stopPropagation();
        window.open(target, "_blank", "noopener");
    }, true);

    // 3) After a restore: ask the server whether the original media of the restored job is still there
    //    (it is kept about 6 hours). Present -> everything works as before. Gone -> the same "attach your
    //    file again" state as a loaded project file, so choosing the file attaches it instead of starting over.
    function probeAndRevive() {
        window._revivePending = false;
        var jid = (typeof currentJobId !== "undefined") ? currentJobId : null;
        function noMedia() {
            workspaceHasMedia = false; projectWasLoaded = true;
            if (typeof showMediaBanner === "function") showMediaBanner();
            var am = document.getElementById("attachMediaSection"); if (am) am.classList.remove("hidden");
            notify("info", "Your last media is no longer on the server (it is kept for about 6 hours). Choose the original file again to continue; your text and settings are kept.");
        }
        if (!jid) { noMedia(); return; }
        fetch("/api/job_status?job_id=" + encodeURIComponent(jid), { credentials: "same-origin" })
            .then(function (r) { return r.ok ? r.json() : (r.status === 404 ? { media: false } : null); })
            .then(function (d) {
                if (!d) return;                       // could not ask: leave everything as it is
                if (!d.media) { noMedia(); return; }
                workspaceHasMedia = true;
                if (typeof hideMediaBanner === "function") hideMediaBanner();
                notify("success", "Your session is back, including the original file.");
                if (d.generated) {
                    window._mediaAlive = true;
                    if (typeof window.checkGenerateProgress === "function") { try { window.checkGenerateProgress(); } catch (err) {} }
                }
            })
            .catch(function () {});
    }
    window._reviveProbe = probeAndRevive;
})();



// ===== AUTO-STRETCH TIMELINE ON WINDOW RESIZE =====
(function() {
    let resizeTimer;
    window.addEventListener('resize', function() {
        clearTimeout(resizeTimer);
        // Wait 200ms after user stops resizing to prevent lag
        resizeTimer = setTimeout(function() {
            if (typeof renderTimeline === 'function') {
                renderTimeline();
            }
        }, 200);
    });
})();

// ===== Mobile block overlay (#mobileBlockOverlay in index.html) =====
// Below the 768px breakpoint the page is blurred/masked with a message
// telling the user to open Lisan AI on a computer -- the editing tools
// (especially Step 2's tables) don't work on a phone screen. "Continue
// anyway" is an escape hatch for a user who insists; the choice is
// remembered only for this browser tab's session (sessionStorage), not
// persisted across visits, so returning next time shows the overlay again.
(function () {
    var overlay = document.getElementById("mobileBlockOverlay");
    if (!overlay) return;
    var KEY = "lisan_mobile_block_dismissed";
    try {
        if (sessionStorage.getItem(KEY) === "1") {
            overlay.classList.add("dismissed");
        }
    } catch (e) { /* sessionStorage unavailable -- overlay just stays shown */ }
    var dismiss = document.getElementById("mobileBlockDismiss");
    if (dismiss) {
        dismiss.addEventListener("click", function (e) {
            e.preventDefault();
            overlay.classList.add("dismissed");
            try { sessionStorage.setItem(KEY, "1"); } catch (e2) { /* ignore */ }
        });
    }
})();

// ===== Floating quick-nav between steps (hover the edge tab to jump) =====
(function () {
    if (document.getElementById("stepNavWidget")) return;

    // Each step has its English and its Arabic name; the panel shows the one for the language chosen in the app (window.currentLang).
    var STEPS = [
        { id: "step1Card", label: "1 · Upload", ar: "١ · رفع الملف" },
        { id: "editorSection", label: "2 · Edit Segments", ar: "٢ · تحرير المقاطع" },
        { id: "voicesSection", label: "3 · Voice Cloning", ar: "٣ · استنساخ الأصوات" },
        { id: "cloneAnalysisSection", label: "3.5 · Choose Speakers", ar: "٣٫٥ · اختيار المتحدثين" },
        { id: "speakerVoicesSection", label: "4 · Speaker Voices", ar: "٤ · أصوات المتحدثين" },
        { id: "generateSection", label: "5 · Generate Audio", ar: "٥ · توليد الصوت" },
        { id: "resultSection", label: "6 · Final Result", ar: "٦ · النتيجة النهائية" },
        { id: "lipsyncSection", label: "7 · Lip-Sync", ar: "٧ · مزامنة الشفاه" }
    ];
    function navAr() { return window.currentLang === "ar" || (window.currentLang === undefined && document.documentElement.lang === "ar"); }

    var widget = document.createElement("div");
    widget.id = "stepNavWidget";

    var panel = document.createElement("div");
    panel.id = "stepNavPanel";

    var handle = document.createElement("div");
    handle.id = "stepNavHandle";
    handle.textContent = "☰";
    handle.title = "Jump to a step";
    function titleNow() { handle.title = navAr() ? "انتقل إلى خطوة" : "Jump to a step"; }

    widget.appendChild(panel);
    widget.appendChild(handle);
    document.body.appendChild(widget);

    function refreshPanel() {
        titleNow();
        panel.innerHTML = "";
        var any = false;
        STEPS.forEach(function (s) {
            var el = document.getElementById(s.id);
            if (!el || el.classList.contains("hidden")) return;
            any = true;
            var a = document.createElement("a");
            a.textContent = navAr() ? s.ar : s.label;
            a.dataset.i18n = "-1";                  // already in the right language: the page translator must leave it alone
            a.onclick = function () { el.scrollIntoView({ behavior: "smooth", block: "start" }); };
            panel.appendChild(a);
        });
        if (!any) {
            var p = document.createElement("span");
            p.style.cssText = "font-size:12px;color:#6b7280;padding:4px 6px;";
            p.textContent = navAr() ? "لا توجد خطوات لعرضها بعد." : "No steps to show yet.";
            p.dataset.i18n = "-1";
            panel.appendChild(p);
        }
    }

    widget.addEventListener("mouseenter", refreshPanel);
    refreshPanel();
})();

// ===== TIMELINE: Arabic-text tooltips + playhead marker synced to the results player =====
(function () {
    if (window._timelineTipPlayheadV1) return; window._timelineTipPlayheadV1 = true;

    // --- Arabic text tooltip on each segment block ---
    function applySegmentTooltips() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData || !segmentsData.length) return;
        var divs = wrap.querySelectorAll("div");
        for (var i = 0; i < divs.length; i++) {
            var b = divs[i];
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") === -1 || st.indexOf("grab") === -1) continue;
            var num = parseInt(b.textContent, 10);
            if (!num || num < 1 || num > segmentsData.length) continue;
            var seg = segmentsData[num - 1];
            if (!seg) continue;
            var txt = (seg.arabic_text || "").trim();
            b.title = txt ? ("Line " + num + ": " + txt) : ("Line " + num + ": drag to shift");
        }
    }

    // --- Player built into the timeline: play/pause button, time read-out and a red marker with a
    //     triangle handle that can be dragged (or the ruler clicked) to jump anywhere, like a real player.
    //     The Step 6 <audio> element is still the one that plays (it is just hidden); everything else
    //     in the app that reloads or reads it keeps working unchanged. ---
    function player() { return document.querySelector("#audioResults audio"); }
    function timelineScale() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData || !segmentsData.length) return null;
        var total = timelineSpan();
        return { wrap: wrap, scale: (wrap.clientWidth || 900) / total, width: wrap.clientWidth || 900 };
    }
    function fmtTime(t) {
        t = Math.max(0, t || 0);
        var m = Math.floor(t / 60), sec = t - m * 60;
        return m + ":" + (sec < 10 ? "0" : "") + sec.toFixed(1);
    }
    function ensurePlayhead(wrap) {
        var m = document.getElementById("timelinePlayhead");
        if (!m) {
            m = document.createElement("div");
            m.id = "timelinePlayhead";
            var h = document.createElement("div");
            h.className = "tl-ph-handle"; h.id = "tlPhHandle";
            h.setAttribute("role", "slider"); h.setAttribute("aria-label", "Playback position"); h.tabIndex = 0;
            h.addEventListener("pointerdown", startDrag);
            h.addEventListener("keydown", function (e) {
                var au = player(); if (!au) return;
                var step = e.shiftKey ? 5 : 1;
                if (e.key === "ArrowRight") { e.preventDefault(); seekTo(au.currentTime + step); }
                else if (e.key === "ArrowLeft") { e.preventDefault(); seekTo(au.currentTime - step); }
                else if (e.key === " " || e.key === "Enter") { e.preventDefault(); togglePlay(); }
            });
            m.appendChild(h);
        }
        if (m.parentNode !== wrap) wrap.appendChild(m);
        return m;
    }
    function setPos(g, t) {
        var m = ensurePlayhead(g.wrap);
        var x = Math.max(0, Math.min(t * g.scale, g.width));
        m.style.left = x + "px"; m.style.display = "block";
        var h = m.firstChild;
        // keep the whole triangle visible at both ends of the ruler
        var hl = Math.max(0, Math.min(x - 9, g.width - 18));
        h.style.left = (hl - (x - 1)) + "px";
    }
    var dragging = false, phRaf = null, lastLang = null;
    var timeNode = null;
    function setText(el, txt) {
        // character-data edits only: the page-wide DOM watchdog listens for child additions/removals, so a
        // text node that is updated in place never wakes it (this runs several times a second while playing).
        if (!el) return;
        var n = el.firstChild;
        if (!n || n.nodeType !== 3) { el.textContent = txt; return; }
        if (n.nodeValue !== txt) n.nodeValue = txt;
    }
    function syncTransport() {
        var au = player(), btn = document.getElementById("tlPlay"), tm = document.getElementById("tlTime");
        var ar = window.currentLang === "ar";
        if (btn) {
            var playing = !!(au && !au.paused && !au.ended);
            btn.disabled = !au;
            btn.classList.toggle("playing", playing);
            var lab = playing ? (ar ? "إيقاف مؤقت" : "Pause") : (ar ? "تشغيل" : "Play");
            if (btn.getAttribute("aria-label") !== lab) btn.setAttribute("aria-label", lab);
        }
        var dur = au && isFinite(au.duration) ? au.duration : 0;
        setText(tm, fmtTime(au ? au.currentTime : 0) + " / " + fmtTime(dur));
        if (lastLang !== ar) {
            lastLang = ar;
            var ti = document.getElementById("tlTitle");
            if (ti) setText(ti, ar ? "المشغّل والخط الزمني" : "Player & Fine-Tune Timeline");
        }
        var m = document.getElementById("tlPhHandle");
        if (m) { m.setAttribute("aria-valuemin", "0"); m.setAttribute("aria-valuemax", String(Math.round(dur))); m.setAttribute("aria-valuenow", String(Math.round(au ? au.currentTime : 0))); }
    }
    function syncPlayhead() {
        var g = timelineScale(), au = player();
        if (!g) return;
        if (!dragging) setPos(g, au ? au.currentTime : 0);
    }
    function tick() {
        syncPlayhead(); syncTransport();
        var au = player();
        if (au && !au.paused && !au.ended) phRaf = requestAnimationFrame(tick); else phRaf = null;
    }
    function kick() { if (!phRaf) phRaf = requestAnimationFrame(tick); }
    function togglePlay() {
        var au = player(); if (!au) return;
        if (au.paused || au.ended) { var pr = au.play(); if (pr && pr.catch) pr.catch(function () {}); } else au.pause();
    }
    function seekTo(t) {
        var au = player(), g = timelineScale(); if (!au || !g) return;
        var dur = isFinite(au.duration) && au.duration > 0 ? au.duration : g.width / g.scale;
        t = Math.max(0, Math.min(t, dur));
        try { au.currentTime = t; } catch (e) {}
        setPos(g, t); syncTransport();
    }
    function seekFromX(clientX) {
        var g = timelineScale(); if (!g) return;
        seekTo((clientX - g.wrap.getBoundingClientRect().left) / g.scale);
    }
    function startDrag(e) {
        if (e.button !== undefined && e.button !== 0) return;
        var g = timelineScale(); if (!g || !player()) return;
        e.preventDefault(); e.stopPropagation();
        dragging = true; g.wrap.classList.add("tl-dragging");
        var target = e.currentTarget;
        try { if (e.pointerId !== undefined && target.setPointerCapture) target.setPointerCapture(e.pointerId); } catch (err) {}
        seekFromX(e.clientX);
        function move(ev) { seekFromX(ev.clientX); }
        function up() {
            dragging = false; g.wrap.classList.remove("tl-dragging");
            document.removeEventListener("pointermove", move); document.removeEventListener("pointerup", up); document.removeEventListener("pointercancel", up);
            syncPlayhead();
        }
        document.addEventListener("pointermove", move); document.addEventListener("pointerup", up); document.addEventListener("pointercancel", up);
    }
    function hookRuler() {
        var wrap = document.getElementById("timelineWrap");
        var ruler = wrap && wrap.querySelector(".tl-ruler");
        if (ruler && !ruler.dataset.seekHooked) {
            ruler.dataset.seekHooked = "1";
            ruler.addEventListener("pointerdown", startDrag);
        }
    }
    function hookAudio(au) {
        if (!au || au.dataset.playheadHooked) return;
        au.dataset.playheadHooked = "1";
        ["play", "playing"].forEach(function (n) { au.addEventListener(n, function () { syncTransport(); kick(); }); });
        ["pause", "ended", "seeked", "seeking", "timeupdate", "loadedmetadata", "durationchange", "emptied", "loadeddata"].forEach(function (n) {
            au.addEventListener(n, function () { syncTransport(); syncPlayhead(); });
        });
    }
    function scanForPlayer() {
        var au = player();
        if (au) hookAudio(au);
        syncTransport(); syncPlayhead();
    }
    var playBtn = document.getElementById("tlPlay");
    if (playBtn) playBtn.addEventListener("click", togglePlay);
    scanForPlayer();
    var audioResultsEl = document.getElementById("audioResults");
    if (audioResultsEl && typeof MutationObserver !== "undefined") {
        new MutationObserver(scanForPlayer).observe(audioResultsEl, { childList: true, subtree: true });
    }
    window.addEventListener("resize", function () { syncPlayhead(); });

    // Both the tooltip pass and the marker need to run after every timeline render (renderTimeline wipes
    // #timelineWrap's contents each time).
    if (typeof renderTimeline === "function") {
        var _rtTipPh = renderTimeline;
        renderTimeline = function () {
            var r = _rtTipPh.apply(this, arguments);
            applySegmentTooltips();
            hookRuler();
            var g = timelineScale();
            if (g) { var au = player(); if (au) hookAudio(au); setPos(g, au ? au.currentTime : 0); }
            syncTransport();
            return r;
        };
    }
})();

// ===== TIMELINE: overlay showing each line's actual Arabic audio duration =====
// vs its slot — the timeline block's own width is always the segment's
// original slot (end - start). This draws ONE continuous bar per line: it
// starts aligned with the block's own left edge, is tinted lighter for
// however much of the slot the actually-generated Arabic audio fills, and,
// only when the audio is LONGER than the slot, continues past the block's
// right edge in a darker shade for the extra length — a single element, not
// two separate pieces, so there is nothing that can visually double up.
// Only appears once a line has been generated (needs window._lineDurations,
// populated after Step 5 Generate completes).
(function () {
    if (window._timelineDubDurationV2) return; window._timelineDubDurationV2 = true;
    // A stray element from the earlier two-piece version (dubDurFill /
    // dubDurOverflow) would be exactly the "doubled" look reported — make
    // sure none linger from before this rewrite.
    document.querySelectorAll(".dubDurFill, .dubDurOverflow").forEach(function (el) { el.remove(); });

    // Bars are kept and UPDATED in place (never blindly removed + recreated)
    // whenever the numbers haven't actually changed. renderTimeline() gets
    // re-invoked constantly for unrelated reasons (any DOM change anywhere
    // on the page retriggers a 300ms watchdog that calls it again), and a
    // blind remove-then-recreate every single time was itself a DOM mutation
    // that retriggered that same watchdog. Only touching the DOM when a
    // value actually differs breaks that loop.
    window._dubOverlayNodes = window._dubOverlayNodes || {};
    function drawDubDurationOverlay() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData || !segmentsData.length) return;
        if (window._hideArabicDubOverlay) {
            // Toggle is off -- drop any bars/legend already drawn and stop.
            Object.keys(window._dubOverlayNodes).forEach(function (sid) {
                try { window._dubOverlayNodes[sid].remove(); } catch (e) {}
                delete window._dubOverlayNodes[sid];
            });
            var leg0 = document.getElementById("timelineLegendDub");
            if (leg0) leg0.remove();
            return;
        }
        var total = timelineSpan();
        var scale = (wrap.clientWidth || 900) / total;
        var divs = wrap.querySelectorAll("div");
        var any = false;
        var seen = {};
        for (var i = 0; i < divs.length; i++) {
            var b = divs[i];
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") === -1 || st.indexOf("grab") === -1) continue;
            var num = parseInt(b.textContent, 10);
            if (!num || num < 1 || num > segmentsData.length) continue;
            var seg = segmentsData[num - 1];
            if (!seg || !(seg.arabic_text || "").trim()) continue;
            var dubDur = (window._lineDurations || {})[seg.segment_id] || 0;
            if (dubDur <= 0) continue;
            var lane = b.parentElement;
            if (!lane) continue;
            any = true;
            seen[seg.segment_id] = true;
            var slot = Math.max(seg.end - seg.start, 0.01);
            var blockW = b.offsetWidth || Math.max(8, slot * scale);
            var totalPx = Math.max(blockW, dubDur * scale);
            var hasOverflow = (totalPx - blockW) > 1;
            // Arabic shorter than the block: the green bar is only as long as the Arabic audio; the blue left over after it is silence.
            var shortArabic = !hasOverflow && (blockW - dubDur * scale) > 2;
            if (!hasOverflow) totalPx = shortArabic ? Math.max(3, dubDur * scale) : blockW;

            var bar = window._dubOverlayNodes[seg.segment_id];
            if (bar && (!bar.isConnected || bar.parentNode !== lane)) {
                try { bar.remove(); } catch (e) {}
                bar = null;
            }
            if (!bar) {
                bar = document.createElement("div");
                bar.className = "dubDurBar";
                bar.style.cssText = "position:absolute;pointer-events:none;z-index:3;border-radius:0 4px 4px 0;";
                lane.appendChild(bar);
                window._dubOverlayNodes[seg.segment_id] = bar;
            }
            var topStr = b.offsetTop + "px", hStr = b.offsetHeight + "px", leftStr = b.offsetLeft + "px", wStr = totalPx + "px";
            if (bar.style.top !== topStr) bar.style.top = topStr;
            if (bar.style.height !== hStr) bar.style.height = hStr;
            if (bar.style.left !== leftStr) bar.style.left = leftStr;
            if (bar.style.width !== wStr) bar.style.width = wStr;
            var bg;
            if (hasOverflow) {
                var pct = Math.max(0, Math.min(100, (blockW / totalPx) * 100));
                var p1 = Math.max(0, pct - 0.4).toFixed(2), p2 = Math.min(100, pct + 0.4).toFixed(2);
                bg = "linear-gradient(90deg, rgba(34,197,94,0.35) 0%, rgba(34,197,94,0.35) " + p1 + "%, #15803d " + p1 + "%, #15803d " + p2 + "%, rgba(34,197,94,0.6) " + p2 + "%, rgba(34,197,94,0.6) 100%)";
            } else {
                bg = shortArabic ? "rgba(34,197,94,0.55)" : "rgba(34,197,94,0.35)";
            }
            if (bar.style.background !== bg) bar.style.background = bg;
            var radStr = shortArabic ? "4px" : "0 4px 4px 0";
            if (bar.style.borderRadius !== radStr) bar.style.borderRadius = radStr;
            var ar = window.currentLang === "ar";
            var durationText = dubDur.toFixed(2), slotText = slot.toFixed(2);
            var title = ar
                ? "الصوت العربي: " + durationText + " ثانية — " + (shortArabic ? "أقصر من المقطع الأصلي" : hasOverflow ? "أطول من المقطع الأصلي" : "يناسب المقطع الأصلي") + " (المدة الأصلية " + slotText + " ثانية)."
                : "Arabic audio: " + durationText + "s — " + (shortArabic ? "shorter than the original line" : hasOverflow ? "longer than the original line" : "fits the original line") + " (original slot " + slotText + "s).";
            if (bar.title !== title) bar.title = title;
        }
        // Drop overlay bars for segments that no longer qualify (deleted,
        // no longer generated, etc.) so they don't linger.
        Object.keys(window._dubOverlayNodes).forEach(function (sid) {
            if (seen[sid]) return;
            try { window._dubOverlayNodes[sid].remove(); } catch (e) {}
            delete window._dubOverlayNodes[sid];
        });
        if (any && !document.getElementById("timelineLegendDub")) {
            var leg = document.createElement("div");
            leg.id = "timelineLegendDub";
            leg.style.cssText = "display:flex;gap:16px;justify-content:flex-end;align-items:center;margin-top:4px;font-size:11px;color:#64748b;";
            leg.innerHTML = '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:16px;height:12px;background:linear-gradient(90deg, rgba(34,197,94,0.55) 0 60%, rgba(34,197,94,0.15) 60% 100%);border:1px solid #15803d;border-radius:3px;display:inline-block;"></span>Arabic audio length</span>'
                + '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:rgba(34,197,94,0.55);border:1px dashed #15803d;border-radius:3px;display:inline-block;"></span>Arabic audio runs past its slot</span>'
                + '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:#42a5f5;border:1px dotted #0f172a;border-radius:3px;display:inline-block;"></span>blue after the green = silence (Arabic ends early)</span>'
                + '<span style="display:inline-flex;align-items:center;gap:5px;"><span style="width:12px;height:12px;background:#42a5f5;outline:2px solid #f59e0b;outline-offset:-2px;border-radius:3px;display:inline-block;"></span>moved over 1 s from the original</span>';
            var after = document.getElementById("timelineLegendFinal") || wrap;
            if (after && after.parentNode) after.parentNode.insertBefore(leg, after.nextSibling);
        }
    }

    // Live drag-sync: the block's own left/width update instantly during a
    // drag (mousemove writes box.style.left directly, without a full
    // renderTimeline() call). The bar is a SIBLING of the block (never a
    // child — the block clips its children, which would cut off the part
    // that runs past its edge), so it needs an explicit redraw to track the
    // block while dragging. This watches each block's style attribute and
    // redraws on every animation frame while a drag is in progress — the
    // same pattern already used above for the fade-overlay hooks (hook8/
    // hook9 + sched8/sched9). drawDubDurationOverlay() never writes to a
    // block's own style, so there's no feedback-loop risk.
    var pendDub = false;
    function scheduleDubDraw() {
        if (pendDub) return;
        pendDub = true;
        requestAnimationFrame(function () { pendDub = false; drawDubDurationOverlay(); });
    }
    function hookDubBlocks() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || typeof MutationObserver === "undefined") return;
        wrap.querySelectorAll("div").forEach(function (b) {
            var st = b.getAttribute("style") || "";
            if (st.indexOf("cursor") > -1 && st.indexOf("grab") > -1 && !b.dataset.hookDub) {
                b.dataset.hookDub = "1";
                new MutationObserver(scheduleDubDraw).observe(b, { attributes: true, attributeFilter: ["style"] });
            }
        });
    }

    if (typeof renderTimeline === "function") {
        var _rtDub = renderTimeline;
        renderTimeline = function () {
            var r = _rtDub.apply(this, arguments);
            drawDubDurationOverlay();
            hookDubBlocks();
            return r;
        };
    }
})();

// ===== SAVED VOICES: reusable cloned voices from the account's voice =====
// library (task #61, 2026-09-27). Adds each of the logged-in user's saved
// voices (see /api/my_voices -- the account page's "Voices" tab) as an
// extra option in the Step 4 per-speaker dropdown, alongside the "Cloned
// voice (from video)" / custom-voice options already injected by the
// patches above. Written as one more wrap of applyChoice/renderSpeakerVoices,
// same pattern those earlier patches use (capture the current function,
// call through to it, layer the new behavior on top) -- this never
// touches the original implementations or any earlier wrap, so it can't
// break what they already do; placed at the very end of the file so it
// always wraps whatever those functions have already become by the time
// this runs, on page load.
(function () {
    window.savedVoices = window.savedVoices || [];
    window._savedVoicesLoaded = false;

    function ensureSavedVoices() {
        if (window._savedVoicesLoaded) return Promise.resolve();
        // Set before the fetch resolves -- a slow or failed request must
        // not be re-fired on every single render call while it's still in
        // flight (renderSpeakerVoices can be called many times in a row).
        window._savedVoicesLoaded = true;
        return fetch("/api/my_voices")
            .then(function (r) { return r.json(); })
            .then(function (data) { window.savedVoices = (!data.error && data.voices) ? data.voices : []; })
            .catch(function () { window.savedVoices = []; });
    }

    if (typeof applyChoice === "function" && !window._acWrapSaved) {
        window._acWrapSaved = true;
        var _acSaved = applyChoice;
        applyChoice = function (name) {
            var choice = speakerChoices[name] || "";
            if (choice.indexOf("saved:") === 0) {
                var vid = choice.slice(6);
                var v = (window.savedVoices || []).filter(function (x) { return x.elevenlabs_voice_id === vid; })[0];
                speakerVoices[name] = vid;
                speakerVoiceNames[name] = "🎙️ " + (v ? v.name : "Saved voice");
                return;
            }
            return _acSaved.apply(this, arguments);
        };
    }

    if (typeof renderSpeakerVoices === "function" && !window._rsvWrapSaved) {
        window._rsvWrapSaved = true;
        var _rsvSaved = renderSpeakerVoices;
        renderSpeakerVoices = function () {
            var p = _rsvSaved.apply(this, arguments);
            var addOptions = function () {
                if (!window.savedVoices || !window.savedVoices.length) return;
                document.querySelectorAll("#speakerVoicesTable tbody tr").forEach(function (row) {
                    var name = (row.cells[0] || {}).textContent || "";
                    var sel = row.querySelector("select");
                    if (!sel) return;
                    window.savedVoices.forEach(function (v) {
                        var val = "saved:" + v.elevenlabs_voice_id;
                        if (sel.querySelector('option[value="' + val + '"]')) return;
                        var o = document.createElement("option");
                        o.value = val;
                        o.textContent = "🎙️ " + (v.name || "Saved voice");
                        var anchor = sel.querySelector('option[value="custom"]') || sel.querySelector('option[value="clone"]');
                        if (anchor) anchor.insertAdjacentElement("afterend", o); else sel.insertBefore(o, sel.firstChild);
                    });
                    sel.value = speakerChoices[name] || sel.value;
                });
            };
            Promise.all([ensureSavedVoices(), Promise.resolve(p)]).then(addOptions);
            return p;
        };
    }
})();

// ===== TIMELINE: end-of-clip marker + cut zone =====
// The timeline is drawn longer than the clip (see computeTimelineSpan). Everything after the clip's end is
// cut in the final video, so that stretch is hatched and marked, and a note names every line whose Arabic
// audio runs into it. Purely visual: nothing here changes what is mixed.
(function () {
    if (window._tlEndZoneV1) return; window._tlEndZoneV1 = true;
    function isAr() { return window.currentLang === "ar"; }
    function fmt(n) { return (Math.round(n * 10) / 10).toFixed(1); }

    function drawEndZone() {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !segmentsData || !segmentsData.length) return;
        var clip = (window._tlClip > 0) ? window._tlClip : timelineClip();
        var span = timelineSpan();
        if (!(span > clip + 0.01)) return;
        var W = wrap.clientWidth || 900, scale = W / span, x = clip * scale;
        var modeEl = document.getElementById("durationMode");
        var extendAudioOnly = !!(modeEl && modeEl.value === "extend" && !isVideoUpload);   // only then is the audio allowed to be longer
        wrap.querySelectorAll(".tlEndZone").forEach(function (e) { e.remove(); });

        var zone = document.createElement("div");
        zone.className = "tlEndZone";
        zone.style.cssText = "position:absolute;top:0;bottom:0;left:" + x + "px;width:" + Math.max(0, W - x) + "px;pointer-events:none;z-index:7;" +
            (extendAudioOnly ? "background:rgba(148,163,184,0.14);"
                             : "background:repeating-linear-gradient(135deg,rgba(239,68,68,0.20) 0,rgba(239,68,68,0.20) 6px,rgba(15,23,42,0.60) 6px,rgba(15,23,42,0.60) 12px);");
        wrap.appendChild(zone);

        var line = document.createElement("div");
        line.className = "tlEndZone";
        line.style.cssText = "position:absolute;top:0;bottom:0;left:" + Math.max(0, x - 1) + "px;width:2px;background:" + (extendAudioOnly ? "#94a3b8" : "#ef4444") + ";pointer-events:none;z-index:8;";
        wrap.appendChild(line);

        var tag = document.createElement("div");
        tag.className = "tlEndZone";
        tag.textContent = extendAudioOnly ? (isAr() ? "نهاية المقطع" : "End of clip") : (isAr() ? "نهاية المقطع ✂ ما بعده يُقصّ" : "End of clip ✂ cut after this");
        tag.style.cssText = "position:absolute;bottom:2px;right:" + (W - x + 5) + "px;pointer-events:none;z-index:9;font-size:10px;line-height:14px;padding:0 6px;border-radius:3px;white-space:nowrap;color:#fff;background:" + (extendAudioOnly ? "#475569" : "#b91c1c") + ";";
        wrap.appendChild(tag);
        if (x < 90) tag.style.display = "none";
        updateNote(clip, extendAudioOnly);
    }

    function updateNote(clip, extendAudioOnly) {
        var wrap = document.getElementById("timelineWrap");
        if (!wrap || !wrap.parentNode) return;
        var overs = [];
        segmentsData.forEach(function (s, i) {
            if (!(s.arabic_text || "").trim()) return;
            var dur = (window._lineDurations || {})[s.segment_id] || 0;
            if (dur <= 0) return;
            var over = s.start + (segmentOffsets[s.segment_id] || 0) + dur - clip;
            if (over > 0.05) overs.push({ n: i + 1, over: over });
        });
        var txt = "";
        if (overs.length) {
            var list = overs.map(function (o) { return o.n + " (" + fmt(o.over) + (isAr() ? " ث)" : " s)"); }).join(", ");
            if (isAr()) txt = "⚠ " + (overs.length > 1 ? "الأسطر " : "السطر ") + list + " يتجاوز نهاية المقطع. " +
                (extendAudioOnly ? "سيصبح الصوت أطول من المقطع (وضع تمديد المدة)." : "الجزء الواقع بعد العلامة الحمراء يُقصّ في الفيديو النهائي.") + " قصّر النص العربي أو ابدأ السطر في وقت أبكر.";
            else txt = "⚠ " + (overs.length > 1 ? "Lines " : "Line ") + list + (overs.length > 1 ? " run" : " runs") + " past the end of the clip. " +
                (extendAudioOnly ? "The audio will be longer than the clip (Extend duration)." : "The part after the red end marker is cut in the final video.") + " Shorten its Arabic text or start it earlier.";
        }
        var note = document.getElementById("timelineEndNote");
        if (!note) {
            if (!txt) return;
            note = document.createElement("div");
            note.id = "timelineEndNote";
            note.style.cssText = "margin:4px 0 8px;padding:8px 12px;border-radius:8px;font-size:13px;background:#fef2f2;border:1px solid #fecaca;color:#991b1b;";
            wrap.parentNode.insertBefore(note, wrap.nextSibling);
        }
        // only touch the page when something changed (renderTimeline() is re-run often; see the dub overlay above)
        if (note.dataset.txt !== txt) {
            note.dataset.txt = txt;
            note.textContent = txt;
            note.style.display = txt ? "" : "none";
            note.dir = isAr() ? "rtl" : "ltr";
        }
    }

    if (typeof renderTimeline === "function") {
        var _rtEnd = renderTimeline;
        renderTimeline = function () {
            var r = _rtEnd.apply(this, arguments);
            try { drawEndZone(); } catch (e) {}
            return r;
        };
    }
})();

// ===== TIMELINE: no self-rebuilding, no rebuilding under the mouse =====
// (1) renderTimeline() is called by a page-wide watcher 300 ms after ANY change, and drawing the timeline is
//     itself a change, so it used to rebuild itself about three times a second even when nothing had changed.
//     A rebuild throws away every block, including the one being dragged: after a short pause the block froze
//     on screen while the mouse kept going, then jumped on release. _tlUpToDate() lets that watcher skip the
//     redraw when what the timeline shows has not changed.
// (2) While a block is being dragged, redraws are held back and done once, when the mouse is released.
(function () {
    if (window._tlNoLoopV1) return; window._tlNoLoopV1 = true;
    function signature() {
        var wrap = document.getElementById("timelineWrap");
        var modeEl = document.getElementById("durationMode");
        return [
            segmentsData.map(function (s) { return [s.segment_id, s.speaker, s.start, s.end, (s.text || "").length, (s.arabic_text || "").trim() ? 1 : 0].join(":"); }).join("|"),
            JSON.stringify(segmentOffsets || {}), JSON.stringify(window._lineDurations || {}),
            JSON.stringify(window.overlapAllowed || {}), JSON.stringify(window.deadSpaceAllowed || {}),
            totalDuration, wrap ? wrap.clientWidth : 0, window.currentLang || "", modeEl ? modeEl.value : "",
            isVideoUpload ? 1 : 0, window._hideArabicDubOverlay ? 1 : 0
        ].join("#");
    }
    window._tlUpToDate = function () {
        try {
            var wrap = document.getElementById("timelineWrap");
            if (!wrap || !wrap.children.length) return false;
            return window._tlLastSig === signature();
        } catch (e) { return false; }
    };
    if (typeof renderTimeline === "function") {
        var _rtNoLoop = renderTimeline;
        renderTimeline = function () {
            if (window._tlDragging) { window._tlRenderHeld = true; return; }
            window._tlRenderHeld = false;
            var r = _rtNoLoop.apply(this, arguments);
            try { window._tlLastSig = signature(); } catch (e) {}
            return r;
        };
    }
})();


// ===== STEP 5.5 FINAL: sliders show REAL loudness (dB), start at the ORIGINAL speaker's level =====
// Internal state stays `window._volumeGains[sid]` = gain (dB) applied to the generated line file
// (that is what the server mixes). The slider DISPLAYS level = dub_db + gain, so every slider
// starts at the loudness measured from the original audio (gain = auto_gain_db) instead of 0.
// This block is last on purpose: it replaces the earlier layered Step 5.5 patches' slider/master/apply logic.
(function () {
    var GMAX = 12;
    function clampG(v) { return Math.max(-GMAX, Math.min(GMAX, v)); }
    function r1(v) { return Math.round(v * 10) / 10; }
    function fmtDb(v) { return (v < 0 ? "−" : "") + Math.abs(v).toFixed(1) + " dB"; }
    function fmtGain(v) { return (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(1) + " dB"; }
    function gainsMap() { window._volumeGains = window._volumeGains || {}; return window._volumeGains; }
    function hasDb(ln) { return ln && typeof ln.dub_db === "number" && isFinite(ln.dub_db); }
    function lineLevel(ln) { return hasDb(ln) ? ln.dub_db + (gainsMap()[ln.segment_id] || 0) : null; }
    function markDirty() {
        var btn = document.getElementById("applyVolumesBtn");
        if (btn && !btn.disabled) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    }
    function applyNode(sid) {
        var n = (window.VOL_NODES || {})[sid];
        if (n) n.g.gain.value = Math.pow(10, (gainsMap()[sid] || 0) / 20);
    }
    // keep the older code paths from adding a second "master" offset on top
    window.masterTrimValue = function () { return 0; };
    window._masterPrev = 0;

    function measurable() { return (window._volumeLines || []).filter(hasDb); }
    function meanLevel() {
        var ls = measurable();
        if (!ls.length) return null;
        var t = 0; ls.forEach(function (ln) { t += lineLevel(ln); });
        return t / ls.length;
    }
    // Master = the average level of the Arabic lines (dB). When no line could be measured it is a plain
    // "change all lines by" control (relative mode), so it is never dead.
    function relMode() { return measurable().length === 0; }
    function baseGain(ln) { return clampG(Number(ln.auto_gain_db) || 0); }
    function meanVal() {
        if (!relMode()) return meanLevel();
        var all = window._volumeLines || [];
        if (!all.length) return null;
        var t = 0; all.forEach(function (ln) { t += (gainsMap()[ln.segment_id] || 0) - baseGain(ln); });
        return t / all.length;
    }
    function meanOrig() {
        var ls = measurable().filter(function (ln) { return typeof ln.orig_db === "number" && isFinite(ln.orig_db); });
        if (!ls.length) return null;
        var t = 0; ls.forEach(function (ln) { t += ln.orig_db; });
        return t / ls.length;
    }
    function atLimit() {
        return (window._volumeLines || []).some(function (ln) { return Math.abs(gainsMap()[ln.segment_id] || 0) >= GMAX - 0.05; });
    }
    function masterLabels() {
        var lab = document.getElementById("masterTrimLab");
        var mt = document.getElementById("masterTrim");
        var m = meanVal();
        var txt = m === null ? "\u2014" : (relMode() ? fmtGain(r1(m)) : fmtDb(r1(m)));
        if (lab && lab.textContent !== txt) lab.textContent = txt;      // (this node is observed: no needless writes)
        if (mt) {
            var tip = "Overall volume: moves every dubbed line up or down together.";
            var o = meanOrig();
            if (relMode()) tip += " The lines could not be measured, so the number is the change from where they started.";
            else if (m !== null) tip += " Average dub level " + fmtDb(r1(m)) + (o !== null ? "; original speakers " + fmtDb(r1(o)) + " on average (" + fmtGain(r1(m - o)) + ")." : ".");
            if (atLimit()) tip += " Some lines have reached their \u00B112 dB limit.";
            mt.title = tip;
            var th = mt.closest ? mt.closest("th") : null;
            if (th) th.title = tip;
        }
    }
    window._s55MasterLabels = masterLabels;
    function syncMaster() {
        var mt = document.getElementById("masterTrim");
        if (!mt) return;
        var all = window._volumeLines || [];
        if (!all.length) { mt.disabled = true; masterLabels(); return; }
        mt.disabled = false;
        mt.step = "0.1";
        var m = meanVal();
        if (relMode()) { mt.min = -GMAX; mt.max = GMAX; }
        else {
            var ls = measurable(), meanDub = 0; ls.forEach(function (ln) { meanDub += ln.dub_db; }); meanDub /= ls.length;
            mt.min = r1(meanDub - GMAX); mt.max = r1(meanDub + GMAX);
        }
        mt.value = r1(m);
        masterLabels();
    }
    function updateRowUi(ln) {
        var rg = document.getElementById("volsl_" + ln.segment_id);
        var lab = document.getElementById("vollab_" + ln.segment_id);
        var g = gainsMap()[ln.segment_id] || 0;
        if (hasDb(ln)) {
            if (rg) rg.value = r1(ln.dub_db + g);
            if (lab) lab.textContent = fmtDb(ln.dub_db + g);
        } else {
            if (rg) rg.value = g;
            if (lab) lab.textContent = fmtGain(g) + " (rel.)";   // level could not be measured: shown as a change
        }
    }
    window.onVolSlider = function (sid, val) {
        // `val` is what the slider shows: absolute level when measurable, else a gain
        var ln = (window._volumeLines || []).find(function (l) { return l.segment_id === sid; }) || {};
        var g = hasDb(ln) ? clampG(r1(val - ln.dub_db)) : clampG(val);
        gainsMap()[sid] = g;
        applyNode(sid);
        updateRowUi(ln.segment_id ? ln : { segment_id: sid });
        syncMaster();
        markDirty();
    };

    function renameHeaders() {
        var autoIdx = -1, volIdx = -1;
        var ths = Array.prototype.slice.call(document.querySelectorAll("#volumeTable thead th"));
        ths.forEach(function (th, i) {
            var t = (th.textContent || "").trim();
            if (t === "Auto" || t === "Original level") { autoIdx = i; if (t !== "Original level") th.textContent = "Original level"; th.title = "Loudness of the original speaker in this line's time window"; }
            if (th.dataset.s55vol === "1") { volIdx = i; }
            else if (t === "Volume" || t === "Dub volume") { volIdx = i; if (t !== "Dub volume") th.textContent = "Dub volume"; th.title = "Loudness of the Arabic line. Starts at the original speaker's level."; }
        });
        return [autoIdx, volIdx];
    }
    // Re-skin the rows the earlier builders produced: "Auto" cell -> original level, slider -> absolute level
    var _prevBuild = window.buildVolumeTable;
    window.buildVolumeTable = function (lines) {
        if (typeof _prevBuild === "function") _prevBuild.apply(this, arguments);
        try {
            var table = document.getElementById("volumeTable");
            if (!table) return;
            var idx = renameHeaders();
            var autoIdx = idx[0], volIdx = idx[1];
            // an earlier layer re-writes the header a moment after a rebuild: rename again afterwards
            setTimeout(renameHeaders, 0); setTimeout(renameHeaders, 300);
            if (autoIdx < 0 || volIdx < 0) return;
            var rows = table.querySelectorAll("tbody tr");
            (lines || []).forEach(function (ln, i) {
                var tr = rows[i]; if (!tr) return;
                var cA = tr.children[autoIdx], cV = tr.children[volIdx], cL = tr.children[volIdx + 1];
                if (!cA || !cV) return;
                cA.textContent = (typeof ln.orig_db === "number") ? fmtDb(ln.orig_db) : "—";
                cA.title = (typeof ln.orig_db === "number") ? "Loudness of the original speaker during this line, measured from the original audio" : "The original loudness could not be measured for this line";
                cV.innerHTML = "";
                var rg = document.createElement("input");
                rg.type = "range"; rg.id = "volsl_" + ln.segment_id; rg.step = "0.1";
                if (hasDb(ln)) { rg.min = r1(ln.dub_db - GMAX); rg.max = r1(ln.dub_db + GMAX); }
                else { rg.min = -GMAX; rg.max = GMAX; }
                rg.oninput = function () { window.onVolSlider(ln.segment_id, parseFloat(rg.value)); };
                cV.appendChild(rg);
                if (cL) cL.innerHTML = '<span id="vollab_' + ln.segment_id + '"></span>';
                updateRowUi(ln);
            });
        } catch (e) { if (window.console) console.warn("[volume] re-skin failed", e); }
    };

    function resetAll() {
        var g = {};
        (window._volumeLines || []).forEach(function (ln) { g[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0); });
        window._volumeGains = g;
        window.buildVolumeTable(window._volumeLines || []);
        Object.keys(window.VOL_NODES || {}).forEach(applyNode);
        syncMaster();
    }
    window.resetVolumesV2 = function () {
        resetAll();
        notify("info", "Sliders reset to the levels measured from the original audio.");
    };
    window.applyVolumesV2 = function () {
        if (!currentJobId) { notify("error", "Please upload your video first."); return; }
        var btn = document.getElementById("applyVolumesBtn");
        var gains = {};
        // send EVERY line's gain (server merges, but never rely on a partial payload)
        (window._volumeLines || []).forEach(function (ln) { gains[ln.segment_id] = clampG(gainsMap()[ln.segment_id] || 0); });
        btn.disabled = true; btn.textContent = "⏳ Rebuilding...";
        var offs = {};
        Object.keys(segmentOffsets).forEach(function (k) { if (Math.abs(segmentOffsets[k]) > 0.001) offs[k] = segmentOffsets[k]; });
        fetch("/api/remix_audio", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                job_id: currentJobId, segments: segmentsData, offsets: offs, gains: gains,
                total_duration: totalDuration, duration_mode: document.getElementById("durationMode").value,
                overlap_allowed: window.overlapAllowed || {}, dead_space_allowed: window.deadSpaceAllowed || {},
                room: (typeof window.getRoomSettings === "function") ? window.getRoomSettings() : {}
            })
        }).then(settingsResponse).then(function (data) {
            if (!data || data.status !== "success") { notify("error", "Rebuild failed: " + ((data && (data.error || data.detail)) || "server error")); return; }
            if (typeof window.onRoomApplied === "function") window.onRoomApplied(data.room);
            var cuts = (data.duration_cuts || 0);
            notify("success", "Final MP3 rebuilt" + (cuts > 0 ? " — " + cuts + " line(s) still trimmed." : " — no lines were trimmed."));
            if (Array.isArray(data.trimmed_segment_ids)) {
                var t = {}; data.trimmed_segment_ids.forEach(function (sid) { t[sid] = true; });
                (window._volumeLines || []).forEach(function (ln) { ln.trimmed = !!t[ln.segment_id]; });
                window.buildVolumeTable(window._volumeLines || []);
            }
            var au = document.querySelector("#audioResults audio");
            if (au) { au.pause(); au.src = "/api/download/" + encodeURIComponent(currentJobId || "") + "_final_dubbed.mp3?cache=" + Date.now(); au.load(); }
        }).catch(function (e) { notify("error", e.message); })
          .finally(function () { btn.disabled = false; btn.textContent = "🔊 Apply changes & rebuild MP3"; });
    };

    function bindMasterFinal() {
        var mt = document.getElementById("masterTrim");
        if (!mt) return;
        if (mt.dataset.finalBound !== "1") {
            var fresh = mt.cloneNode(true);          // drops every earlier handler
            mt.parentNode.replaceChild(fresh, mt);
            mt = fresh;
            mt.dataset.finalBound = "1";
            mt.oninput = function () {
                var target = parseFloat(mt.value);
                var cur = meanVal();
                if (cur === null || !isFinite(target)) return;
                var delta = target - cur;
                if (Math.abs(delta) < 0.001) return;
                var g = gainsMap();
                (window._volumeLines || []).forEach(function (ln) {
                    g[ln.segment_id] = clampG(r1((g[ln.segment_id] || 0) + delta));
                    applyNode(ln.segment_id);
                    updateRowUi(ln);
                });
                var m = meanVal();
                if (m !== null && Math.abs(m - target) > 0.05) mt.value = r1(m);     // some lines hit their limit: the slider shows where it really is
                masterLabels();
                markDirty();
            };
        }
        var strong = document.querySelector("#masterTrimWrap strong");
        if (strong) strong.textContent = "🎚️ Overall volume";
        var ab = document.getElementById("applyVolumesBtn");
        if (ab) ab.onclick = function () { window.applyVolumesV2(); };
        var rb = document.getElementById("resetVolumesBtn");
        if (rb) rb.onclick = function () { window.resetVolumesV2(); };
    }

    var _prevShow = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        // start every slider at the level measured from the original audio
        var g = {};
        (lines || []).forEach(function (ln) { g[ln.segment_id] = clampG(Number(ln.auto_gain_db) || 0); });
        window._volumeGains = g;
        if (typeof _prevShow === "function") _prevShow.apply(this, arguments);
        window._volumeGains = g;                       // earlier layers may have touched it
        window._volumeLines = lines;
        window.masterTrimValue = function () { return 0; };
        window._masterPrev = 0;
        bindMasterFinal();
        window.buildVolumeTable(lines);
        syncMaster();
    };
    // when the table is rebuilt for any other reason keep the master readout honest
    var _build2 = window.buildVolumeTable;
    window.buildVolumeTable = function () { var r = _build2.apply(this, arguments); try { syncMaster(); } catch (e) {} return r; };
})();


// ===== STEP 5.5: ROOM SOUND =====
// The original recording's room (hall vs. open air) is measured on the server from the separated voices; the dry
// Arabic voice gets the same room. "Match original" = the measured room (with an optional correction), "None" = dry,
// a preset or "Custom" = one room of your own for every line.
// The setting travels with "Apply changes & rebuild MP3" (the dry mix is kept on the server, so nothing stacks up).
(function () {
    var PRESETS = {
        small: { label: "Small room", rt60: 0.4, wet_db: -27 },
        room:  { label: "Room", rt60: 0.8, wet_db: -25 },
        hall:  { label: "Hall", rt60: 1.4, wet_db: -21 },
        large: { label: "Large hall / church", rt60: 2.2, wet_db: -17 }
    };
    var state = { mode: "auto", rt60: 0.8, wet_db: -25, trim_db: 0, profile: null };   // mode: auto | off | small | room | hall | large | custom
    function $(id) { return document.getElementById(id); }
    function fmtS(v) { return Number(v).toFixed(2).replace(/0$/, "") + " s"; }
    function fmtDb(v) { return (v < 0 ? "−" : v > 0 ? "+" : "") + Math.abs(Number(v)).toFixed(0) + " dB"; }
    function fmtTrim(v) { return (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(Number(v)).toFixed(0) + " dB"; }
    function markDirty() {
        var btn = $("applyVolumesBtn");
        if (btn && !btn.disabled) btn.textContent = "🔊 Apply changes & rebuild MP3 •";
    }
    function roomIndexAt(p, t) {
        var regs = (p && p.regions) || [];
        for (var i = 0; i < regs.length; i++) { if (t >= regs[i][0] && t < regs[i][1]) return regs[i][2]; }
        return regs.length ? regs[regs.length - 1][2] : 0;
    }
    function ranges(nums) {
        var out = [], a = null, b = null;
        nums.forEach(function (n) {
            if (a === null) { a = b = n; }
            else if (n === b + 1) { b = n; }
            else { out.push(a === b ? "" + a : a + "–" + b); a = b = n; }
        });
        if (a !== null) out.push(a === b ? "" + a : a + "–" + b);
        return out.join(", ");
    }
    function describe(p) {
        var base = describeRooms(p);
        if (p && p.detail && p.detail.length) {
            var bits = p.detail.slice(0, 14).map(function (e) {
                return e.t + " s " + (e.dry ? "dry" : (fmtS(e.rt) + " / " + fmtDb(e.w)));
            });
            base += " Phrase ends measured (reverb time / amount): " + bits.join(" · ") + (p.detail.length > 14 ? " …" : "") + ".";
        }
        return base;
    }
    function describeRooms(p) {
        if (!p) return "Room could not be measured.";
        if (!p.ok || !p.groups || !p.groups.length) return "Room could not be measured (" + (p.note || "no data") + ").";
        var lines = window._volumeLines || [];
        var members = {};
        lines.forEach(function (ln, i) {
            var seg = (typeof segmentsData !== "undefined" ? segmentsData : []).find(function (x) { return x.segment_id === ln.segment_id; });
            if (!seg) return;
            var g = roomIndexAt(p, (seg.start + seg.end) / 2);
            (members[g] = members[g] || []).push(i + 1);
        });
        var parts = p.groups.map(function (g, gi) {
            var what = g.dry ? "dry" : (g.label + ", " + fmtS(g.rt60) + ", " + fmtDb(g.wet_db));
            var ln = members[gi] ? " — lines " + ranges(members[gi]) : " — no lines";
            return "Room " + (gi + 1) + ": " + what + ln + (g.confidence === "ok" ? "" : " (few phrases measured — applied softer)");
        });
        var head = p.groups.length === 1 ? "1 room detected. " : p.groups.length + " rooms detected. ";
        if (p.groups.every(function (g) { return g.dry; })) return head + parts.join(" | ") + " — Auto adds nothing.";
        return head + parts.join(" | ");
    }
    function summary() {
        var m = state.mode, p = state.profile;
        if (m === "off") return "No room sound is added: the Arabic voice stays dry.";
        if (m !== "auto") {
            var nm = PRESETS[m] ? PRESETS[m].label : "Custom room";
            return "Every line gets: " + nm + " — reverb " + fmtS(state.rt60) + ", amount " + fmtDb(state.wet_db) + ".";
        }
        if (!p) return "Measuring the room of the original…";
        if (!p.ok || !p.groups || !p.groups.length) return "The room of the original could not be measured. Pick a preset below instead.";
        if (p.groups.every(function (g) { return g.dry; })) return "The original sounds dry (little or no room sound), so nothing is added.";
        if (p.groups.length > 1) return p.groups.length + " different rooms were found in the original — each line gets the room it was spoken in.";
        var g = p.groups[0];
        var amt = g.wet_db + (state.trim_db || 0);
        return "Detected: " + g.label + " — reverb " + fmtS(g.rt60) + ", amount " + fmtDb(amt) + (state.trim_db ? " (measured " + fmtDb(g.wet_db) + ")" : "")
            + (g.confidence === "ok" ? "." : ". Only a few phrases could be measured, so this is a rough reading.");
    }
    function sync() {
        var m = $("roomMode"); if (!m) return;
        var mode = state.mode;
        m.value = mode;
        var auto = (mode === "auto"), off = (mode === "off");
        var ar = $("roomAutoRow"), cr = $("roomCustomRow");
        if (ar) ar.style.display = auto ? "" : "none";
        if (cr) cr.style.display = (auto || off) ? "none" : "";
        $("roomRt").value = state.rt60; $("roomWet").value = state.wet_db;
        $("roomRtLab").textContent = fmtS(state.rt60);
        $("roomWetLab").textContent = fmtDb(state.wet_db);
        $("roomTrim").value = state.trim_db;
        $("roomTrimLab").textContent = state.trim_db ? fmtTrim(state.trim_db) : "as measured";
        var sm = $("roomSummary"); if (sm) sm.textContent = summary();
        var info = $("roomInfo");
        if (info && !info.dataset.applied) info.textContent = describe(state.profile);
    }
    function build() {
        var card = $("volumeSection");
        if (!card || $("roomFxWrap")) return;
        var wrap = document.createElement("div");
        wrap.id = "roomFxWrap";
        wrap.className = "s55-block";
        wrap.innerHTML =
            '<div class="s55-title">🏛️ Room sound</div>' +
            '<div class="s55-help">The echo of the space the original was recorded in (a hall sounds different from open air). The same echo can be added to the Arabic voice.</div>' +
            '<div class="s55-row"><select id="roomMode" title="Room sound for every line">' +
            '<option value="auto">Match the original (recommended)</option><option value="off">None — dry voice</option>' +
            '<optgroup label="Choose a room yourself">' +
            '<option value="small">Small room</option><option value="room">Room</option><option value="hall">Hall</option><option value="large">Large hall / church</option><option value="custom">Custom…</option>' +
            '</optgroup></select></div>' +
            '<div class="s55-row" id="roomAutoRow" style="margin-top:8px;"><span class="s55-lab">Adjust the detected amount</span>' +
            '<span class="s55-end">Less</span><input type="range" id="roomTrim" min="-12" max="12" step="1" value="0" title="Make the detected room quieter or louder">' +
            '<span class="s55-end">More</span><span id="roomTrimLab" class="s55-val">as measured</span></div>' +
            '<div id="roomCustomRow" style="margin-top:8px;display:none;">' +
            '<div class="s55-row"><span class="s55-lab">Reverb time</span><input type="range" id="roomRt" min="0.2" max="3.5" step="0.05" value="0.8"><span id="roomRtLab" class="s55-val">0.8 s</span></div>' +
            '<div class="s55-row" style="margin-top:4px;"><span class="s55-lab">Amount</span><input type="range" id="roomWet" min="-34" max="-3" step="1" value="-25"><span id="roomWetLab" class="s55-val">−25 dB</span></div>' +
            '</div>' +
            '<div id="roomSummary" class="s55-summary"></div>' +
            '<details class="s55-details"><summary>Measurement details</summary><div id="roomInfo" class="note"></div></details>';
        var tw = card.querySelector(".table-wrap");
        if (tw) card.insertBefore(wrap, tw); else card.appendChild(wrap);
        $("roomMode").onchange = function () {
            var v = this.value;
            if (PRESETS[v]) { state.rt60 = PRESETS[v].rt60; state.wet_db = PRESETS[v].wet_db; }
            else if (v === "custom" && state.mode === "auto" && state.profile && state.profile.ok && state.profile.rt60) {
                state.rt60 = state.profile.rt60; state.wet_db = state.profile.wet_db;      // start Custom from the measured room
            }
            state.mode = v;
            var inf = $("roomInfo"); if (inf) delete inf.dataset.applied;
            sync(); markDirty();
        };
        function custom() { if (state.mode === "auto" || state.mode === "off" || PRESETS[state.mode]) state.mode = "custom"; }
        $("roomRt").oninput = function () { custom(); state.rt60 = parseFloat(this.value); sync(); markDirty(); };
        $("roomWet").oninput = function () { custom(); state.wet_db = parseFloat(this.value); sync(); markDirty(); };
        $("roomTrim").oninput = function () { state.trim_db = parseFloat(this.value); sync(); markDirty(); };
    }
    window.getRoomSettings = function () {
        if (state.mode === "off") return { mode: "off" };
        if (state.mode === "auto") return { mode: "auto", trim_db: state.trim_db || 0 };
        return { mode: "manual", rt60: state.rt60, wet_db: state.wet_db };
    };
    window.onRoomApplied = function (room) {
        var info = $("roomInfo");
        if (!info || !room) return;
        info.dataset.applied = "1";
        if (room.profile) state.profile = room.profile;
        info.textContent = (state.mode === "auto" ? (room.applied ? "Applied. " : "Nothing added. ") : ((room.applied ? "Applied — " : "Not added — ") + (room.why || "") + ". "))
            + (state.mode === "off" ? "" : describe(state.profile));
        var sm = $("roomSummary"); if (sm) sm.textContent = summary();
    };
    function presetFor(rt, wet) {
        for (var k in PRESETS) { if (Math.abs(PRESETS[k].rt60 - rt) < 0.01 && Math.abs(PRESETS[k].wet_db - wet) < 0.6) return k; }
        return "custom";
    }
    function load() {
        if (typeof currentJobId === "undefined" || !currentJobId) return;
        fetch("/api/room_profile?job_id=" + encodeURIComponent(currentJobId) + "&t=" + Date.now())
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || d.error) { var i = $("roomInfo"); if (i) i.textContent = "Room sound is not available for this video."; var sm = $("roomSummary"); if (sm) sm.textContent = "Room sound is not available for this video."; return; }
                state.profile = d.profile || null;
                var st = d.settings || {};
                if (typeof st.rt60 === "number") state.rt60 = st.rt60;
                if (typeof st.wet_db === "number") state.wet_db = st.wet_db;
                if (typeof st.trim_db === "number") state.trim_db = st.trim_db;
                state.mode = st.mode === "off" ? "off" : (st.mode === "manual" ? presetFor(state.rt60, state.wet_db) : "auto");
                var inf = $("roomInfo"); if (inf) delete inf.dataset.applied;
                sync();
                if (inf && d.last) {
                    inf.textContent = (state.mode === "auto" ? (d.last.applied ? "In the current MP3: room added. " : "In the current MP3: no room added. ")
                        : ("In the current MP3: " + (d.last.why || "") + ". ")) + (state.mode === "off" ? "" : describe(state.profile));
                    inf.dataset.applied = "1";
                }
            }).catch(function () {});
    }
    var _prevShow = window.showVolumeSection;
    window.showVolumeSection = function (lines) {
        var r = (typeof _prevShow === "function") ? _prevShow.apply(this, arguments) : undefined;
        build();
        state.mode = "auto"; state.rt60 = 0.8; state.wet_db = -25; state.trim_db = 0; state.profile = null;
        sync();
        load();
        return r;
    };
})();


// ===== STEP 5.5: CLEAN LAYOUT =====
// Pure layout on top of the logic above: a short intro, the room sound block, and the table with the overall-volume
// slider in the "Dub volume" column header (explained by its tooltip only).
(function () {
    var CSS =
        "#volumeSection .s55-top{margin:12px 0;}" +
        "#volumeSection .s55-block{border:1px solid var(--border);background:var(--muted-surface);border-radius:10px;padding:12px 14px;margin:0;}" +
        "#volumeSection .s55-title{font-weight:700;font-size:14px;display:block;margin:0 0 2px;}" +
        "#volumeSection .s55-help{font-size:12px;color:var(--text-muted);margin:0 0 8px;line-height:1.4;}" +
        "#volumeSection .s55-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}" +
        "#volumeSection .s55-row input[type=range]{flex:1 1 130px;min-width:110px;}" +
        "#volumeSection .s55-row select{flex:1 1 220px;min-width:0;}" +
        "#volumeSection .s55-lab{font-size:13px;min-width:92px;}" +
        "#volumeSection .s55-end{font-size:11px;color:var(--text-muted);}" +
        "#volumeSection .s55-val{min-width:64px;text-align:right;font-size:13px;font-variant-numeric:tabular-nums;}" +
        "#volumeSection .s55-summary{margin-top:10px;font-size:13px;line-height:1.45;}" +
        "#volumeSection .s55-details{margin-top:6px;font-size:12px;color:var(--text-muted);}" +
        "#volumeSection .s55-details summary{cursor:pointer;}" +
        "#volumeSection .s55-details .note{margin-top:6px;font-size:12px;}" +
        "#volumeSection #volumeTable th:nth-child(3){width:30%;min-width:150px;}" +
        "#volumeSection #volumeTable td input[type=range]{min-width:140px;}" +
        "#volumeSection #volumeTable td:last-child{white-space:nowrap;min-width:125px;}" +
        "#volumeSection #volumeTable th .s55-th{display:flex;align-items:center;gap:8px;}" +
        "#volumeSection #volumeTable th .s55-th input[type=range]{min-width:140px;width:140px;margin:0;}" +
        "#volumeSection #volumeTable th .s55-th .s55-val{text-transform:none;letter-spacing:0;font-weight:600;min-width:58px;text-align:left;}" +
        "#volumeSection .s55-reset{border:0;background:none;color:var(--primary-light-fg,#3949ab);cursor:pointer;font-size:11px;padding:0;margin-left:6px;}" +
        "#volumeSection .s55-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:12px;}" +
        "#volumeSection .s55-dirty{font-size:12px;color:var(--warning,#d97706);display:none;}";
    function $(id) { return document.getElementById(id); }
    function style() {
        if ($("s55Style")) return;
        var st = document.createElement("style"); st.id = "s55Style"; st.textContent = CSS; document.head.appendChild(st);
    }
    var busy = false;
    function headers() {
        var table = $("volumeTable"); if (!table) return;
        Array.prototype.forEach.call(table.querySelectorAll("thead th"), function (th) {
            var t = (th.textContent || "").trim();
            if (/^(Original level|Auto)$/.test(t) && !th.title) th.title = "Loudness of the original speaker during this line, measured from the original audio.";
        });
        // the overall-volume slider lives in the "Dub volume" header
        var volTh = table.querySelector("th[data-s55vol='1']");
        if (!volTh) {
            Array.prototype.forEach.call(table.querySelectorAll("thead th"), function (th) {
                if (!volTh && /^(Dub volume|Volume)$/.test((th.textContent || "").trim())) volTh = th;
            });
            if (volTh) {
                volTh.dataset.s55vol = "1";
                volTh.textContent = "";
                var box = document.createElement("div"); box.className = "s55-th";
                var nm = document.createElement("span"); nm.textContent = "Dub volume";
                box.appendChild(nm);
                volTh.appendChild(box);
            }
        }
        if (volTh) {
            var box2 = volTh.querySelector(".s55-th");
            // an older layer rewrites the whole header row once after the table is built, which detaches the slider:
            // keep a reference and put it back
            var keep = window._s55Master = window._s55Master || {};
            var inp = $("masterTrim") || keep.inp, lab = $("masterTrimLab") || keep.lab;
            if (inp) keep.inp = inp;
            if (lab) keep.lab = lab;
            var moved = false;
            if (inp && inp.parentNode !== box2) { inp.removeAttribute("style"); box2.appendChild(inp); moved = true; }
            if (lab && lab.parentNode !== box2) { lab.className = "s55-val"; lab.removeAttribute("style"); box2.appendChild(lab); moved = true; }
            if (moved && typeof window._s55MasterLabels === "function") window._s55MasterLabels();
        }
    }
    function organise() {
        var card = $("volumeSection"); if (!card || busy) return;
        busy = true;
        try {
            style();
            var note = $("volumeMatchNote");
            if (note) {
                var t = "Every dubbed line starts at the loudness of the original speaker. Press ▶ to hear a line, drag its slider to make it louder or quieter, then rebuild the MP3.";
                if (note.textContent !== t) note.textContent = t;
            }
            var tw = card.querySelector(".table-wrap");
            var top = $("s55Top");
            if (!top && tw) { top = document.createElement("div"); top.id = "s55Top"; top.className = "s55-top"; card.insertBefore(top, tw); }
            var mw = $("masterTrimWrap");
            if (mw) mw.style.display = "none";                       // the old master block: its slider now sits in the table header
            var rw = $("roomFxWrap");
            if (rw && top && rw.parentNode !== top) top.appendChild(rw);
            var ab = $("applyVolumesBtn"), rb = $("resetVolumesBtn");
            if (ab && !$("s55Actions")) {
                var act = document.createElement("div"); act.id = "s55Actions"; act.className = "s55-actions";
                ab.parentNode.insertBefore(act, ab);
                act.appendChild(ab); if (rb) act.appendChild(rb);
                var dirty = document.createElement("span"); dirty.id = "s55Dirty"; dirty.className = "s55-dirty";
                dirty.textContent = "Changes not applied yet — press “Apply changes” to rebuild the MP3.";
                act.appendChild(dirty);
                new MutationObserver(function () { dirty.style.display = /•/.test(ab.textContent || "") ? "inline" : "none"; })
                    .observe(ab, { childList: true, characterData: true, subtree: true });
            }
            headers();
            decorate();
        } catch (e) { if (window.console) console.warn("[step 5.5] layout", e); }
        busy = false;
    }
    function decorate() {
        var table = $("volumeTable"); if (!table) return;
        var lines = window._volumeLines || [];
        Array.prototype.forEach.call(table.querySelectorAll("tbody tr"), function (tr, ri) {
            var ln = lines[ri]; if (!ln) return;
            var lab = $("vollab_" + ln.segment_id);
            if (lab && lab.parentNode && !lab.parentNode.querySelector(".s55-reset")) {
                var rs = document.createElement("button"); rs.type = "button"; rs.className = "s55-reset"; rs.textContent = "↺ reset"; rs.title = "Put this line back to the level measured from the original";
                rs.onclick = function () {
                    var base = Math.max(-12, Math.min(12, Number(ln.auto_gain_db) || 0));
                    var v = (typeof ln.dub_db === "number") ? ln.dub_db + base : base;
                    if (typeof window.onVolSlider === "function") window.onVolSlider(ln.segment_id, v);
                };
                lab.parentNode.appendChild(rs);
            }
        });
    }
    // re-apply whenever the table is rebuilt by any of the layers underneath
    var timer = null;
    function later() { clearTimeout(timer); timer = setTimeout(organise, 60); }
    var _prevShow = window.showVolumeSection;
    window.showVolumeSection = function () {
        var r = (typeof _prevShow === "function") ? _prevShow.apply(this, arguments) : undefined;
        organise(); later();
        try {
            var card = $("volumeSection");
            if (card && !card.dataset.s55obs) {
                card.dataset.s55obs = "1";
                new MutationObserver(later).observe(card, { childList: true, subtree: true });
            }
        } catch (e) {}
        return r;
    };
})();

// ---- free-tier watermark notice (the files of an account that has never paid carry a small mark, see watermark.py) ----
(function () {
    function build() {
        if (document.getElementById("wmBanner")) return;
        var bar = document.getElementById("userBar");
        if (!bar) return;
        var d = document.createElement("div");
        d.id = "wmBanner";
        d.style.cssText = "margin:8px 16px;padding:9px 14px;border-radius:8px;background:#fef3c7;border:1px solid #fbbf24;color:#92400e;font-size:13px;line-height:1.5;";
        d.innerHTML = '<span data-wm="en"><strong>Free version:</strong> videos you make carry a small semi-transparent Lisan AI logo. <a href="/pricing" style="color:#92400e;font-weight:700;">Buy credits or subscribe</a> to make videos without it.</span>' +
            '<span data-wm="ar" dir="rtl" style="display:none;"><strong>النسخة المجانية:</strong> تحمل الفيديوهات التي تصنعها شعار Lisan AI صغيراً شبه شفاف. <a href="/pricing" style="color:#92400e;font-weight:700;">اشترِ رصيداً أو اشترك</a> لتصنع فيديوهات بدونه.</span>';
        bar.insertAdjacentElement("afterend", d);
        function sync() {
            var ar = window.currentLang === "ar";
            var a = d.querySelector('[data-wm="ar"]'), e = d.querySelector('[data-wm="en"]');
            if (a) a.style.display = ar ? "" : "none";
            if (e) e.style.display = ar ? "none" : "";
        }
        sync();
        setInterval(sync, 1500);
    }
    function start() {
        fetch("/api/user/info", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (u) {
            if (u && u.watermark) { window._lisanWatermark = true; build(); }
        }).catch(function () {});
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();

// Text and voice controls update the numeric generation price without opening a dialog.
document.addEventListener("input", function() { scheduleGeneratePrice(); });
document.addEventListener("change", function() { scheduleGeneratePrice(); });

document.addEventListener("input", function(e) { if (e.target && (e.target.id === "speakerCount" || e.target.id === "speakerNames")) renderSpeakerGenderInputs(); });
document.addEventListener("DOMContentLoaded", function() { renderSpeakerGenderInputs(); });
if (document.readyState !== "loading") renderSpeakerGenderInputs();
// Quote the merge as soon as the Merge button appears, and again whenever a new dub is shown, so its price is on the button.
(function () {
    var sec = document.getElementById("mergeSection"), results = document.getElementById("audioResults"), timer = null, was = sec ? !sec.classList.contains("hidden") : false;
    function later() { clearTimeout(timer); timer = setTimeout(function() { refreshMergePrice(); }, 800); }
    if (sec) new MutationObserver(function() { var now = !sec.classList.contains("hidden"); if (now && !was) later(); was = now; }).observe(sec, { attributes: true, attributeFilter: ["class"] });
    if (results) new MutationObserver(function() { if (sec && !sec.classList.contains("hidden")) later(); }).observe(results, { childList: true });
})();

// ===== Final Duration Mode only applies to audio files =====
// "Extend duration" lets the Arabic audio run past the end of the original. A merged video always ends where the
// original video ends (the audio is cut there), so for a video the choice does nothing: it is hidden and kept on
// "Exact input duration". Checked on a light timer because the video flag is set in many places.
(function () {
    function sync() {
        var wrap = document.getElementById("durationModeWrap"), sel = document.getElementById("durationMode");
        if (!wrap || !sel) return;
        var hide = !!isVideoUpload;
        if (wrap.style.display !== (hide ? "none" : "")) wrap.style.display = hide ? "none" : "";
        if (hide && sel.value !== "exact") sel.value = "exact";
    }
    sync();
    setInterval(sync, 600);
})();

// ===== Video-only options are hidden when the user works with an audio file =====
// Lip-sync (Step 1 choice) and "Enhance Background Audio" (used only when the dub is merged into a video) do
// nothing for an MP3/WAV. Hidden, and lip-sync is un-ticked so the 15 s lip-sync length limit cannot apply to audio.
(function () {
    var AUDIO_EXT = /\.(mp3|wav|m4a|aac|flac|ogg|oga|opus|wma)$/i;
    function chosenIsAudio() {
        var fi = document.getElementById("audioFile"), f = fi && fi.files && fi.files[0];
        return !!(f && ((f.type && f.type.indexOf("audio/") === 0) || AUDIO_EXT.test(f.name || "")));
    }
    function show(el, on) { if (el && el.style.display !== (on ? "" : "none")) el.style.display = on ? "" : "none"; }
    function sync() {
        var audio = chosenIsAudio();
        var ls = document.getElementById("lipsyncChoiceSection"), cb = document.getElementById("lipsyncWantedCheckbox");
        show(ls, !audio);
        if (audio && cb && cb.checked) { cb.checked = false; if (typeof onLipsyncChoiceChanged === "function") onLipsyncChoiceChanged(cb); }
        show(document.getElementById("enhanceBgRow"), !(audio || (currentJobId && !isVideoUpload)));
    }
    sync();
    setInterval(sync, 600);
})();


function shortLanguageMismatch(data) {
    if (!data || data.status !== "language_mismatch") return false;
    clearInterval(transcribePollTimer);
    if (typeof stopFriendlyMessages === "function") stopFriendlyMessages("progressText");
    var box = document.getElementById("shortLanguageMismatch");
    if (!box) {
        box = document.createElement("div"); box.id = "shortLanguageMismatch";
        box.className = "credits-info-box";
        document.getElementById("progressSection").appendChild(box);
    }
    box.replaceChildren();
    var ar = window.currentLang === "ar", info = data.language_mismatch || {};
    var message = document.createElement("p");
    message.textContent = ar ? "يبدو أن الكلام بلغة أخرى. اختر لغة الفيديو للمتابعة." : "The speech appears to be in a different language. Choose the video's language to continue.";
    var select = document.createElement("select");
    select.setAttribute("aria-label", ar ? "لغة الفيديو الأصلية" : "Original video language");
    LisanSource.options(select, info.supported ? info.detected : currentSourceLanguage, ar ? "ar" : "en");
    var button = document.createElement("button");
    function label() { button.textContent = (ar ? "التبديل إلى " : "Switch to ") + LisanSource.name(select.value, ar ? "ar" : "en"); }
    select.onchange = label; label();
    button.onclick = async function () {
        button.disabled = true;
        try {
            var response = await fetch("/api/transcribe/" + encodeURIComponent(currentJobId) + "/source-language", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({source_language: select.value})});
            var result = await response.json();
            if (!response.ok) throw new Error(result.error || (ar ? "تعذّرت المتابعة. حاول مرة أخرى." : "Could not continue. Please try again."));
            currentSourceLanguage = LisanSource.normalise(result.source_language);
            var originalLanguageSelect = document.getElementById("sourceLanguage");
            if (originalLanguageSelect) originalLanguageSelect.value = currentSourceLanguage;
            box.remove();
            transcribePollTimer = setInterval(checkTranscribeProgress, 1000);
        } catch (error) { notify("error", error.message); button.disabled = false; }
    };
    box.append(message, select, button);
    return true;
}

(function () {
    function sourceControls() {
        LisanSource.mount(document.getElementById("sourceLanguageSection"), window.currentLang || "en");
        var heading = document.getElementById("thEnglish");
        if (heading) heading.textContent = LisanSource.name(currentSourceLanguage, window.currentLang || "en");
    }
    var previousRender = renderTable;
    renderTable = function () { var result = previousRender.apply(this, arguments); sourceControls(); return result; };
    if (typeof applyLang === "function") {
        var previousLang = applyLang;
        applyLang = function () { var result = previousLang.apply(this, arguments); sourceControls(); return result; };
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", sourceControls); else sourceControls();
})();


function sourceLineDuration(row) {
    if (currentSourceLanguage === "en") return (row.text || "").length / ENGLISH_CHARS_PER_SEC;
    return Math.max(0.1, (Number(row.end) || 0) - (Number(row.start) || 0));
}


function openShortSpeechRemoval(seg, index) {
    if (!currentJobId || !window.LisanSpeechRemoval) return;
    var id = currentJobId, lang = typeof currentLang === "string" ? currentLang : "en";
    var original = originalSegments.find(function (r) { return r.segment_id === seg.segment_id; }) || seg;
    LisanSpeechRemoval.open({job:id,endpoint:"/api/speech-removals/"+encodeURIComponent(id),
        current:function(){return currentJobId===id;},
        error:function(ex){notify("error",lang==="ar" ? "تعذّر حفظ المقطع. راجع التوقيت وحاول مرة أخرى." : ex.message);},
        saved:function(){window._mergeShownTotal=null;notify("info",lang==="ar" ? "حُفظت إزالة الكلام. تُطبّق عند الدمج التالي." : "Speech removal saved. Applied on the next merge.");refreshMergePrice();},
        player:{lang:lang,index:index+1,speaker:seg.speaker||"",text:seg.text||"",arabic:seg.arabic_text||"",
            start:Number(original.start),end:Number(original.end),duration:totalDuration,kind:"audio",
            fetchSource:function(){return workspaceHasMedia ? {url:"/api/source/"+encodeURIComponent(id),kind:"audio"} : null;}}
    });
}

// ===== 1.109.0: automatic translation, "Translate again", Long dub hand-over, "free credits used" note =====
(function () {
    var T2 = function (en, ar) { return window.currentLang === "ar" ? ar : en; };

    // ---- the Translate button: one function for the first run, new lines and a full new translation ----
    async function translateLines(list, auto) {
        if (!list.length) return false;
        notify("info", auto ? T2("Translating to Arabic automatically…", "جارٍ الترجمة إلى العربية تلقائياً…")
                            : T2("Translating " + list.length + " line(s) to Arabic…", "جارٍ ترجمة " + list.length + " سطر إلى العربية…"));
        showBusy("Translating to Arabic… this takes a few seconds.", "جارٍ الترجمة إلى العربية… يستغرق ذلك بضع ثوانٍ.");
        try {
            var res = await fetch("/api/translate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(translateBody(list)) });
            var data = await res.json();
            if (data.error) { notify("error", data.error); return false; }
            adoptHeardGenders(data);
            var matched = 0;
            (data.translated_segments || []).forEach(function (item) {
                var seg = segmentsData.find(function (s) { return s.segment_id === item.segment_id; });
                if (seg) { seg.arabic_text = item.arabic_text || ""; seg.gender_check = item.gender_check === true; var clean = sanitizeStyle(item.emotion); if (clean) seg.emotion = clean; matched++; }
            });
            renderTable();
            notify("success", auto ? T2("The Arabic is ready. Check it in the table, then press Generate Arabic Audio.", "النص العربي جاهز. راجعه في الجدول ثم اضغط «توليد الصوت العربي».")
                                   : T2("Translation complete: " + matched + " line(s).", "اكتملت الترجمة: " + matched + " سطر."));
            fetchUsage();
            return matched > 0;
        } catch (e) { notify("error", e.message); return false; } finally { hideBusy(); }
    }

    function emptyLines() { return segmentsData.filter(function (s) { return !s.locked && !(s.arabic_text || "").trim(); }); }
    function hasArabic() { return segmentsData.some(function (s) { return (s.arabic_text || "").trim(); }); }

    window.translateButton = function () {
        var unlocked = segmentsData.filter(function (s) { return !s.locked; });
        if (!unlocked.length) { notify("error", T2("All lines are locked — nothing to translate.", "كل الأسطر مقفلة، فلا يوجد ما يُترجم.")); return; }
        if (!hasArabic()) { translateLines(unlocked, false); return; }
        var empty = emptyLines();
        if (empty.length) { translateLines(empty, false); return; }
        LisanDialog.confirm(T2("Translate all unlocked lines again? This replaces the Arabic text, including your own changes. Lock (🔒) the lines you want to keep.",
                               "هل تريد ترجمة كل الأسطر غير المقفلة من جديد؟ سيستبدل ذلك النص العربي، بما في ذلك تعديلاتك. اقفل (🔒) الأسطر التي تريد الاحتفاظ بها."),
                            { okText: T2("Translate again", "ترجم من جديد") }).then(function (ok) { if (ok) translateLines(unlocked, false); });
    };

    function labelButton() {
        var b = document.getElementById("btnTranslate"), l = document.getElementById("btnTranslateLabel");
        if (!b || !l) return;
        var text = (!segmentsData || !segmentsData.length || !hasArabic()) ? T2("Auto Translate to Arabic", "ترجمة تلقائية إلى العربية")
                 : emptyLines().length ? T2("Translate the new lines", "ترجمة الأسطر الجديدة")
                 : T2("🔄 Translate again", "🔄 ترجمة من جديد");
        if (l.textContent !== text) l.textContent = text;
    }
    if (typeof renderTable === "function") {
        var origRender = renderTable;
        renderTable = function () { var r = origRender.apply(this, arguments); try { labelButton(); lisanEmotionLabel(); } catch (e) {} return r; };
    }
    try { new MutationObserver(function () { labelButton(); lisanEmotionLabel(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] }); } catch (e) {}
    // 1.110.1: the emotion button says "again" once the check ran for this video
    window.lisanEmotionLabel = function () {
        var l = document.getElementById("btnEmotionsLabel");
        if (!l) return;
        var text = window._emotionsRun ? T2("🔄 Detect emotions again", "🔄 اكتشف المشاعر من جديد") : T2("Detect Emotions from Voice", "كشف المشاعر من الصوت");
        if (l.textContent !== text) l.textContent = text;
    };
    function firstLabel() { var l = document.getElementById("btnTranslateLabel"); if (l) l.textContent = T2("Auto Translate to Arabic", "ترجمة تلقائية إلى العربية"); labelButton(); lisanEmotionLabel(); }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", firstLabel); else firstLabel();

    // ---- automatic translation as soon as a new transcription is in ----
    if (typeof checkTranscribeProgress === "function") {
        var origCheck = checkTranscribeProgress, autoFor = {};
        checkTranscribeProgress = async function () {
            var prev = segmentsData, job = currentJobId;
            await origCheck.apply(this, arguments);
            if (job && !autoFor[job] && segmentsData !== prev && segmentsData && segmentsData.length && !hasArabic()) {
                autoFor[job] = true;
                window._emotionsRun = false; lisanEmotionLabel();
                var unlocked = segmentsData.filter(function (s) { return !s.locked && (s.text || "").trim(); });
                var ok = await translateLines(unlocked, true);
                if (!ok) notify("info", T2("The automatic translation did not finish. Press “Auto Translate to Arabic” in Step 2.", "لم تكتمل الترجمة التلقائية. اضغط «ترجمة تلقائية إلى العربية» في الخطوة 2."));
                // 1.110.1: then the emotion check from the voice starts by itself (after the translation, which also sets a style)
                else if (currentJobId === job && typeof detectEmotions === "function") {
                    var started = await detectEmotions(true);
                    if (!started) notify("info", T2("The emotion check did not start. Press “Detect emotions again” in Step 2.", "لم يبدأ فحص المشاعر. اضغط «اكتشف المشاعر من جديد» في الخطوة 2."));
                }
            }
        };
    }

    // ---- safety net: Generate without any Arabic jumps to the Translate button ----
    if (typeof generateAudio === "function") {
        var origGen = generateAudio;
        generateAudio = function () {
            if (segmentsData && segmentsData.length && !hasArabic()) {
                notify("error", T2("First translate the text: press “Auto Translate to Arabic” in Step 2.", "ترجم النص أولاً: اضغط «ترجمة تلقائية إلى العربية» في الخطوة 2."));
                var b = document.getElementById("btnTranslate");
                if (b) { b.scrollIntoView({ behavior: "smooth", block: "center" }); b.style.boxShadow = "0 0 0 4px #f59e0b"; setTimeout(function () { b.style.boxShadow = ""; }, 3000); }
                return;
            }
            return origGen.apply(this, arguments);
        };
    }

    // ---- a video too long for a short dub goes to Long dub with the same file ----
    window.lisanHandOffToLongDub = function (file) {
        var go = function () { location.href = "/dub-long?from=short"; };
        try {
            var req = indexedDB.open("lisan_handoff", 1);
            req.onupgradeneeded = function () { req.result.createObjectStore("files"); };
            req.onsuccess = function () {
                try {
                    var tx = req.result.transaction("files", "readwrite");
                    tx.objectStore("files").put({ file: file, at: Date.now() }, "short_to_long");
                    tx.oncomplete = go;
                    tx.onerror = go;
                } catch (e) { go(); }
            };
            req.onerror = go;
        } catch (e) { go(); }
    };

    // ---- free credits used up: what the smallest pack buys ----
    function freeCreditsNote() {
        Promise.all([
            fetch("/api/user/info", { credentials: "same-origin" }).then(function (r) { return r.json(); }),
            fetch("/api/billing/packs").then(function (r) { return r.json(); })
        ]).then(function (res) {
            var u = res[0] || {}, d = res[1] || {};
            if (u.is_guest || !u.watermark || typeof u.credits !== "number" || u.credits >= 20) return;     // only free accounts that are (almost) out of credits
            try { if (sessionStorage.getItem("lisan_free_note_closed") === "1") return; } catch (e) {}
            var packs = Object.keys(d.packs || {}).map(function (k) { return d.packs[k]; }).filter(function (p) { return p && p.amount_usd > 0; })
                .sort(function (a, b) { return a.amount_usd - b.amount_usd; });
            if (!packs.length) return;
            var p = packs[0], per = parseFloat(d.longDubPerMin) || 0, mins = per > 0 ? Math.floor(p.credits / per) : 0;
            var price = "$" + (p.amount_usd % 1 ? p.amount_usd.toFixed(2) : String(p.amount_usd));
            var minAr = (mins >= 3 && mins <= 10) ? "دقائق" : "دقيقة";
            var text = T2("You have used your free credits. " + p.credits.toLocaleString() + " credits cost " + price + (mins ? ", enough for about " + mins + " more minutes of long dub" : "") + ", and your videos come without the Lisan AI logo.",
                          "لقد استخدمت رصيدك المجاني. " + p.credits.toLocaleString() + " رصيد مقابل " + price + (mins ? "، وهو ما يكفي لنحو " + mins + " " + minAr + " إضافية من الدبلجة الطويلة" : "") + "، وتصبح فيديوهاتك بلا شعار Lisan AI.");
            var box = document.createElement("div");
            box.id = "freeCreditsNote";
            box.style.cssText = "display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 14px;padding:12px 14px;border-radius:10px;background:#fff7e6;border:1px solid #f0c36d;color:#5b4300;font-size:14px;";
            var span = document.createElement("span"); span.style.flex = "1 1 260px"; span.textContent = text;
            var buy = document.createElement("button"); buy.className = "green"; buy.textContent = T2("Buy credits", "اشترِ رصيداً");
            buy.onclick = function () { if (typeof openBuyModal === "function") openBuyModal(); else location.href = "/pricing"; };
            var x = document.createElement("button"); x.className = "btn-plain"; x.textContent = "✕"; x.setAttribute("aria-label", T2("Close", "إغلاق"));
            x.style.cssText = "background:none;border:none;font-size:16px;cursor:pointer;color:#5b4300;";
            x.onclick = function () { box.remove(); try { sessionStorage.setItem("lisan_free_note_closed", "1"); } catch (e) {} };
            box.appendChild(span); box.appendChild(buy); box.appendChild(x);
            var anchor = document.getElementById("step1Card");
            if (anchor && anchor.parentNode && !document.getElementById("freeCreditsNote")) anchor.parentNode.insertBefore(box, anchor);
        }).catch(function () {});
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", freeCreditsNote); else freeCreditsNote();
})();
