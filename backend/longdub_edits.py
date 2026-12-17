"""Repeatable, selected-line corrections. Originals are immutable; each export is a new owned job."""
import languages
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import time
import uuid
import speech_removal
import line_check
import longdub_service as ld
import dub_review
from shortdub_billing import debit_confirmed


EDIT_PAGE_URL = 'https://lisanai.org/dub-long-edit'


def ready_link(parent_id):
    """The link in the 'corrections are ready' email: opens the finished project on the correction page, at its downloads.
    A project id that does not look like one falls back to the plain page."""
    pid = str(parent_id or '')
    if not 1 <= len(pid) <= 64 or not all(c.isalnum() or c in '-_' for c in pid):
        return EDIT_PAGE_URL
    return EDIT_PAGE_URL + '?project=' + pid


def ready_email_text(parent_id):
    return 'Your correction tracks are ready. Open the project and download them here: ' + ready_link(parent_id) + '\n\n' + ld.READY_EMAIL_FOOT


def active(parent):
    return any(j.get('edit_of') == parent['id'] and j.get('status') in ('payment_pending', 'confirmed', 'dubbing')
               for j in ld.list_jobs_for_uid(parent['uid']))


def rows(parent):
    # An empty draft is an intentional deletion of its lines, not a request to restore the original.
    value = copy.deepcopy(parent['correction_draft'] if 'correction_draft' in parent else ld.read_segments(parent))
    if not ld.image_unit.enabled():
        for row in value:
            row.pop('picture_gender_check', None)
    return value


def _editable(parent):
    if parent.get('status') != 'done' or active(parent):
        raise ValueError('Wait for this project to finish before editing.')


def _save_rows(parent, current):
    parent['correction_draft'] = sorted(current, key=lambda r: r['start'])
    ld._save(parent)


def line_operation(parent, operation, segment_id, position=-1):
    """Use the original editor's split/translation/diacritics rules on the separate correction draft."""
    with ld._lock_for(parent['id']):
        _editable(parent)
        current = rows(parent)
        index = next((i for i, r in enumerate(current) if r['segment_id'] == segment_id), None)
        if index is None:
            raise ValueError('Line not found in this project.')
        row = current[index]
        new_id = None
        if operation == 'delete':
            del current[index]
        elif operation == 'insert':
            if len(current) >= ld.MAX_SEGMENTS:
                raise ValueError('The project has reached its line limit.')
            start = round(float(row['end']), 3)
            later = [r['start'] for r in current if r['start'] >= start and r['segment_id'] != segment_id]
            end = round(min(start + ld.NEW_LINE_SEC, min(later) if later else ld._total_secs(parent)), 3)
            if end - start < ld.MIN_LINE_SEC:
                raise ValueError('Make room after this line before inserting a new one.')
            new_id = 'edit_' + uuid.uuid4().hex
            current.insert(index + 1, dict(segment_id=new_id, start=start, end=end, text='', arabic_text='',
                speaker_id=row['speaker_id'], speaker=row.get('speaker'), gender=row.get('gender', 'male'),
                emotion='neutral', words=[], added=True, manual_time=True))
        elif operation == 'split':
            if len(current) >= ld.MAX_SEGMENTS:
                raise ValueError('The project has reached its line limit.')
            plan, error = ld._split_plan(row, position)
            if error:
                raise ValueError(error)
            new_id = 'edit_' + uuid.uuid4().hex
            first, second = copy.deepcopy(row), copy.deepcopy(row)
            if row.get('picture_evidence'):
                ld._clear_picture_advice(first)
                ld._clear_picture_advice(second)
            first.update(text=plan['left'], words=plan['w_left'], end=plan['t1'], arabic_text='', manual_time=True)
            second.update(segment_id=new_id, text=plan['right'], words=plan['w_right'], start=plan['t2'],
                          arabic_text='', added=True, manual_time=True)
            flags = {}
            translated = ld._translate_batch(parent['id'], [first, second], parent.get('glossary'),
                                             gender=ld._gender_args(parent, [r for r in current if r['segment_id'] != segment_id] + [first, second], [first, second]), flags=flags)
            ld._apply_gender_flags([first, second], flags)
            if not all(translated.get(r['segment_id'], ('',))[0] for r in (first, second)):
                raise ValueError('Translation did not finish. The original line was kept.')
            for part in (first, second):
                part['arabic_text'], emotion = translated[part['segment_id']]
                if not part.get('emotion_set'):
                    part['emotion'] = emotion
            current[index:index + 1] = [first, second]
        elif operation == 'retranslate':
            if not row.get('text', '').strip():
                raise ValueError('Enter the original text first.')
            flags = {}
            translated = ld._translate_batch(parent['id'], [row], parent.get('glossary'), gender=ld._gender_args(parent, current, [row]), flags=flags)
            ld._apply_gender_flags([row], flags)
            if not translated.get(segment_id, ('',))[0]:
                raise ValueError('Translation did not finish. Your text was kept.')
            row['arabic_text'], emotion = translated[segment_id]
            if not row.get('emotion_set'):
                row['emotion'] = emotion
        elif operation == 'tashkeel':
            import gemini_service
            text = row.get('arabic_text', '').strip()
            if not text:
                raise ValueError('Enter Arabic text first.')
            if not ld.button_needs_tashkeel(text):      # 1.119.4: every word has its tashkeel -- the page says so
                return ld.TASHKEEL_COMPLETE
            result = gemini_service.add_tashkeel_lines(parent['id'],
                [{'segment_id': segment_id, 'arabic_text': text}], ld.GEMINI_API_KEY, complete=True)
            if result is None:
                raise ValueError('Tashkeel did not finish. Your text was kept.')
            marked = ld.merge_tashkeel(text, result.get(segment_id, ''), complete=True)
            if marked == text:
                raise ValueError('No diacritics could be added. Your text was kept.')
            row['arabic_text'] = marked
        else:
            raise ValueError('Unknown line action.')
        _save_rows(parent, current)
        return new_id


def listening_source(parent):
    source = restore_source(parent)
    if source:
        return source
    return parent if ld.has_media(parent) else None


def player_source(parent):
    source = listening_source(parent)
    if source:
        return source
    return parent if ld.preview_path(parent).exists() else None


