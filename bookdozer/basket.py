"""Reading-list audio basket: starring (optionally synced to a Calibre column) + batch submission to Colab or the local GPU.

- Starring/unstarring a book updates `books.want_list` in Bookdozer immediately and
  writes `#want_list` back to live Calibre strictly via official `calibredb set_metadata`
  over the Content Server (taking a daily SQLite online backup first).
- Batch submission supports both:
  1. `start_colab_batch(...)` -> prepares Qwen3 packets on CPU and uploads to Google Drive
  2. `queue_local_batch(...)` -> queues Qwen3 jobs on the local GPU worker
  Both support `voice='auto'` (genre-matched Baritone casting) or an explicit Baritone voice.
"""
import hashlib
import json
import logging
import queue
import subprocess
import threading
import time
from datetime import date

from bookdozer import calibre_tools
from bookdozer import catalogue
from bookdozer import colab_packet
from bookdozer import profiles
from bookdozer import ratings_sync
from bookdozer import speech
from bookdozer import store
from bookdozer import voice_casting
from bookdozer.settings import CONFIG, reading_list

CALIBRE_CONTAINER = ratings_sync.CALIBRE_CONTAINER
CALIBRE_SERVER_URL = ratings_sync.CALIBRE_SERVER_URL

_CALIBRE_WRITE_Q = queue.Queue()
_CALIBRE_WORKER_STARTED = False
_CALIBRE_WORKER_LOCK = threading.Lock()
_LAST_BACKUP_DAY = None

_BATCH_LOCK = threading.Lock()
_BATCH_STATE = {
    'running': False,
    'done': 0,
    'total': 0,
    'staged': 0,
    'failed': 0,
    'current_title': '',
    'started_at': None,
    'finished_at': None,
    'last_result': None,
    'error': None,
}

_CALIBRE_WANT_LIST_SCRIPT = r"""
import contextlib, io, json, sys
import calibre.db.cli.main as cli_main

payload = json.loads(sys.stdin.read())
library_url = payload['library_url']
items = payload['items']
ok = []
failed = []
for item in items:
    bid = str(item['book_id'])
    val = '5' if item['saved'] else '0'
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cli_main.main([
                'calibredb', 'set_metadata',
                '--with-library', library_url,
                '--field', f'#want_list:{val}',
                bid,
            ])
        if rc in (0, None):
            ok.append(int(item['book_id']))
        else:
            failed.append({'book_id': int(item['book_id']), 'error': (buf.getvalue().strip() or f'exit {rc}')[:200]})
    except SystemExit as exc:
        if exc.code in (0, None):
            ok.append(int(item['book_id']))
        else:
            failed.append({'book_id': int(item['book_id']), 'error': (buf.getvalue().strip() or f'exit {exc.code}')[:200]})
    except Exception as exc:
        failed.append({'book_id': int(item['book_id']), 'error': f'{type(exc).__name__}: {exc}'[:200]})
print(json.dumps({'ok': ok, 'failed': failed}))
""".strip()


