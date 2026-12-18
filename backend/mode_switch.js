/* Lisan AI: the "Short dub | Long dub | From text | Lip-sync only" switch under the top bar of the app, the Long dub page and Text to voice.
 *
 * A page puts <div id="modeSwitch" data-mode="short"></div> (or data-mode="full" / "text") under its top bar and loads this file.
 * The numbers in the captions come from /api/limits, the same ones the server enforces, so the switch can never promise
 * a length the upload would refuse. If that call fails the captions stay generic ("Quick dubs" / "Full-length dubs").
 * The language follows the page: Arabic when <html lang> is "ar" or the saved choice (lisan_lang) is Arabic, and the
 * switch redraws by itself when the page flips <html lang> (the app does that without reloading). */
(function () {
  "use strict";
  var host = document.getElementById("modeSwitch");
  if (!host) return;

  var mode = host.getAttribute("data-mode");
  if (mode !== "full" && mode !== "text" && mode !== "lipsync") mode = "short";
  var limits = null;

  function lang() {
    var attr = document.documentElement.getAttribute("lang");
    if (attr === "ar") return "ar";
    try { if (localStorage.getItem("lisan_lang") === "ar" && attr !== "en") return "ar"; } catch (e) {}
    return "en";
  }

  function num(v) {
    v = Number(v);
    return isFinite(v) && v > 0 ? Math.round(v) : 0;
  }

  // Arabic counted nouns: 3-10 take the plural, everything else the singular ("5 ثوانٍ", "30 ثانية", "10 دقائق", "15 دقيقة").
  function arUnit(n, plural, singular) { return (n >= 3 && n <= 10) ? plural : singular; }

  function shortCaption(l) {
    var n = limits ? num(limits.short_max_sec) : 0;
    if (l === "ar") return n ? "حتى " + n + " " + arUnit(n, "ثوانٍ", "ثانية") : "دبلجة سريعة";
    return n ? "Up to " + n + " seconds" : "Quick dubs";
  }

  function fullCaption(l) {
    var n = limits ? num(limits.long_max_min) : 0;
    if (l === "ar") return n ? "حتى " + n + " " + arUnit(n, "دقائق", "دقيقة") : "دبلجة كاملة";
    return n ? "Up to " + n + " minutes" : "Full-length dubs";
  }

  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; });
  }

  function tab(key, href, icon, title, caption, badge) {
    var inner = '<span class="ms-ico" aria-hidden="true">' + icon + '</span>' +
      '<span class="ms-txt"><b>' + esc(title) + (badge ? ' <span class="ms-alpha">' + esc(badge) + '</span>' : '') + '</b><small>' + esc(caption) + '</small></span>';
    if (key === mode) return '<div class="ms-tab on" data-mode="' + key + '" aria-current="page">' + inner + '</div>';
    return '<a class="ms-tab" data-mode="' + key + '" href="' + href + '">' + inner + '</a>';
  }

  function render() {
    var l = lang();
    host.className = "mode-switch";
    host.setAttribute("role", "navigation");
    host.setAttribute("aria-label", l === "ar" ? "نوع الدبلجة" : "Dubbing type");
    host.setAttribute("dir", l === "ar" ? "rtl" : "ltr");
    host.innerHTML =
      tab("short", "/app", "⚡", l === "ar" ? "دبلجة قصيرة" : "Short dub", shortCaption(l)) +
      tab("full", "/dub-long", "🎞️", l === "ar" ? "دبلجة طويلة" : "Long dub", fullCaption(l)) +
      tab("text", "/text-voice", "📝", l === "ar" ? "من نص" : "From text", l === "ar" ? "نص إلى صوت عربي" : "Script to Arabic voice") +
      tab("lipsync", "/lipsync", "👄", l === "ar" ? "مزامنة الشفاه فقط" : "Lip-sync only", l === "ar" ? "فيديوك + صوتك المدبلج" : "Your video + your dubbed audio", window.__lipAlpha === false ? "" : "ALPHA");
  }

  // 1.129.1: the "Alpha" marks of lip-sync follow the admin's engine (/api/limits lipsync_alpha): hidden with Eleven Lipsync,
  // shown again with Wan 3.0. One class on <html> hides every badge and alpha note on the page; the notes are also emptied
  // because some pages show them inside a "?" bubble.
  function applyLipAlpha() {
    try {
      if (!document.getElementById("lipAlphaCss")) {
        var st = document.createElement("style"); st.id = "lipAlphaCss";
        st.textContent = ".no-lip-alpha .alpha-badge,.no-lip-alpha .ms-alpha,.no-lip-alpha #lipsyncAlphaChoiceNote,.no-lip-alpha #lipsyncAlphaNote,.no-lip-alpha #alphaNote{display:none!important}";
        document.head.appendChild(st);
      }
      var off = window.__lipAlpha === false;
      document.documentElement.classList.toggle("no-lip-alpha", off);
      if (off) ["lipsyncAlphaChoiceNote", "lipsyncAlphaNote", "alphaNote"].forEach(function (id) {
        var e = document.getElementById(id); if (e) e.innerHTML = "";
      });
    } catch (e) {}
  }

  render();

  try {
    fetch("/api/limits", { cache: "no-cache" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (j && typeof j === "object") {
          limits = j;
          if (typeof j.lipsync_alpha === "boolean") window.__lipAlpha = j.lipsync_alpha;
          render(); applyLipAlpha();
        }
      })
      .catch(function () {});
  } catch (e) {}

  try {
    new MutationObserver(function () { render(); setTimeout(applyLipAlpha, 0); }).observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
  } catch (e) {}
})();