def edit(parent, incoming):
    if parent.get('status') != 'done' or active(parent):
        raise ValueError('Wait for this project to finish before editing.')
    current = rows(parent)
    by_id = {r['segment_id']: r for r in current}
    speakers = {s['id'] for s in parent.get('speaker_list', [])}
    names = {s['id']: s.get('name') for s in parent.get('speaker_list', [])}
    duration = ld._total_secs(parent)
    for change in incoming:
        sid = change.get('segment_id')
        if sid not in by_id:
            raise ValueError('This line is not part of the selected project.')
        row = by_id[sid]
        picture_before = (row.get('text'), row.get('speaker_id'), row.get('start'), row.get('end')) if row.get('picture_evidence') else None
        for field in ('text', 'arabic_text'):
            if field in change:
                if not isinstance(change[field], str) or len(change[field]) > 2000:
                    raise ValueError('Line text must be at most 2000 characters.')
                row[field] = change[field]
        if 'speaker_id' in change:
            if change['speaker_id'] not in speakers:
                raise ValueError('Choose one of this project’s original speakers.')
            row['speaker_id'] = change['speaker_id']
            row['speaker'] = names.get(change['speaker_id'], row.get('speaker'))
        if isinstance(change.get('waqf'), str):
            import arabic_waqf
            row['waqf'] = arabic_waqf.clean_mode(change['waqf'])      # how the voice ends this line: auto / stop / join
        if 'emotion' in change and ld.clean_emotion(change['emotion']) != row.get('emotion', 'neutral'):
            row['emotion'] = ld.clean_emotion(change['emotion'])
            row['emotion_set'] = True
        start, end = float(change.get('start', row['start'])), float(change.get('end', row['end']))
        if not math.isfinite(start + end) or start < 0 or end <= start or end > duration + 0.01:
            raise ValueError('Set finite start/end times inside the original file’s duration.')
        row['start'], row['end'] = start, end
        if picture_before is not None and picture_before != (row.get('text'), row.get('speaker_id'), start, end):
            ld._clear_picture_advice(row)
        if 'manual_time' in change:
            row['manual_time'] = bool(change['manual_time'])
        if change.get('emotion_set') is True:
            row['emotion_set'] = True
        if isinstance(change.get('acting_seed'), bool):     # "Improve the acting" (1.111.0): this line gets the film-like acting
            row['acting_seed'] = change['acting_seed']
    current.sort(key=lambda r: r['start'])
    ld._refresh_picture_speakers(parent, current)
    parent['correction_draft'] = current
    ld._save(parent)
    return current


# 1.116.0: the page recognises this beginning (code needs_original) and sends the file the customer opened, see main.py
NEEDS_ORIGINAL = 'This step needs the original file this project was made from.'


def background(parent):
    path = ld.OUTPUT_DIR / f"{parent['id']}{ld.TRACK_KINDS['effects']}"
    return path if path.exists() else None


def restore_source(parent):
    child = ld.load_job(parent.get('edit_restore_id', ''))
    if child and child.get('uid') == parent['uid'] and child.get('status') == 'editing' and ld.has_media(child):
        return child
    return None


def view(parent):
    current = rows(parent)
    removal_file = ld._wd(parent) / speech_removal.FILE_NAME
    import acting_direction
    current = [dict(r, **acting_direction.view(r), check=check_view(parent, r)) for r in current]      # "How it is said" (1.110.0) + 1.114.0
    return {'segments': current, 'speech_removals': speech_removal.read(removal_file),
            'speech_removal_configured': removal_file.exists(), 'batches': dub_review.batches(current, parent.get('correction_reviewed')),
            'overlaps': dub_review.overlaps(current), 'speaker_list': parent.get('speaker_list', []),
            'duration': ld._total_secs(parent), 'can_play': bool(player_source(parent)), 'has_assets': bool(background(parent)) and parent.get('background_speech_removals', speech_removal.read(removal_file)) == speech_removal.read(removal_file) and all(
                (parent.get('edit_assets') and (parent.get('dub') or {}).get('voices', {}).get(s['id'])) or
                (ld.job_dir(parent['id']) / 'editrefs' / (s['id'] + '.wav')).exists()
                for s in parent.get('speaker_list', [])),
            'can_restore': bool(parent.get('media_fp')), 'restore_id': parent.get('edit_restore_id'),
            'busy': active(parent), 'history': [ld.public_view(j) for j in ld.list_jobs_for_uid(parent['uid'])
                                              if j.get('edit_of') == parent['id']]}


def output_budget(parent):
    total = ld._total_secs(parent)
    budget = dub_review.output_budget(0, total, False, False, False)
    if background(parent) is None:
        budget += math.ceil(total * 25000) + 1048576
    if speech_removal.read(ld._wd(parent) / speech_removal.FILE_NAME):
        budget += math.ceil(total * 25000) + 1048576  # a reusable cleaned background is a stored user asset
    refs = ld.job_dir(parent['id']) / 'editrefs'
    budget += sum(30 * 44100 * 2 for s in parent.get('speaker_list', []) if not (refs / (s['id'] + '.wav')).exists())
    return budget


