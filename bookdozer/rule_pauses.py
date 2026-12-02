"""Deterministic $0 rule-based contextual pause policy for bulk/Colab rendering.

Uses Bookdozer's exact quiet-gap mapping and zero-sample insertion primitives
without any hosted API calls or network latency.
"""
import re

import numpy as np
import soundfile as sf

from bookdozer.pause_rules import map_boundaries, insert_pauses, write
from bookdozer.reading_plan import digest

RULE_TARGETS_MS = {
    'clause': 160,
    'sentence': 220,
    'turn': 300,
    'paragraph': 480,
    'scene': 950,
}

POLICY = {
    'schema': 1,
    'name': 'rule-enhanced-v1',
    'targets_ms': RULE_TARGETS_MS,
}

_SCENE_BREAK_RE = re.compile(r'^(?:\*+\s*){2,}$|^(?:-+\s*){3,}$|^#{2,}$|^~\s*~\s*~$|^\.\s*\.\s*\.$')
_QUOTE_OPEN = {'"', '\u201c', "'", '\u2018'}
_QUOTE_CLOSE = {'"', '\u201d', "'", '\u2019'}
_ABBREV_RE = re.compile(r'\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|[A-Z])\.$')
_ATTR_RE = re.compile(r'\s+(?:(?:[A-Z][\w-]*|he|she|they|i|we)\s+){1,3}(?:said|asked|replied|whispered|shouted|muttered|answered|added|cried|called|groaned|laughed)\b', re.IGNORECASE)


def classify_boundaries(span_text, next_span_text='', chapter_last=False):
    """Deterministically assign total quiet-gap targets (ms) for punctuation boundaries."""
    text = span_text or ''
    rows = []
    next_is_scene = bool(_SCENE_BREAK_RE.match((next_span_text or '').strip()))
    for mark in re.finditer(r'[,;:.!?]["\u201d\u2019\)]*(?=\s|$)', text):
        at = mark.start()
        end = mark.end()
        punct = text[at]
        tail = text[end:]
        at_paragraph_end = not tail.strip()
        if chapter_last and at_paragraph_end:
            continue
        if punct == '.' and ((at and text[at - 1] == '.') or (at + 1 < len(text) and text[at + 1] == '.')):
            continue
        if punct == '.' and not at_paragraph_end and _ABBREV_RE.search(text[:at + 1]):
            continue

        role = 'keep'
        target_ms = 0
        if at_paragraph_end:
            role = 'scene' if next_is_scene else 'paragraph'
            target_ms = RULE_TARGETS_MS[role]
        elif punct in '.!?':
            if _ATTR_RE.match(tail):
                role = 'keep'
            else:
                after_ws = tail.lstrip()
                closed_quote = any(c in _QUOTE_CLOSE for c in text[at:end])
                opens_quote = bool(after_ws and after_ws[0] in _QUOTE_OPEN)
                if closed_quote and opens_quote:
                    role = 'turn'
                    target_ms = RULE_TARGETS_MS['turn']
                elif punct in '?!' and closed_quote:
                    role = 'turn'
                    target_ms = RULE_TARGETS_MS['turn']
                else:
                    role = 'sentence'
                    target_ms = RULE_TARGETS_MS['sentence']
        elif punct in ';:':
            role = 'clause'
            target_ms = RULE_TARGETS_MS['clause']
        elif punct == ',':
            # Only add a subtle turn beat when a comma directly separates quoted speech from a new quote.
            after_ws = tail.lstrip()
            if any(c in _QUOTE_CLOSE for c in text[at:end]) and after_ws and after_ws[0] in _QUOTE_OPEN:
                role = 'turn'
                target_ms = RULE_TARGETS_MS['turn']

        if target_ms > 0:
            rows.append({
                'id': f'b{at}',
                'offset': end,
                'punctuation_offset': at,
                'role': role,
                'target_ms': target_ms,
            })
    return rows


