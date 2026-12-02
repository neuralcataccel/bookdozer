"""Render free-tier ElevenLabs Peter Rabbit auditions for head-to-head comparison.

Reads the API key strictly from a secret file (never printed, logged, or committed),
checks remaining free credits via /v1/user/subscription before synthesizing, and
registers rendered MP3s into Bookdozer's Voice Auditions room (kind='showdown').
"""
import sys as _sys
from pathlib import Path as _Path
if __package__ in (None, ''):  # allow running this file directly
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import time
import urllib.error
import urllib.request

import mutagen

from bookdozer import catalogue
from bookdozer import extract
from bookdozer.settings import RUNTIME

BASE_URL = 'https://api.elevenlabs.io/v1'

# Preferred built-in American/classic male audiobook narrator names on ElevenLabs.
PREFERRED_MALE_NAMES = ['Brian', 'Bill', 'Adam', 'Chris', 'George', 'Daniel', 'Liam', 'Roger', 'Will', 'Eric', 'Callum', 'Charlie']


def _api_request(api_key, path, payload=None, accept='application/json', timeout=120):
    headers = {'xi-api-key': api_key, 'Accept': accept}
    data = None
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode('utf-8')) if accept == 'application/json' else raw


def peter_rabbit_text():
    """Return exact Bookdozer-extracted text of Calibre 4329 (The Tale of Peter Rabbit)."""
    source = catalogue.source_file(4329)
    extracted = extract.extract_book(source, {'skip_notes': True, 'skip_frontmatter': True}, include_structure=True)
    ch = extracted['chapters'][0]
    paragraphs = [b['text'] for b in ch.get('blocks', []) if b.get('text')]
    if not paragraphs:
        paragraphs = list(ch['chunks'])
    full_text = '\n\n'.join(paragraphs)
    # Also build a rich ~1,900-char excerpt covering the opening + Mr. McGregor's garden chase
    # so 1 full Multilingual v2 + 1 full Flash v2.5 + 1 Multilingual v2 excerpt fit inside 10,000 free credits.
    excerpt_parts = []
    total = 0
    for p in paragraphs:
        if excerpt_parts and total + len(p) + 2 > 1950:
            break
        excerpt_parts.append(p)
        total += len(p) + 2
    excerpt_text = '\n\n'.join(excerpt_parts)
    return full_text, excerpt_text, paragraphs


def _split_chunks(text, max_chars=4500):
    if len(text) <= max_chars:
        return [text]
    chunks, cur, cur_len = [], [], 0
    for para in text.split('\n\n'):
        if cur and cur_len + len(para) + 2 > max_chars:
            chunks.append('\n\n'.join(cur))
            cur, cur_len = [para], len(para)
        else:
            cur.append(para)
            cur_len += len(para) + (2 if cur_len else 0)
    if cur:
        chunks.append('\n\n'.join(cur))
    return chunks


def _synth_elevenlabs_mp3(api_key, voice_id, model_id, text, out_path):
    chunks = _split_chunks(text, max_chars=4500)
    voice_settings = {'stability': 0.55, 'similarity_boost': 0.78, 'style': 0.15, 'use_speaker_boost': True}
    parts = []
    for idx, chunk in enumerate(chunks):
        payload = {'text': chunk, 'model_id': model_id, 'voice_settings': voice_settings}
        if idx > 0:
            payload['previous_text'] = chunks[idx - 1][-500:]
        if idx + 1 < len(chunks):
            payload['next_text'] = chunks[idx + 1][:500]
        parts.append(_api_request(
            api_key,
            f'/text-to-speech/{voice_id}?output_format=mp3_44100_128',
            payload=payload,
            accept='audio/mpeg',
            timeout=180,
        ))
    audio_bytes = b''.join(parts)
    tmp = out_path.with_suffix('.tmp.mp3')
    tmp.write_bytes(audio_bytes)
    tmp.replace(out_path)
    return audio_bytes