def quote(parent, selected):
    if parent.get('status') != 'done' or active(parent):
        raise ValueError('This project is still being processed.')
    removal_file = ld._wd(parent) / speech_removal.FILE_NAME
    removals = speech_removal.read(removal_file)
    if not isinstance(selected, list) or (not selected and not removal_file.exists()) or len(selected) != len(set(selected)):
        raise ValueError('Select at least one different line to correct.')
    current = rows(parent)
    subset = [r for r in current if r['segment_id'] in selected]
    if len(subset) != len(selected) or any(not r.get('arabic_text', '').strip() for r in subset):
        raise ValueError('Each selected line must belong to this project and contain Arabic text.')
    source = restore_source(parent)
    base = background(parent)
    if parent.get('background_speech_removals', removals) != removals:
        base = None  # an older project recovered with these masks needs its original again for undo
    if base is None and source is None:
        raise ValueError(NEEDS_ORIGINAL + ' It is needed to rebuild this older project’s background sound.')
    import inworld_service
    pricing = ld._job_pricing(parent)
    cpc = max(1, int(pricing.get('chars_per_credit', 60)))
    chars = sum(len(inworld_service.row_tag(r)) + len(r['arabic_text'].strip()) for r in subset)
    speaker_ids = sorted({r['speaker_id'] for r in subset})
    voice_map = (parent.get('dub') or {}).get('voices') or {}
    # Old IDs were deleted even if their names remain in the checkpoint.
    need_clones = [sid for sid in speaker_ids if not parent.get('edit_assets') or not voice_map.get(sid)]
    for sid in need_clones:
        if not (ld.job_dir(parent['id']) / 'editrefs' / f'{sid}.wav').exists() and source is None:
            raise ValueError(NEEDS_ORIGINAL + ' It is needed to rebuild this speaker’s voice sample.')
    cached = removal_background(parent, removals) if removals and base is not None else None
    if base is None and source:
        music = ld.music_quote(source, removals=removals)
    elif removals and cached is None:
        import dub_background
        fee = max(0, int(pricing.get('music_fill_credits', 10)))
        reference = dub_background.speech_spans(ld._wd(parent) / 'speech_spans.json', ld.read_segments(parent), removals=[])
        music = dub_background.removal_quote(base, removals, ld._wd(parent), fee, bool(ld.FAL_API_KEY), reference=reference)
    else:
        music = {'max_credits': 0, 'repairs': 0, 'kept': True}
    voice, clones = math.ceil(chars / cpc), len(need_clones) * max(0, int(pricing.get('clone_credits', 5)))
    # film-like acting (1.111.0): the lines marked with "Improve the acting", and every selected line while the admin switch is on;
    # it needs the original voices (the attached original or the project's own media) to hear how each line was acted
    import seed_acting
    acting_ids = []
    listen = listening_source(parent)
    if seed_acting.ready(ld.FAL_API_KEY, ld.GEMINI_API_KEY) and listen is not None and (ld._wd(listen) / 'vocals_mono.wav').exists():
        everyone = seed_acting.enabled(ld.FAL_API_KEY, ld.GEMINI_API_KEY)
        acting_ids = [r['segment_id'] for r in subset if everyone or r.get('acting_seed')]
    acting = seed_acting.line_price(len(acting_ids))
    merge = max(1, int(pricing.get('merge_credits', 1))) if subset and not removal_file.exists() else 0
    payload = {'rows': subset, 'speaker_ids': speaker_ids, 'need_clones': need_clones, 'chars': chars,
               'voice': voice, 'clones': clones, 'merge': merge, 'cpc': cpc, 'acting': acting, 'acting_ids': acting_ids,
               'acting_per_line': seed_acting.settings()['per_line'],
               'music': music, 'speech_removals': removals, 'background_base': speech_removal.asset_signature(base),
               'cached_background': cached.name if cached is not None else '',
               'due': voice + clones + merge + acting, 'max_total': voice + clones + merge + acting + music['max_credits']}
    payload['token'] = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    # 1.116.0: lines were asked to be acted like the original, the acting works, only the original voices are not on the server:
    # the page then sends the file the customer opened and asks again. Outside the token: it describes, it is not part of the order.
    payload['acting_needs_original'] = bool(not acting_ids and any(r.get('acting_seed') for r in subset)
                                            and seed_acting.ready(ld.FAL_API_KEY, ld.GEMINI_API_KEY))
    return payload


def start(parent, selected, token):
    with ld._lock_for(parent['id']):
        plan = quote(parent, selected)
        if token != plan['token']:
            raise ValueError('The selected lines or price changed. Review the price again.')
        balance = ld.Hooks.get_credits(parent['uid'])
        if plan['max_total'] and (balance is None or balance < plan['max_total']):
            raise ValueError('Your verified balance must cover the confirmed maximum price.')
        # The same price check made twice (a retry after a lost reply, a second click) names the same job, so it
        # can be paid only once -- while that job is still waiting or running. A finished or failed one is never answered
        # again (1.116.1): dubbing the same unchanged line once more is a wish for a new take, and it used to end silently
        # with the old result. (While a pass runs, quote() above already refuses a second one.)
        try:
            jid = str(uuid.uuid5(uuid.UUID(parent['id']), token))
        except ValueError:
            jid = str(uuid.uuid4())
        earlier = ld.load_job(jid)
        if earlier is not None:
            if earlier.get('status') in ('payment_pending', 'confirmed', 'dubbing') and earlier.get('uid') == parent['uid']:
                return earlier
            jid = str(uuid.uuid4())
        job = {'id': jid, 'uid': parent['uid'], 'edit_of': parent['id'], 'source_language': languages.get(parent.get('source_language')).code, 'status': 'payment_pending',
               'stage': 'queued', 'percent': 0, 'message': 'Waiting to generate the selected lines…',
               'filename': parent.get('filename', 'audio'), 'name': ld.project_name(parent) + ' — corrections',
               'ext': '.m4a', 'has_video': False, 'duration': ld._total_secs(parent), 'size': 0,
               'analysis': {'audio_duration': ld._total_secs(parent)}, 'created': time.time(),
               'paid': {'dub': 0}, 'correction_plan': plan,
               'reserved_output_bytes': output_budget(parent)}
        ld.job_dir(jid).mkdir(parents=True, exist_ok=True)
        ld._save(job)
        if plan['due'] and not debit_confirmed(ld._charge(job, 'dub', parent['uid'], plan['due'], 'long_dub_correction')):
            job['status'] = 'failed'
            job['error'] = 'The correction payment could not be confirmed. Nothing was submitted.'
            ld._save(job)
            raise ValueError(job['error'])
        job['paid']['dub'] = plan['due']
        job['status'] = 'confirmed'
        try:
            ld._save(job)
            if plan['rows']:
                parent['edit_voice_last_used'] = ld._now()
                ld._save(parent)
            ld.start_worker(jid)
        except Exception:
            refunded = ld._refund(job, parent['uid'], plan['due'], 'dub', 'queue_failed') if plan['due'] else True
            job['status'] = 'failed'
            job['error'] = ('The export could not be queued. Try again.' if not plan['due'] else
                            'The correction could not be queued. Its confirmed payment was refunded.' if refunded else
                            'The correction could not be queued. Its payment is being returned and will appear in your credit history.')
            try:
                ld._save(job)
            except Exception:
                pass
            raise
        return job