def _write_calibre_want_list_batch(items):
    global _LAST_BACKUP_DAY
    if not items:
        return {'ok': [], 'failed': []}
    today = date.today().isoformat()
    if _LAST_BACKUP_DAY != today:
        try:
            existing_today = list(ratings_sync.BACKUP_DIR.glob(f'calibre-metadata-before-ratings-{today.replace("-", "")}-*.db'))
            if not existing_today:
                ratings_sync.backup_calibre_db()
            _LAST_BACKUP_DAY = today
        except Exception:
            logging.warning('Could not create daily Calibre backup before want_list write', exc_info=True)
    payload = json.dumps({'library_url': CALIBRE_SERVER_URL, 'items': items})
    script = _CALIBRE_WANT_LIST_SCRIPT.replace('#want_list:', '#' + reading_list('want')['column'] + ':')
    proc = calibre_tools.run_debug_script(script, payload, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f'Calibre want_list sync failed: {(proc.stderr or proc.stdout).strip()[:240]}')
    lines = [ln.strip() for ln in (proc.stdout or '').splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else {'ok': [], 'failed': []}


def _calibre_writer_loop():
    while True:
        first = _CALIBRE_WRITE_Q.get()
        batch = {first['book_id']: first}
        # Coalesce rapid consecutive star clicks over a brief 0.4s window.
        time.sleep(0.4)
        while True:
            try:
                nxt = _CALIBRE_WRITE_Q.get_nowait()
                batch[nxt['book_id']] = nxt
            except queue.Empty:
                break
        try:
            res = _write_calibre_want_list_batch(list(batch.values()))
            if res.get('failed'):
                logging.warning('Calibre want_list partial failure: %s', res['failed'])
        except Exception:
            logging.exception('Calibre want_list write-back failed for %d book(s)', len(batch))


def _ensure_calibre_writer():
    global _CALIBRE_WORKER_STARTED
    with _CALIBRE_WORKER_LOCK:
        if not _CALIBRE_WORKER_STARTED:
            threading.Thread(target=_calibre_writer_loop, daemon=True, name='bookdozer-calibre-w2r').start()
            _CALIBRE_WORKER_STARTED = True


def toggle_want_list(book_id, saved=None, sync_calibre=True, calibre_writer=None):
    """Star or unstar a book in Bookdozer's reading-list basket and optionally sync back to Calibre."""
    bid = int(book_id)
    with store.db() as con:
        row = con.execute('SELECT id, title, want_list, priority_list FROM books WHERE id=?', (bid,)).fetchone()
        if not row:
            raise ValueError('Book not found.')
        currently_saved = bool((row['want_list'] or 0) > 0)
        target = (not currently_saved) if saved is None else bool(saved)
        new_val = 10 if target else None
        con.execute('UPDATE books SET want_list=? WHERE id=?', (new_val, bid))

    calibre_queued = False
    if sync_calibre and (calibre_writer is not None or calibre_tools.write_back_enabled()):
        item = {'book_id': bid, 'saved': target}
        if calibre_writer is not None:
            calibre_writer([item])
        else:
            _ensure_calibre_writer()
            _CALIBRE_WRITE_Q.put(item)
        calibre_queued = True

    return {
        'book_id': bid,
        'title': row['title'],
        'want_list': target,
        'in_basket': bool(target or (row['priority_list'] or 0) > 0),
        'calibre_queued': calibre_queued,
    }


def select_basket_books(limit=10, skip_owned=True, genre='', tags=None, query='', dedupe=True, exclude_queued=True):
    """Return eligible reading-list books ready for batch conversion (paginating across all pages)."""
    cap = max(1, min(250, int(limit)))
    busy = set()
    if exclude_queued:
        with store.db() as con:
            active_local = {
                int(r[0]) for r in con.execute(
                    "SELECT DISTINCT book_id FROM jobs WHERE kind='book' AND book_id IS NOT NULL "
                    "AND status IN ('queued','running','delivering','awaiting_plex','ready')"
                ).fetchall()
            }
            active_colab = {
                int(r[0]) for r in con.execute(
                    "SELECT DISTINCT book_id FROM batch_jobs WHERE status IN ('queued','running','awaiting_plex','ready')"
                ).fetchall()
            }
        busy = active_local | active_colab

    collected = []
    seen = set()
    page = 1
    while len(collected) < cap:
        res = catalogue.search(
            query=query,
            page=page,
            available_only=True,
            shelf='want_list',
            genre=genre,
            sort='priority',
            tags=tags,
            dedupe=dedupe,
            hide_owned=skip_owned,
            page_size=60,
        )
        items = res.get('items') or []
        if not items:
            break
        for b in items:
            bid = int(b['id'])
            if bid in busy or bid in seen:
                continue
            seen.add(bid)
            collected.append(b)
            if len(collected) >= cap:
                break
        if page >= int(res.get('pages') or 1):
            break
        page += 1
    return collected[:cap]


def _resolve_voice(book, voice_choice):
    v = str(voice_choice or 'auto').strip()
    if v and v != 'auto' and v in speech.QWEN3_VOICE_IDS:
        return v
    cast = voice_casting.cast_qwen3_book(book)
    return cast['voice_id']


def queue_local_batch(voice='auto', limit=10, skip_owned=True, genre='', tags=None, query='', wake_fn=None):
    """Queue selected reading-list books onto the local Qwen3-TTS GPU worker."""
    books = select_basket_books(limit=limit, skip_owned=skip_owned, genre=genre, tags=tags, query=query)
    queued = []
    skipped = []
    errors = []

    for b in books:
        bid = int(b['id'])
        try:
            detail = catalogue.get(bid, detail=True)
            if not detail or not detail.get('available'):
                skipped.append({'book_id': bid, 'title': b['title'], 'reason': 'source_unavailable'})
                continue
            source = catalogue.source_file(bid)
            with source.open('rb') as stream:
                source_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            chosen_voice = _resolve_voice(detail, voice)
            opts = {
                'voice': chosen_voice,
                'style': 'natural',
                'pace': 1.0,
                'skip_notes': True,
                'skip_frontmatter': True,
                'tts_engine': 'qwen3',
                'speaker': speech.voice_info(chosen_voice)['name'],
                '_engine': speech.default_engine(chosen_voice),
                'source_sha256': source_sha,
            }
            opts = profiles.resolve(opts, detail)
            key = speech.cache_key(bid, opts, source_sha)
            job = store.create_job('book', detail, opts, key)
            queued.append({'book_id': bid, 'job_id': job['id'], 'title': detail['title'], 'voice': chosen_voice})
        except ValueError as exc:
            # Queue full (25 max) or validation error: stop cleanly without failing prior items
            errors.append({'book_id': bid, 'title': b['title'], 'error': str(exc)})
            if 'queue is full' in str(exc).lower():
                break
        except Exception as exc:
            errors.append({'book_id': bid, 'title': b['title'], 'error': f'{type(exc).__name__}: {exc}'[:200]})

    if queued and wake_fn:
        wake_fn()
    return {
        'selected': len(books),
        'queued': len(queued),
        'skipped': len(skipped),
        'errors': errors,
        'items': queued,
    }


def colab_batch_status():
    with _BATCH_LOCK:
        return dict(_BATCH_STATE)


def start_colab_batch(voice='auto', limit=10, skip_owned=True, genre='', tags=None, query='', stager=None):
    """Launch a single-flight background batch upload of reading-list books to Google Drive for Colab."""
    books = select_basket_books(limit=limit, skip_owned=skip_owned, genre=genre, tags=tags, query=query)
    with _BATCH_LOCK:
        if _BATCH_STATE['running']:
            return False, dict(_BATCH_STATE)
        if not books:
            _BATCH_STATE.update({
                'running': False,
                'done': 0,
                'total': 0,
                'staged': 0,
                'failed': 0,
                'current_title': '',
                'started_at': time.time(),
                'finished_at': time.time(),
                'last_result': {'staged': 0, 'failed': 0, 'items': [], 'errors': []},
                'error': None,
            })
            return True, dict(_BATCH_STATE)
        _BATCH_STATE.update({
            'running': True,
            'done': 0,
            'total': len(books),
            'staged': 0,
            'failed': 0,
            'current_title': books[0]['title'],
            'started_at': time.time(),
            'finished_at': None,
            'error': None,
        })

    stage_fn = stager or (lambda bid, v: colab_packet.stage_book_for_colab(bid, voice=v, upload=True))

    def _run():
        staged_items = []
        errs = []
        try:
            for idx, b in enumerate(books):
                bid = int(b['id'])
                with _BATCH_LOCK:
                    _BATCH_STATE['current_title'] = b['title']
                try:
                    detail = catalogue.get(bid, detail=True) or b
                    chosen_voice = _resolve_voice(detail, voice)
                    res = stage_fn(bid, chosen_voice)
                    staged_items.append({
                        'book_id': bid,
                        'job_id': res.get('job_id'),
                        'title': res.get('title', b['title']),
                        'voice': res.get('voice', chosen_voice),
                        'packet_bytes': res.get('packet_bytes', 0),
                    })
                except Exception as exc:
                    logging.warning('Colab batch stage failed for book %s: %s', bid, exc)
                    errs.append({'book_id': bid, 'title': b['title'], 'error': str(exc)[:200]})
                with _BATCH_LOCK:
                    _BATCH_STATE['done'] = idx + 1
                    _BATCH_STATE['staged'] = len(staged_items)
                    _BATCH_STATE['failed'] = len(errs)
            with _BATCH_LOCK:
                _BATCH_STATE['last_result'] = {
                    'staged': len(staged_items),
                    'failed': len(errs),
                    'items': staged_items,
                    'errors': errs,
                }
        except Exception as exc:
            logging.exception('Colab batch staging failed')
            with _BATCH_LOCK:
                _BATCH_STATE['error'] = str(exc)
        finally:
            with _BATCH_LOCK:
                _BATCH_STATE['running'] = False
                _BATCH_STATE['current_title'] = ''
                _BATCH_STATE['finished_at'] = time.time()

    threading.Thread(target=_run, daemon=True, name='bookdozer-colab-batch').start()
    return True, colab_batch_status()
