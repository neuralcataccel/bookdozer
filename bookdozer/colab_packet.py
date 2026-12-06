"""Prepare self-contained Bookdozer synthesis packets for Colab GPUs.

Runs entirely on the local CPU ($0 Colab CUs):
- Validates source ebook & runs audio-suitability preflight
- Extracts chapters & builds immutable reading-plan.json
- Applies book/series pronunciation dictionaries and genre/series voice casting
- Default engine ('qwen3'): prepares Qwen3-TTS 1.7B CustomVoice packets with
  genre-directed narration prompts & safe sentence-bounded segments (zero eSpeak needed)
- Legacy engine ('kokoro'): pre-phonemizes every chunk via Bookdozer's pinned ONNX/eSpeak frontend
- Writes a compact packet.json.gz (~0.5-3 MB per novel) ready for Google Drive staging
"""
import argparse
import base64
import gzip
import hashlib
import json
import re
import time
from pathlib import Path

from bookdozer import annotations
from bookdozer import catalog_rank
from bookdozer import catalogue
from bookdozer import extract
from bookdozer import jev_client
from bookdozer import occurrence_phones
from bookdozer import profiles
from bookdozer import pronunciation
from bookdozer import reading_plan
from bookdozer import rule_pauses
from bookdozer import speech
from bookdozer import store
from bookdozer import voice_casting
from bookdozer import worker
from bookdozer.settings import CONFIG, RUNTIME
from bookdozer.speech_engines import (
    COLAB_RUNTIME,
    FRONTEND_RUNTIME,
    NATIVE_CONFIG_SHA,
    NATIVE_MODEL_SHA,
    QWEN3_BASE_COLAB_RUNTIME,
    QWEN3_BASE_MODEL_ID,
    QWEN3_COLAB_RUNTIME,
    QWEN3_MODEL_ID,
)

PACKET_SCHEMA = 2
QWEN3_MAX_SEGMENT_CHARS = 360


def _split_qwen3_segments(text, max_chars=QWEN3_MAX_SEGMENT_CHARS):
    """Split text cleanly on sentence/clause boundaries so Qwen3-TTS never hits token caps.

    Returns a list of [segment_text, intra_pause_seconds] pairs (final segment pause is 0.0).
    """
    cleaned = re.sub(r'\s+', ' ', str(text or '')).strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [[cleaned, 0.0]]

    # First split on sentence-ending punctuation (preserving optional closing quotes/parens).
    sentences = [s.strip() for s in re.findall(r'[^.!?]+[.!?]+["\'\u201d\u2019\)\]]*|[^.!?]+$', cleaned) if s.strip()]
    units = []
    for sent in sentences:
        if len(sent) <= max_chars:
            units.append(sent)
            continue
        # Sub-split unusually long sentences on clause breaks (; : — ,).
        clauses = [c.strip() for c in re.split(r'(?<=[;:\u2014,])\s+', sent) if c.strip()]
        buf = ''
        for cl in clauses:
            if len(cl) > max_chars:
                if buf:
                    units.append(buf)
                    buf = ''
                # Last resort: split on whitespace.
                words = cl.split(' ')
                wbuf = ''
                for w in words:
                    if wbuf and len(wbuf) + 1 + len(w) > max_chars:
                        units.append(wbuf)
                        wbuf = w
                    else:
                        wbuf = f'{wbuf} {w}'.strip()
                if wbuf:
                    units.append(wbuf)
            elif buf and len(buf) + 1 + len(cl) > max_chars:
                units.append(buf)
                buf = cl
            else:
                buf = f'{buf} {cl}'.strip()
        if buf:
            units.append(buf)

    # Greedily merge consecutive short units up to max_chars so natural prosody is preserved.
    merged = []
    cur = ''
    for u in units:
        if cur and len(cur) + 1 + len(u) > max_chars:
            merged.append(cur)
            cur = u
        else:
            cur = f'{cur} {u}'.strip()
    if cur:
        merged.append(cur)

    return [[seg, 0.0 if i == len(merged) - 1 else 0.10] for i, seg in enumerate(merged)]


