var EMOTIONS = ["neutral", "happy", "sad", "angry", "fearful", "surprised", "disgusted", "shouting", "whispering", "screaming", "yelling", "crying", "laughing", "sarcastic", "seductive", "narrative", "announcer", "conversational", "depressed", "anxious", "confident", "indifferent", "excited", "serious", "playful", "terrified", "relieved", "thoughtful", "mocking", "pleading", "commanding", "slowly", "rushed", "drawn out", "hesitant", "stammering", "softly", "booming", "sorrowful", "frustrated", "annoyed", "appalled", "awe", "regretful", "resigned", "curious", "deadpan", "tired", "sneezing", "coughing", "sighing", "gasping", "laugh", "sigh", "clear throat", "yawn", "very fast", "very quiet", "high pitch"];
var EMO_AR = {"neutral": "محايد", "happy": "سعيد", "sad": "حزين", "angry": "غاضب", "fearful": "خائف", "surprised": "متفاجئ", "disgusted": "مشمئز", "shouting": "يصيح", "whispering": "يهمس", "screaming": "يصرخ", "yelling": "ينادي بصوت عالٍ", "crying": "يبكي", "laughing": "يضحك أثناء الكلام", "sarcastic": "ساخر", "seductive": "مُغرٍ", "narrative": "سردي", "announcer": "مذيع", "conversational": "حواري", "depressed": "مكتئب", "anxious": "قلق", "confident": "واثق", "indifferent": "لامبالٍ", "excited": "متحمس", "serious": "جاد", "playful": "مرح", "terrified": "مرعوب", "relieved": "مرتاح", "thoughtful": "متأمل", "mocking": "مستهزئ", "pleading": "متوسل", "commanding": "آمر", "slowly": "ببطء", "rushed": "مستعجل", "drawn out": "مع مدّ الكلمات", "hesitant": "متردد", "stammering": "متلعثم", "softly": "بصوت خافت", "booming": "بصوت جهوري", "sorrowful": "كئيب", "frustrated": "محبط", "annoyed": "منزعج", "appalled": "مصدوم", "awe": "مبهور", "regretful": "نادم", "resigned": "مستسلم", "curious": "فضولي", "deadpan": "ببرود", "tired": "متعب", "sneezing": "يعطس", "coughing": "يسعل", "sighing": "يتنهد", "gasping": "يشهق", "laugh": "ضحكة", "sigh": "تنهيدة", "clear throat": "تنحنح", "yawn": "تثاؤب", "very fast": "سريع جداً", "very quiet": "هادئ جداً", "high pitch": "نبرة عالية"};
/* Correction edits never replace the original transcript or published dub. */
(function () {
  'use strict';
  var lang = localStorage.getItem('lisan_lang') === 'ar' ? 'ar' : 'en', project = null, state = null;
  var selected = new Set(), page = 0, dirty = false, working = false, saveTimer = null, saveFlight = null;
  var manualNoticeId = '', notified = new Set(), pollTimer = null; var meta = {}, listen = null, backgroundPrice = null;
  var $ = function(id) { return document.getElementById(id); };
  var tr = function(en, ar) { return lang === 'ar' ? ar : en; };
  async function api(path, method, body) {
    var options = {method:method || 'GET', credentials:'same-origin'};
    if (body) { options.headers = {'Content-Type':'application/json'}; options.body = JSON.stringify(body); }
    var response = await fetch(path, options), data = await response.json();
    if (!response.ok) { var failure = new Error(data.error || tr('Request failed.', 'تعذّر تنفيذ الطلب.')); failure.code = data.code || ''; throw failure; }
    return data;
  }
  function error(ex) {
    $('error').textContent = lang === 'ar' ? 'تعذّر إكمال الخطوة. تحقق من التوقيت والملف الأصلي ثم حاول مرة أخرى.' : ex.message || String(ex);
  }
  function notify(type, message) {
    var item = document.createElement('div'); item.className = 'notify ' + type;
    var text = document.createElement('div'); text.className = 'msg'; text.textContent = message;
    var close = document.createElement('button'); close.type = 'button'; close.textContent = tr('OK', 'حسناً'); close.onclick = function() { item.remove(); };
    item.append(text, close); $('notifyPanel').appendChild(item); $('notifyPanel').style.display = 'flex';
    setTimeout(function() { item.remove(); if (!$('notifyPanel').children.length) $('notifyPanel').style.display = 'none'; }, 10000);
  }
  function staticText() {
    document.documentElement.lang = lang; document.documentElement.dir = lang === 'ar' ? 'rtl' : 'ltr';
    document.title = tr('Lisan AI — Correct a long dub', 'لسان — تصحيح الدبلجة الطويلة');
    $('title').textContent = document.title;
    $('back').textContent = tr('← Long dub', '← الدبلجة الطويلة'); $('appLink').textContent = tr('← Back to App', '← العودة إلى التطبيق');
    $('logout').textContent = tr('Log Out', 'تسجيل الخروج'); $('creditsWord').textContent = tr('credits', 'رصيد');
    $('language').textContent = lang === 'ar' ? 'English' : 'العربية';
    $('chooseLabel').textContent = tr('Choose a completed project', 'اختر مشروعاً مكتملاً');
    $('intro').textContent = tr('Select the lines that need another dub, correct their text or timing, and generate a correction track. Each export keeps the original duration, with no generated voices outside the selected lines.', 'حدد الأسطر التي تحتاج إعادة الدبلجة، وصحح النص أو التوقيت ثم أنشئ مسار التصحيحات. يحافظ كل ملف على مدة الأصل، ولا يحتوي على أصوات مولدة خارج الأسطر المحددة.');
    $('dub').textContent = tr('Dub selected lines', 'دبلجة الأسطر المحددة'); $('finish').textContent = tr('Finish corrections', 'إنهاء التصحيحات');
    $('trackHelp').textContent = tr('Use selected voices only when keeping your existing background in Premiere, DaVinci or CapCut. Each new pass generates only the lines you select.', 'استخدم الأصوات المحددة فقط عند الإبقاء على الخلفية الموجودة في برنامج المونتاج. في كل مرة تُولد الأسطر المحددة فقط.');
    $('pickFile').textContent = tr('Choose original file', 'اختيار الملف الأصلي'); $('openProject').textContent = tr('Open', 'فتح');
    $('pickHint').textContent = tr('Choose the film, then your original file, then press Open. The file is played in your browser and costs no credits. It is sent to the server only if a step you start needs it.', 'اختر الفيلم، ثم ملفك الأصلي، ثم اضغط فتح. يُشغَّل الملف في متصفحك ولا يكلّف أي رصيد، ولا يُرسَل إلى الخادم إلا إذا احتاجت إليه خطوة تبدؤها أنت.');
    $('exportsTitle').textContent = tr('Correction exports', 'ملفات التصحيحات');
    $('timeHeading').textContent = tr('Timing and speaker', 'التوقيت والمتحدث');
    $('originalHeading').textContent = tr('Original text', 'النص الأصلي'); $('arabicHeading').textContent = tr('Arabic text', 'النص العربي');
  }
  function setBusy(value) {
    working = value;
    document.querySelectorAll('#lines input,#lines textarea,#lines select,#lines button,#pages button,#pages input,#pagesBottom button,#pagesBottom input').forEach(function(c) { c.disabled = value; });
    ['dub','untick','finish','projects','pickFile','openProject'].forEach(function(id) { $(id).disabled = value; });
  }
  function count() { $('selectedCount').textContent = tr(selected.size + ' selected lines', selected.size + ' أسطر محددة');
    /* 1.116.2: one press unticks every line, also the ones ticked on other pages (they would be dubbed again unnoticed) */
    $('untick').textContent = tr('Untick all (' + selected.size + ')', 'إلغاء تحديد الكل (' + selected.size + ')'); $('untick').hidden = !selected.size;
    $('dub').textContent = !selected.size&&state&&state.speech_removal_configured ? (backgroundPrice&&project&&backgroundPrice.id===project.id ? tr('Export background · up to '+backgroundPrice.max+' credits','تصدير الخلفية · حتى '+backgroundPrice.max+' رصيد') : tr('Export background','تصدير الخلفية')) : tr('Dub selected lines','دبلجة الأسطر المحددة'); }
  function invalidate(row) {
    var index = state.segments.findIndex(function(r) { return r.segment_id === row.segment_id; });
    var batch = (state.batches || []).find(function(b) { return b.page === Math.floor(index / 10); });
    if (batch) batch.reviewed = false;
  }
  function speakerBadge(row){if(row.speaker_confidence!=='low')return null;var names={short_reply:['Short reply','رد قصير'],voters_split:['Not sure who says this line','لسنا متأكدين ممن يقول هذا السطر'],candidate_rejected:['May belong to another voice we could not confirm','قد يعود إلى صوت آخر لم نتمكن من تأكيده'],overlapping_speech:['Voices overlap','تداخل أصوات'],no_detected_turn:['Speech outside the detected turns','كلام خارج الأدوار المكتشفة'],word_in_gap:['Speech outside the detected turns','كلام خارج الأدوار المكتشفة'],speaker_not_supported:['The detected voice may belong to someone else','قد يكون الصوت لمتحدث آخر'],word_speaker_disagrees:['The detected voice may belong to someone else','قد يكون الصوت لمتحدث آخر'],weak_time_coverage:['The detected voice may belong to someone else','قد يكون الصوت لمتحدث آخر'],picture_disagrees:['The picture suggests another speaker','تشير الصورة إلى متحدث آخر'],two_faces:['Two different people seem to speak as this speaker','يبدو أن شخصين مختلفين يتكلمان باسم هذا المتحدث'],smoothed_assignment:['The detected voice may belong to someone else','قد يكون الصوت لمتحدث آخر']};var seen={},list=[];(row.speaker_reasons||[]).forEach(function(k){var n=names[k];if(n){var t=tr(n[0],n[1]);if(!seen[t]){seen[t]=1;list.push(t);}}});var b=document.createElement('span');b.className='ld-spk-check';b.tabIndex=0;b.textContent=tr('Check speaker','راجع المتحدث');b.title=list.length?list.join(' · '):tr('Check who says this line','راجع من يقول هذا السطر');b.setAttribute('aria-label',b.textContent+(list.length?': '+list.join(', '):''));return b;}
  function change(row, field, value) {
    row[field] = value;
    if (field === 'emotion') row.emotion_set = true;
    dirty = true; invalidate(row);
    renderPages(); $('saveState').textContent = tr('Unsaved changes', 'تغييرات غير محفوظة');
    clearTimeout(saveTimer); saveTimer = setTimeout(function() { save().catch(error); }, 900);
  }
  async function save() {
    if (saveFlight) { await saveFlight; return save(); }
    saveFlight = saveOnce();
    try { await saveFlight; } finally { saveFlight = null; }
    if (dirty) return save();
  }
  async function saveOnce() {
    clearTimeout(saveTimer);
    if (!dirty || !project) return;
    var id = project.id, snapshot = JSON.stringify(state.segments);
    var data = await api('/api/longdub/' + id + '/corrections', 'PUT', {edits:JSON.parse(snapshot)});
    if (!project || project.id !== id) return;
    if (JSON.stringify(state.segments) === snapshot) {
      // Keep the row objects bound to the controls; replacing them loses the next keystroke after autosave.
      var reordered = data.segments.map(function(r) { return r.segment_id; }).join('|') !== state.segments.map(function(r) { return r.segment_id; }).join('|');
      var active = document.activeElement && document.activeElement.closest('.ld-seg');
      var anchor = active ? active.dataset.id : state.segments[page*10] && state.segments[page*10].segment_id;
      var byId = new Map(state.segments.map(function(r) { return [r.segment_id,r]; }));
      state.segments = data.segments.map(function(r) { return byId.get(r.segment_id); });
      state.batches = data.batches; state.overlaps = data.overlaps; dirty = false;
      $('saveState').textContent = tr('Saved', 'تم الحفظ');
      if(reordered) { page = Math.max(0,Math.floor(state.segments.findIndex(function(r) { return r.segment_id===anchor; })/10)); renderLines(); }
      else { renderPages(); refreshOverlaps(); }
    }
  }
  async function markBatch(batch, checked) {
    if (working) return;
    setBusy(true);
    try {
      await save();
      var result = await api('/api/longdub/' + project.id + '/review', 'POST', {page:batch.page,correction:true,reviewed:checked});
      state.batches = result.batches;
    } catch(ex) { error(ex); }
    finally { setBusy(false); renderPages(); }
  }
  function renderPages() {
    ['pages','pagesBottom'].forEach(function(id) {
      $(id).replaceChildren();
      (state.batches || []).forEach(function(batch) {
        var group = document.createElement('span'); group.className = 'ld-page-group'; group.classList.toggle('reviewed', batch.reviewed);
        var button = document.createElement('button'); button.type = 'button'; button.className = 'btn-plain';
        button.textContent = batch.first + '–' + batch.last; button.disabled = working;
        button.setAttribute('aria-current', batch.page === page ? 'page' : 'false');
        button.onclick = async function() { if (working) return; try { await save(); state.segments.sort(function(a,b) { return a.start-b.start; }); page = batch.page; renderLines(); } catch(ex) { error(ex); } };
        var label = document.createElement('label'), check = document.createElement('input'); check.type = 'checkbox'; check.checked = batch.reviewed; check.disabled = working;
        label.title = tr('These lines are reviewed', 'تمت مراجعة هذه الأسطر'); check.setAttribute('aria-label', label.title + ' ' + button.textContent);
        check.onchange = function() { markBatch(batch, check.checked); };
        label.appendChild(check); group.append(button, label); $(id).appendChild(group);
      });
    });
  }
  function button(parent, en, ar, callback, danger) {
    var control = document.createElement('button'); control.type = 'button'; control.className = danger ? 'btn-danger' : 'btn-plain'; control.textContent = tr(en, ar); control.onclick = callback; parent.appendChild(control); return control;
  }
  function refreshOverlaps() {
    document.querySelectorAll('#lines .ld-seg').forEach(function(element) {
      var overlaps = (state.overlaps[element.dataset.id] || []).length > 0;
      element.classList.toggle('ld-overlap', overlaps); var warning = element.querySelector('.ld-overlap-warning'); if(warning) warning.classList.toggle('hidden', !overlaps);
    });
  }
  // Times are written the way the long-dub page writes them: minutes:seconds.milliseconds (2:03.620).
  function clockText(seconds) { return window.LisanPlayer.fmt(seconds); }
  function timeInput(parent, row, field, en, ar) {
    var wrap = document.createElement('label'); wrap.className = 'ld-tf'; var title = document.createElement('span'); title.textContent = tr(en, ar);
    var input = document.createElement('input'); input.type = 'text'; input.className = 'ld-t'; input.dir = 'ltr'; input.maxLength = 14; input.autocomplete = 'off';
    input.setAttribute('inputmode', 'decimal'); input.value = clockText(row[field]); input.setAttribute('aria-label', tr(en, ar));
    input.onchange = function() {
      var value = window.LisanPlayer.parse(input.value);
      if (value === null || value < 0 || value > state.duration + 0.001) {
        input.value = clockText(row[field]);
        notify('error', tr('Write the time like 1:23.500 or 83.5 (minutes:seconds), inside the length of the file.', 'اكتب الوقت بهذا الشكل: 1:23.500 أو 83.5 (دقائق:ثوانٍ)، ضمن مدة الملف.'));
        return;
      }
      value = Math.round(value * 1000) / 1000; input.value = clockText(value);
      if (value !== Number(row[field])) change(row, field, value);
    };
    wrap.append(title, input); parent.appendChild(wrap);
  }
  function stylePicker(parent,row,onPick) {
    var shell = document.createElement('details'); shell.className = 'ld-edit-style';
    var summary = document.createElement('summary'); shell.appendChild(summary); var menu = document.createElement('div'); shell.appendChild(menu);
    var tags = (row.emotion || 'neutral').split(',').map(function(t) { return t.trim(); });
    function refresh() { summary.textContent = tags.map(function(t) { return lang==='ar' ? EMO_AR[t] || t : t.charAt(0).toUpperCase()+t.slice(1); }).join(lang==='ar' ? '، ' : ', '); }
    EMOTIONS.forEach(function(tag) {
      var label=document.createElement('label'), box=document.createElement('input'); box.type='checkbox'; box.checked=tags.includes(tag);
      label.append(box,document.createTextNode(lang==='ar' ? EMO_AR[tag] || tag : tag.charAt(0).toUpperCase()+tag.slice(1)));
      box.onchange=function() {
        if(working) { box.checked=!box.checked; return; }
        if(box.checked && tags.filter(function(t){return t!=='neutral';}).length>=3 && tag!=='neutral') { box.checked=false; return; }
        tags=box.checked ? (tag==='neutral' ? ['neutral'] : tags.filter(function(t){return t!=='neutral';}).concat(tag)) : tags.filter(function(t){return t!==tag;});
        if(!tags.length) tags=['neutral'];
        menu.querySelectorAll('input').forEach(function(c,i){c.checked=tags.includes(EMOTIONS[i]);}); change(row,'emotion',tags.join(', ')); refresh(); if(onPick) onPick();
      };
      menu.appendChild(label);
    }); refresh(); parent.appendChild(shell);
  }
  function waqfPicker(parent,row) {
    var wrap=document.createElement('label'); wrap.className='ld-waqf'; wrap.title=tr('How the voice ends this line: Auto decides from the punctuation and the pause after it; Stop ends it as a full stop; Join lets it flow into the next line; As written reads every word exactly as it is written, also before a comma and at the end. The text itself is never changed.','كيف ينطق الصوت نهاية السطر: تلقائي يقرّر من علامات الترقيم والوقفة بعده؛ وقف ينهيه كوقفة تامة؛ وصل يتركه متصلاً بالسطر التالي؛ كما كُتب يقرأ كل كلمة كما كُتبت تمامًا، حتى قبل الفاصلة وفي آخر الجملة. النص نفسه لا يتغيّر.');
    var select=document.createElement('select'); select.setAttribute('aria-label',tr('Line ending','نهاية السطر'));
    [['auto','Auto','تلقائي'],['stop','Stop','وقف'],['join','Join','وصل'],['exact','As written','كما كُتب']].forEach(function(o){var opt=document.createElement('option'); opt.value=o[0]; opt.textContent=tr(o[1],o[2]); select.appendChild(opt);});
    select.value=row.waqf||'auto'; select.onchange=function(){ if(working){select.value=row.waqf||'auto';return;} change(row,'waqf',select.value); };
    var title=document.createElement('span'); title.textContent=tr('Line ending','نهاية السطر');
    wrap.append(title,select); parent.appendChild(wrap);
  }
  async function action(row,operation,extra) {
    if(working) return;
    setBusy(true); $('error').textContent='';
    try {
      await save(); var data=await api('/api/longdub/'+project.id+'/corrections/line/'+operation,'POST',Object.assign({segment_id:row.segment_id},extra || {}));
      state=data; dirty=false;
      var existing=new Set(state.segments.map(function(r){return r.segment_id;})); selected.forEach(function(id){if(!existing.has(id))selected.delete(id);});
      if(data.new_id) {
        selected.add(data.new_id); if(operation==='split') selected.add(row.segment_id);
        manualNoticeId=data.new_id; page=Math.floor(state.segments.findIndex(function(r){return r.segment_id===data.new_id;})/10);
        notify('info',tr('Enter the start and end times manually for precise placement.','أدخل وقت البداية والنهاية يدوياً لتحديد موضع السطر بدقة.'));
      }
      $('saveState').textContent=tr('Saved','تم الحفظ'); renderLines();
    } catch(ex) { error(ex); }
    finally { setBusy(false); }
  }
  /* 1.113.1: when the server has no original audio, "Check from audio" records this one line from the original file opened in the
     player (it stays on this computer; only the clip of at most 30 s is sent). Web Audio + MediaRecorder: nothing is heard. */
  function localClipTools() {
    if (!(listen && listen.url && project && listen.projectId === project.id) || !window.MediaRecorder) return null;
    var Ctx = window.AudioContext || window.webkitAudioContext; if (!Ctx) return null;
    var el = document.createElement('video'); el.preload = 'auto'; el.playsInline = true; el.src = listen.url;
    var ctx = new Ctx(); try { ctx.resume(); } catch (e) {}
    return {el: el, ctx: ctx};
  }
  function closeCtx(ctx) { try { if (ctx && ctx.state !== 'closed') { var p = ctx.close(); if (p && p.catch) p.catch(function () {}); } } catch (e) {} }
  async function recordLine(tools, start, end) {
    var el = tools.el, ctx = tools.ctx;
    try {
      if (el.readyState < 1) await new Promise(function (ok, bad) { el.onloadedmetadata = ok; el.onerror = function () { bad(new Error(tr('The original file could not be read.', 'تعذّرت قراءة الملف الأصلي.'))); }; });
      var dest = ctx.createMediaStreamDestination(); ctx.createMediaElementSource(el).connect(dest);
      var mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'].filter(function (m) { return MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m); })[0] || '';
      var rec = new MediaRecorder(dest.stream, mime ? {mimeType: mime} : undefined), parts = [];
      rec.ondataavailable = function (e) { if (e.data && e.data.size) parts.push(e.data); };
      await new Promise(function (ok) { var done = false, fin = function () { if (!done) { done = true; ok(); } }; el.onseeked = fin; el.currentTime = Math.max(0, start); setTimeout(fin, 3000); });
      var stopped = new Promise(function (ok) { rec.onstop = ok; });
      rec.start(); await ctx.resume(); await el.play();
      await new Promise(function (ok) {
        var timer = setInterval(function () { if (el.currentTime >= end || el.ended) { clearInterval(timer); ok(); } }, 30);
        setTimeout(function () { clearInterval(timer); ok(); }, Math.max(0, end - start) * 1000 + 5000);
      });
      el.pause(); rec.stop(); await stopped;
      return new Blob(parts, {type: rec.mimeType || mime || 'audio/webm'});
    } finally { closeCtx(ctx); el.removeAttribute('src'); try { el.load(); } catch (e) {} }
  }
  async function styleResult(row, tools) {
    var response = await fetch('/api/longdub/' + project.id + '/corrections/emotion', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({segment_id: row.segment_id})});
    var data = await response.json();
    if (response.ok) return data;
    if (data.code !== 'no_original_audio' || !tools) throw new Error(data.error || tr('Request failed.', 'تعذّر تنفيذ الطلب.'));
    notify('info', tr('Listening to this line from the original file you opened…', 'جارٍ الاستماع إلى هذا السطر من الملف الأصلي الذي فتحته…'));
    var clip = await recordLine(tools, Number(row.start), Number(row.end)), form = new FormData();
    form.append('segment_id', row.segment_id); form.append('clip', clip, 'line.' + (/mp4/.test(clip.type) ? 'm4a' : /ogg/.test(clip.type) ? 'ogg' : 'webm'));
    var sent = await fetch('/api/longdub/' + project.id + '/corrections/emotion_clip', {method: 'POST', credentials: 'same-origin', body: form});
    var answer = await sent.json();
    if (!sent.ok) throw new Error(answer.error || tr('Request failed.', 'تعذّر تنفيذ الطلب.'));
    return answer;
  }
  async function checkStyle(row) {
    if(working) return; setBusy(true);
    var tools = localClipTools();      // made right at the click, so the browser allows the recording
    try {
      await save(); var result=await styleResult(row, tools);
      /* 1.116.1: an unsure listener still says what it heard (a long line that changes tone is "unsure", not unheard) */
      var unsure=!result.fallback, heard=result.fallback||result.suggested||'';
      if(!heard||(unsure&&heard===row.emotion)) { notify('info',tr('The listener was not sure and heard nothing different from the current style, so it was kept.','لم يكن الاستماع متأكداً ولم يسمع ما يختلف عن الأسلوب الحالي، لذلك أُبقي كما هو.')+(lang==='en'&&result.reason?' ('+result.reason+')':'')); return; }
      result.fallback=heard;
      var style=lang==='ar' ? EMO_AR[result.fallback] || result.fallback : result.fallback;
      var text=(unsure?tr('The listener was not sure about this line, so judge it yourself.\n','لم يكن الاستماع متأكداً من هذا السطر، فاحكم بنفسك.\n'):'')+tr('Suggested style: ','الأسلوب المقترح: ')+style+(lang==='en' ? '\n'+result.reason : '')+'\n'+tr('Apply this suggestion?','هل تريد تطبيق هذا الاقتراح؟');
      if(await LisanDialog.confirm(text)) { change(row,'emotion',result.fallback); if(row.acting_by==='ai'){row.acting_text='';row.acting_note='';row.acting_by='';} await save(); renderLines(); }
    } catch(ex) { error(ex); }
    finally { if (tools) closeCtx(tools.ctx); setBusy(false); }
  }
  /* 1.114.0: what went wrong with a corrected line (row.check, see line_check.py) and one-click fixes; and before a dub, a
     warning when a tight line has a "How it is said" note that makes voices slow. */
  var SLOW_WORDS=['measured','slowly','slow','pausing','pauses','pause','hesitant','hesitating','hesitation','hesitantly','deliberate','deliberately','drawn out','drawn-out','dragging','lingering','unhurried','carefully','careful','trailing off','savoring','savouring','halting','reflective','contemplative','dreamy','sleepy','weary'];
  function slowWords(){var found=[];Array.prototype.forEach.call(arguments,function(t){var low=' '+String(t||'').toLowerCase().replace(/[^a-z\- ]/g,' ')+' ';SLOW_WORDS.forEach(function(w){if(new RegExp('(^|[^a-z])'+w.replace(/[-]/g,'\\-')+'([^a-z]|$)').test(low)&&!found.some(function(f){return f.indexOf(w)>-1||w.indexOf(f)>-1;}))found.push(w);});});return found;}
  function secs(v){return (Math.round(Number(v)*10)/10).toFixed(1);}
  async function saveActingText(row,text){
    await save();
    var response=await fetch('/api/longdub/'+project.id+'/acting',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({segment_id:row.segment_id,text:text,correction:true})});
    var data=await response.json().catch(function(){return {};});
    if(!response.ok)throw new Error(data.error||tr('Request failed.','تعذّر تنفيذ الطلب.'));
    row.acting_text=data.acting_text;row.acting_by=data.acting_by;row.acting_note=data.acting_note;return data;
  }
  function pick(row){selected.add(row.segment_id);count();}
  async function normalPace(row){
    if(working)return;setBusy(true);
    try{
      var base=String(row.acting_note||'');slowWords(base).forEach(function(w){base=base.replace(new RegExp(w.replace(/[-]/g,'\\-'),'ig'),'');});
      base=base.replace(/\s*,\s*(,\s*)+/g,', ').replace(/^[\s,]+|[\s,]+$/g,'').replace(/\s{2,}/g,' ');
      var words=base.split(/\s+/).filter(Boolean).slice(0,8).join(' ');
      await saveActingText(row,(words?words+', ':'')+'normal pace, no long pauses');
      row.check=null;pick(row);renderLines();notify('success',tr('"How it is said" now asks for a normal pace. The line is selected: dub it again.','أصبحت «كيف تُقال الجملة» تطلب سرعة عادية. السطر محدد: دبلجه من جديد.'));
    }catch(ex){error(ex);}finally{setBusy(false);}
  }
  async function shorterArabic(row){
    if(working)return;setBusy(true);
    try{
      await save();var data=await api('/api/longdub/'+project.id+'/corrections/shorter','POST',{segment_id:row.segment_id});
      setBusy(false);
      if(await LisanDialog.confirm(tr('A shorter wording with the same meaning:','صياغة أقصر بالمعنى نفسه:')+'\n\n'+data.text+'\n\n'+tr('Use it for this line?','هل تستخدمها لهذا السطر؟'))){
        change(row,'arabic_text',data.text);row.check=null;pick(row);renderLines();
      }
    }catch(ex){error(ex);setBusy(false);}
  }
  function usePause(row,next,need){
    var end=Math.min(next?next.start-0.05:row.end+2,row.start+Math.max(need||0,row.end-row.start));
    if(!(end>row.end+0.02))return;
    change(row,'end',Math.round(end*1000)/1000);row.check=null;pick(row);renderLines();
  }
  function lineAdvice(row,next,arabicText){
    var c=row.check,box=document.createElement('div');box.className='ld-advice';
    function p(text,cls){var e=document.createElement('p');e.className=cls||'';e.textContent=text;box.appendChild(e);return e;}
    function act(en,ar,fn){var b=document.createElement('button');b.type='button';b.className='btn-plain ld-fix';b.textContent=tr(en,ar);b.onclick=fn;row_.appendChild(b);}
    var row_=document.createElement('div');row_.className='ld-fixes';
    var gap=next?next.start-row.end:2;
    if(c&&(c.cut||c.word_problem)){
      box.classList.add('bad');
      if(c.cut)p(tr('✂ The end of this line was cut: the voice needed '+secs(c.need)+' s, the line has '+secs(c.have)+' s.','✂ قُطع آخر هذا السطر: احتاج الصوت إلى '+secs(c.need)+' ث، وللسطر '+secs(c.have)+' ث.')+(c.retried?tr(' We tried it twice.',' جرّبناه مرتين.'):''),'ld-adv-h');
      if(c.word_problem)p(tr('🔤 A word may be missing or wrong: ','🔤 قد تكون كلمة ناقصة أو خاطئة: ')+c.word_problem,'ld-adv-h');
      (c.pauses||[]).slice(0,3).forEach(function(x){p(x.after?tr('• The voice paused '+secs(x.sec)+' s after «'+x.after+'».','• توقّف الصوت '+secs(x.sec)+' ث بعد «'+x.after+'».'):tr('• The voice paused '+secs(x.sec)+' s in the middle.','• توقّف الصوت '+secs(x.sec)+' ث في المنتصف.'));});
      if(c.slow_pct)p(tr('• It read '+c.slow_pct+'% slower than usual.','• قرأ أبطأ من المعتاد بنسبة '+c.slow_pct+'٪.'));
      (c.note_words||[]).slice(0,2).forEach(function(w){p(tr('• "How it is said" says “'+w+'”, which makes the voice slow.','• ملاحظة «كيف تُقال الجملة» تقول «'+w+'»، وهذا يُبطئ الصوت.'));});
      if(c.cut){
        if((c.note_words||[]).length||(c.pauses||[]).length||c.slow_pct)act('🏃 Read at normal pace','🏃 اقرأ بسرعة عادية',function(){normalPace(row);});
        act('✂ Shorter Arabic','✂ عربية أقصر',function(){shorterArabic(row);});
        if(gap>0.15)act('⏱ Use the pause after the line','⏱ استخدم الوقفة بعد السطر',function(){usePause(row,next,c.need);});
      } else act('🔁 Make it again','🔁 أنشئه من جديد',function(){pick(row);var b=document.querySelector('.ld-seg[data-id="'+row.segment_id+'"] .lc-pick input');if(b)b.checked=true;notify('info',tr('The line is selected: dub it again.','السطر محدد: دبلجه من جديد.'));});
      box.appendChild(row_);return box;
    }
    if(c&&c.words_checked){box.classList.add('good');p(tr('✓ The last take was checked: it fits its time and every word was said.','✓ فُحص آخر أداء: يناسب الوقت وقيلت كل الكلمات.'));return box;}
    var fit=window.LisanLineCard?LisanLineCard.fitOf(arabicText,row.start,row.end,next?next.start:null,lang):null;
    var slow=slowWords(row.acting_note,row.emotion);
    if(fit&&fit.cls!=='ok'&&slow.length){
      box.classList.add('warn');
      p(tr('⚠ This line may be too long with the note “'+slow[0]+'”. Voices read slowly with it. Try “normal pace”.','⚠ قد يكون هذا السطر طويلاً مع ملاحظة «'+slow[0]+'»، فالصوت يقرأ معها ببطء. جرّب «سرعة عادية».'));
      act('🏃 Read at normal pace','🏃 اقرأ بسرعة عادية',function(){normalPace(row);});box.appendChild(row_);return box;
    }
    return null;
  }
  function renderLines() {
    page=Math.max(0,Math.min(page,Math.ceil(state.segments.length/10)-1)); renderPages(); $('lines').replaceChildren();
    state.segments.slice(page*10,page*10+10).forEach(function(row,index) {
      var line=document.createElement('div'); line.className='ld-seg'; line.dataset.id=row.segment_id;
      var tools=document.createElement('div'); tools.className='ld-time';
      var label=document.createElement('label'); label.className='ld-select-line'; var box=document.createElement('input'); box.type='checkbox'; box.checked=selected.has(row.segment_id);
      box.onchange=function(){if(box.checked)selected.add(row.segment_id);else selected.delete(row.segment_id);count();}; label.append(box,document.createTextNode(tr('Correct line ','تصحيح السطر ')+(page*10+index+1))); tools.appendChild(label);
      timeInput(tools,row,'start','From','من'); timeInput(tools,row,'end','To','إلى');
      var speaker=document.createElement('select'); state.speaker_list.forEach(function(s){var opt=document.createElement('option');opt.value=s.id;opt.textContent=s.name;speaker.appendChild(opt);}); speaker.value=row.speaker_id;speaker.setAttribute('aria-label',tr('Speaker','المتحدث'));speaker.onchange=function(){change(row,'speaker_id',speaker.value);if(badge){badge.remove();badge=null;}};tools.appendChild(speaker);var badge=speakerBadge(row);if(badge)tools.appendChild(badge);if(row.picture_gender_check){var vg=document.createElement('span');vg.className='ld-spk-check';vg.tabIndex=0;vg.textContent=tr('Check speaker gender','راجع جنس المتحدث');vg.title=tr('Appearance and voice advice differ; your chosen voice and gender stay unchanged.','يختلف تقدير المظهر عن الصوت؛ لم نغيّر الصوت أو الجنس الذي اخترته.');tools.appendChild(vg);}
      var warning=document.createElement('p');warning.className='ld-time-notice ld-overlap-warning hidden';warning.textContent=tr('⚠ Overlaps another line. Check both timings.','⚠ يتداخل مع سطر آخر. راجع توقيت السطرين.');tools.appendChild(warning);
      if(manualNoticeId===row.segment_id){var notice=document.createElement('p');notice.className='ld-time-notice';notice.setAttribute('role','status');notice.textContent=tr('Set both times manually for precise placement.','أدخل الوقتين يدوياً لتحديد الموضع بدقة.');tools.appendChild(notice);}
      var original=document.createElement('textarea'); original.className='en'; original.dir='ltr'; original.maxLength=2000; original.value=row.text||''; original.setAttribute('aria-label',tr('Original text','النص الأصلي')); original.oninput=function(){change(row,'text',original.value);};
      var caret=false; ['click','keyup','select'].forEach(function(event){original.addEventListener(event,function(){caret=true;});});
      var controls=document.createElement('div');controls.className='ld-lbtns';
      var bMan=button(controls,'⏱  Set the times by ear','⏱  ضبط الوقت بالاستماع',function(){openPlayer(row);});
      LisanSpeechRemoval.button(controls,function(){openPlayer(row,'speech-removal');},lang);
      var removalBtn=controls.lastChild; if(removalBtn===bMan) removalBtn=null; else removalBtn.textContent=tr('🔇  Remove speech from the background','🔇  إزالة الكلام من الخلفية');
      var bPlay=button(controls,'','',function(){openPlayer(row);}); LisanLineCard.icon(bPlay,'▶',tr('Play the original line and set its time','تشغيل السطر الأصلي وضبط وقته'));
      var bSplit=button(controls,'','',function(){if(!caret){notify('info',tr('Click between two words in the original text, then split.','انقر بين كلمتين في النص الأصلي ثم اضغط التقسيم.'));return;}action(row,'split',{position:original.selectionStart});}); LisanLineCard.icon(bSplit,'✂',tr('Split at the cursor','تقسيم عند المؤشر'));
      var bIns=button(controls,'','',function(){action(row,'insert');}); LisanLineCard.icon(bIns,'＋',tr('Insert a line after','إدراج سطر بعده'));
      var bDel=button(controls,'','',async function(){if(await LisanDialog.confirm(tr('Delete this correction line? The first dub stays saved.','حذف هذا السطر من التصحيحات؟ تظل الدبلجة الأولى محفوظة.'),{danger:true}))action(row,'delete');},true); LisanLineCard.icon(bDel,'🗑',tr('Delete line','حذف السطر')); bDel.classList.add('lc-del');
      var wrap=document.createElement('div');wrap.className='ld-arwrap';var arabic=document.createElement('textarea');arabic.className='ar';arabic.dir='rtl';arabic.maxLength=2000;arabic.value=row.arabic_text||'';arabic.classList.toggle('missing',!arabic.value.trim());arabic.setAttribute('aria-label',tr('Arabic text','النص العربي'));
      var foot=document.createElement('div');foot.className='ld-arfoot';var countText=document.createElement('span');countText.className='ld-cnt';function updateCount(){countText.textContent=arabic.value.length+tr(' characters',' حرفاً');}updateCount();arabic.oninput=function(){change(row,'arabic_text',arabic.value);arabic.classList.toggle('missing',!arabic.value.trim());updateCount();};
      // "How it is said" (1.110.0): the AI's acting note or the customer's own direction; a changed direction selects the line for the new dub.
      var acting=LisanActing.field({lang:lang,view:row,save:async function(text){
        await save();
        var response=await fetch('/api/longdub/'+project.id+'/acting',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({segment_id:row.segment_id,text:text,correction:true})});
        var data=await response.json().catch(function(){return {};});
        if(!response.ok){var failure=new Error(data.error||'');failure.code=data.code;throw failure;}
        return data;
      },onSaved:function(view){row.acting_text=view.acting_text;row.acting_by=view.acting_by;row.acting_note=view.acting_note;selected.add(row.segment_id);box.checked=true;count();if(typeof card!=='undefined'&&card)card.setActingChip(view);}});
      function dropAiNote(){if(row.acting_by==='ai'){row.acting_text='';row.acting_note='';row.acting_by='';}acting.dropAi();if(typeof card!=='undefined'&&card)card.setActingChip(row);}
      original.addEventListener('input',dropAiNote);
      var right=document.createElement('div');right.className='ld-foot-r';stylePicker(right,row,dropAiNote);waqfPicker(right,row);
      var bStyle=button(right,'','',function(){checkStyle(row);}); LisanLineCard.icon(bStyle,'🎧',tr('Check style from audio','فحص الأسلوب بالصوت'));
      // "Improve the acting" (1.111.0): the next correction dub acts this line again like the original actor, in the same voice
      var actBtn=button(right,'','',function(){if(working)return;var on=!row.acting_seed;change(row,'acting_seed',on);if(on){selected.add(row.segment_id);box.checked=true;count();notify('info',tr('This line will be acted again like the original actor when you dub the selected lines. It needs the original file (attach it if asked).','سيُعاد أداء هذا السطر كما أدّاه الممثل الأصلي عند دبلجة الأسطر المحددة. يحتاج ذلك إلى الملف الأصلي (أرفقه إذا طُلب منك).'));}actLabel();});
      LisanLineCard.icon(actBtn,'🎭','');
      function actLabel(){actBtn.classList.toggle('on',!!row.acting_seed);actBtn.setAttribute('aria-label',row.acting_seed?tr('Acting like the original ✓','أداء كالأصل ✓'):tr('Improve the acting','حسّن الأداء التمثيلي'));actBtn.title=(row.acting_seed?tr('Acting like the original ✓ — ','أداء كالأصل ✓ — '):tr('Improve the acting — ','حسّن الأداء التمثيلي — '))+tr('Acts this line again like the original actor, in the same voice, checked word by word. If the result is not right, the line keeps its current voice and the credit is given back.','يُعيد أداء هذا السطر كما أدّاه الممثل الأصلي، بالصوت نفسه، مع مراجعة الكلمات. إذا لم تكن النتيجة صحيحة يبقى السطر بصوته الحالي ويُردّ الرصيد.');}
      actLabel();
      var bTash=button(right,'','',function(){action(row,'tashkeel');}); LisanLineCard.icon(bTash,'حَ',tr('Add tashkeel','أضف التشكيل'));
      var bRe=button(right,'','',function(){action(row,'retranslate');}); LisanLineCard.icon(bRe,'🔄',tr('Translate again','أعد الترجمة'));
      // 1.112.0: the line as a tidy card (line_card.js), the same as on the long-dub page
      label.className='lc-pick'; label.lastChild.textContent=tr(' Correct',' تصحيح');
      var tfs=tools.querySelectorAll('.ld-tf, label:not(.lc-pick)');
      speaker.classList.add('lc-chip');
      var picker=right.querySelector('.ld-edit-style'), ending=right.querySelector('.ld-waqf');
      var spIndex=Math.max(0,state.speaker_list.findIndex(function(x){return x.id===row.speaker_id;}));
      var nextRow0=state.segments[state.segments.indexOf(row)+1],advice=lineAdvice(row,nextRow0,arabic.value);
      var card=LisanLineCard.build({card:line,lang:lang,pick:label,number:page*10+index+1,speakerIndex:spIndex,
        times:[tfs[0],tfs[1]],warnings:[badge,typeof vg!=='undefined'?vg:null],
        icons:[actBtn,bPlay,bSplit,bIns,bDel],more:[bMan,removalBtn],notes:[warning,typeof notice!=='undefined'?notice:null,advice],
        original:original,arabic:arabic,arabicIcons:[bRe,bTash],bodyExtra:[countText],
        chips:[speaker,picker,bStyle,ending],acting:acting});
      bStyle.classList.remove('lc-chip');
      card.setActingChip(row);
      var origSaved=acting.set; acting.set=function(v){origSaved(v);card.setActingChip(v);};
      var nextRow=state.segments[state.segments.indexOf(row)+1];
      function refit(){card.fit(arabic.value,row.start,row.end,nextRow?nextRow.start:null);} refit(); arabic.addEventListener('input',refit);
      $('lines').appendChild(line);
    });count();refreshOverlaps();setBusy(working);
  }
  function statusText(job) {
    if(lang==='en')return job.message||job.status;
    return ({done:'اكتملت التصحيحات',failed:'تعذّر إكمال التصحيحات',dubbing:'جارٍ توليد التصحيحات',confirmed:'التصحيحات في قائمة الانتظار',payment_pending:'جارٍ التحقق من الرصيد'})[job.status]||'جارٍ معالجة المشروع';
  }
  function cost(job) { return Object.values(job.paid||{}).reduce(function(sum,value){return sum+(Number.isFinite(value)?value:0);},0); }
  function renderHistory() {
    $('history').replaceChildren();$('exports').classList.toggle('hidden',!state.history.length);
    state.history.forEach(function(job){
      var item=document.createElement('div');item.className='ld-list-item';var content=document.createElement('div'),label=document.createElement('strong');label.textContent=job.name;content.appendChild(label);var status=document.createElement('p');status.className='ld-plain-note';status.textContent=statusText(job)+(job.status==='done' ? tr(' · Cost: ',' · التكلفة: ')+cost(job)+tr(' credits',' رصيد') : '');content.appendChild(status);
      if(job.status==='done' && window.LisanBackground) content.insertAdjacentHTML('beforeend', window.LisanBackground.html((job.result || {}).background_report, lang));
      if(job.status==='done'&&job.file_available){var links=document.createElement('div');links.className='ld-downloads';((job.result||{}).background_only ? [['download',tr('Cleaned background','الخلفية بعد إزالة الكلام')]] : [['download',tr('Music/effects + selected voices','الموسيقى والمؤثرات مع الأصوات المحددة')],['track/voices',tr('Selected voices only','الأصوات المحددة فقط')]]).forEach(function(pair){var link=document.createElement('a');link.className='ld-dl';link.href='/api/longdub/'+job.id+'/'+pair[0];link.textContent=pair[1];links.appendChild(link);});content.appendChild(links);}
      if(job.error){var note=document.createElement('p');note.className='ld-err';note.textContent=lang==='ar' ? 'تعذّر إكمال هذا التصدير. راجع الملف الأصلي والتوقيت.' : job.error;content.appendChild(note);}
      item.appendChild(content);$('history').appendChild(item);
    });
  }
  function progress(job,override) {
    var percent=Math.max(0,Math.min(100,Number(job.percent)||0));$('genProgress').classList.remove('hidden');$('progressFill').style.width=percent+'%';$('progressBar').setAttribute('aria-valuenow',String(percent));$('progress').textContent=percent+'% — '+(override||statusText(job));
  }
  async function refreshCredits() { var data=await api('/api/longdub');$('balance').textContent=data.credits==null ? '…' : data.credits; }
  async function open(id) {
    if(working)return;setBusy(true);
    try{if(dirty)await save();clearTimeout(pollTimer);selected.clear();page=0;manualNoticeId='';project={id:id};state=null;$('editor').classList.add('hidden');
      state=await api('/api/longdub/'+id+'/corrections');notified=new Set(state.history.filter(function(j){return j.status==='done';}).map(function(j){return j.id;}));$('editor').classList.remove('hidden');$('error').textContent='';$('genProgress').classList.add('hidden');renderLines();renderHistory();if(state.busy)await poll();}
    finally{if(!state||!state.busy)setBusy(false);}
  }
  async function poll() {
    if(!project)return;var id=project.id,data;
    try{data=await api('/api/longdub/'+id+'/corrections');}
    catch(ex){if(project&&project.id===id){error(ex);pollTimer=setTimeout(function(){poll().catch(error);},3000);}return;}
    if(!project||project.id!==id)return;$('error').textContent='';
    state.history=data.history;renderHistory();var busy=data.history.find(function(j){return ['payment_pending','dubbing','confirmed'].includes(j.status);});state.busy=!!busy;setBusy(!!busy);
    if(busy){progress(busy);pollTimer=setTimeout(function(){poll().catch(error);},3000);}
    else{var finished=data.history.filter(function(j){return j.status==='done'&&!notified.has(j.id);});finished.forEach(function(j){notified.add(j.id);notify('success',tr('Correction tracks ready. Cost: ','ملفات التصحيحات جاهزة. التكلفة: ')+cost(j)+tr(' credits.',' رصيد.'));progress(j);});var failed=data.history.find(function(j){return j.status==='failed';});if(!finished.length&&failed)progress(failed);state=data;renderLines();await refreshCredits().catch(function(){$('balance').textContent='…';});}
  }
  $('dub').onclick=async function(){
    if(working)return;$('error').textContent='';setBusy(true);
    try{
      await save();var ids=Array.from(selected),id=project.id;
      var quote,sent=false,ask=function(){return api('/api/longdub/'+id+'/corrections/quote','POST',{selected:ids});};
      try{quote=await ask();}
      catch(ex){if(ex.code!=='needs_original')throw ex;if(!await autoSend())return;sent=true;quote=await ask();}
      if(!Number.isInteger(quote.max_total)||quote.max_total<0)throw new Error(tr('The price is unavailable.','السعر غير متاح.'));
      if(!ids.length&&quote.max_total>0&&(!backgroundPrice||backgroundPrice.id!==id||backgroundPrice.token!==quote.token)){backgroundPrice={id:id,token:quote.token,max:quote.max_total};count();notify('info',tr('Check the price on the button, then click Export background again.','تحقق من السعر على الزر، ثم اضغط تصدير الخلفية مرة أخرى.'));return;}
      var ACTING_NOTE=function(quote){return tr(' This includes up to '+quote.acting+' credits for acting '+(quote.acting_ids||[]).length+' line(s) like the original; lines that keep their current voice are given back.',' يشمل ذلك حتى '+quote.acting+' رصيداً لإعادة أداء '+(quote.acting_ids||[]).length+' سطر كالأصل، ويُردّ رصيد الأسطر التي تبقى بصوتها الحالي.');};
      var actingNote=quote.acting?ACTING_NOTE(quote):'';
      var askedActing=state.segments.filter(function(r){return r.acting_seed&&ids.indexOf(r.segment_id)>=0;}).length;
      if(askedActing&&!(quote.acting_ids||[]).length&&quote.acting_needs_original&&!sent){if(!await autoSend(tr(' Or switch off 🎭 on those lines to dub them with the current voice.',' أو أوقف 🎭 في تلك الأسطر لدبلجتها بالصوت الحالي.')))return;sent=true;quote=await ask();actingNote=quote.acting?ACTING_NOTE(quote):'';}
      if(ids.length&&(ids.length>1||actingNote||sent)){var question=tr('Dub '+ids.length+' selected lines for up to '+quote.max_total+' credits?','دبلجة '+ids.length+' أسطر محددة بحد أقصى '+quote.max_total+' رصيداً؟')+actingNote;if(!await LisanDialog.confirm(question))return;}
      var job=await api('/api/longdub/'+id+'/corrections/dub','POST',{selected:ids,token:quote.token});state.busy=true;progress(job);await poll();await refreshCredits().catch(function(){$('balance').textContent='…';});
    }catch(ex){error(ex);}finally{if(!state||!state.busy)setBusy(false);}
  };
  $('untick').onclick=function(){if(working||!state)return;selected.clear();count();renderLines();};
  $('finish').onclick=async function(){if(working)return;try{if(await LisanDialog.confirm(tr('Release the saved cloned voices? Later re-cloning will cost credits.','تحرير الأصوات المستنسخة المحفوظة؟ تُحتسب إعادة الاستنساخ لاحقاً من الرصيد.'))){await api('/api/longdub/'+project.id+'/corrections/finish','POST',{});notify('success',tr('Cloned voices released. Your exports and reference samples remain saved.','تم تحرير الأصوات المستنسخة. تظل الملفات والعينات المرجعية محفوظة.'));}}catch(ex){error(ex);}};
  /* 1.116.0: no second file picker. The file chosen at Open is sent to the server only when a step that was started needs it
     (missing voice samples or background, or acting a line like the original). The server accepts only the very file the
     project was made from (same size); a re-saved copy is fine for listening but not for this. */
  async function sendOriginal(file){
    var id=project.id,restored=await api('/api/longdub/'+id+'/corrections/restore','POST',{filename:file.name,size:file.size}),chunk=restored.chunk_bytes||8*1024*1024;
    for(var at=0,index=0;at<file.size;at+=chunk,index++){var response=await fetch('/api/longdub/'+restored.id+'/chunk?index='+index,{method:'PUT',body:file.slice(at,at+chunk)});if(!response.ok)throw new Error((await response.json()).error||'Upload failed');var percent=Math.min(100,Math.round(Math.min(at+chunk,file.size)/file.size*100));progress({percent:percent},tr('Sending your original file… ','جارٍ إرسال ملفك الأصلي… '));}
    await api('/api/longdub/'+restored.id+'/finish','POST',{});
    for(;;){var job=await api('/api/longdub/'+restored.id);progress(job,tr('Preparing original audio…','جارٍ تحضير الصوت الأصلي…'));if(job.status==='failed')throw new Error(job.error||tr('The original file could not be prepared.','تعذّر تحضير الملف الأصلي.'));if(job.status==='editing')break;await new Promise(function(ok){setTimeout(ok,3000);});if(!project||project.id!==id)throw new Error(tr('The project was closed.','أُغلق المشروع.'));}
    var view=await api('/api/longdub/'+id+'/corrections');state.has_assets=view.has_assets;state.can_play=view.can_play;state.restore_id=view.restore_id;
  }
  /* true when the original is now on the server; false (with a plain note) when it could not be sent */
  async function autoSend(extra){
    extra=extra||'';
    var id=project.id,info=meta[id]||{},file=listen&&listen.projectId===id?listen.file:null;
    if(!file){notify('info',tr('This step needs your original file. Choose it at the top of the page, press Open, then press the button again.','تحتاج هذه الخطوة إلى ملفك الأصلي. اختره في أعلى الصفحة واضغط «فتح»، ثم اضغط الزر مرة أخرى.')+extra);return false;}
    if(info.size&&file.size!==+info.size){notify('info',tr('This step needs the exact file this project was made from. The file you opened is a different copy: it works for listening only. Choose the exact original at the top of the page, press Open, then press the button again.','تحتاج هذه الخطوة إلى الملف نفسه الذي أُنشئ منه المشروع. الملف الذي فتحته نسخة مختلفة تصلح للاستماع فقط. اختر الملف الأصلي نفسه في أعلى الصفحة واضغط «فتح»، ثم اضغط الزر مرة أخرى.')+extra);return false;}
    notify('info',tr('This step needs your original file on the server. Sending it now…','تحتاج هذه الخطوة إلى ملفك الأصلي على الخادم. جارٍ إرساله الآن…'));
    try{await sendOriginal(file);$('genProgress').classList.add('hidden');}
    catch(ex){notify('error',tr('Your original file could not be sent: ','تعذّر إرسال ملفك الأصلي: ')+(ex.message||String(ex)));$('genProgress').classList.add('hidden');return false;}
    return true;
  }
  /* Enter man.: the same dialog as the long-dub page (longdub_player.js). This part only says where the sound comes from
     and what happens with the new times. */
  function openPlayer(row, purpose) {
    if (working || !project || !window.LisanPlayer || LisanPlayer.isOpen()) return;
    var id = project.id, info = meta[id] || {}, kind = info.has_video ? 'video' : 'audio';
    var who = (state.speaker_list || []).find(function(s) { return s.id === row.speaker_id; });
    var options = {
      lang: lang, index: state.segments.indexOf(row) + 1, speaker: (who && who.name) || row.speaker || '',
      text: row.text || '', arabic: row.arabic_text || '', start: Number(row.start), end: Number(row.end), duration: state.duration,
      size: info.size, kind: kind,
      local: listen && listen.projectId === id ? {url: listen.url, kind: kind} : null,
      fetchSource: function() {
        return api('/api/longdub/' + id + '/corrections/player', 'POST', {}).then(function(source) { return {url: source.url, kind: source.kind}; }, function() { return null; });
      },
      onLocal: function(file, url) { keepFile(id, file, url); },
      onApply: async function(a, b) {
        if (!Number.isFinite(a + b) || a < 0 || b <= a || b > state.duration) throw new Error(tr('Set valid times inside the original duration.', 'أدخل وقتين صالحين ضمن مدة الأصل.'));
        change(row, 'start', a); change(row, 'end', b); change(row, 'manual_time', true);
        await save();
        state.segments.sort(function(x, y) { return x.start - y.start; });
        renderLines();
        return true;
      }
    };
    if(purpose==='speech-removal') return LisanSpeechRemoval.open({job:id,endpoint:'/api/longdub/'+id+'/speech-removals',player:options,
      busy:function(){return working;},current:function(){return project&&project.id===id;},error:error,
      saved:function(data){backgroundPrice=null;state.speech_removals=data.ranges;state.speech_removal_configured=true;count();notify('info',tr('Speech removal saved. Applied on the next export.','حُفظت إزالة الكلام. تُطبّق عند التصدير التالي.'));
        api('/api/longdub/'+id+'/corrections').then(function(view){if(!project||project.id!==id)return;state.has_assets=view.has_assets;state.can_play=view.can_play;}).catch(error);}});
    LisanPlayer.open(options);
  }
  /* The person's own copy of the film is played in their browser. It is sent to the server only when a step needs it (autoSend). */
  function keepFile(id, file, url) {
    if (listen && listen.url !== url) URL.revokeObjectURL(listen.url);
    listen = {projectId: id, url: url, name: file.name, file: file};
    showPicked();
  }
  function showPicked() {
    var file = $('listenFile').files[0];
    $('pickedFile').textContent = file ? file.name : (listen && listen.projectId === $('projects').value ? listen.name : '');
  }
  function openNote(text) { $('openNote').textContent = text || ''; }
  $('pickFile').onclick = function() { $('listenFile').click(); };
  $('listenFile').onchange = function() { openNote(''); showPicked(); };
  $('openProject').onclick = async function() {
    var id = $('projects').value, file = $('listenFile').files[0];
    openNote('');
    if (!id) { openNote(tr('Choose a project first.', 'اختر مشروعاً أولاً.')); return; }
    var info = meta[id] || {};
    if (file) {
      var verdict = await LisanPlayer.checkFile(file, {size: info.size, duration: info.duration}, lang);
      if (!verdict.ok) { openNote(verdict.message); return; }
      if (listen && listen.url) URL.revokeObjectURL(listen.url);
      listen = {projectId: id, url: URL.createObjectURL(file), name: file.name, file: file};
    }
    else if (listen && listen.projectId !== id) { URL.revokeObjectURL(listen.url); listen = null; }
    open(id).catch(error);
  };
  /* The link in the "corrections are ready" email (?project=<id>) opens that project and shows its downloads. */
  function autoOpen() {
    var want = new URLSearchParams(location.search).get('project');
    if (!want) return;
    if (!meta[want]) { openNote(tr('That project is not available here. Choose it from the list.', 'هذا المشروع غير متاح هنا. اختره من القائمة.')); return; }
    $('projects').value = want;
    open(want).then(function() {
      var card = $('exports');
      if (!card.classList.contains('hidden')) card.scrollIntoView({behavior: 'smooth', block: 'start'});
    }).catch(error);
  }
  $('projects').onchange=function(){openNote('');showPicked();};
  $('language').onclick=function(){localStorage.setItem('lisan_lang',lang==='en'?'ar':'en');location.reload();};
  $('back').onclick=function(){location.href='/dub-long';};$('appLink').onclick=function(){location.href='/app';};
  $('logout').onclick=function(){try{sessionStorage.removeItem('lisan_notify_log');sessionStorage.removeItem('lisan_notify_log_owner');}catch(e){};fetch('/api/logout',{method:'POST'}).then(function(){location.href='/login';});};
  function dark(on){document.body.classList.toggle('dark',on);localStorage.setItem('lisan_dark_mode',on?'1':'0');$('darkModeBtn').textContent=on?'☀️':'🌙';}
  dark(localStorage.getItem('lisan_dark_mode')!=='0');$('darkModeBtn').onclick=function(){dark(!document.body.classList.contains('dark'));};
  window.addEventListener('beforeunload',function(e){if(dirty){e.preventDefault();e.returnValue='';}});
  staticText();
  api('/api/longdub').then(function(data){$('balance').textContent=data.credits==null?'…':data.credits;$('projects').replaceChildren();var initial=document.createElement('option');initial.value='';initial.textContent=tr('Choose a project…','اختر مشروعاً…');$('projects').appendChild(initial);data.jobs.filter(function(j){return j.status==='done'&&!j.edit_of;}).forEach(function(job){var option=document.createElement('option');option.value=job.id;option.textContent=job.name;meta[job.id]={size:job.size,duration:job.duration,has_video:!!job.has_video};$('projects').appendChild(option);});autoOpen();}).catch(error);
})();