def _acting_take(job, parent, row, voice, work, fit, meta, slot, room, ref, start):
    """The film-like acting of one corrected line (seed_acting): the checked take replaces the Inworld take when it fits the same
    room at the allowed speed. The result is kept in job['acting'] (segment -> "seed" or why not). Never raises."""
    import seed_acting
    sid = row['segment_id']
    done = job.setdefault('acting', {})
    try:
        listen = listening_source(parent)
        adir = work / 'acting'; adir.mkdir(parents=True, exist_ok=True)
        # 1.120.0: the speaker's own voice from the film (the sample his voice copy was made from); Lisan's voice only without it
        sample = seed_acting.own_voice_sample(ld.job_dir(parent['id']) / 'editrefs' / f"{row['speaker_id']}.wav",
                                              adir / f"own_{row['speaker_id']}.mp3")
        if not sample:
            sample = seed_acting.voice_sample(lambda t: ld._tts_with_retry(voice, t, 'auto', 99.0, parent.get('delivery_mode'))[0],
                                              adir / f"voice_{row['speaker_id']}.mp3")
        perf = seed_acting.original_clip(ld._wd(listen) / 'vocals_mono.wav', row['start'], row['end'], adir / f'orig_{sid}.mp3') if listen else None
        if not sample or not perf:
            done[sid] = 'no sample'
            return meta
        ld._mark(job, 'speak', job.get('percent') or 10, 'Acting the line like the original…')
        res = seed_acting.take(job['id'], row['arabic_text'], sample, perf, adir / f'take_{sid}.wav', ld.FAL_API_KEY, ld.GEMINI_API_KEY,
                               str(row.get('emotion') or ''), keep_last=True,       # 1.121.0
                               too_slow=ld._seed_too_slow(row['arabic_text'], float(row['end']) - float(row['start'])))
        try:
            import resource_meter
            resource_meter.add_api_usd(float(res.get('usd') or 0))
        except Exception:
            pass
        if not res.get('ok'):
            done[sid] = f"{res.get('status')}: {res.get('detail') or ''}"[:120]
            return meta
        out = fit / f'{sid}.acting.wav'
        m2 = ld._fit_line(Path(res['path']), out, slot, room, ref, start)
        Path(res['path']).unlink(missing_ok=True)
        if m2['dur'] > room + 0.02 or m2['tempo'] > ld.TEMPO_MAX + 0.02:
            out.unlink(missing_ok=True)
            done[sid] = f"too long ({m2['raw']:.1f}s for {room:.1f}s)"
            return meta
        os.replace(out, fit / f'{sid}.wav')
        m2['engine'] = 'seed'
        done[sid] = 'seed'
        return m2
    except Exception as ex:
        done[sid] = f'not used ({type(ex).__name__})'
        return meta


def _acting_settle(job, plan):
    """Gives back the film-like acting of the lines that kept their Inworld take. Once."""
    reserve = int(plan.get('acting') or 0)
    if not reserve or job.get('acting_settled'):
        return
    done = job.get('acting') or {}
    used = min(reserve, sum(1 for s in plan.get('acting_ids') or [] if done.get(s) == 'seed') * max(0, int(plan.get('acting_per_line') or 1)))
    back = reserve - used
    if back > 0 and not ld._refund(job, job['uid'], back, 'dub', 'acting_unused'):
        ld._ev(job, 'acting_done', 'failed', f'{back} credits not yet confirmed')
        return
    job['acting_settled'] = True
    ld._ev(job, 'acting_done', 'ok', f"{used // max(1, int(plan.get('acting_per_line') or 1))} line(s) acted like the original"
           + (f'; {back} credits back' if back > 0 else ''), back or None)
    ld._save(job)


_POOL = None


def _check_pool():
    global _POOL
    if _POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        _POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="line-check")
    return _POOL


def _word_check(job_id, path, text):
    """The film-like acting's letter-by-letter check, on a corrected line's normal take: (ok, problem)."""
    import seed_acting
    return seed_acting._gemini_check(job_id, path, text, ld.GEMINI_API_KEY)


def _settle_checks(job, parent, checks, futs):
    """Puts the checks of this run on the project (one per line, the newest wins). Never raises."""
    try:
        for sid, fut in futs.items():
            try:
                ok, problem = fut.result(timeout=150)
                checks[sid]['words_checked'] = True
                if not ok and problem and 'could not run' not in problem and 'check failed' not in problem:
                    checks[sid]['word_problem'] = str(problem)[:160]
            except Exception:
                pass
        if not checks:
            return
        job['line_checks'] = checks
        kept = parent.setdefault('line_checks', {})
        kept.update(checks)
        bad = [s for s, c in checks.items() if line_check.has_problem(c)]
        ld._ev(job, 'line_checks', 'partial' if bad else 'ok',
               f"{len(checks)} line(s) checked; cut: {sum(1 for c in checks.values() if c.get('cut'))}; "
               f"word problems: {sum(1 for c in checks.values() if c.get('word_problem'))}; "
               f"tried twice: {sum(1 for c in checks.values() if c.get('retried'))}"
               + ('; ' + '; '.join(f"{s}: {json.dumps({k: checks[s][k] for k in ('cut', 'need', 'have', 'pauses', 'slow_pct', 'note_words', 'word_problem') if checks[s].get(k)}, ensure_ascii=False)}" for s in bad[:8]) if bad else ''))
        ld._save(parent); ld._save(job)
    except Exception as ex:
        print(f"[longdub] line checks not saved: {type(ex).__name__}: {ex}")


def check_view(parent, row):
    """The newest check of a line, while the line is unchanged since it was made (else None)."""
    c = (parent.get('line_checks') or {}).get(row.get('segment_id'))
    if not c or c.get('fp') != line_check.fingerprint(row):
        return None
    return {k: c.get(k) for k in ('cut', 'need', 'have', 'pauses', 'slow_pct', 'note_words', 'word_problem', 'retried', 'words_checked')}