def pick_male_voices(api_key, count=3):
    voices = _api_request(api_key, '/voices').get('voices') or []
    by_name = {}
    fallback_males = []
    for v in voices:
        labels = {k.lower(): str(val).lower() for k, val in (v.get('labels') or {}).items()}
        gender = labels.get('gender', '')
        first_name = str(v.get('name', '')).split(' - ')[0].strip()
        if gender == 'male' or first_name in PREFERRED_MALE_NAMES:
            by_name.setdefault(first_name, v)
            if gender == 'male':
                fallback_males.append(v)

    chosen = []
    seen = set()
    for name in PREFERRED_MALE_NAMES:
        v = by_name.get(name)
        if v and v['voice_id'] not in seen:
            chosen.append(v)
            seen.add(v['voice_id'])
            if len(chosen) >= count:
                return chosen
    for v in fallback_males:
        if v['voice_id'] not in seen:
            chosen.append(v)
            seen.add(v['voice_id'])
            if len(chosen) >= count:
                return chosen
    if not chosen and voices:
        chosen = voices[:count]
    return chosen


def register_showdown_items(new_items):
    aud_dir = RUNTIME / 'data' / 'auditions'
    aud_dir.mkdir(parents=True, exist_ok=True)
    index_path = aud_dir / 'index.json'
    if index_path.is_file():
        backup = aud_dir / f'index.backup-{int(time.time())}.json'
        shutil.copy2(index_path, backup)
        data = json.loads(index_path.read_text(encoding='utf-8'))
    else:
        data = {'schema': 1, 'items': []}
    new_ids = {item['id'] for item in new_items}
    kept = [item for item in data.get('items', []) if item.get('id') not in new_ids]
    data['items'] = kept + new_items
    tmp = index_path.with_suffix('.tmp.json')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(index_path)


def ensure_kokoro_baseline():
    """Register the Colab T4 am_michael Peter Rabbit canary in the Showdown section for direct A/B."""
    aud_dir = RUNTIME / 'data' / 'auditions'
    aud_dir.mkdir(parents=True, exist_ok=True)
    src = RUNTIME / 'data' / 'colab-staging' / 'incoming' / '8862ca0876cb353c' / '001 - Chapter 1.mp3'
    if not src.is_file():
        return None
    dst = aud_dir / 'showdown-kokoro-michael.mp3'
    shutil.copy2(src, dst)
    with dst.open('rb') as f:
        sha = hashlib.file_digest(f, 'sha256').hexdigest()
    info = mutagen.File(dst)
    secs = round(float(info.info.length), 2) if info else 332.4
    return {
        'id': 'showdown-kokoro-michael',
        'file': dst.name,
        'kind': 'showdown',
        'name': 'Kokoro-82M (Michael · Colab CUDA) — Full Peter Rabbit',
        'speaker': 'Michael (am_michael)',
        'engine': 'Kokoro-82M · $0 API (~0.25 CU/novel)',
        'text': 'The Tale of Peter Rabbit (full story, 5,082 chars)',
        'description': 'Your Colab GPU canary baseline ($0 API fees) for direct A/B comparison against ElevenLabs and expressive open-weights models.',
        'audio_seconds': secs,
        'audio_sha256': sha,
        'state': 'rendered',
    }


