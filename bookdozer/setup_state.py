"""First-run setup that runs in the background while the web UI is already reachable.

- Downloads/verifies the Kokoro speech model (when auto_download_models) with byte progress.
- Installs Qwen3 voice anchors (when auto_download_voices).
- Fills the starter shelf with public-domain classics when no library is configured yet, then indexes it
  and fetches their community ratings from Open Library.

`snapshot()` feeds /api/status so the UI can show progress instead of a silent wait.
"""
import hashlib
import logging
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

from bookdozer.settings import CONFIG, STARTER_SHELF

# SHA-256 of the published starter-shelf archive (public-domain Standard Ebooks editions, CC0).
STARTER_SHELF_SHA256 = 'f1f6ef19957ef3a6387a20569a63cce2b269377736af1f734251f93ed60ee665'
_LOCK = threading.Lock()
_STATE = {'tasks': {}, 'started': None}


def _set(task, **values):
    with _LOCK:
        _STATE['tasks'].setdefault(task, {'state': 'pending', 'done': 0, 'total': 0, 'message': ''}).update(values)


def snapshot():
    with _LOCK:
        tasks = {k: dict(v) for k, v in _STATE['tasks'].items()}
    busy = any(t['state'] in {'pending', 'running'} for t in tasks.values())
    return {'busy': busy, 'tasks': tasks, 'starter_shelf': bool(CONFIG.get('starter_shelf_active')),
            'configured_library_root': CONFIG.get('configured_library_root')}


def _progress(task):
    def hook(blocks, block_size, total):
        _set(task, done=min(blocks * block_size, total) if total > 0 else blocks * block_size, total=max(total, 0))
    return hook


def _download(url, destination, task, expected_sha256=None):
    partial = destination.with_suffix(destination.suffix + '.download')
    urllib.request.urlretrieve(url, partial, reporthook=_progress(task))
    if expected_sha256:
        digest = hashlib.sha256(partial.read_bytes()).hexdigest()
        if digest != expected_sha256:
            partial.unlink(missing_ok=True)
            raise RuntimeError(f'Checksum mismatch for {url}')
    partial.replace(destination)


def _models():
    from bookdozer import models
    from bookdozer.settings import MODELS
    if models.kokoro_ready():
        _set('models', state='done', message='Speech model ready')
        return
    _set('models', state='running', message='Downloading the Kokoro speech model')
    MODELS.mkdir(parents=True, exist_ok=True)
    for name, expected in models.kokoro_files().items():
        destination = MODELS / name
        if not destination.exists():
            _set('models', message=f'Downloading {name}', done=0, total=0)
            _download(models.KOKORO_BASE + name, destination, 'models', expected)
    models.ensure_kokoro(log=lambda m: None)
    _set('models', state='done', message='Speech model ready')


def _voices():
    from bookdozer import voices
    _set('voices', state='running', message='Installing narrator voices')
    voices.ensure_anchors(log=lambda m: _set('voices', message=m))
    _set('voices', state='done', message='Narrator voices ready')


def _starter_shelf():
    from bookdozer import catalogue
    STARTER_SHELF.mkdir(parents=True, exist_ok=True)
    if not any(STARTER_SHELF.rglob('*.epub')):
        _set('starter_shelf', state='running', message='Fetching the starter shelf of public-domain classics')
        archive = STARTER_SHELF / 'starter-shelf.tar.gz'
        _download(CONFIG['starter_shelf_url'], archive, 'starter_shelf', STARTER_SHELF_SHA256 or None)
        with tarfile.open(archive) as tar:
            members = [m for m in tar.getmembers() if m.isfile() and Path(m.name).suffix.lower() in {'.epub', '.txt', '.md'}]
            tar.extractall(STARTER_SHELF, members=members, filter='data')
        archive.unlink(missing_ok=True)
    _set('starter_shelf', state='running', message='Indexing the starter shelf', done=0, total=0)
    catalogue.sync(force=True)
    try:
        from bookdozer import ratings_enrich
        ratings_enrich.enrich_priority_books(limit=50, delay_seconds=0.3)
    except Exception:
        logging.warning('Starter shelf ratings could not be fetched', exc_info=True)
    _set('starter_shelf', state='done', message='Starter shelf ready')


def _run():
    steps = []
    if CONFIG.get('auto_download_models'):
        steps.append(('models', _models))
    if CONFIG.get('auto_download_voices'):
        steps.append(('voices', _voices))
    if CONFIG.get('starter_shelf_active'):
        steps.append(('starter_shelf', _starter_shelf))
    labels = {'models': 'Speech model download', 'voices': 'Narrator voices', 'starter_shelf': 'Starter shelf'}
    for task, _ in steps:
        _set(task, state='pending', message=f'Waiting: {labels[task]}')
    for task, step in steps:
        try:
            step()
        except Exception as exc:
            logging.exception('First-run setup step %s failed', task)
            _set(task, state='failed', message=f'{type(exc).__name__}: {exc}'[:200])


def start():
    """Run first-run setup in the background (idempotent: completed steps are quick no-ops)."""
    with _LOCK:
        if _STATE['started']:
            return
        _STATE['started'] = time.time()
    threading.Thread(target=_run, daemon=True, name='bookdozer-setup').start()