def suggest_shorter(parent, segment_id):
    """A shorter Arabic wording of one line, with the same meaning (the same AI steps as the first dub's shortening): the text,
    or ValueError with the reason. Nothing is changed: the page shows it and the customer decides."""
    import gemini_service
    import arabic_rewrite_guard
    current = rows(parent)
    row = next((r for r in current if r.get('segment_id') == segment_id), None)
    if row is None:
        raise ValueError('This line is not part of the selected project.')
    cur = (row.get('arabic_text') or '').strip()
    n = ld._ar_letters(cur)
    if n < 6:
        raise ValueError('This line is already very short.')
    c = (parent.get('line_checks') or {}).get(segment_id) or {}
    ratio = 0.8
    if c.get('cut') and c.get('need') and c.get('have'):
        ratio = max(0.5, min(0.85, float(c['have']) / float(c['need']) * 0.92))
    gender = ld._rephrase_gender(parent, row, current)
    context = gender.get('lines', {}).get(segment_id, {})
    reviewed = gender['reviewed_arabic_text']
    gender_kw = {'gender': gender} if (gender.get('speakers') or context.get('reviewed_addressee') or context.get('addressee_is')
                                       or arabic_rewrite_guard.address_gender(reviewed)) else {}
    code = languages.get(parent.get('source_language')).code
    src_kw = {'source_language': code} if code != 'en' else {}
    ctx = ld._shorten_context(current, segment_id)
    rejected = []
    for _ in range(2):
        new = gemini_service.shorten_arabic_line(parent['id'], row.get('text') or '', cur, max(3, int(n * ratio)), ld.GEMINI_API_KEY,
                                                 **gender_kw, **src_kw, context=ctx, rejected=rejected)
        if not new or ld._ar_letters(new) >= n * 0.95:
            continue
        if ld.needs_tashkeel(new):
            try:
                got = gemini_service.add_tashkeel_lines(parent['id'], [{'segment_id': segment_id, 'arabic_text': new}], ld.GEMINI_API_KEY)
                if got:
                    new = ld.merge_tashkeel(new, got.get(segment_id, ''))
            except Exception:
                pass
        if arabic_rewrite_guard.conflict(reviewed, new, context.get('speaker_gender'), context.get('addressee_is') or context.get('reviewed_addressee')):
            continue
        verdict = gemini_service.check_shortened_arabic(parent['id'], row.get('text') or '', reviewed, new, ld.GEMINI_API_KEY, **src_kw, context=ctx)
        if verdict and verdict.get('same'):
            return new
        rejected.append({'text': new, 'lost': (verdict or {}).get('lost') or 'the meaning check gave no answer'})
    raise ValueError('No shorter wording with the same meaning was found. Try changing "How it is said" instead.')