def run_elevenlabs_audition(api_key):
    sub = _api_request(api_key, '/user/subscription')
    used = int(sub.get('character_count') or 0)
    limit = int(sub.get('character_limit') or 10000)
    remaining = max(0, limit - used)
    print(f'ElevenLabs subscription tier={sub.get("tier")} | remaining credits={remaining:,} / {limit:,}', flush=True)

    full_text, excerpt_text, _ = peter_rabbit_text()
    voices = pick_male_voices(api_key, count=3)
    if not voices:
        raise RuntimeError('No ElevenLabs voices available on this account.')

    # Plan fits safely inside 10,000 free credits:
    #   1. Voice #1: FULL Peter Rabbit on eleven_multilingual_v2 (~5,082 credits)
    #   2. Voice #2: FULL Peter Rabbit on eleven_flash_v2_5 (~2,541 credits @ 0.5 cr/char)
    #   3. Voice #3: ~2,100-char excerpt on eleven_multilingual_v2 (~2,100 credits)
    # If remaining credits are tighter, gracefully downgrade length so we NEVER hit quota error.
    plan = []
    budget = remaining - 150  # small safety margin
    specs = [
        (voices[0], 'eleven_multilingual_v2', 1.0, full_text, 'Full Peter Rabbit', 'Multilingual v2 (~$48/novel API)'),
        (voices[min(1, len(voices) - 1)], 'eleven_flash_v2_5', 0.5, full_text, 'Full Peter Rabbit', 'Flash v2.5 (~$24/novel API)'),
        (voices[min(2, len(voices) - 1)], 'eleven_multilingual_v2', 1.0, excerpt_text, 'Peter Rabbit excerpt (~2.2 min)', 'Multilingual v2 (~$48/novel API)'),
    ]
    for v, model_id, mult, text, label, cost_note in specs:
        est = int(len(text) * mult)
        if est <= budget:
            plan.append((v, model_id, text, label, cost_note, est))
            budget -= est
        elif int(len(excerpt_text) * mult) <= budget:
            est2 = int(len(excerpt_text) * mult)
            plan.append((v, model_id, excerpt_text, 'Peter Rabbit excerpt (~2.2 min)', cost_note, est2))
            budget -= est2

    if not plan:
        raise RuntimeError(f'Not enough remaining ElevenLabs credits ({remaining}) for audition.')

    aud_dir = RUNTIME / 'data' / 'auditions'
    aud_dir.mkdir(parents=True, exist_ok=True)
    rendered = []
    baseline = ensure_kokoro_baseline()
    if baseline:
        rendered.append(baseline)

    for idx, (v, model_id, text, label, cost_note, est_credits) in enumerate(plan, 1):
        vname = str(v['name']).split(' - ')[0].strip()
        aid = f"showdown-el-{idx}-{vname.lower().replace(' ', '-')}-{model_id.replace('_', '-')}"[:78]
        mp3_path = aud_dir / f'{aid}.mp3'
        print(f'Synthesizing {aid} ({vname} on {model_id}, {len(text)} chars, ~{est_credits} credits)...', flush=True)
        t0 = time.perf_counter()
        audio_bytes = _synth_elevenlabs_mp3(api_key, v['voice_id'], model_id, text, mp3_path)
        synth_s = round(time.perf_counter() - t0, 2)
        sha = hashlib.sha256(audio_bytes).hexdigest()
        info = mutagen.File(mp3_path)
        secs = round(float(info.info.length), 2) if info else 0.0
        labels = v.get('labels') or {}
        accent = labels.get('accent', '')
        desc_meta = labels.get('description', '')
        rendered.append({
            'id': aid,
            'file': mp3_path.name,
            'kind': 'showdown',
            'name': f'ElevenLabs · {vname} ({model_id.replace("eleven_", "")}) — {label}',
            'speaker': vname,
            'engine': f'ElevenLabs · {cost_note}',
            'text': f'The Tale of Peter Rabbit ({len(text):,} chars)',
            'description': f'ElevenLabs {vname} ({accent} {desc_meta}). {label}, {secs:.1f}s audio rendered in {synth_s:.1f}s (~{est_credits:,} free credits).',
            'audio_seconds': secs,
            'synthesis_seconds': synth_s,
            'audio_sha256': sha,
            'state': 'rendered',
        })
        print(f'  OK -> {mp3_path.name} ({secs:.1f}s audio in {synth_s:.1f}s)', flush=True)

    register_showdown_items(rendered)
    sub_after = _api_request(api_key, '/user/subscription')
    rem_after = max(0, int(sub_after.get('character_limit') or 0) - int(sub_after.get('character_count') or 0))
    print(f'Done! Registered {len(rendered)} showdown clips. Remaining ElevenLabs credits: {rem_after:,}', flush=True)
    return rendered


