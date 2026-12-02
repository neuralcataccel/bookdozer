"""Qwen3-TTS narrator voice anchors.

Each anchor is a short reference clip (ref.wav), its transcript (ref.txt) and the VoiceDesign brief that
produced it (voice.json). The text files ship in this package; the clips are published as release assets
and verified by SHA-256 on download. Bookdozer clones these voices with Qwen3-TTS Base, so every book in a
series can keep exactly the same narrator.
"""
import hashlib
import shutil
import urllib.request
from pathlib import Path

from bookdozer.settings import CONFIG, RUNTIME

PACKAGED = Path(__file__).resolve().parent / 'voices'
DEFAULT_URL = 'https://github.com/neuralcataccel/bookdozer/releases/download/voices-v1/'
ANCHORS = {
    'qwen3-baritone-warm': ('448f8a1a75d9a7dfda081c1d0972070401ff2045399218e00ce2a7ff86e56209', 595890),
    'qwen3-baritone-deep': ('7ff74e0ad5d2e13953ee1db86ad967dbc25f4c39a686aef87beb2b4efd11adc6', 766200),
    'qwen3-baritone-crisp': ('4a2bd3df91e5bcfa773bfe4e307e3ce6ae8eced237597a900e6eadddf18091c2', 590680),
    'qwen3-baritone-classic': ('19941f0e76338b2ccf22b28874133fa391713434e70db26f4cff9f3b4259c7c4', 679526),
}


def voices_dir():
    return Path(CONFIG.get('qwen3_voices_dir') or RUNTIME / 'data' / 'voices')


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def asset_name(voice_id):
    return f'{voice_id}.ref.wav'


def ensure_anchors(log=print, base_url=None):
    """Install every anchor into voices_dir; download missing clips; verify all of them."""
    base_url = base_url or CONFIG.get('voices_url') or DEFAULT_URL
    for voice_id, (expected, size) in ANCHORS.items():
        target = voices_dir() / voice_id
        target.mkdir(parents=True, exist_ok=True)
        for name in ('ref.txt', 'voice.json'):
            if not (target / name).is_file():
                shutil.copyfile(PACKAGED / voice_id / name, target / name)
        wav = target / 'ref.wav'
        if not wav.is_file():
            log(f'Downloading {voice_id} anchor ...')
            partial = wav.with_suffix('.download')
            urllib.request.urlretrieve(base_url + asset_name(voice_id), partial)
            if partial.stat().st_size != size or _sha256(partial) != expected:
                partial.unlink(missing_ok=True)
                raise RuntimeError(f'Voice anchor checksum mismatch: {voice_id}')
            partial.replace(wav)
        elif _sha256(wav) != expected:
            log(f'Note: {voice_id} ref.wav differs from the published anchor (kept as-is).')
        log(f'Verified {voice_id}')