def run(job):
    """Checkpoint each generated line; never generate an unselected voice line."""
    import inworld_service
    import ffmpeg_utils as ff
    import dub_background
    parent = ld.load_job(job['edit_of'])
    # Scratch files live in their own sub-folder: the folder is deleted when the run ends, and the job's own record
    # (job.json: status, price paid, download names) sits next to it and must outlive the run.
    work = ld._wd(job) / 'scratch'
    fit = work / 'fit'; fit.mkdir(parents=True, exist_ok=True)
    try:
        if not parent or parent['uid'] != job['uid']:
            raise ValueError('The original project is no longer available.')
        job['status'] = 'dubbing'; ld._save(job)
        plan, total = job['correction_plan'], ld._total_secs(parent)
        checkpoint = job.setdefault('correction_lines', {})
        source = restore_source(parent)
        refs = ld.job_dir(parent['id']) / 'editrefs'; refs.mkdir(exist_ok=True)
        voice_map = parent.setdefault('dub', {}).setdefault('voices', {})
        if plan['rows'] and not parent.get('edit_assets'):
            voice_map.clear()  # pre-upgrade IDs were already deleted at the provider
        for sid in plan['need_clones']:
            ref = refs / f'{sid}.wav'
            if not ref.exists():
                wav, secs = ld._clone_sample(source, sid, ld.read_segments(source), work)
                if wav is None:
                    raise ValueError('The original file has too little clear speech for this speaker.')
                shutil.copyfile(wav, ref)
            if sid not in job.setdefault('correction_voices', {}):
                vid, err = ld._clone_with_retry(f'lisan-edit-{parent["id"][:8]}-{sid}', ref, **({"source_language": languages.get(parent.get("source_language")).code} if languages.get(parent.get("source_language")).code != "en" else {}))
                if not vid:
                    raise ValueError('Could not recover the original speaker’s voice: ' + str(err))
                job['correction_voices'][sid] = vid
                voice_map[sid] = vid
                parent.setdefault('voices_pending_delete', []).append(vid)
                parent['edit_assets'] = True
                parent['edit_voice_last_used'] = time.time()
                ld._save(parent); ld._save(job)
        line_checks, word_futs = {}, {}
        # 1.128.3: three passes instead of one line at a time. (1) every selected line is spoken in the copied voice and fitted;
        # (2) the lines with film-like acting are acted ALL AT THE SAME TIME (each can need up to 4 takes of 1-2.5 minutes:
        # Ali, 17 Dec 2026, 9 short lines took over 1.5 hours one after the other); (3) each line is finished as before.
        n_rows = len(plan['rows'])
        todo = [(i, row) for i, row in enumerate(plan['rows'])
                if not (row['segment_id'] in checkpoint and (fit / f"{row['segment_id']}.wav").exists())]
        prep = {}
        for k_, (i, row) in enumerate(todo):
            sid = row['segment_id']
            ld._mark(job, 'speak', 5 + int(k_ * 20 / max(1, len(todo))), f'Speaking selected line {i + 1} of {n_rows}…')
            voice = job.get('correction_voices', {}).get(row['speaker_id']) or voice_map.get(row['speaker_id'])
            _later = sorted(r['start'] for r in rows(parent) if r['segment_id'] != sid and r['start'] >= row['end'] - 0.05)
            gap = (_later[0] - row['end']) if _later else 99.0       # silence after the line: a long one is a real stop
            voice_text = inworld_service.row_tag(row) + row['arabic_text'].strip()
            audio, err = ld._tts_with_retry(voice, voice_text, row.get('waqf'), gap, parent.get('delivery_mode'))
            if audio is None:
                # A deleted provider voice cannot be recovered by reusing its old ID. Next quote includes a clone.
                if '404' in str(err):
                    voice_map.pop(row['speaker_id'], None); ld._save(parent)
                raise ValueError('A selected line could not be generated: ' + str(err))
            raw = work / f'{sid}.mp3'; raw.write_bytes(audio)
            slot = row['end'] - row['start']
            # a corrected line may run on into the silence after it (never over the next line), exactly as in the first dubbing
            # the last line may run on to the end of the video, as in the first dubbing (it was cut at its own end before 1.98.1)
            room = max(slot, (_later[0] - 0.05 - row['start']) if _later else total - row['start'])
            ref = ld._wd(source) / 'vocals_mono.wav' if source else refs / f'{row["speaker_id"]}.wav'
            meta = ld._fit_line(raw, fit / f'{sid}.wav', slot, room, ref, row['start'] if source else 0)
            prep[sid] = {'voice': voice, 'gap': gap, 'voice_text': voice_text, 'raw': raw, 'slot': slot, 'room': room, 'ref': ref,
                         'meta': meta}
        acting_rows = [row for _i, row in todo if row['segment_id'] in (plan.get('acting_ids') or [])]
        if acting_rows:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            import seed_acting
            n_act = len(acting_rows)
            ld._mark(job, 'speak', 25, f'Acting the lines like the original (0 of {n_act} done)…'); ld._save(job)

            def _act_one(row):
                # each line on its own small job record (so the worker threads never touch the job that is being saved)
                p_ = prep[row['segment_id']]
                own = {'id': job['id'], 'acting': {}, 'percent': job.get('percent')}
                m_ = _acting_take(own, parent, row, p_['voice'], work, fit, p_['meta'], p_['slot'], p_['room'], p_['ref'],
                                  row['start'] if source else 0)
                return m_, own['acting']
            with ThreadPoolExecutor(max_workers=max(1, min(int(seed_acting.settings().get('workers') or 4), n_act)),
                                    thread_name_prefix='edit-acting') as pool_:
                futs_ = {pool_.submit(_act_one, row): row['segment_id'] for row in acting_rows}
                for n_done, f_ in enumerate(as_completed(futs_), 1):
                    sid_ = futs_[f_]
                    try:
                        m_, acted_ = f_.result()
                        prep[sid_]['meta'] = m_
                        job.setdefault('acting', {}).update(acted_)
                    except Exception as ex_:
                        job.setdefault('acting', {})[sid_] = f'not used ({type(ex_).__name__})'
                    ld._mark(job, 'speak', 25 + int(n_done * 35 / n_act), f'Acting the lines like the original ({n_done} of {n_act} done)…')
                    ld._save(job)
        for k_, (i, row) in enumerate(todo):
            sid = row['segment_id']
            ld._mark(job, 'speak', 60 + int(k_ * 10 / max(1, len(todo))), f'Finishing selected line {i + 1} of {n_rows}…')
            p_ = prep[sid]
            voice, gap, voice_text, raw, slot, room, ref, meta = (p_['voice'], p_['gap'], p_['voice_text'], p_['raw'], p_['slot'],
                                                                p_['room'], p_['ref'], p_['meta'])
            _later = sorted(r['start'] for r in rows(parent) if r['segment_id'] != sid and r['start'] >= row['end'] - 0.05)
            # 1.118.0: a take read unnaturally slowly is spoken again (the same instruction once more, then the feeling alone);
            # the fastest take is used. A customer who asked for a slow reading gets what they asked for.
            if meta.get('engine') != 'seed' and ld._slow_take(row['arabic_text'], meta, slot) and not inworld_service.wants_slow(row):
                tag0 = inworld_service.row_tag(row)
                ladder = [('the same instruction again', tag0)]
                if inworld_service.plain_tag(row.get('emotion')) != tag0:
                    ladder.append(('feeling only, no acting note', inworld_service.plain_tag(row.get('emotion'))))
                meta, used_tag = ld._retake_slow(job, row, voice, tag0, ladder, meta, raw, fit / f'{sid}.wav', slot, room, ref,
                                                 row['start'] if source else 0, gap, parent.get('delivery_mode'))
                voice_text = used_tag + row['arabic_text'].strip()
            # 1.114.0 (line_check): a take that would have its end cut gets one more try -- takes differ, and the second one often
            # fits. The shorter of the two is used. Then the take is measured (free) and its words are checked (in the background).
            retried = False
            if meta.get('engine') != 'seed' and meta['dur'] > room + 0.02:
                audio2, _err2 = ld._tts_with_retry(voice, voice_text, row.get('waqf'), gap, parent.get('delivery_mode'))
                if audio2 is not None:
                    retried = True
                    raw2 = work / f'{sid}.try2.mp3'; raw2.write_bytes(audio2)
                    m2 = ld._fit_line(raw2, fit / f'{sid}.try2.wav', slot, room, ref, row['start'] if source else 0)
                    if m2['dur'] < meta['dur']:
                        os.replace(fit / f'{sid}.try2.wav', fit / f'{sid}.wav'); raw.unlink(missing_ok=True); raw, meta = raw2, m2
                    else:
                        (fit / f'{sid}.try2.wav').unlink(missing_ok=True); raw2.unlink(missing_ok=True)
                    ld._ev(job, 'line_retried', 'ok', f"{sid}: the take was too long for its time, tried once more; "
                           + ('the second take is used' if raw == raw2 else 'the first take was shorter'))
            check = line_check.diagnose(raw if meta.get('engine') != 'seed' else fit / f'{sid}.wav', row, meta, room, ld.TEMPO_MAX,
                                        note_text=inworld_service.row_tag(row))
            check.update(retried=retried, fp=line_check.fingerprint(row), job=job['id'], at=time.time())
            line_checks[sid] = check
            if not check['cut'] and meta.get('engine') != 'seed' and ld.GEMINI_API_KEY:
                word_futs[sid] = _check_pool().submit(_word_check, job['id'], fit / f'{sid}.wav', row['arabic_text'])
            # the original line is measured the same way as the corrected line (the speech level, see ld._speech_levels), so the two compare
            original = None
            if source:
                original, _ = ld._speech_levels(ref, row['start'], slot)
                if original is not None:
                    parent.setdefault('original_voice_levels', {})[sid] = original
                    ld._save(parent)
            if original is None:
                original = parent.get('original_voice_levels', {}).get(sid)
            if original is None:
                envelope = parent.get('original_voice_envelope') or []
                samples = envelope[max(0, int(row['start'] * 2)):min(len(envelope), math.ceil(row['end'] * 2))]
                if samples:
                    rms = math.sqrt(sum(v*v for v in samples) / len(samples))
                    original = 20 * math.log10(max(rms, 1e-8))
            measured, peak = ld._speech_levels(fit / f'{sid}.wav')
            if original is not None and measured is not None and peak is not None:
                # the speaker's usual level (kept from the first dubbing) keeps a corrected line at the same level as its neighbours
                anchor = (parent.get('voice_anchor') or {}).get(str(row['speaker_id']))
                meta['gain_db'] = ld._voice_gain(original, measured, peak, anchor)
            allowed = min(meta['dur'], room)
            meta.update(seg=sid, start=row['start'], allowed=allowed, trim=meta['dur'] > allowed + 0.02)
            checkpoint[sid] = meta; ld._save(job)
            raw.unlink(missing_ok=True)
        _acting_settle(job, plan)
        _settle_checks(job, parent, line_checks, word_futs)
        ld._mark(job, 'mix', 72, 'Placing the corrected lines on the timeline…'); ld._save(job)
        pieces = []
        # Silence is the base of every chunk; only selected voice clips are placed on it.
        for i, start in enumerate(range(0, math.ceil(total), 45)):
            end = min(total, start + 45)
            items = []
            for original in checkpoint.values():
                a, b = original['start'], original['start'] + original['allowed']
                if a < end and b > start:
                    # A crossing line is rendered once into the first chunk, then split sample-exactly below.
                    items.append(original)
            path = work / f'chunk{i}.wav'
            _mix_correction_chunk(items, start, end, fit, path)
            pieces.append(path)
        voices = work / 'voices.wav'; ld._concat_wavs(pieces, voices)
        removals = plan.get('speech_removals') or []
        effects = background(parent)
        if parent.get('background_speech_removals', removals) != removals:
            effects = None
        recovered_background = effects is None
        background_report = None
        if effects is None:
            if source is None:
                raise ValueError('The original background is unavailable. Attach the original file.')
            sw = ld._wd(source); all_rows = ld.read_segments(source)
            fee = int(ld._job_pricing(job).get('music_fill_credits', 10))
            def allow():
                bal = ld.Hooks.get_credits(job['uid'])
                return bal is not None and bal >= fee and job['paid'].get('music_fill', 0) + fee <= plan['music']['max_credits']
            def charge(a, b):
                if not debit_confirmed(ld._charge(job, f'music_fill:{a:.3f}:{b:.3f}', job['uid'], fee, 'long_dub_music_fill')):
                    raise ValueError('Music repair payment could not be verified')
                ld._sync_paid(job); ld._save(job)
            rebuilt = dub_background.checkpointed_prepare(job, ld._save, plan['music'].get('repairs', 0), sw / 'background.wav', sw / 'vocals_mono.wav', voices, work,
                'restore_bg', dub_background.speech_spans(sw / 'speech_spans.json', all_rows, removals=removals),
                key=ld.FAL_API_KEY, gemini_key=ld.GEMINI_API_KEY, allow=allow, on_filled=charge, original=sw / "audio.wav")
            background_report = rebuilt['music_fill']
            effects = ld.OUTPUT_DIR / f"{parent['id']}{ld.TRACK_KINDS['effects']}"
            restored_effects = work / 'recovered_effects.m4a'
            ff.run_ffmpeg(['ffmpeg', '-y', '-i', str(rebuilt['path']), '-t', str(total), '-c:a', 'aac', '-b:a', '192k', str(restored_effects)])
            os.replace(restored_effects, effects)
            parent['background_speech_removals'] = removals
            parent.setdefault('result', {})['background_report'] = background_report
            ld._save(parent)
        ld._mark(job, 'mix', 88, 'Saving the correction tracks…'); ld._save(job)
        # Explicit removal is independent of where corrected voices are placed.
        if removals and not recovered_background:
            cached = removal_background(parent, removals)
            if cached is not None:
                effects = cached
                background_report = (parent.get('speech_removal_cache') or {}).get('report')
            else:
                if speech_removal.asset_signature(effects) != plan.get('background_base'):
                    raise ValueError('The saved background changed. Check the export price again.')
                fee = max(0, int(ld._job_pricing(parent).get('music_fill_credits', 10)))
                def allow_removal_music():
                    balance = ld.Hooks.get_credits(job['uid'])
                    return balance is not None and balance >= fee and job['paid'].get('music_fill', 0) + fee <= plan['music']['max_credits']
                def charge_removal_music(a, b):
                    if fee and not debit_confirmed(ld._charge(job, f'removal_music:{a:.3f}:{b:.3f}', job['uid'], fee, 'long_dub_music_fill')):
                        raise ValueError('Music repair payment could not be verified')
                    ld._sync_paid(job); ld._save(job)
                reference = dub_background.speech_spans(ld._wd(parent) / 'speech_spans.json', ld.read_segments(parent), removals=[])
                explicit = speech_removal.SpeechSpans(removals, removals, reference)
                cleaned = dub_background.checkpointed_prepare(job, ld._save, plan['music'].get('repairs', 0),
                    effects, None, voices, work, 'manual_bg', explicit, original=effects,
                    key=ld.FAL_API_KEY if plan['music'].get('kept', True) else '', gemini_key='',
                    allow=allow_removal_music, on_filled=charge_removal_music, strict=False)
                spliced = work / "selected_background.wav"
                speech_removal.splice_background(effects, cleaned["path"], removals, spliced)
                output = ld.OUTPUT_DIR / f"{job['id']}{ld.TRACK_KINDS['effects']}"
                tmp_bg = work / 'cleaned_background.m4a'
                ff.run_ffmpeg(['ffmpeg', '-y', '-i', str(spliced), '-t', str(total), '-c:a', 'aac', '-b:a', '192k', str(tmp_bg)])
                os.replace(tmp_bg, output)
                parent['speech_removal_cache'] = {'ranges': removals, 'base': plan['background_base'],
                    'job_id': job['id'], 'report': cleaned['music_fill']}
                ld._save(parent)
                effects, background_report = output, cleaned['music_fill']
        # New plans keep output placement separate from source cleanup. Legacy queued plans retain their old behavior.
        quiet = 'anull' if 'speech_removals' in plan else quiet_filter(quiet_ranges(checkpoint.values(), {r['segment_id']: r for r in ld.read_segments(parent)}))
        final = ld.OUTPUT_DIR / f"{job['id']}_final_corrections.m4a"
        tmp = work / 'corrections.m4a'
        ff.run_ffmpeg(['ffmpeg', '-y', '-i', str(voices), '-i', str(effects), '-filter_complex',
                      f'[1:a]{quiet}[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:level=disabled[out]',
                      '-map', '[out]', '-t', str(total), '-c:a', 'aac', '-b:a', '192k', str(tmp)])
        pure = ld.OUTPUT_DIR / f"{job['id']}{ld.TRACK_KINDS['voices']}"
        ff.run_ffmpeg(['ffmpeg', '-y', '-i', str(voices), '-t', str(total), '-c:a', 'aac', '-b:a', '192k', str(pure)])
        os.replace(tmp, final)
        job['result'] = {'kind': 'audio', 'file': final.name, 'size': final.stat().st_size, 'duration': total,
                         'finished': time.time(), 'lines': len(plan['rows']), 'selected': [r['segment_id'] for r in plan['rows']],
                         'tracks': {'voices': {'size': pure.stat().st_size}}}
        job['result']['background_report'] = (parent.get('result') or {}).get('background_report') or ((job.get('background_checkpoint') or {}).get('restore_bg') or {}).get('music_fill')
        if plan['rows']:
            parent['edit_voice_last_used'] = time.time(); ld._save(parent)
        if background_report is not None:
            job['result']['background_report'] = background_report
        job['result']['background_only'] = not bool(plan['rows'])
        job['status'] = 'done'; ld._mark(job, 'done', 100, 'Your correction tracks are ready.'); ld._save(job)
        try:
            if ld.Hooks.wants_ready_email(job['uid']):      # the Account page switch (1.117.1)
                ld.Hooks.send_email(job['uid'], 'Your Lisan AI corrections are ready', ready_email_text(job.get('edit_of')))
        except Exception:
            pass  # a mail outage must not refund and mark a finished export as failed
    except Exception as ex:
        ld._fail(job, str(ex), 'dub')
    finally:
        shutil.rmtree(work, ignore_errors=True)


