/* Lisan AI: the new design of the short dub (1.113.0, see short_design.py).
 *
 * Loaded only when the server adds class="sd-new" to <html> (admin switch, or /app?design=new). It does not replace any of
 * app.js: it moves the page's own buttons, fields and sections into 4 steps and a few menus, so every button keeps its own
 * handler, price and translation, and the old design is the same page without this file.
 *   1 Upload  : #step1Card + the Start button, consent and speaker setup of #step1_5Card ("More options")
 *   2 Text    : #editorSection (tools in one menu, the timeline above the lines, every line a card with a ⋯ menu)
 *   3 Voices  : #speakerVoicesSection + cloning (#voicesSection, #cloneAnalysisSection) + #generateSection
 *   4 Result  : #resultSection + the volume/mix card (#volumeSection) + #mergeSection; lip-sync stays its own card
 * Notes move behind the page's own (?) buttons (LisanTip, dialogs.js). Text that exists only here is set in English or Arabic
 * by paint() and marked data-i18n="none" so app.js's translator leaves it alone. */
(function () {
  "use strict";
  var root = document.documentElement;
  if (!root.classList.contains("sd-new") || window.LisanShortNew) return;
  window.LisanShortNew = true;

  // ------------------------------------------------------------------ helpers
  function ar() { return root.lang === "ar" || window.currentLang === "ar"; }
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  var texts = [];
  function say(e, en, arText, html) {
    if (!e) return e;
    e.setAttribute("data-i18n", "none");
    texts.push([e, en, arText, !!html]);
    paintOne(texts[texts.length - 1]);
    return e;
  }
  function paintOne(x) { var v = ar() ? x[2] : x[1]; if (x[3]) { if (x[0].innerHTML !== v) x[0].innerHTML = v; } else if (x[0].textContent !== v) x[0].textContent = v; }
  function paint() { texts.forEach(paintOne); }
  function tipText(en, arText) { return function () { return ar() ? arText : en; }; }
  function tip(host, sources) {
    if (!host || !window.LisanTip) return null;
    return LisanTip.attach(host, sources);
  }
  function hidden(e) { return !e || e.classList.contains("hidden"); }
  function firstText(btn, en, arText) {
    // set the label of a button that also holds a price badge (<span class="badge">) without removing the badge
    if (!btn) return;
    var span = btn.querySelector(":scope > .sd-lbl");
    if (!span) {
      span = el("span", "sd-lbl");
      Array.prototype.slice.call(btn.childNodes).forEach(function (n) { if (n.nodeType === 3) btn.removeChild(n); });
      btn.insertBefore(span, btn.firstChild);
    }
    btn.setAttribute("data-i18n", "none");
    say(span, en, arText);
  }
  function stepTitle(h3, n, en, arText) {
    if (!h3) return;
    h3.setAttribute("data-i18n", "none");
    Array.prototype.slice.call(h3.childNodes).forEach(function (c) { if (!(c.nodeType === 1 && c.classList.contains("lt-btn"))) h3.removeChild(c); });
    var num = el("span", "sd-n", String(n)), label = el("span", "sd-t");
    h3.insertBefore(label, h3.firstChild); h3.insertBefore(num, label);
    say(label, en, arText);
    h3.classList.add("sd-h");
  }
  function details(cls, en, arText, open) {
    var d = el("details", "sd-more " + (cls || "")), s = el("summary");
    say(s, en, arText); d.appendChild(s);
    var body = el("div", "sd-more-in"); d.appendChild(body);
    if (open) d.open = true;
    return { d: d, body: body };
  }
  function menu(btnEn, btnAr) {
    var wrap = el("span", "sd-dd"), b = el("button", "sd-ghost"); b.type = "button";
    say(b, btnEn, btnAr);
    var m = el("div", "sd-menu");
    b.addEventListener("click", function (e) { e.stopPropagation(); var was = m.classList.contains("open"); closeMenus(); if (!was) m.classList.add("open"); });
    m.addEventListener("click", function (e) { if (e.target.closest("button") && !e.target.closest(".lt-btn")) m.classList.remove("open"); });
    wrap.appendChild(b); wrap.appendChild(m);
    return { wrap: wrap, btn: b, menu: m };
  }
  function closeMenus() { document.querySelectorAll(".sd-menu.open").forEach(function (m) { m.classList.remove("open"); }); }
  document.addEventListener("click", function (e) { if (!e.target.closest || !e.target.closest(".sd-dd")) closeMenus(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenus(); });
  function jobId() { try { return typeof currentJobId !== "undefined" && currentJobId ? String(currentJobId) : ""; } catch (e) { return ""; } }
  function segs() { try { return (typeof segmentsData !== "undefined" && segmentsData) || []; } catch (e) { return []; } }

  // ------------------------------------------------------------------ the 4 steps bar
  var STEPS = [["Upload", "الرفع", "step1Card"], ["Text", "النص", "editorSection"], ["Voices", "الأصوات", "speakerVoicesSection"], ["Result", "النتيجة", "resultSection"]];
  var stepper = el("nav", "sd-stepper"); stepper.setAttribute("aria-label", "Steps");
  var stepEls = STEPS.map(function (s, i) {
    var b = el("button", "sd-st"); b.type = "button";
    var n = el("i", null, String(i + 1)), t = el("span"); say(t, s[0], s[1]);
    b.appendChild(n); b.appendChild(t);
    b.addEventListener("click", function () { var c = $(s[2]); if (c && !hidden(c)) c.scrollIntoView({ behavior: "smooth", block: "start" }); });
    stepper.appendChild(b);
    return b;
  });
  function stepState() {
    var text = !hidden($("editorSection")), result = !hidden($("resultSection"));
    var state = [result || text ? "done" : "now", result ? "done" : (text ? "now" : ""), result ? "done" : (text ? "now" : ""), result ? "now" : ""];
    stepEls.forEach(function (b, i) {
      var c = "sd-st" + (state[i] ? " " + state[i] : ""), n = state[i] === "done" ? "✓" : String(i + 1);
      if (b.className !== c) b.className = c;
      if (b.firstChild.textContent !== n) b.firstChild.textContent = n;
      b.disabled = !state[i];
    });
    root.classList.toggle("sd-res", result);
    root.classList.toggle("sd-text", text);
  }

  // ------------------------------------------------------------------ step 1: upload
  function buildStep1() {
    var card = $("step1Card"), main = card && card.querySelector(".step1-main");
    if (!main) return;
    var h = $("step1Title");
    stepTitle(h, 1, "Upload your video", "ارفع الفيديو");
    var sub = el("p", "sd-sub"); say(sub, "Choose a clip of 4 to 30 seconds. You can pick the part after uploading.", "اختر مقطعاً من ٤ إلى ٣٠ ثانية. يمكنك تحديد الجزء بعد الرفع.");
    h.parentNode.insertBefore(sub, h.nextSibling);
    tip(h, [$("noTrainNote"), $("step1CreditsNote"), $("tempFileWarning")].filter(Boolean));
    var upText = $("fileUploadText");
    var dz = $("uploadMediaBtn");
    if (dz) {
      dz.classList.add("sd-drop");
      var small = el("small", "sd-drop-s"); say(small, "Video or audio, 4 to 30 seconds", "فيديو أو صوت، من ٤ إلى ٣٠ ثانية");
      dz.appendChild(small);
      // drop a file on the box: the same path as choosing it (onFileSelected on #audioFile)
      ["dragenter", "dragover"].forEach(function (n) { dz.addEventListener(n, function (e) { e.preventDefault(); dz.classList.add("sd-over"); }); });
      ["dragleave", "drop"].forEach(function (n) { dz.addEventListener(n, function () { dz.classList.remove("sd-over"); }); });
      dz.addEventListener("drop", function (e) {
        e.preventDefault();
        var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0], input = $("audioFile");
        if (!f || !input) return;
        try { var dt = new DataTransfer(); dt.items.add(f); input.files = dt.files; input.dispatchEvent(new Event("change", { bubbles: true })); } catch (err) {}
      });
    }
    if (upText) upText.setAttribute("data-sd", "1");

    // the Start button, its progress bar and the consent box: under the upload box, shown when step 1.5 would be shown
    var s15 = $("step1_5Card"), startBtn = s15 && s15.querySelector("button[onclick^='startTranscribe']"), prog = $("progressSection");
    var row = el("div", "sd-startrow hidden"); row.id = "sdStartRow";
    var consent = $("voiceConsentSection");
    var startLine = el("div", "sd-row");
    if (startBtn) { startBtn.classList.add("sd-main"); startLine.appendChild(startBtn); }
    row.appendChild(startLine);
    if (prog) row.appendChild(prog);
    var upRow = $("step1UploadRow");
    upRow.parentNode.insertBefore(row, upRow.nextSibling);
    if (consent) row.insertBefore(consent, startLine);
    if (consent) {
      var lab = consent.querySelector("label");
      if (lab) tip(lab, tipText("We ask this because the dub can copy the voices of the people in the video. Only dub videos you made yourself or have permission to use.",
                               "نسأل عن ذلك لأن الدبلجة قد تنسخ أصوات الأشخاص في الفيديو. دبلج فقط مقاطع صنعتها بنفسك أو لديك إذن باستخدامها."));
    }
    function syncStart() { row.classList.toggle("hidden", hidden(s15)); }
    syncStart();
    if (s15) new MutationObserver(syncStart).observe(s15, { attributes: true, attributeFilter: ["class"] });

    // More options: lip-sync, speakers, language of the video, open a saved project
    var more = details("sd-more1", "More options", "خيارات أخرى");
    row.parentNode.insertBefore(more.d, row.nextSibling);
    var lip = $("lipsyncChoiceSection");
    if (lip) {
      more.body.appendChild(lip);
      var alpha = $("lipsyncAlphaChoiceNote"), lipLab = $("lipsyncChoiceLabel");
      if (alpha && lipLab) tip(lipLab.parentNode, alpha);
    }
    if (s15) {
      var sp = el("div", "sd-speakers");
      Array.prototype.slice.call(s15.children).forEach(function (c) {
        if (c.tagName === "H3" || c === prog || c === startBtn) return;
        if (c.tagName === "BR") { c.remove(); return; }
        sp.appendChild(c);
      });
      more.body.appendChild(sp);
    }
    var src = $("sourceLanguageSection");
    if (src) more.body.appendChild(src);
    var lp = $("loadProjectStep1Btn");
    if (lp) {
      var lpRow = el("div", "sd-lp"); lp.classList.add("sd-ghost"); lp.classList.remove("green");
      firstText(lp, "📂 Open a saved project", "📂 فتح مشروع محفوظ");
      lpRow.appendChild(lp); lpRow.appendChild($("projectFileStep1"));
      tip(lpRow, tipText("Opens a project you saved with 💾 Save project. Then upload the same video again to listen to and change the lines.",
                         "يفتح مشروعاً حفظته بزر 💾 حفظ المشروع. ثم ارفع الفيديو نفسه مرة أخرى للاستماع إلى الأسطر وتغييرها."));
      more.body.appendChild(lpRow);
    }
  }

  // ------------------------------------------------------------------ step 2: text
  var tlOrig = null, tlRaf = 0;
  function buildStep2() {
    var card = $("editorSection");
    if (!card) return;
    var h = card.querySelector("h3");
    stepTitle(h, 2, "Check the Arabic text", "راجع النص العربي");
    var note = $("textStepsNote");
    tip(h, [note, tipText("Click a line's text, speaker, style or 🎭 to change it. ⋯ on a line has more: check the style or gender, add, lock or delete a line.",
                          "اضغط على نص السطر أو متحدثه أو أسلوبه أو 🎭 لتغييره. وفي ⋯ على السطر المزيد: فحص الأسلوب أو الجنس، وإضافة سطر أو قفله أو حذفه.")].filter(Boolean));

    // tools: every button of the old toolbar, in one menu
    var bar = el("div", "sd-toolbar");
    var count = el("span", "sd-count"); bar.appendChild(count);
    var tools = menu("⋯ Tools", "⋯ أدوات");
    bar.appendChild(tools.wrap);
    var kids = Array.prototype.slice.call(card.children);
    var moved = [];
    kids.forEach(function (c) {
      if (c.tagName === "BUTTON") moved.push(c);
      else if (c.tagName === "BR") c.remove();
    });
    // the order in the menu: text tools first, then subtitles and the project
    function rank(b) {
      var on = b.getAttribute("onclick") || "", id = b.id || "";
      if (id === "btnTranslate") return 1; if (/addTashkeel/.test(on)) return 2; if (id === "btnEmotions") return 3; if (/autoFixTiming/.test(on)) return 4;
      if (/subsFile/.test(on)) return 10; if (id === "subsUndoBtn") return 11; if (/exportSRT/.test(on)) return 12; if (/exportSBV/.test(on)) return 13; if (/saveProject/.test(on)) return 14;
      return 20;
    }
    moved.sort(function (a, b) { return rank(a) - rank(b); }).forEach(function (b, i, all) {
      if (i && rank(all[i - 1]) < 10 && rank(b) >= 10) tools.menu.appendChild(el("hr"));
      b.classList.add("sd-mi");
      tools.menu.appendChild(b);
    });
    var lockAll = el("button", "sd-mi"); lockAll.type = "button";
    say(lockAll, "🔒 Lock or unlock all lines", "🔒 قفل كل الأسطر أو فتحها");
    lockAll.addEventListener("click", function () { var b = $("lockAllBtn2"); if (b) b.click(); });
    tools.menu.appendChild(lockAll);
    var tableWrap = $("segmentsTable");
    while (tableWrap && tableWrap.parentNode !== card) tableWrap = tableWrap.parentNode;
    card.insertBefore(bar, tableWrap);
    function countLines() {
      var s = segs(), names = {};
      s.forEach(function (x) { names[x.speaker || "Speaker 1"] = 1; });
      var n = s.length, k = Object.keys(names).length;
      count.setAttribute("data-i18n", "none");
      var ct = ar() ? (n + " سطر · " + k + " متحدث") : (n + (n === 1 ? " line · " : " lines · ") + k + (k === 1 ? " speaker" : " speakers"));
      if (count.textContent !== ct) count.textContent = ct;
    }
    window._sdCountLines = countLines;

    // the timeline, above the lines (it used to appear only with the result)
    var ts = $("timelineSection");
    if (ts) {
      card.insertBefore(ts, bar);
      ts.classList.add("sd-tl");
      var tr = $("tlTransport"), title = $("tlTitle");
      if (title) title.classList.add("sd-gone");
      var myTitle = el("b", "sd-tltitle");
      say(myTitle, "Timeline: listen and move the lines", "الخط الزمني: استمع وحرّك الأسطر");
      if (tr && title) tr.insertBefore(myTitle, title);
      tip(myTitle, tipText("Press ▶ to listen. Drag a line left or right to move it. Before the voice is made, ▶ plays the original and each line is as long as its original; the moves are used when the voice is made. After the voice is made, ▶ plays the Arabic dub and the light bar shows the real Arabic length: press Apply to rebuild with your moves, without paying for the voice again.",
                           "اضغط ▶ للاستماع. اسحب السطر يميناً أو يساراً لتحريكه. قبل إنشاء الصوت يشغّل ▶ الأصل ويكون كل سطر بطول أصله، وتُستخدم التحريكات عند إنشاء الصوت. وبعد إنشاء الصوت يشغّل ▶ الدبلجة العربية ويُظهر الشريط الفاتح الطول الحقيقي للعربية: اضغط «تطبيق» لإعادة البناء بتحريكاتك، دون دفع ثمن الصوت مرة أخرى."));
      // before the voice exists: our own ▶ that plays the original, with a marker on the timeline
      var ob = el("button", "tl-play sd-origplay"); ob.type = "button"; ob.textContent = "▶";
      ob.setAttribute("aria-label", "Play the original");
      ob.addEventListener("click", playOriginal);
      if (tr) tr.insertBefore(ob, tr.firstChild);
    }
  }
  function playOriginal() {
    var id = jobId(); if (!id) return;
    if (!tlOrig) { tlOrig = new Audio(); tlOrig.preload = "auto"; }
    var want = "/api/source/" + encodeURIComponent(id);
    if (tlOrig.dataset.src !== want) { tlOrig.src = want; tlOrig.dataset.src = want; }
    if (tlOrig.paused) { var p = tlOrig.play(); if (p && p.catch) p.catch(function () {}); } else tlOrig.pause();
    tickOrig();
  }
  function tickOrig() {
    cancelAnimationFrame(tlRaf);
    var wrap = $("timelineWrap"), btn = document.querySelector(".sd-origplay");
    if (btn) btn.classList.toggle("playing", !!(tlOrig && !tlOrig.paused));
    if (!wrap || !tlOrig) return;
    var span = window._tlSpan > 0 ? window._tlSpan : 0;
    var mk = wrap.querySelector(".sd-mk");
    if (!mk) { mk = el("div", "sd-mk"); wrap.appendChild(mk); }
    if (span) mk.style.left = Math.max(0, Math.min(tlOrig.currentTime / span, 1)) * (wrap.clientWidth || 1) + "px";
    mk.style.display = tlOrig.paused && !tlOrig.currentTime ? "none" : "block";
    var tm = $("tlTime");
    if (tm && !root.classList.contains("sd-res")) {
      var f = function (t) { t = Math.max(0, t || 0); var m = Math.floor(t / 60), s = (t - m * 60).toFixed(1); return m + ":" + (s < 10 ? "0" : "") + s; };
      tm.textContent = f(tlOrig.currentTime) + " / " + f(isFinite(tlOrig.duration) ? tlOrig.duration : 0);
    }
    if (!tlOrig.paused) tlRaf = requestAnimationFrame(tickOrig);
  }
  function syncTimeline() {
    var ts = $("timelineSection"), card = $("editorSection");
    if (!ts || !card) return;
    var on = !hidden(card) && segs().some(function (s) { return (s.arabic_text || "").trim(); });
    if (on && ts.classList.contains("hidden")) {
      ts.classList.remove("hidden");
      if (typeof window.renderTimeline === "function") try { window.renderTimeline(); } catch (e) {}
    }
    if (root.classList.contains("sd-res") && tlOrig && !tlOrig.paused) tlOrig.pause();
  }
  // moves made on the timeline before the voice exists are applied right after it is made (a free rebuild, /api/remix_audio)
  var movesAtGenerate = false;
  function hasMoves() {
    try { return Object.keys(segmentOffsets || {}).some(function (k) { return Math.abs(segmentOffsets[k]) > 0.001; }); } catch (e) { return false; }
  }
  function watchGenerate() {
    var gb = $("generateButton");
    if (gb) gb.addEventListener("click", function () { movesAtGenerate = hasMoves(); }, true);
    var ar0 = $("audioResults");
    if (!ar0) return;
    new MutationObserver(function () {
      if (!movesAtGenerate || !ar0.querySelector("audio")) return;
      movesAtGenerate = false;
      setTimeout(function () { if (typeof window.confirmTimeline === "function") window.confirmTimeline(); }, 600);
    }).observe(ar0, { childList: true, subtree: true });
  }

  // every line as a card: the same row (same inputs and handlers), laid out by short_new.css; the less used buttons go into ⋯
  var SPK = {};
  function lineCards() {
    var body = document.querySelector("#segmentsTable tbody");
    if (!body) return;
    var s = segs();
    var order = [];
    s.forEach(function (x) { var n = x.speaker || "Speaker 1"; if (order.indexOf(n) < 0) order.push(n); });
    Array.prototype.forEach.call(body.rows, function (row, i) {
      var seg = s[i];
      if (seg) {
        var k = order.indexOf(seg.speaker || "Speaker 1");
        row.className = row.className.replace(/\bsd-sp\d\b/g, "").trim() + " sd-sp" + ((k < 0 ? 0 : k) % 6);
      }
      if (row.dataset.sd) { fitRow(row, i); return; }
      row.dataset.sd = "1";
      row.classList.add("sd-line");
      var cells = row.cells;
      if (cells.length < 8) return;
      cells[0].classList.add("sd-c-num"); cells[1].classList.add("sd-c-start"); cells[2].classList.add("sd-c-end");
      cells[3].classList.add("sd-c-spk"); cells[4].classList.add("sd-c-style"); cells[5].classList.add("sd-c-en");
      cells[6].classList.add("sd-c-ar"); cells[7].classList.add("sd-c-act");
      var num = cells[0].firstChild;
      if (num && num.nodeType === 3) num.nodeValue = "#" + num.nodeValue.trim();
      var arrow = el("span", "sd-arrow", "→"); cells[1].appendChild(arrow);
      // ⋯ menu: check style, check gender (when asked), add a line, lock, cut out speech, delete
      var act = cells[7];
      var dd = el("span", "sd-dd sd-linemenu"), b = el("button", "action-btn sd-ib", "⋯"); b.type = "button";
      b.setAttribute("aria-label", ar() ? "المزيد" : "More");
      var m = el("div", "sd-menu");
      b.addEventListener("click", function (e) { e.stopPropagation(); var was = m.classList.contains("open"); closeMenus(); if (!was) m.classList.add("open"); });
      m.addEventListener("click", function (e) { if (e.target.closest("button")) m.classList.remove("open"); });
      dd.appendChild(b); dd.appendChild(m);
      var check = Array.prototype.find.call(cells[4].querySelectorAll(":scope > button.action-btn"), function () { return true; });
      var buttons = Array.prototype.slice.call(act.querySelectorAll(":scope > button"));
      var ins = buttons.find(function (x) { return /^Insert$|^إدراج/.test((x.textContent || "").trim()) || (x.onclick && /insertSegmentAfter/.test(String(x.onclick))); });
      var del = buttons.find(function (x) { return x.classList.contains("red"); });
      var lock = buttons.find(function (x) { return /🔒|🔓/.test(x.textContent || ""); });
      var rest = buttons.filter(function (x) { return x !== ins && x !== del && x !== lock && !/^(▶|🔄|🎭)$/.test((x.textContent || "").trim()); });
      function item(btn, en, arText) {
        if (!btn) return;
        btn.classList.add("sd-mi");
        if (en) { btn.setAttribute("data-i18n", "none"); say(btn, en, arText); }
        m.appendChild(btn);
      }
      item(check, "🎧 Check the style from the audio", "🎧 افحص الأسلوب من الصوت");
      item(ins, "＋ Add a line after this one", "＋ أضف سطراً بعد هذا");
      if (lock) { var locked = /🔒/.test(lock.textContent); item(lock, locked ? "🔓 Unlock this line" : "🔒 Lock this line", locked ? "🔓 افتح قفل هذا السطر" : "🔒 اقفل هذا السطر"); }
      rest.forEach(function (x) { item(x); });
      if (del) { m.appendChild(el("hr")); item(del, "🗑 Delete this line", "🗑 احذف هذا السطر"); }
      act.appendChild(dd);
      // the fit badge: does the Arabic fit the line's time? (an estimate; the same rule as the long-dub cards)
      var fit = el("span", "sd-fit"); fit.setAttribute("data-i18n", "none");
      cells[4].appendChild(fit);
      var arT = cells[6].querySelector("textarea");
      if (arT) arT.addEventListener("input", function () { fitRow(row, i); });
      [cells[1], cells[2]].forEach(function (c) { var inp = c.querySelector("input"); if (inp) inp.addEventListener("input", function () { fitRow(row, i); }); });
      fitRow(row, i);
    });
    if (window._sdCountLines) window._sdCountLines();
  }
  function letters(t) { return String(t || "").replace(/[\sً-ٰٟـ.,!?؟،؛:;"'«»()\-–—…]/g, "").length; }
  function fitRow(row, i) {
    var fit = row.querySelector(".sd-fit"), s = segs(), seg = s[i];
    if (!fit || !seg) return;
    var arT = row.querySelector(".sd-c-ar textarea"), a = arT ? arT.value : seg.arabic_text;
    var st = parseFloat((row.querySelector(".sd-c-start input") || {}).value), en = parseFloat((row.querySelector(".sd-c-end input") || {}).value);
    if (!isFinite(st)) st = seg.start; if (!isFinite(en)) en = seg.end;
    var n = letters(a);
    if (!n || !(en > st)) { if (fit.textContent) { fit.className = "sd-fit"; fit.textContent = ""; } return; }
    var next = s[i + 1] ? s[i + 1].start : null;
    var room = Math.max(0.3, (en - st) + Math.max(0, Math.min(0.8, next == null ? 0.8 : next - en)));
    var stops = (String(a).match(/[.!?؟،,;؛:…]/g) || []).length;
    var r = (n / 11 + Math.max(0, stops - 1) * 0.3) / room;
    var cls = r <= 1 ? "ok" : (r <= 1.25 ? "tight" : "long");
    var ft = cls === "ok" ? (ar() ? "✓ مناسب" : "✓ fits") : cls === "tight" ? (ar() ? "ضيق · " : "tight · ") + r.toFixed(1) + "×" : (ar() ? "طويل جداً" : "too long");
    if (fit.className !== "sd-fit " + cls) fit.className = "sd-fit " + cls;
    if (fit.textContent !== ft) fit.textContent = ft;
    fit.title = ar() ? "تقدير من عدد الحروف العربية ووقت السطر (مع الوقفة بعده). السطر الضيق يُنطق أسرع قليلاً، والسطر الطويل جداً يُسرَّع عند الدبلجة."
                     : "An estimate from the number of Arabic letters and the time of the line (with the pause after it). A tight line is spoken a little faster; a line that is too long is sped up when it is dubbed.";
  }

  // ------------------------------------------------------------------ step 3: voices (+ cloning and Generate)
  function buildStep3() {
    var card = $("speakerVoicesSection");
    if (!card) return;
    var h = $("step4Title");
    stepTitle(h, 3, "Choose a voice for each speaker", "اختر صوتاً لكل متحدث");
    var sub = el("p", "sd-sub"); say(sub, "Pick a studio voice from the list, or copy each speaker's own voice from the video.", "اختر صوتاً من الاستوديو من القائمة، أو انسخ صوت كل متحدث نفسه من الفيديو.");
    h.parentNode.insertBefore(sub, h.nextSibling);
    var bar = el("div", "sd-vtools"), autoTip = null;
    var buttons = Array.prototype.slice.call(card.querySelectorAll(":scope > button"));
    buttons.forEach(function (b) {
      var on = b.getAttribute("onclick") || "";
      if (/loadVoiceOptions/.test(on)) { b.classList.add("sd-gone"); return; }
      b.classList.add("sd-ghost");
      if (/autoAssignVoices/.test(on)) {
        firstText(b, "🎲 Choose voices for me", "🎲 اختر الأصوات عني");
        bar.appendChild(b);
        autoTip = tipText("🎲 listens to each speaker and picks the closest studio voice; you can still change every choice. It costs very little and is added to the price of the voice.",
                         "🎲 يستمع إلى كل متحدث ويختار أقرب صوت من الاستوديو، ويمكنك تغيير كل اختيار. التكلفة قليلة جداً وتُضاف إلى سعر الصوت.");
      } else if (/toggleVoiceLibraryBrowser/.test(on)) { firstText(b, "🌐 Listen to all voices", "🌐 استمع إلى كل الأصوات"); bar.appendChild(b); }
    });
    var vc = $("voicesSection"), clone = vc && vc.querySelector("button");
    if (clone) {
      clone.classList.add("sd-ghost"); clone.classList.remove("orange");
      firstText(clone, "🎙️ Copy their own voices from the video", "🎙️ انسخ أصواتهم من الفيديو");
      bar.insertBefore(clone, bar.firstChild);
      var cn = vc.querySelector(".note");
      tip(h, [tipText("Studio voices are ready-made Arabic voices; two speakers never get the same one. 🎙️ copies each speaker's own voice from the video: it costs a few credits per speaker and sounds best with 20 seconds of speech or more. After copying, choose 🎙️ in the speaker's list.",
                      "أصوات الاستوديو أصوات عربية جاهزة، ولا يحصل متحدثان على الصوت نفسه. 🎙️ ينسخ صوت كل متحدث نفسه من الفيديو: يكلّف بضعة أرصدة لكل متحدث، ويكون أفضل مع ٢٠ ثانية من الكلام أو أكثر. بعد النسخ اختر 🎙️ في قائمة المتحدث.")].concat(cn ? [cn] : []));
    }
    h.parentNode.insertBefore(bar, sub.nextSibling);
    if (autoTip) tip(bar, autoTip);
    var lib = $("voiceLibraryBrowser");
    if (lib) bar.parentNode.insertBefore(lib, bar.nextSibling);
    var ca = $("cloneAnalysisSection");
    if (ca) {
      ca.classList.add("sd-inner");
      var ch = ca.querySelector("h3");
      if (ch) { ch.setAttribute("data-i18n", "none"); say(ch, "🎙️ Which voices to copy?", "🎙️ أي الأصوات تُنسخ؟"); }
      (lib || bar).parentNode.insertBefore(ca, (lib || bar).nextSibling);
    }
    // Generate: the same card, under the voices, with its settings behind ⚙
    var gen = $("generateSection");
    if (gen) {
      gen.classList.add("sd-gen");
      var gh = gen.querySelector("h3"); if (gh) gh.classList.add("sd-gone");
      var gb = $("generateButton");
      if (gb) { gb.classList.add("sd-go"); firstText(gb, "▶ Make the Arabic voice", "▶ أنشئ الصوت العربي"); }
      var set = details("sd-set", "⚙ Settings", "⚙ الإعدادات");
      ["durationModeWrap", "enhanceBgRow"].forEach(function (id) { var x = $(id); if (x) set.body.appendChild(x); });
      Array.prototype.slice.call(set.body.querySelectorAll("br")).forEach(function (b) { b.remove(); });
      var line = el("div", "sd-genline");
      if (gb) { gb.parentNode.insertBefore(line, gb); line.appendChild(gb); }
      line.appendChild(set.d);
      var lab = $("durationMode") && $("durationMode").previousElementSibling;
      if (lab) tip(lab, tipText("Exact: the Arabic is fitted into the length of the clip. Extend: the clip gets a little longer when the Arabic needs more time.",
                                "المدة نفسها: تُوضع العربية داخل طول المقطع. تمديد: يطول المقطع قليلاً عندما تحتاج العربية وقتاً أكثر."));
    }
  }
  function markVoices() {
    var body = document.querySelector("#speakerVoicesTable tbody");
    if (!body) return;
    var missing = 0;
    Array.prototype.forEach.call(body.rows, function (row) {
      var sel = row.querySelector("select:not([data-sd-age])");
      var sels = row.querySelectorAll("select"), voice = null;
      Array.prototype.forEach.call(sels, function (x) { if (!voice && Array.prototype.some.call(x.options, function (o) { return /voice|صوت|clone|🎙/i.test(o.textContent) || o.value.indexOf(":") > 0; })) voice = x; });
      voice = voice || sel;
      if (!voice) return;
      var need = !voice.value;
      voice.classList.toggle("sd-need", need);
      var hint = row.querySelector(".sd-hint");
      if (need) {
        missing++;
        if (!hint) { hint = el("div", "sd-hint"); hint.setAttribute("data-i18n", "none"); voice.parentNode.appendChild(hint); }
        var ht = ar() ? "اختر صوتاً للمتابعة." : "Choose a voice to continue.";
        if (hint.textContent !== ht) hint.textContent = ht;
        if (!voice.dataset.sdHook) { voice.dataset.sdHook = "1"; voice.addEventListener("change", function () { setTimeout(markVoices, 50); }); }
      } else if (hint) hint.remove();
    });
    root.classList.toggle("sd-voices-missing", missing > 0);
  }

  // ------------------------------------------------------------------ step 4: result
  function buildStep4() {
    var card = $("resultSection");
    if (!card) return;
    var h = card.querySelector("h3");
    stepTitle(h, 4, "Your Arabic dub", "دبلجتك العربية");
    var saved = $("resultSavedBanner");
    if (saved) tip(h, saved);
    var vol = $("volumeSection");
    if (vol) {
      var mix = details("sd-mix", "🔊 Volume and mix of each line", "🔊 مستوى الصوت ومزج كل سطر");
      var vh = vol.querySelector("h3"); if (vh) vh.classList.add("sd-gone");
      vol.classList.add("sd-inner");
      mix.body.appendChild(vol);
      var ar0 = $("audioResults");
      card.insertBefore(mix.d, ar0 ? ar0.nextSibling : null);
      var vn = $("volumeMatchNote");
      if (vn) tip(mix.d.querySelector("summary"), vn);
      // the mix card shows and hides itself (class "hidden"); the menu follows it
      var syncMix = function () { mix.d.classList.toggle("hidden", hidden(vol)); };
      syncMix();
      new MutationObserver(syncMix).observe(vol, { attributes: true, attributeFilter: ["class"] });
    }
    var back = el("p", "sd-back");
    say(back, "⏱ To move a line, use the timeline in Step 2, then press Apply there. To change one line, press 🔄 or 🎭 on it in Step 2: only that line is made again.",
              "⏱ لتحريك سطر استخدم الخط الزمني في الخطوة ٢ ثم اضغط «تطبيق» هناك. ولتغيير سطر واحد اضغط 🔄 أو 🎭 عليه في الخطوة ٢: يُعاد إنشاء ذلك السطر فقط.");
    var mergeSec = $("mergeSection");
    card.insertBefore(back, mergeSec || null);
    var lip = $("lipsyncSection");
    if (lip) {
      var lt = $("lipsyncStepTitle");
      if (lt) { lt.setAttribute("data-i18n", "none"); say(lt, "👄 Lip-sync", "👄 مزامنة الشفاه"); }
      var lh = lip.querySelector("h3");
      if (lh) tip(lh, [$("lipsyncAlphaNote"), $("lipsyncNote")].filter(Boolean));
    }
  }

  // ------------------------------------------------------------------ step numbers in messages
  // app.js's messages name the old 9 steps ("play Step 6", "Pick voices in Step 4", "Re-clone in Step 3.5"). In the new design the
  // same message names the new step: 1 and 1.5 -> 1, 2 -> 2, 3 to 5 -> 3, 5.5 to 7 -> 4. Only the text shown on screen changes
  // (pop-up messages, their history, message boxes, (?) bubbles), so app.js's own translations of the messages keep working.
  function newStep(n, d) {
    var v = parseFloat(n + (d ? "." + d : ""));
    return v < 2 ? 1 : v < 3 ? 2 : v < 5.5 ? 3 : 4;
  }
  function renumber(t) {
    if (!t || !/Step \d|الخطوة \d/.test(t)) return t;
    return t.replace(/\bthe Step 4 table\b/g, "the Step 3 list").replace(/\bStep 4 table\b/g, "Step 3 list")
            .replace(/جدول الخطوة 4/g, "قائمة الخطوة 3")
            .replace(/\bStep (\d)(?:\.(\d))?/g, function (m, n, d) { return "Step " + newStep(n, d); })
            .replace(/الخطوة (\d)(?:\.(\d))?/g, function (m, n, d) { return "الخطوة " + newStep(n, d); });
  }
  var MSG_AREAS = "#notifyPanel, #notifyHistoryPanel, .ld-overlay, .lt-bubble";
  var written = typeof WeakMap === "function" ? new WeakMap() : null;      // each text is renumbered once (4 must not become 3 again)
  function fixText(t) {
    if (written && written.get(t) === t.nodeValue) return;
    var v = renumber(t.nodeValue);
    if (v !== t.nodeValue) t.nodeValue = v;
    if (written) written.set(t, t.nodeValue);
  }
  function fixSteps(node) {
    if (!node) return;
    if (node.nodeType === 3) {
      var p = node.parentNode;
      if (p && p.closest && p.closest(MSG_AREAS)) fixText(node);
      return;
    }
    if (node.nodeType !== 1) return;
    var inside = node.closest && node.closest(MSG_AREAS);
    var roots = inside ? [node] : Array.prototype.slice.call(node.querySelectorAll ? node.querySelectorAll(MSG_AREAS) : []);
    roots.forEach(function (r) {
      var w = document.createTreeWalker(r, NodeFilter.SHOW_TEXT), t;
      while ((t = w.nextNode())) fixText(t);
    });
  }
  function watchSteps() {
    fixSteps(document.body);
    new MutationObserver(function (list) {
      list.forEach(function (m) {
        if (m.type === "characterData") fixSteps(m.target);
        else Array.prototype.forEach.call(m.addedNodes, fixSteps);
      });
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  window._sdRenumber = renumber;

  // ------------------------------------------------------------------ start
  function hookRender(name, after) {
    var prev = window[name];
    if (typeof prev !== "function" || prev._sd) return;
    var wrapped = function () {
      var r = prev.apply(this, arguments);
      if (r && typeof r.then === "function") r.then(function () { try { after(); } catch (e) {} });
      else try { after(); } catch (e) {}
      return r;
    };
    wrapped._sd = true;
    window[name] = wrapped;
  }
  function start() {
    var mode = $("modeSwitch");
    if (mode && mode.parentNode) mode.parentNode.insertBefore(stepper, mode.nextSibling);
    [buildStep1, buildStep2, buildStep3, buildStep4, watchGenerate, watchSteps].forEach(function (f) { try { f(); } catch (e) { if (window.console) console.error("short_new:", e); } });
    hookRender("renderTable", lineCards);
    hookRender("renderSpeakerVoices", markVoices);
    var tb = document.querySelector("#segmentsTable tbody");
    if (tb) new MutationObserver(function () { lineCards(); }).observe(tb, { childList: true });
    var vb = document.querySelector("#speakerVoicesTable tbody");
    if (vb) new MutationObserver(function () { markVoices(); }).observe(vb, { childList: true, subtree: true });
    lineCards(); markVoices(); stepState();
    var watch = new MutationObserver(function () { stepState(); syncTimeline(); });
    ["editorSection", "resultSection", "speakerVoicesSection", "timelineSection"].forEach(function (id) { var x = $(id); if (x) watch.observe(x, { attributes: true, attributeFilter: ["class"] }); });
    new MutationObserver(function () { paint(); lineCards(); markVoices(); if (window._sdCountLines) window._sdCountLines(); }).observe(root, { attributes: true, attributeFilter: ["lang"] });
    try { if (window.lisanTrace) window.lisanTrace.msg("info", "Design: new short dub page (1.113.0)"); } catch (e) {}
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