COLAB_SHOWDOWN_SPECS = {
    'showdown-qwen3-1.7b-ryan.mp3': {
        'id': 'showdown-qwen3-1-7b-ryan',
        'name': 'Qwen3-TTS 1.7B CustomVoice (Ryan · Directed) — Full Peter Rabbit',
        'speaker': 'Ryan (Qwen3-TTS)',
        'engine': 'Qwen3-TTS 1.7B · $0 API (Colab GPU)',
        'description': 'Open-weights Apache 2.0 directed audiobook narrator (warm American male prompt) rendered on Colab GPU ($0 API fees).',
    },
    'showdown-chatterbox.mp3': {
        'id': 'showdown-chatterbox',
        'name': 'Chatterbox TTS (Resemble AI · MIT) — Full Peter Rabbit',
        'speaker': 'Chatterbox default / ref',
        'engine': 'Chatterbox TTS · $0 API (Colab GPU)',
        'description': 'Open-weights MIT expressive TTS (Resemble AI) rendered on Colab GPU ($0 API fees).',
    },
    'showdown-vibevoice-1.5b-frank.mp3': {
        'id': 'showdown-vibevoice-1-5b-frank',
        'name': 'Microsoft VibeVoice 1.5B (Frank) — Full Peter Rabbit',
        'speaker': 'Frank (VibeVoice)',
        'engine': 'VibeVoice 1.5B · $0 API (Colab GPU)',
        'description': 'Open-weights continuous long-form audiobook model rendered on Colab GPU ($0 API fees).',
    },
    'qwen3-ryan-baritone.mp3': {
        'id': 'qwen3-ryan-baritone',
        'name': 'Qwen3-TTS 1.7B · Ryan (Baritone-Steered) — 3-Genre Showcase',
        'speaker': 'Ryan (CustomVoice · Baritone)',
        'engine': 'Qwen3-TTS 1.7B CustomVoice · $0 API',
        'description': 'Built-in Ryan steered via deep 45yo American baritone instruct across Dark Fantasy, Seafaring Adventure, and History.',
    },
    'qwen3-aiden-baritone.mp3': {
        'id': 'qwen3-aiden-baritone',
        'name': 'Qwen3-TTS 1.7B · Aiden (Baritone-Steered) — 3-Genre Showcase',
        'speaker': 'Aiden (CustomVoice · Baritone)',
        'engine': 'Qwen3-TTS 1.7B CustomVoice · $0 API',
        'description': 'Built-in Aiden steered via deep 40s American baritone instruct across Dark Fantasy, Seafaring Adventure, and History.',
    },
    'qwen3-baritone-warm.mp3': {
        'id': 'qwen3-baritone-warm',
        'name': 'Qwen3-TTS 1.7B · Warm Studio Baritone (46yo · Custom Design) — 3-Genre Showcase',
        'speaker': 'Warm Studio Baritone (VoiceDesign -> Base)',
        'engine': 'Qwen3-TTS 1.7B Base Clone · $0 API',
        'description': 'Bespoke 46yo grounded Audible-style warm baritone designed via VoiceDesign & locked via Base voice-clone prompt.',
    },
    'qwen3-baritone-deep.mp3': {
        'id': 'qwen3-baritone-deep',
        'name': 'Qwen3-TTS 1.7B · Deep Bass-Baritone (52yo · Dark Fantasy / Thriller) — 3-Genre Showcase',
        'speaker': 'Deep Bass-Baritone (VoiceDesign -> Base)',
        'engine': 'Qwen3-TTS 1.7B Base Clone · $0 API',
        'description': 'Bespoke 52yo deep resonant bass-baritone with subtle weathered gravitas designed via VoiceDesign & locked via Base clone.',
    },
    'qwen3-baritone-crisp.mp3': {
        'id': 'qwen3-baritone-crisp',
        'name': 'Qwen3-TTS 1.7B · Crisp Broadcast Baritone (44yo · Sci-Fi / Non-Fiction) — 3-Genre Showcase',
        'speaker': 'Crisp Broadcast Baritone (VoiceDesign -> Base)',
        'engine': 'Qwen3-TTS 1.7B Base Clone · $0 API',
        'description': 'Bespoke 44yo steady low-mid broadcast baritone with crisp documentary clarity designed via VoiceDesign & locked via Base clone.',
    },
    'qwen3-baritone-classic.mp3': {
        'id': 'qwen3-baritone-classic',
        'name': 'Qwen3-TTS 1.7B · Distinguished Classic Baritone (58yo · Literary / History) — 3-Genre Showcase',
        'speaker': 'Distinguished Classic Baritone (VoiceDesign -> Base)',
        'engine': 'Qwen3-TTS 1.7B Base Clone · $0 API',
        'description': 'Bespoke 58yo deep mellow literary baritone with unhurried gravitas designed via VoiceDesign & locked via Base clone.',
    },
}