def apply_to_chapter_arrays(spans, piece_arrays, piece_timings, piece_meta, rate=24000):
    """Apply rule-enhanced pauses directly to in-memory float32 PCM arrays (ideal for Colab).

    Returns (adjusted_arrays, inserted_samples_total, edits_count).
    """
    audio = np.concatenate(piece_arrays)
    edits = []
    for si, span in enumerate(spans):
        if span.get('kind', '').startswith('h') or span.get('kind') == 'legacy_chunk':
            continue
        next_text = spans[si + 1]['text'] if si + 1 < len(spans) else ''
        rows = classify_boundaries(span['text'], next_span_text=next_text, chapter_last=(si == len(spans) - 1))
        if not rows:
            continue
        gaps = {}
        for pi, meta in enumerate(piece_meta):
            if meta['span']['id'] != span['id']:
                continue
            local = [
                {**r, 'punctuation_offset': r['punctuation_offset'] - meta['piece']['start']}
                for r in rows if meta['piece']['start'] <= r['punctuation_offset'] < meta['piece']['end']
            ]
            if not local:
                continue
            try:
                start = meta['start']
                end = start + meta['samples']
                mapped = map_boundaries(audio[start:min(len(audio), end + rate)], rate, piece_timings[pi], meta['piece']['text'], local)
                for gap in mapped:
                    if gap['status'] == 'mapped':
                        gap['sample'] += start
                    gaps[gap['id']] = gap
            except (ValueError, StopIteration):
                continue
        for r in rows:
            gap = gaps.get(r['id'])
            if not gap or gap['status'] != 'mapped':
                continue
            extra = max(0, r['target_ms'] - gap['existing_ms'])
            if extra > 0:
                edits.append({
                    'id': r['id'], 'sample': gap['sample'], 'extra_ms': extra,
                    'role': r['role'], 'existing_ms': gap['existing_ms'], 'target_total_ms': r['target_ms'],
                })

    unique = {}
    for edit in edits:
        at = edit['sample']
        if at not in unique or edit['extra_ms'] > unique[at]['extra_ms']:
            unique[at] = edit

    adjusted_arrays = []
    inserted_total = 0
    for meta in piece_meta:
        data = audio[meta['start']:meta['start'] + meta['samples']]
        local = [
            {**e, 'sample': e['sample'] - meta['start']}
            for e in unique.values() if meta['start'] <= e['sample'] < meta['start'] + meta['samples']
        ]
        if local:
            adj, receipt = insert_pauses(data, local, rate)
            inserted_total += sum(x['inserted_samples'] for x in receipt)
            adjusted_arrays.append(adj)
        else:
            adjusted_arrays.append(data)
    return adjusted_arrays, inserted_total, len(unique)


def apply_chapter(plan, ci, wavs, index, options):
    """Disk-backed chapter runner compatible with worker.py."""
    root = wavs[0].parent
    retained = root.parent.parent / 'pause-plans'
    retained.mkdir(exist_ok=True)
    spans = plan['chapters'][ci]['spans']
    pieces = [(s, p) for s in spans for p in s['pieces']]
    if len(pieces) != len(wavs):
        raise ValueError('Pause source/chunk coverage mismatch.')
    pcm, timings, piece_meta = [], [], []
    pos = 0
    for path, (span, piece) in zip(wavs, pieces):
        data, rate = sf.read(path, dtype='float32')
        if rate != 24000 or data.ndim != 1:
            raise ValueError('Pause editing requires mono 24 kHz PCM.')
        import json
        row = json.loads(path.with_suffix('.timings.json').read_text(encoding='utf-8'))
        pcm.append(data)
        timings.append(row['timings'])
        piece_meta.append({'path': path, 'span': span, 'piece': piece, 'start': pos, 'samples': len(data)})
        pos += len(data)
    adjusted_arrays, inserted_samples, edit_count = apply_to_chapter_arrays(spans, pcm, timings, piece_meta)
    outputs = []
    offset = 0.0
    for meta, adj, chunk in zip(piece_meta, adjusted_arrays, index['chunks']):
        target = meta['path'].with_suffix('.paused.wav')
        temp = target.with_suffix('.tmp.wav')
        sf.write(temp, adj, 24000, subtype='PCM_16')
        temp.replace(target)
        outputs.append(target)
        chunk.update(start_seconds=offset, duration=len(adj) / 24000)
        offset += len(adj) / 24000
    result = {
        'schema': 1, 'policy': POLICY, 'source_plan_sha256': plan['sha256'],
        'inserted_samples': inserted_samples, 'edits_applied': edit_count,
        'audio_seconds': offset, 'plan_sha256': digest([POLICY, plan['sha256'], ci, inserted_samples, edit_count]),
    }
    write(retained / f'chapter-{ci + 1:04}.json', result)
    index['contextual_pauses'] = result
    return outputs, result