def _prephonemize_chunk(k, text, voice, speed, lang, dictionary_entries, chunk_occurrences=None):
    """Run Bookdozer's exact ONNX/eSpeak frontend (+ optional heteronym phone alignment)."""
    remapped, mapped, skipped = pronunciation.remap(text, dictionary_entries or [], chunk_occurrences or [])
    phone_input, outcomes = (occurrence_phones.align(remapped, mapped, k.tokenizer, lang=lang) if mapped else (None, []))
    target_input = phone_input if phone_input is not None else remapped
    is_phonemes = phone_input is not None
    _, _, batches = k._prepare(target_input, voice, speed, lang, is_phonemes, 0.25, 0.1)
    return {
        'source_text': text,
        'spoken_text': remapped,
        'batches': [[phones, float(pause)] for phones, pause in batches],
        'pronunciation_outcomes': skipped + outcomes,
        'used_context_phones': is_phonemes,
    }


def resolve_book_heteronyms(plan, book_id, options, owner_id, min_confidence=0.82, min_unique=0.88,
                            max_occurrences=400, decide_fn=None):
    """Auto-resolve high-confidence heteronyms across all chapters using Bookdozer's decision client.

    Falls back conservatively to baseline narration on any uncertainty or provider error.
    Returns (approved_occurrences_list, stats_dict).
    """
    decide = decide_fn or jev_client.decide
    parser_opts = annotations.parser_options(options)
    approved = []
    checked = 0
    total_cost = 0.0
    unavailable = False

    for ci in range(len(plan['chapters'])):
        found = occurrence_phones.find(plan, book_id, ci, parser_opts)
        for occ in found:
            if checked >= max_occurrences:
                break
            checked += 1
            try:
                wide = annotations.payload(occ, narrow=False)
                criteria = wide['questions']['decision']['criteria']
                res = decide(wide, owner_id, criteria)
                total_cost += float(res.get('new_cost') or res.get('cost') or 0.0)
                ans = res.get('answer') or {}
                choice = ans.get('choice')
                conf = float(ans.get('confidence') or 0.0)
                uniq = float(res.get('unique_probability') or 0.0)
                if choice and choice != 'unknown' and conf >= min_confidence and uniq >= min_unique:
                    approved.append({
                        'id': occ['id'],
                        'block_key': occ['block_key'],
                        'lexicon_sha256': occurrence_phones.LEXICON_SHA,
                        'word': occ['word'],
                        'start': occ['start'],
                        'end': occ['end'],
                        'choice': choice,
                        'confidence': round(conf, 4),
                        'unique_probability': round(uniq, 4),
                    })
            except jev_client.Unavailable:
                unavailable = True
                break
        if unavailable or checked >= max_occurrences:
            break

    return approved, {
        'checked': checked,
        'resolved': len(approved),
        'cost_usd': round(total_cost, 6),
        'unavailable': unavailable,
    }


def _resolve_tts_engine(options, tokenizer_model=None):
    explicit = (options or {}).get('tts_engine')
    if explicit in {'qwen3', 'kokoro'}:
        return explicit
    voice = str((options or {}).get('voice') or '')
    if tokenizer_model is not None or voice.startswith(('am_', 'af_', 'bm_', 'bf_')):
        return 'kokoro'
    return 'qwen3'


def _load_series_casts():
    try:
        store.init()
        with store.db() as con:
            rows = con.execute('SELECT * FROM series_voice_cast').fetchall()
        return {r['series_key']: dict(r) for r in rows}
    except Exception:
        return {}