QUIET_DB = -20.0      # how far the reused effects layer is lowered over the stretch a corrected line gained
QUIET_FADE = 0.08     # seconds of fade in and out, so the change is not heard
QUIET_MIN = 0.05      # a gain shorter than this is only rounding of the times


def quiet_ranges(items, originals):
    """Stretches (start, end) of the corrected lines that the line did not occupy in the first dubbing. A line that did not exist
    then (an inserted one) is new throughout. Overlapping stretches are joined."""
    found = []
    for item in items:
        a, b = float(item['start']), float(item['start']) + float(item['allowed'])
        old = originals.get(item['seg'])
        if not old:
            found.append((a, b)); continue
        oa, ob = float(old['start']), float(old['end'])
        if min(b, oa) - a > QUIET_MIN:
            found.append((a, min(b, oa)))
        if b - max(a, ob) > QUIET_MIN:
            found.append((max(a, ob), b))
    found.sort()
    joined = []
    for a, b in found:
        if joined and a <= joined[-1][1] + QUIET_FADE:
            joined[-1] = (joined[-1][0], max(joined[-1][1], b))
        else:
            joined.append((a, b))
    return joined


def quiet_filter(ranges):
    """ffmpeg filters that lower the audio over each stretch with a short fade in and out ('anull' when there is nothing to do)."""
    if not ranges:
        return 'anull'
    low = 10 ** (QUIET_DB / 20)
    parts = []
    for a, b in ranges:
        f = QUIET_FADE; a, b = max(0.0, a - f), b + f      # the fades sit just outside the stretch, so all of it is at full depth
        parts.append(f"volume='if(between(t,{a:.3f},{b:.3f}),1-{1 - low:.4f}*min(1,min((t-{a:.3f})/{f:.3f},({b:.3f}-t)/{f:.3f})),1)':eval=frame")
    return ','.join(parts)


