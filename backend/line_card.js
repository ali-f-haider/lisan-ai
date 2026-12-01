/* Lisan AI: one line of a long dub as a tidy card (1.112.0). Used by the long-dub page (/dub-long) and the correction page
 * (/dub-long-edit), so both look the same. The pages keep making their own controls (with their own handlers); this file only
 * places them:
 *   header  : [pick] #n  [from → to]  [⚠ notes]          [icons ...]  [⋯ More]
 *   body    : original text, then the Arabic with small icons inside its box
 *   footer  : chips (speaker, style, line ending, 🎭 how it is said)                    [fit badge]
 * LisanLineCard.build(opts) -> {el, fit(arabic, start, end, next), setActingChip(view)}.
 * LisanLineCard.icon(button, symbol, tip): turns a text button into a small icon button with a tooltip. */
(function () {
  "use strict";
  if (window.LisanLineCard) return;

  var TXT = {
    en: { more: "More", original: "Original", arabic: "Arabic", fitOk: "✓ fits", fitTight: "tight", fitLong: "too long",
          fitTip: "An estimate from the number of Arabic letters and the time of the line (with the pause after it). A tight line is spoken a little faster; a line that is too long is shortened or sped up when it is dubbed.",
          acting: "How it is said", actingNone: "not set" },
    ar: { more: "المزيد", original: "الأصل", arabic: "العربية", fitOk: "✓ مناسب", fitTight: "ضيق", fitLong: "طويل جداً",
          fitTip: "تقدير من عدد الحروف العربية ووقت السطر (مع الوقفة بعده). السطر الضيق يُنطق أسرع قليلاً، والسطر الطويل جداً يُختصر أو يُسرَّع عند الدبلجة.",
          acting: "كيف تُقال الجملة", actingNone: "غير محدد" }
  };
  var LETTERS_PER_SEC = 11, STOP_SEC = 0.3;     // a rough Arabic speaking rate (1.112.0, from the timing logs of real dubs)

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

  function icon(btn, symbol, tip) {
    if (!btn) return btn;
    btn.classList.add("lc-ib");
    btn.classList.remove("btn-plain");
    btn.textContent = symbol;
    btn.setAttribute("data-i18n", "none");
    if (tip) { btn.title = tip; btn.setAttribute("aria-label", tip); }
    return btn;
  }

  function closeMenus(except) {
    document.querySelectorAll(".lc-menu.open").forEach(function (m) { if (m !== except) m.classList.remove("open"); });
  }
  document.addEventListener("click", function (e) { if (!e.target.closest || !e.target.closest(".lc-dd")) closeMenus(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenus(); });

  function letters(text) { return String(text || "").replace(/[\sً-ٰٟـ.,!?؟،؛:;"'«»()\-–—…]/g, "").length; }
  function stops(text) { return (String(text || "").match(/[.!?؟،,;؛:…]/g) || []).length; }

  function fitOf(arabic, start, end, next, lang) {
    var t = TXT[lang === "ar" ? "ar" : "en"];
    var n = letters(arabic);
    if (!n) return null;
    var room = Math.max(0.3, (Number(end) - Number(start)) + Math.max(0, Math.min(0.8, (next == null ? 0.8 : Number(next) - Number(end)))));
    var natural = n / LETTERS_PER_SEC + Math.max(0, stops(arabic) - 1) * STOP_SEC;
    var r = natural / room;
    if (r <= 1.0) return { cls: "ok", text: t.fitOk, title: t.fitTip };
    if (r <= 1.25) return { cls: "tight", text: t.fitTight + " · " + r.toFixed(1) + "×", title: t.fitTip };
    return { cls: "long", text: t.fitLong, title: t.fitTip };
  }

  function build(o) {
    var lang = o.lang === "ar" ? "ar" : "en", t = TXT[lang];
    var card = o.card || el("div");
    card.classList.add("lc");
    if (o.speakerIndex != null) card.classList.add("lc-sp" + (o.speakerIndex % 6));
    // header
    var head = el("div", "lc-head");
    if (o.pick) head.appendChild(o.pick);
    if (o.number != null) head.appendChild(el("span", "lc-num", "#" + o.number));
    if (o.times && o.times.length === 2) {
      var times = el("span", "lc-times");
      times.appendChild(o.times[0]); times.appendChild(el("span", "lc-arrow", lang === "ar" ? "←" : "→")); times.appendChild(o.times[1]);
      head.appendChild(times);
    }
    (o.warnings || []).forEach(function (w) { if (w) { w.classList.add("lc-warn"); head.appendChild(w); } });
    var icons = el("span", "lc-icons");
    (o.icons || []).forEach(function (b) { if (b) icons.appendChild(b); });
    var more = (o.more || []).filter(Boolean);
    if (more.length) {
      var dd = el("span", "lc-dd");
      var mb = el("button", "lc-ib", "⋯"); mb.type = "button"; mb.title = t.more; mb.setAttribute("aria-label", t.more); mb.setAttribute("aria-haspopup", "true");
      var menu = el("div", "lc-menu");
      more.forEach(function (m) { m.classList.add("lc-mi"); m.classList.remove("btn-plain"); menu.appendChild(m); m.addEventListener("click", function () { menu.classList.remove("open"); }); });
      mb.addEventListener("click", function (e) { e.stopPropagation(); var was = menu.classList.contains("open"); closeMenus(); if (!was) menu.classList.add("open"); });
      dd.appendChild(mb); dd.appendChild(menu); icons.appendChild(dd);
    }
    head.appendChild(icons);
    card.appendChild(head);
    (o.notes || []).forEach(function (n) { if (n) { n.classList.add("lc-note"); card.appendChild(n); } });
    // body
    var body = el("div", "lc-body");
    if (o.original) { body.appendChild(el("div", "lc-lab", t.original)); var ob = el("div", "lc-box"); ob.appendChild(o.original); body.appendChild(ob); }
    if (o.arabic) {
      body.appendChild(el("div", "lc-lab", t.arabic));
      var ab = el("div", "lc-box lc-ar"); ab.appendChild(o.arabic);
      var inb = el("span", "lc-inbox");
      (o.arabicIcons || []).forEach(function (b) { if (b) inb.appendChild(b); });
      ab.appendChild(inb);
      body.appendChild(ab);
    }
    (o.bodyExtra || []).forEach(function (x) { if (x) body.appendChild(x); });
    card.appendChild(body);
    // footer
    var foot = el("div", "lc-foot");
    (o.chips || []).forEach(function (c) { if (c) { c.classList.add("lc-chip"); foot.appendChild(c); } });
    var actChip = null, actPanel = null;
    if (o.acting) {
      actChip = el("button", "lc-chip lc-actchip"); actChip.type = "button"; actChip.setAttribute("data-i18n", "none");
      var ai = el("span", null, "🎭"), at = el("span", "lc-t"); at.dir = "auto";
      actChip.appendChild(ai); actChip.appendChild(at); actChip.title = t.acting;
      actPanel = el("div", "lc-actpanel"); actPanel.appendChild(o.acting.el);
      actChip.addEventListener("click", function () {
        actPanel.classList.toggle("open");
        if (actPanel.classList.contains("open") && o.acting.input) o.acting.input.focus();
      });
      foot.appendChild(actChip);
    }
    var fitEl = el("span", "lc-fit"); fitEl.setAttribute("data-i18n", "none"); foot.appendChild(fitEl);
    card.appendChild(foot);
    if (actPanel) card.appendChild(actPanel);
    (o.extra || []).forEach(function (x) { if (x) card.appendChild(x); });

    function setActingChip(v) {
      if (!actChip) return;
      v = v || {};
      at.textContent = v.acting_text || t.actingNone;
      actChip.classList.toggle("mine", v.acting_by === "you");
      actChip.classList.toggle("empty", !v.acting_text);
    }
    function fit(arabic, start, end, next) {
      var f = fitOf(arabic, start, end, next, lang);
      fitEl.className = "lc-fit" + (f ? " " + f.cls : " none");
      fitEl.textContent = f ? f.text : "";
      fitEl.title = f ? f.title : "";
    }
    return { el: card, fit: fit, setActingChip: setActingChip };
  }

  window.LisanLineCard = { build: build, icon: icon, fitOf: fitOf };
})();