def build_packet_data(book, source_path, options, cover_path=None, tokenizer_model=None,
                      preflight_result=None, genre_bucket='general_fiction',
                      auto_pronunciation=False, decide_fn=None):
    """Create the complete packet dictionary for one book (testable without Calibre DB)."""
    source_path = Path(source_path)
    with source_path.open('rb') as stream:
        source_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()

    tts_engine = _resolve_tts_engine(options, tokenizer_model=tokenizer_model)

    if tts_engine == 'qwen3':
        raw_voice = str((options or {}).get('voice') or (options or {}).get('voice_ref_id') or voice_casting.QWEN3_DEFAULT_VOICE)
        vspec = voice_casting.qwen3_voice_spec(raw_voice)
        qwen3_mode = str((options or {}).get('qwen3_mode') or vspec['mode'])
        voice_ref_id = str((options or {}).get('voice_ref_id') or vspec.get('voice_ref_id', '')) if qwen3_mode == 'base_clone' else ''
        speaker = str((options or {}).get('speaker') or vspec['speaker'])
        instruct = str((options or {}).get('instruct') if (options or {}).get('instruct') is not None else vspec['instruct'])
        language = str((options or {}).get('language') or 'English')
        default_model = QWEN3_BASE_MODEL_ID if qwen3_mode == 'base_clone' else QWEN3_MODEL_ID
        model_id = str((options or {}).get('qwen3_model_id') or default_model)
        canonical_voice = voice_ref_id if qwen3_mode == 'base_clone' and voice_ref_id else vspec['id']

        ref_wav_sha256 = str((options or {}).get('ref_wav_sha256') or '')
        ref_text = str((options or {}).get('ref_text') or '')
        if qwen3_mode == 'base_clone' and voice_ref_id and not ref_wav_sha256:
            vdir = RUNTIME / 'data' / 'voices' / voice_ref_id
            if (vdir / 'ref.wav').is_file():
                with (vdir / 'ref.wav').open('rb') as rf:
                    ref_wav_sha256 = hashlib.file_digest(rf, 'sha256').hexdigest()
            if not ref_text and (vdir / 'ref.txt').is_file():
                ref_text = (vdir / 'ref.txt').read_text(encoding='utf-8').strip()

        opts = {
            'tts_engine': 'qwen3',
            'qwen3_mode': qwen3_mode,
            'qwen3_model_id': model_id,
            'voice_ref_id': voice_ref_id,
            'ref_wav_sha256': ref_wav_sha256,
            'ref_text': ref_text,
            'speaker': speaker,
            'voice': canonical_voice,
            'language': language,
            'instruct': instruct,
            'style': 'natural',
            'pace': 1.0,
            'skip_notes': True,
            'skip_frontmatter': True,
            'clean_title': True,
            'pause_mode': 'paragraph',
            'paragraph_pause': 0.42,
            'chapter_pause': 0.90,
            'build_m4b': False,
            **options,
            'tts_engine': 'qwen3',
            'qwen3_mode': qwen3_mode,
            'qwen3_model_id': model_id,
            'voice_ref_id': voice_ref_id,
            'ref_wav_sha256': ref_wav_sha256,
            'ref_text': ref_text,
            'speaker': speaker,
            'voice': canonical_voice,
            'language': language,
            'instruct': instruct,
            'source_sha256': source_sha256,
        }
    else:
        opts = {
            'tts_engine': 'kokoro',
            'voice': speech.DEFAULT_VOICE,
            'style': 'natural',
            'pace': 1.0,
            'skip_notes': True,
            'skip_frontmatter': True,
            'clean_title': True,
            'pause_mode': 'paragraph',
            'paragraph_pause': 0.38,
            'chapter_pause': 0.85,
            'build_m4b': False,
            **options,
            'source_sha256': source_sha256,
        }
        if opts.get('colab_pause_policy', 'rules') == 'rules':
            opts['_pause_policy'] = dict(rule_pauses.POLICY)

    extracted = extract.extract_book(source_path, opts, include_structure=True)
    extracted = {**extracted, 'version': extract.EXTRACTOR_VERSION}

    if tts_engine == 'qwen3':
        is_base = opts['qwen3_mode'] == 'base_clone'
        runtime_id = QWEN3_BASE_COLAB_RUNTIME if is_base else QWEN3_COLAB_RUNTIME
        colab_engine_key = {
            'runtime': runtime_id,
            'mode': opts['qwen3_mode'],
            'model': opts['qwen3_model_id'],
            'voice_ref_id': opts['voice_ref_id'],
            'ref_wav_sha256': opts['ref_wav_sha256'],
            'speaker': opts['speaker'],
            'language': opts['language'],
            'instruct': opts['instruct'],
            'precision': 'bfloat16',
        }
        edition_key = hashlib.sha256(json.dumps({
            'book': book.get('id'),
            'options': {k: v for k, v in opts.items() if not k.startswith('_')},
            'engine': colab_engine_key,
            'source': source_sha256,
            'extractor': extract.EXTRACTOR_VERSION,
        }, sort_keys=True).encode()).hexdigest()

        job_id = hashlib.sha256(f'colab|{edition_key}'.encode()).hexdigest()[:16]
        voice_name = opts['speaker']
        eff_speed = 1.0
        vocab_sha256 = ''
        pinned_artifacts = {
            'qwen3_mode': opts['qwen3_mode'],
            'qwen3_model_id': opts['qwen3_model_id'],
            'voice_ref_id': opts['voice_ref_id'],
            'ref_wav_sha256': opts['ref_wav_sha256'],
        }
        profile = {
            'schema': 1,
            'engine': {
                'id': 'qwen3',
                'runtime': runtime_id,
                'mode': opts['qwen3_mode'],
                'model_id': opts['qwen3_model_id'],
                'sample_rate': 24000,
                'direction': not is_base,
                'cloning': is_base,
                'pace': False,
                'pronunciation': 'respelling',
            },
            'model_sha256': opts['qwen3_model_id'],
            'voice': {
                'id': opts['voice'],
                'name': opts['speaker'],
                'description': 'Qwen3-TTS 1.7B Base Clone' if is_base else 'Qwen3-TTS 1.7B CustomVoice',
                'lang': 'en-us',
            },
            'voice_ref_id': opts['voice_ref_id'],
            'ref_wav_sha256': opts['ref_wav_sha256'],
            'instruct': opts['instruct'],
            'language': opts['language'],
            'style': dict(speech.style_info(opts['style'])),
            'pace': 1.0,
            'effective_speed': 1.0,
            'pause_policy': opts.get('pause_mode', 'paragraph'),
            'skip_notes': opts['skip_notes'],
            'skip_frontmatter': opts['skip_frontmatter'],
            'renderer': colab_engine_key,
        }
    else:
        colab_engine_key = {
            'runtime': COLAB_RUNTIME,
            'model': NATIVE_MODEL_SHA,
            'config': NATIVE_CONFIG_SHA,
            'voices': CONFIG['voices_sha256'],
            'frontend': FRONTEND_RUNTIME,
            'frontend_model': CONFIG['model_sha256'],
            'precision': 'fp32-tf32',
        }
        edition_key = hashlib.sha256(json.dumps({
            'book': book.get('id'),
            'options': {k: v for k, v in opts.items() if not k.startswith('_')},
            'pause_policy': opts.get('_pause_policy'),
            'engine': colab_engine_key,
            'source': source_sha256,
            'extractor': extract.EXTRACTOR_VERSION,
        }, sort_keys=True).encode()).hexdigest()

        job_id = hashlib.sha256(f'colab|{edition_key}'.encode()).hexdigest()[:16]
        vinfo = speech.voice_info(opts['voice'])
        voice_name = vinfo['name']
        eff_speed = speech.effective_speed(opts)
        pinned_artifacts = {
            'kokoro_model_sha256': NATIVE_MODEL_SHA,
            'kokoro_config_sha256': NATIVE_CONFIG_SHA,
            'voices_sha256': CONFIG['voices_sha256'],
            'frontend_model_sha256': CONFIG['model_sha256'],
        }
        profile = {
            'schema': 1,
            'engine': {'id': 'kokoro', 'runtime': COLAB_RUNTIME, 'sample_rate': 24000,
                       'direction': False, 'cloning': False, 'pace': True, 'pronunciation': 'respelling'},
            'model_sha256': NATIVE_MODEL_SHA,
            'voices_sha256': CONFIG['voices_sha256'],
            'voice': dict(vinfo),
            'style': dict(speech.style_info(opts['style'])),
            'pace': opts['pace'],
            'effective_speed': eff_speed,
            'pause_policy': opts.get('pause_mode', 'paragraph'),
            'skip_notes': opts['skip_notes'],
            'skip_frontmatter': opts['skip_frontmatter'],
            'renderer': colab_engine_key,
        }
        if opts.get('_pause_policy'):
            profile['contextual_pauses'] = opts['_pause_policy']

    plan = reading_plan.build(extracted, source_sha256, profile)

    pron_stats = {'checked': 0, 'resolved': 0, 'applied': 0, 'cost_usd': 0.0, 'enabled': bool(auto_pronunciation and tts_engine == 'kokoro')}
    approved_occurrences = list(opts.get('_occurrences') or [])
    if tts_engine == 'kokoro' and auto_pronunciation and not approved_occurrences:
        auto_occ, pstats = resolve_book_heteronyms(plan, book.get('id') or 0, opts, job_id, decide_fn=decide_fn)
        approved_occurrences = auto_occ
        pron_stats.update(pstats)

    k = None
    if tts_engine == 'kokoro':
        k = tokenizer_model or speech.load()
        vocab_sha256 = hashlib.sha256(json.dumps(k.tokenizer.vocab, sort_keys=True).encode()).hexdigest()

    dict_entries = opts.get('pronunciations') or []
    chapters_payload = []
    total_chunks = 0
    total_segments = 0
    for ci, (ch_ext, ch_plan) in enumerate(zip(extracted['chapters'], plan['chapters'])):
        chunk_rows = []
        spans = ch_plan['spans']
        tidx = 0
        total_in_ch = len(ch_ext['chunks'])
        for span in spans:
            for pi, piece in enumerate(span['pieces']):
                last_piece = (pi == len(span['pieces']) - 1)
                if opts.get('pause_mode') == 'paragraph':
                    trailing = (opts.get('chapter_pause', 0.90) if tidx == total_in_ch - 1 else opts.get('paragraph_pause', 0.42)) if last_piece else 0.0
                else:
                    trailing = speech.style_info(opts['style'])['pause']

                if tts_engine == 'qwen3':
                    remapped, _, skipped = pronunciation.remap(piece['text'], dict_entries or [], [])
                    segments = _split_qwen3_segments(remapped, max_chars=QWEN3_MAX_SEGMENT_CHARS)
                    if not segments:
                        segments = [[remapped.strip() or piece['text'].strip(), 0.0]]
                    total_segments += len(segments)
                    chunk_rows.append({
                        'index': tidx,
                        'span_id': span['id'],
                        'piece': pi,
                        'source_text': piece['text'],
                        'spoken_text': remapped,
                        'segments': segments,
                        'trailing_pause': float(trailing),
                        **({'pronunciation_outcomes': skipped} if skipped else {}),
                    })
                else:
                    chunk_occs = (
                        occurrence_phones.chunk_occurrences(plan, span, piece, approved_occurrences)
                        if approved_occurrences else []
                    )
                    pre = _prephonemize_chunk(k, piece['text'], opts['voice'], eff_speed, vinfo['lang'], dict_entries,
                                              chunk_occurrences=chunk_occs)
                    pron_stats['applied'] += sum(1 for o in pre['pronunciation_outcomes'] if o.get('status') == 'applied')
                    total_segments += len(pre['batches'])
                    chunk_rows.append({
                        'index': tidx,
                        'span_id': span['id'],
                        'piece': pi,
                        'source_text': pre['source_text'],
                        'spoken_text': pre['spoken_text'],
                        'batches': pre['batches'],
                        'trailing_pause': float(trailing),
                        **({'pronunciation_outcomes': pre['pronunciation_outcomes']} if pre['pronunciation_outcomes'] else {}),
                    })
                tidx += 1
                total_chunks += 1
        chapters_payload.append({
            'number': ci + 1,
            'title': ch_ext['title'],
            'chunks': chunk_rows,
        })

    from bookdozer.settings import normalize_author
    clean_author = normalize_author(book['author'])
    job_stub = {'id': job_id, 'title': book['title'], 'author': clean_author, 'edition_key': edition_key}
    album_title, relative = worker.output_names(job_stub, opts)

    cover_b64 = None
    if cover_path and Path(cover_path).is_file():
        cover_bytes = Path(cover_path).read_bytes()
        if len(cover_bytes) <= 4 * 1024 * 1024:
            cover_b64 = base64.b64encode(cover_bytes).decode('ascii')

    return {
        'schema': PACKET_SCHEMA,
        'tts_engine': tts_engine,
        'created': time.time(),
        'job_id': job_id,
        'edition_key': edition_key,
        'calibre_id': book.get('id'),
        'title': book['title'],
        'author': clean_author,
        'album_title': album_title,
        'relative_folder': relative.as_posix(),
        'genre_bucket': genre_bucket,
        'source_sha256': source_sha256,
        'extraction_version': extract.EXTRACTOR_VERSION,
        'characters': extracted['characters'],
        'total_chunks': total_chunks,
        'total_segments': total_segments,
        'total_chapters': len(chapters_payload),
        'options': opts,
        'voice': opts['voice'],
        'voice_name': voice_name,
        'qwen3_mode': opts.get('qwen3_mode', ''),
        'voice_ref_id': opts.get('voice_ref_id', ''),
        'ref_wav_sha256': opts.get('ref_wav_sha256', ''),
        'ref_text': opts.get('ref_text', ''),
        'speaker': opts.get('speaker', voice_name),
        'language': opts.get('language', 'English'),
        'instruct': opts.get('instruct', ''),
        'effective_speed': eff_speed,
        'vocab_sha256': vocab_sha256,
        'pinned_artifacts': pinned_artifacts,
        'book_meta': {
            'title': book.get('title'),
            'author': book.get('author'),
            'series': book.get('series'),
            'series_index': book.get('series_index'),
            'tags': book.get('tags') or [],
            'publisher': book.get('publisher'),
            'pubdate': book.get('pubdate'),
            'identifiers': book.get('identifiers') or {},
            'description': book.get('description') or '',
            'rating': book.get('rating'),
            'display_rating': book.get('display_rating'),
            'rating_count': book.get('rating_count') or 0,
            'rating_source': book.get('rating_source'),
        },
        'preflight': preflight_result,
        'pronunciation_stats': pron_stats,
        'reading_plan': plan,
        'chapters': chapters_payload,
        'cover_jpg_b64': cover_b64,
    }


