"""Generate matched US-male Kokoro voice auditions across 3 distinct genres.

Outputs MP3 clips into RUNTIME/data/auditions/ and updates index.json (with backup)
so a listener can compare all 8 US male Kokoro voices in the Voice auditions room.
"""
import sys as _sys
from pathlib import Path as _Path
if __package__ in (None, ''):  # allow running this file directly
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from bookdozer import speech
from bookdozer import voice_casting
from bookdozer import worker
from bookdozer.settings import CONFIG, RUNTIME

GENRE_PASSAGES = [
    (
        'Dark Fantasy',
        'Beyond the iron gate, black ash drifted across the courtyard like dead snow. '
        'Aldric drew his cloak tighter and studied the pale runes etched into the stone. '
        '"If the ward breaks before dawn," he muttered, "nothing in this valley wakes again."',
    ),
    (
        'Seafaring Adventure',
        'A hard squall struck the starboard quarter, driving salt spray high across the deck. '
        '"Hold her steady, two points north!" Captain Mercer shouted over the snapping canvas. '
        'The brigantine shuddered, climbed the green swell, and surged cleanly into open water.',
    ),
    (
        'History & Non-Fiction',
        'In the autumn of 1914, railway timetables dictated strategy across Europe more forcefully than any general expected. '
        'Once mobilization began, each delay rippled through supply lines, garrisons, and diplomatic channels alike. '
        'Within three weeks, a regional crisis had become an industrial war.',
    ),
]


def render_auditions(voices=None, register_index=True, use_native=True):
    voices = list(voices or voice_casting.US_MALE_VOICES)
    out_dir = RUNTIME / 'data' / 'auditions'
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir / '_tmp_us_male'
    tmp_dir.mkdir(exist_ok=True)

    engine = speech.default_engine() if use_native else speech.cpu_descriptor()
    engine_label = 'Kokoro native · CUDA' if engine.get('runtime') == speech.NATIVE_RUNTIME else 'Kokoro ONNX · CPU'
    rendered = []
    try:
        for vid in voices:
            vinfo = speech.voice_info(vid)
            opts = {
                'voice': vid,
                'style': 'natural',
                'pace': 1.0,
                'skip_notes': True,
                'skip_frontmatter': True,
                '_engine': engine,
            }
            wav_parts = []
            total_synth = 0.0
            for idx, (genre_label, passage) in enumerate(GENRE_PASSAGES):
                wpath = tmp_dir / f'{vid}-{idx}.wav'
                _, synth = speech.generate(passage, opts, wpath)
                total_synth += synth
                pcm, rate = sf.read(wpath, dtype='float32')
                wav_parts.append(pcm)
                if idx < len(GENRE_PASSAGES) - 1:
                    wav_parts.append(np.zeros(int(rate * 0.85), dtype=np.float32))
            combined = np.concatenate(wav_parts)
            combined_wav = tmp_dir / f'{vid}-combined.wav'
            sf.write(combined_wav, combined, 24000, subtype='PCM_16')
            aid = f'us-male-{vid.replace("_", "-")}'
            mp3_name = f'{aid}.mp3'
            mp3_path = out_dir / mp3_name
            tmp_mp3 = out_dir / f'{aid}.tmp.mp3'
            worker.ffmpeg(['-i', str(combined_wav), '-c:a', 'libmp3lame', '-b:a', '96k', '-ar', '24000', '-ac', '1', str(tmp_mp3)])
            tmp_mp3.replace(mp3_path)
            with mp3_path.open('rb') as stream:
                sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            # Find which genres currently map to this voice as provisional default
            default_for = [cfg['label'] for cfg in voice_casting.DEFAULT_GENRE_CAST.values() if cfg['voice'] == vid]
            role_note = f" Provisional default for: {', '.join(default_for)}." if default_for else ' Candidate US male narrator.'
            rendered.append({
                'id': aid,
                'file': mp3_name,
                'kind': 'voice_audition',
                'name': f"{vinfo['name']} ({vid}) · 3-genre showcase",
                'speaker': vinfo['name'],
                'engine': engine_label,
                'text': 'Dark Fantasy → Seafaring Adventure → History & Non-Fiction',
                'description': f"{vinfo['description']}.{role_note} Same 3 matched passages (Dark Fantasy, Seafaring Adventure, History).",
                'audio_seconds': round(len(combined) / 24000, 3),
                'synthesis_seconds': round(total_synth, 3),
                'audio_sha256': sha,
                'state': 'rendered',
            })
            print(f"Rendered {aid}: {len(combined)/24000:.1f}s audio in {total_synth:.2f}s ({engine_label})", flush=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if register_index:
        index_path = out_dir / 'index.json'
        if index_path.is_file():
            backup = out_dir / f'index.backup-{int(time.time())}.json'
            shutil.copy2(index_path, backup)
            data = json.loads(index_path.read_text(encoding='utf-8'))
        else:
            data = {'schema': 1, 'items': []}
        new_ids = {item['id'] for item in rendered}
        kept = [item for item in data.get('items', []) if item.get('id') not in new_ids]
        data['items'] = kept + rendered
        tmp_idx = index_path.with_suffix('.tmp.json')
        tmp_idx.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp_idx.replace(index_path)
    return rendered


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cpu', action='store_true', help='Force CPU ONNX instead of native CUDA')
    parser.add_argument('--no-register', action='store_true', help='Do not update auditions/index.json')
    args = parser.parse_args()
    render_auditions(register_index=not args.no_register, use_native=not args.cpu)