def _mix_correction_chunk(items, start, end, fit, output):
    """Trim an already timed line at the chunk boundary instead of restarting its audio."""
    import ffmpeg_utils as ff
    inputs = ['-f', 'lavfi', '-t', str(end - start), '-i', f'anullsrc=r={ld.SAMPLE_RATE}:cl=stereo']
    filters, labels = [], ['[0:a]']
    for i, item in enumerate(items, 1):
        inputs += ['-i', str(fit / f'{item["seg"]}.wav')]
        offset = max(0, start - item['start'])
        duration = min(end, item['start'] + item['allowed']) - max(start, item['start'])
        delay = max(0, round((item['start'] - start) * 1000))
        gain = 10 ** (item.get('gain_db', 0) / 20)
        filters.append(f'[{i}:a]atrim=start={offset}:duration={duration},asetpts=PTS-STARTPTS,volume={gain},adelay={delay}|{delay}[a{i}]')
        labels.append(f'[a{i}]')
    filters.append(''.join(labels) + f'amix=inputs={len(labels)}:duration=first:normalize=0,atrim=duration={end-start}[out]')
    ff.run_ffmpeg(['ffmpeg', '-y'] + inputs + ['-filter_complex', ';'.join(filters), '-map', '[out]', '-c:a', 'pcm_s16le', str(output)])


def finish(parent):
    with ld._lock_for(parent['id']):
        if active(parent):
            raise ValueError('Wait for the correction export to finish.')
        ld._delete_pending_voices(parent)
        parent['edit_assets'] = False
        parent.setdefault('dub', {})['voices'] = {}
        ld._save(parent)


def removal_background(parent, ranges):
    """Reuse only a completed, owned cleanup against the same original bed."""
    if parent.get('background_speech_removals') == ranges and background(parent) is not None:
        return background(parent)  # recovered once with exactly these regions: no repeat repair
    record = parent.get('speech_removal_cache') or {}
    if record.get('ranges') != ranges or record.get('base') != speech_removal.asset_signature(background(parent)):
        return None
    job = ld.load_job(record.get('job_id', ''))
    if not job or job.get('uid') != parent['uid'] or job.get('edit_of') != parent['id'] or job.get('status') != 'done':
        return None
    path = ld.OUTPUT_DIR / f"{job['id']}{ld.TRACK_KINDS['effects']}"
    return path if path.exists() else None