def write_packet(packet, queue_dir):
    """Write packet.json.gz and packet.sha256 atomically into queue_dir/<job_id>/."""
    job_dir = Path(queue_dir) / packet['job_id']
    job_dir.mkdir(parents=True, exist_ok=True)
    target = job_dir / 'packet.json.gz'
    tmp = job_dir / 'packet.tmp.json.gz'
    raw = json.dumps(packet, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    with gzip.open(tmp, 'wb', compresslevel=6) as gz:
        gz.write(raw)
    tmp.replace(target)
    with target.open('rb') as stream:
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    (job_dir / 'packet.sha256').write_text(sha + '\n', encoding='utf-8')
    return target, sha


def prepare_book_packet(book_id, queue_dir, engine='qwen3', voice=None, speaker=None, instruct=None,
                        style=None, pace=None, build_m4b=False, auto_pronunciation=True, force=False):
    """End-to-end local prep for one Calibre book_id (defaults to Qwen3-TTS 1.7B CustomVoice)."""
    book = catalogue.get(book_id, detail=True)
    if not book:
        raise ValueError(f'Book {book_id} not found in Bookdozer catalog.')
    source = catalogue.source_file(book_id)
    pf = catalog_rank.preflight_book(source)
    if not pf['passed'] and not force:
        raise ValueError(f"Preflight rejected book {book_id}: {pf.get('flags')}")

    series_casts = _load_series_casts()
    if engine == 'qwen3':
        cast = voice_casting.cast_qwen3_book(book, series_casts=series_casts)
        vspec = voice_casting.qwen3_voice_spec(voice or speaker or cast['voice_id'])
        opts = {
            'tts_engine': 'qwen3',
            'qwen3_mode': vspec['mode'],
            'voice': vspec['id'],
            'voice_ref_id': vspec['voice_ref_id'],
            'speaker': speaker or vspec['speaker'],
            'instruct': instruct if instruct is not None else (cast['instruct'] if vspec['id'] == cast['voice_id'] else vspec['instruct']),
            'language': 'English',
            'paragraph_pause': cast['paragraph_pause'],
            'chapter_pause': cast['chapter_pause'],
            'clean_title': True,
            'build_m4b': bool(build_m4b),
        }
    else:
        cast = voice_casting.cast_book(book, series_casts=series_casts)
        opts = {
            'tts_engine': 'kokoro',
            'voice': voice or cast['voice_id'],
            'style': style or cast['style'],
            'pace': pace if pace is not None else cast['pace'],
            'clean_title': True,
            'build_m4b': bool(build_m4b),
        }
    opts = profiles.resolve(opts, book)
    cover = catalogue.cover_path(book_id)
    packet = build_packet_data(book, source, opts, cover_path=cover,
                               preflight_result=pf, genre_bucket=cast['genre_bucket'],
                               auto_pronunciation=auto_pronunciation)
    path, sha = write_packet(packet, queue_dir)
    return {
        'job_id': packet['job_id'],
        'book_id': book_id,
        'title': book['title'],
        'author': packet['author'],
        'tts_engine': packet['tts_engine'],
        'voice': packet['voice'],
        'instruct': packet.get('instruct', ''),
        'genre_bucket': cast['genre_bucket'],
        'chapters': packet['total_chapters'],
        'chunks': packet['total_chunks'],
        'segments': packet['total_segments'],
        'estimated_hours': pf.get('estimated_hours'),
        'pronunciation_stats': packet.get('pronunciation_stats'),
        'packet_path': str(path),
        'packet_bytes': path.stat().st_size,
        'packet_sha256': sha,
    }


def stage_book_for_colab(book_id, voice=None, style=None, pace=None, upload=True, force=True,
                         queue_dir=None, remote_queue=None, rclone_runner=None):
    """Prepare one book packet and upload it to Google Drive for Colab Ultra synthesis."""
    import subprocess
    qdir = Path(queue_dir) if queue_dir else (RUNTIME / 'data' / 'colab-staging' / 'queue')
    res = prepare_book_packet(
        int(book_id),
        qdir,
        engine='qwen3',
        voice=voice,
        style=style,
        pace=pace,
        build_m4b=False,
        auto_pronunciation=False,
        force=force,
    )
    job_dir = Path(res['packet_path']).parent
    remote_base = str(remote_queue or CONFIG.get('colab_remote_queue') or f"gdrive:{CONFIG.get('colab_drive_folder', 'BookdozerBatch')}/queue").rstrip('/')
    remote_target = f"{remote_base}/{res['job_id']}"
    uploaded = False
    if upload:
        if rclone_runner:
            rclone_runner(job_dir, remote_target)
        else:
            proc = subprocess.run(
                ['rclone', 'copy', str(job_dir), remote_target],
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            if proc.returncode != 0:
                raise RuntimeError(f'rclone upload to Google Drive failed: {(proc.stderr or proc.stdout).strip()[:240]}')
        uploaded = True

    now = time.time()
    store.init()
    with store.db() as con:
        con.execute(
            '''INSERT OR REPLACE INTO batch_jobs
               (id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket, status,
                priority_score, packet_path, drive_bundle, chapters_done, chapters_total,
                audio_seconds, cu_estimate, qa_summary, error, created, updated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                res['job_id'], int(book_id), res['job_id'], str(book_id), res['title'], res['author'],
                res['voice'], res['genre_bucket'], 'queued', 0.0, res['packet_path'], remote_target,
                0, int(res['chapters']), 0.0, 0.0, '{}', None, now, now,
            ),
        )
    res['uploaded'] = uploaded
    res['remote_path'] = remote_target
    res['notebook_url'] = CONFIG.get('colab_notebook_url', '')
    return res


def select_priority_book_ids(limit, tier=None, skip_owned=True, exclude_book_ids=None):
    """Select top eligible Calibre book_ids from catalog_priority (excluding already published/queued)."""
    store.init()
    exclude = set(exclude_book_ids or ())
    with store.db() as con:
        for row in con.execute("SELECT book_id FROM batch_jobs WHERE status IN ('ready','awaiting_plex')"):
            exclude.add(int(row['book_id']))
        clauses = ["status = 'eligible'"]
        params = []
        if tier is not None:
            clauses.append('tier = ?')
            params.append(int(tier))
        if skip_owned:
            clauses.append('already_owned_audio = 0')
        sql = f"SELECT book_id FROM catalog_priority WHERE {' AND '.join(clauses)} ORDER BY tier ASC, score DESC, book_id ASC"
        rows = con.execute(sql, params).fetchall()
    selected = []
    for r in rows:
        bid = int(r['book_id'])
        if bid not in exclude:
            selected.append(bid)
            if len(selected) >= limit:
                break
    return selected


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('book_ids', nargs='*', type=int, help='Calibre book IDs to prepare')
    parser.add_argument('--from-priority-top', type=int, default=0,
                        help='Select top N eligible books from catalog_priority instead of manual IDs')
    parser.add_argument('--tier', type=int, default=None, help='Restrict --from-priority-top to one tier (e.g. 0 or 1)')
    parser.add_argument('--include-owned', action='store_true', help='Include books flagged already_owned_audio')
    parser.add_argument('--queue-dir', type=Path, default=RUNTIME / 'data' / 'colab-staging' / 'queue')
    parser.add_argument('--engine', choices=['qwen3', 'kokoro'], default='qwen3',
                        help='TTS engine (default: qwen3 — Qwen3-TTS 1.7B CustomVoice)')
    parser.add_argument('--speaker', help='Qwen3 speaker name (default: Ryan via genre cast)')
    parser.add_argument('--instruct', help='Override Qwen3 narration direction prompt')
    parser.add_argument('--voice', help='Legacy Kokoro US male voice ID (or qwen3:Speaker)')
    parser.add_argument('--style', choices=['natural', 'unhurried', 'brisk'])
    parser.add_argument('--pace', type=float)
    parser.add_argument('--no-m4b', action='store_true', help='Skip chaptered M4B alongside MP3s')
    parser.add_argument('--m4b', action='store_true', help='Request chaptered M4B alongside MP3s (default on)')
    parser.add_argument('--no-auto-pronunciation', action='store_true', help='Skip automatic heteronym disambiguation (Kokoro)')
    parser.add_argument('--force', action='store_true', help='Bypass preflight hard failures')
    args = parser.parse_args()

    book_ids = list(args.book_ids)
    if args.from_priority_top > 0:
        book_ids.extend(select_priority_book_ids(
            args.from_priority_top, tier=args.tier, skip_owned=not args.include_owned, exclude_book_ids=book_ids,
        ))
    if not book_ids:
        parser.error('Provide one or more Calibre book_ids or --from-priority-top N.')

    build_m4b = bool(getattr(args, 'm4b', False)) and not bool(args.no_m4b)
    results = []
    for bid in book_ids:
        try:
            res = prepare_book_packet(
                bid, args.queue_dir, engine=args.engine, voice=args.voice, speaker=args.speaker,
                instruct=args.instruct, style=args.style, pace=args.pace, build_m4b=build_m4b,
                auto_pronunciation=not args.no_auto_pronunciation, force=args.force,
            )
            results.append(res)
        except Exception as exc:
            if args.from_priority_top > 0:
                results.append({'book_id': bid, 'error': str(exc)})
            else:
                raise
    print(json.dumps(results, indent=2))