def ingest_colab_auditions(source_dir):
    aud_dir = RUNTIME / 'data' / 'auditions'
    aud_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for fname, meta in COLAB_SHOWDOWN_SPECS.items():
        src = Path(source_dir) / fname
        if not src.is_file():
            continue
        dst = aud_dir / fname
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        with dst.open('rb') as f:
            sha = hashlib.file_digest(f, 'sha256').hexdigest()
        info = mutagen.File(dst)
        secs = round(float(info.info.length), 2) if info else 0.0
        items.append({
            **meta,
            'file': dst.name,
            'kind': 'showdown',
            'text': 'The Tale of Peter Rabbit (full story, 5,156 chars)',
            'audio_seconds': secs,
            'audio_sha256': sha,
            'state': 'rendered',
        })
    if items:
        register_showdown_items(items)
        print(f'Registered {len(items)} Colab showdown clips into Voice Auditions.')
    else:
        print(f'No Colab showdown MP3s found in {source_dir}.')
    return items


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key-file', type=Path, help='Path to file containing ElevenLabs API key')
    parser.add_argument('--export-text', type=Path, help='Export Peter Rabbit text JSON for Colab expressive showdown')
    parser.add_argument('--register-kokoro-only', action='store_true')
    parser.add_argument('--ingest-colab-dir', type=Path, help='Register Colab expressive MP3s from this directory')
    args = parser.parse_args()

    if args.export_text:
        full_text, excerpt_text, paragraphs = peter_rabbit_text()
        args.export_text.parent.mkdir(parents=True, exist_ok=True)
        args.export_text.write_text(json.dumps({
            'book_id': 4329,
            'title': 'The Tale of Peter Rabbit',
            'author': 'Beatrix Potter',
            'characters': len(full_text),
            'full_text': full_text,
            'excerpt_text': excerpt_text,
            'paragraphs': paragraphs,
        }, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'Exported Peter Rabbit ({len(full_text)} chars, {len(paragraphs)} paragraphs) -> {args.export_text}')
    elif args.register_kokoro_only:
        item = ensure_kokoro_baseline()
        if item:
            register_showdown_items([item])
            print('Registered Kokoro Michael baseline in showdown.')
    elif args.ingest_colab_dir:
        ingest_colab_auditions(args.ingest_colab_dir)
    elif args.key_file:
        key = args.key_file.read_text(encoding='utf-8').strip()
        run_elevenlabs_audition(key)
    else:
        parser.error('Provide --key-file, --export-text, --register-kokoro-only, or --ingest-colab-dir.')
