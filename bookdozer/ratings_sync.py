"""Sync Bookdozer community ratings to Calibre, Audiobookshelf, and Plex.

Safety & boundaries:
- Calibre: ALWAYS takes a consistent SQLite online backup of Calibre's metadata.db
  under RUNTIME/data/backups before writing, and writes strictly through
  Calibre's official live Content Server CLI (`calibredb set_metadata --with-library`).
  Never mutates Calibre's metadata.db directly.
- Audiobookshelf: Atomically writes/updates `metadata.json` inside generated audiobook
  folders under CONFIG['output_root'] with native `rating` (0.5-5.0 half-star float).
- Plex: Writes strictly to Bookdozer's configured Plex library section
  via official `plexapi` (`album.rate()` and `album.editSummary()`). Never touches Plex DB.
"""
import argparse
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from bookdozer import abs_metadata
from bookdozer import catalogue
from bookdozer import plex_delivery
from bookdozer import store
from bookdozer.settings import CONFIG, LIBRARY, RUNTIME

from bookdozer import calibre_tools

CALIBRE_CONTAINER = calibre_tools.container()
CALIBRE_SERVER_URL = calibre_tools.server_url()
BACKUP_DIR = RUNTIME / 'data' / 'backups'
MAX_KEEP_BACKUPS = 10

_RATING_LINE_RE = re.compile(r'(?:\n\n)?Community rating: [^\n]+')

_SYNC_LOCK = threading.Lock()
_SYNC_STATE = {
    'running': False,
    'phase': '',
    'started_at': None,
    'finished_at': None,
    'progress': {},
    'last_result': None,
    'error': None,
}

# Script executed by `calibre-debug -c ...` (locally or in the Calibre container) so a batch of
# calibredb set_metadata calls shares one Python/Calibre startup while strictly using
# the official Calibre Content Server HTTP interface.
_CALIBRE_BATCH_SCRIPT = r"""
import contextlib, io, json, sys
import calibre.db.cli.main as cli_main

payload = json.loads(sys.stdin.read())
library_url = payload['library_url']
items = payload['items']
ok = []
failed = []
for item in items:
    bid = str(item['book_id'])
    val = str(item['rating_str'])
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cli_main.main([
                'calibredb', 'set_metadata',
                '--with-library', library_url,
                '--field', f'rating:{val}',
                bid,
            ])
        if rc in (0, None):
            ok.append(int(item['book_id']))
        else:
            failed.append({'book_id': int(item['book_id']), 'error': (buf.getvalue().strip() or f'exit {rc}')[:240]})
    except SystemExit as exc:
        if exc.code in (0, None):
            ok.append(int(item['book_id']))
        else:
            failed.append({'book_id': int(item['book_id']), 'error': (buf.getvalue().strip() or f'exit {exc.code}')[:240]})
    except Exception as exc:
        failed.append({'book_id': int(item['book_id']), 'error': f'{type(exc).__name__}: {exc}'[:240]})
print(json.dumps({'ok': ok, 'failed': failed}))
""".strip()


def half_star_rating(avg):
    """Round a 0-5 average rating to half-star increments (0.5..5.0) using round-half-up."""
    if avg is None:
        return None
    val = float(avg)
    if val <= 0:
        return None
    clamped = min(5.0, val)
    return max(0.5, min(5.0, int(clamped * 2.0 + 0.5) / 2.0))


_SOURCE_LABELS = {
    'goodreads': 'Goodreads',
    'audible': 'Audible',
    'openlibrary': 'Open Library',
    'google': 'Google Books',
}


def format_rating_line(rating_avg, rating_count=0, rating_source='openlibrary'):
    if rating_avg is None or float(rating_avg) <= 0:
        return ''
    rv = round(min(5.0, float(rating_avg)), 2)
    raw_src = (rating_source or 'openlibrary').lower()
    src = _SOURCE_LABELS.get(raw_src, str(rating_source))
    cnt = int(rating_count or 0)
    cnt_part = f' ({cnt:,} ratings · {src})' if cnt > 0 else f' ({src})'
    return f'Community rating: {rv:.2f}★{cnt_part}'


def _merge_rating_line(text, line):
    base = (text or '').strip()
    if not line:
        return base
    cleaned = _RATING_LINE_RE.sub('', base).strip()
    return f'{cleaned}\n\n{line}'.strip() if cleaned else line


def backup_calibre_db(source_db=None, backup_dir=None, keep=MAX_KEEP_BACKUPS):
    """Create a consistent SQLite online backup of Calibre's metadata.db before writing."""
    src_path = Path(source_db) if source_db else (Path(LIBRARY) / 'metadata.db')
    if not src_path.is_file():
        raise FileNotFoundError(f'Calibre metadata.db not found at {src_path}')
    bdir = Path(backup_dir) if backup_dir else BACKUP_DIR
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d-%H%M%S')
    dest = bdir / f'calibre-metadata-before-ratings-{ts}.db'
    tmp = dest.with_suffix('.tmp.db')
    src_uri = src_path.resolve().as_uri() + '?mode=ro'
    src_con = sqlite3.connect(src_uri, uri=True, timeout=30.0)
    dst_con = sqlite3.connect(str(tmp))
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    tmp.replace(dest)

    # Prune old rating-sync backups beyond `keep`.
    if keep and keep > 0:
        existing = sorted(bdir.glob('calibre-metadata-before-ratings-*.db'), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in existing[keep:]:
            try:
                stale.unlink()
            except OSError:
                pass
    return dest


def _docker_calibre_batch_runner(chunk, container=CALIBRE_CONTAINER, library_url=CALIBRE_SERVER_URL, timeout=180):
    payload = json.dumps({'library_url': library_url, 'items': chunk})
    proc = calibre_tools.run_debug_script(_CALIBRE_BATCH_SCRIPT, payload, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or '').strip()[:300]
        raise RuntimeError(f'Calibre batch command failed (exit {proc.returncode}): {err}')
    lines = [ln.strip() for ln in (proc.stdout or '').splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError('Calibre batch command returned empty output')
    return json.loads(lines[-1])


def sync_calibre_ratings(limit=500, dry_run=False, force=False, container=CALIBRE_CONTAINER,
                         library_url=CALIBRE_SERVER_URL, batch_size=50, backup=True,
                         runner=None, progress_cb=None):
    """Push cached community ratings back into Calibre's built-in rating column via calibredb."""
    store.init()
    with store.db() as con:
        if force:
            rows = con.execute(
                "SELECT book_id, rating_avg, rating_count, source, calibre_synced_rating "
                "FROM book_ratings WHERE rating_avg IS NOT NULL "
                "ORDER BY rating_count DESC, rating_avg DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT book_id, rating_avg, rating_count, source, calibre_synced_rating "
                "FROM book_ratings WHERE rating_avg IS NOT NULL "
                "AND (calibre_synced_rating IS NULL OR ABS(calibre_synced_rating - ROUND(rating_avg * 2.0) / 2.0) > 0.01) "
                "ORDER BY rating_count DESC, rating_avg DESC LIMIT ?",
                (int(limit),),
            ).fetchall()

    items = []
    for r in rows:
        hs = half_star_rating(r['rating_avg'])
        if hs is None:
            continue
        if not force and r['calibre_synced_rating'] is not None and abs(float(r['calibre_synced_rating']) - hs) < 0.01:
            continue
        items.append({
            'book_id': int(r['book_id']),
            'half_star': hs,
            'rating_str': f'{hs:g}',
            'calibre_int': int(round(hs * 2)),
        })

    if not items:
        return {'attempted': 0, 'updated': 0, 'failed': 0, 'backup_path': None, 'dry_run': bool(dry_run), 'errors': []}

    if dry_run:
        return {
            'attempted': len(items),
            'updated': len(items),
            'failed': 0,
            'backup_path': None,
            'dry_run': True,
            'errors': [],
        }

    backup_path = None
    if backup:
        backup_path = str(backup_calibre_db())

    exec_batch = runner or (lambda ch: _docker_calibre_batch_runner(ch, container=container, library_url=library_url))
    by_id = {it['book_id']: it for it in items}
    updated = 0
    failed = 0
    errors = []

    for offset in range(0, len(items), max(1, int(batch_size))):
        chunk = items[offset:offset + max(1, int(batch_size))]
        res = exec_batch(chunk)
        ok_ids = [int(i) for i in (res.get('ok') or [])]
        bad = res.get('failed') or []
        now = time.time()
        if ok_ids:
            with store.db() as con:
                for bid in ok_ids:
                    it = by_id.get(bid)
                    if not it:
                        continue
                    con.execute(
                        'UPDATE book_ratings SET calibre_synced_rating=?, calibre_synced_at=? WHERE book_id=?',
                        (it['half_star'], now, bid),
                    )
                    con.execute('UPDATE books SET rating=? WHERE id=?', (it['calibre_int'], bid))
            updated += len(ok_ids)
        for item_err in bad:
            failed += 1
            if len(errors) < 20:
                errors.append(item_err)
        if progress_cb:
            progress_cb({'done': min(len(items), offset + len(chunk)), 'total': len(items), 'updated': updated, 'failed': failed})

    return {
        'attempted': len(items),
        'updated': updated,
        'failed': failed,
        'backup_path': backup_path,
        'dry_run': False,
        'errors': errors,
    }


def _resolve_book_for_manifest(manifest):
    cid = manifest.get('calibre_id') or manifest.get('book_id')
    if cid:
        try:
            b = catalogue.get(int(cid), detail=True)
            if b:
                return b
        except Exception:
            pass
    job_id = manifest.get('job_id')
    if job_id:
        try:
            job = store.get_job(job_id)
            if job and job.get('book_id'):
                b = catalogue.get(int(job['book_id']), detail=True)
                if b:
                    return b
        except Exception:
            pass
    title = (manifest.get('title') or '').strip()
    if title:
        with store.db() as con:
            row = con.execute(
                'SELECT id FROM books WHERE lower(title)=lower(?) ORDER BY has_cover DESC, id ASC LIMIT 1',
                (title,),
            ).fetchone()
        if row:
            return catalogue.get(int(row['id']), detail=True)
    return None


def sync_audiobookshelf_ratings(output_root=None, dry_run=False):
    """Write/update native Audiobookshelf metadata.json ratings across generated audiobook folders."""
    store.init()
    root = Path(output_root) if output_root else Path(CONFIG['output_root'])
    if not root.exists():
        return {'scanned': 0, 'updated': 0, 'created': 0, 'skipped': 0, 'unrated': 0, 'errors': []}

    scanned = 0
    updated = 0
    created = 0
    skipped = 0
    unrated = 0
    errors = []

    found_manifests = sorted(set([
        *root.glob('*/*/bookdozer.json'),
        *root.glob('*/*/booksmith.json'),
        *root.glob('*/bookdozer.json'),
        *root.glob('*/booksmith.json'),
    ]))
    for bj in found_manifests:
        if '_staging' in bj.parts:
            continue
        scanned += 1
        folder = bj.parent
        meta_path = folder / 'metadata.json'
        try:
            manifest = json.loads(bj.read_text(encoding='utf-8'))
            book = _resolve_book_for_manifest(manifest)
            raw_rating = (book or {}).get('display_rating')
            hs = half_star_rating(raw_rating)
            if hs is None:
                unrated += 1
            rating_line = ''
            if book and book.get('display_rating') and book.get('rating_source') != 'calibre':
                rating_line = format_rating_line(
                    book.get('display_rating'),
                    book.get('rating_count', 0),
                    book.get('rating_source', 'openlibrary'),
                )

            if meta_path.is_file():
                existing = json.loads(meta_path.read_text(encoding='utf-8'))
                changed = False
                if hs is not None and existing.get('rating') != hs:
                    existing['rating'] = hs
                    changed = True
                if rating_line:
                    new_desc = _merge_rating_line(existing.get('description', ''), rating_line)
                    if new_desc != existing.get('description', ''):
                        existing['description'] = new_desc
                        changed = True
                bs = dict(existing.get('bookdozer') or {})
                if book and book.get('display_rating') is not None:
                    new_avg = round(float(book['display_rating']), 2)
                    new_cnt = int(book.get('rating_count') or 0)
                    new_src = book.get('rating_source')
                    if bs.get('rating_avg') != new_avg or bs.get('rating_count') != new_cnt or bs.get('rating_source') != new_src:
                        bs['rating_avg'] = new_avg
                        bs['rating_count'] = new_cnt
                        bs['rating_source'] = new_src
                        existing['bookdozer'] = bs
                        changed = True
                if changed:
                    if not dry_run:
                        tmp = meta_path.with_suffix('.tmp.json')
                        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding='utf-8')
                        tmp.replace(meta_path)
                    updated += 1
                else:
                    skipped += 1
            else:
                if not dry_run:
                    abs_metadata.write_abs_metadata(meta_path, manifest, book=book)
                created += 1
        except Exception as exc:
            errors.append({'folder': str(folder), 'error': f'{type(exc).__name__}: {exc}'[:200]})

    return {
        'scanned': scanned,
        'updated': updated,
        'created': created,
        'skipped': skipped,
        'unrated': unrated,
        'errors': errors,
    }


def _match_plex_album_book(album, path_to_book_id):
    # 1. Match via track media file parent folder -> Bookdozer job output_path or booksmith.json
    try:
        tracks = album.tracks()
    except Exception:
        tracks = []
    for tr in tracks[:2]:
        for media in getattr(tr, 'media', None) or []:
            for part in getattr(media, 'parts', None) or []:
                fpath = getattr(part, 'file', None) or ''
                if not fpath:
                    continue
                folder_name = Path(fpath.replace('\\', '/')).parent.name.lower()
                if folder_name in path_to_book_id:
                    return catalogue.get(path_to_book_id[folder_name], detail=True)

    # 2. Match via exact title (stripping trailing [TTS] and optional "(Voice, ...)" edition suffix)
    title = (getattr(album, 'title', None) or '').strip()
    if not title:
        return None
    base = re.sub(r'\s*\[tts\]\s*$', '', title, flags=re.IGNORECASE).strip()
    candidates = [c for c in dict.fromkeys([title, base]) if c]
    stripped = re.sub(r'\s*\([^)]*\)\s*(?:·.*)?$', '', base).strip()
    if stripped and stripped not in candidates:
        candidates.append(stripped)
    with store.db() as con:
        for cand in candidates:
            row = con.execute(
                'SELECT id FROM books WHERE lower(title)=lower(?) ORDER BY has_cover DESC, id ASC LIMIT 1',
                (cand,),
            ).fetchone()
            if row:
                return catalogue.get(int(row['id']), detail=True)
    return None


def sync_plex_ratings(dry_run=False, server=None):
    """Push community ratings to existing Bookdozer albums in the configured Plex section via official plexapi."""
    store.init()
    srv = server if server is not None else plex_delivery.connect()
    if not srv:
        return {'scanned': 0, 'matched': 0, 'updated': 0, 'unchanged': 0, 'unrated': 0, 'errors': ['Plex is not configured or unreachable.']}

    section = srv.library.sectionByID(CONFIG['plex_section'])
    path_to_book_id = {}
    with store.db() as con:
        for r in con.execute("SELECT book_id, output_path FROM jobs WHERE output_path IS NOT NULL AND book_id IS NOT NULL").fetchall():
            fname = Path(str(r['output_path']).replace('\\', '/')).name.lower()
            if fname:
                path_to_book_id[fname] = int(r['book_id'])

    scanned = 0
    matched = 0
    updated = 0
    unchanged = 0
    unrated = 0
    errors = []

    def _is_bookdozer_album(alb):
        lbls = {getattr(x, 'tag', str(x)).strip().lower() for x in (getattr(alb, 'labels', None) or [])}
        if lbls & {'tts', 'bookdozer', 'booksmith'}:
            return True
        t = (getattr(alb, 'title', None) or '').strip()
        if re.search(r'\[tts\]\s*$', t, re.IGNORECASE):
            return True
        summ = (getattr(alb, 'summary', None) or '').lower()
        if 'generated by bookdozer' in summ or 'generated by booksmith' in summ:
            return True
        try:
            for tr in (alb.tracks() or [])[:1]:
                for media in getattr(tr, 'media', None) or []:
                    for part in getattr(media, 'parts', None) or []:
                        fp = getattr(part, 'file', None) or ''
                        if fp and Path(fp.replace('\\', '/')).parent.name.lower() in path_to_book_id:
                            return True
        except Exception:
            pass
        return False

    for album in section.albums():
        if not _is_bookdozer_album(album):
            continue
        scanned += 1
        try:
            book = _match_plex_album_book(album, path_to_book_id)
            if not book:
                continue
            matched += 1
            rating_5 = book.get('display_rating')
            if not rating_5 or float(rating_5) <= 0:
                unrated += 1
                continue
            target_plex_rating = round(min(5.0, float(rating_5)) * 2.0, 1)
            cur_rating = getattr(album, 'userRating', None)
            needs_rate = cur_rating is None or abs(float(cur_rating) - target_plex_rating) >= 0.05

            cur_summary = (getattr(album, 'summary', None) or '').strip()
            rating_line = ''
            if book.get('rating_source') != 'calibre':
                rating_line = format_rating_line(
                    rating_5,
                    book.get('rating_count', 0),
                    book.get('rating_source', 'openlibrary'),
                )
            new_summary = _merge_rating_line(cur_summary, rating_line) if rating_line else cur_summary
            needs_summary = bool(rating_line and new_summary != cur_summary)

            if not needs_rate and not needs_summary:
                unchanged += 1
                continue

            if not dry_run:
                if needs_rate:
                    album.rate(target_plex_rating)
                if needs_summary:
                    album.editSummary(new_summary)
            updated += 1
        except Exception as exc:
            errors.append({'album': getattr(album, 'title', '?'), 'error': f'{type(exc).__name__}: {exc}'[:200]})

    return {
        'scanned': scanned,
        'matched': matched,
        'updated': updated,
        'unchanged': unchanged,
        'unrated': unrated,
        'errors': errors,
    }


def sync_all(calibre=True, plex=True, audiobookshelf=True, limit=500, dry_run=False, force=False, progress_cb=None):
    """Run ratings sync across selected targets (Calibre, Audiobookshelf, Plex)."""
    result = {}
    if calibre and not calibre_tools.write_back_enabled():
        result['calibre'] = {'skipped': 'calibre_write_back is disabled'}
        calibre = False
    if calibre:
        if progress_cb:
            progress_cb('calibre', {'done': 0, 'total': 0})
        result['calibre'] = sync_calibre_ratings(
            limit=limit, dry_run=dry_run, force=force,
            progress_cb=(lambda p: progress_cb('calibre', p)) if progress_cb else None,
        )
    if audiobookshelf:
        if progress_cb:
            progress_cb('audiobookshelf', {})
        result['audiobookshelf'] = sync_audiobookshelf_ratings(dry_run=dry_run)
    if plex:
        if progress_cb:
            progress_cb('plex', {})
        result['plex'] = sync_plex_ratings(dry_run=dry_run)
    return result


def background_status():
    with _SYNC_LOCK:
        return dict(_SYNC_STATE)


def start_background_sync(calibre=True, plex=True, audiobookshelf=True, limit=500, force=False):
    """Launch a single-flight background ratings sync across Calibre, ABS, and Plex."""
    with _SYNC_LOCK:
        if _SYNC_STATE['running']:
            return False, dict(_SYNC_STATE)
        _SYNC_STATE.update({
            'running': True,
            'phase': 'starting',
            'started_at': time.time(),
            'finished_at': None,
            'progress': {},
            'error': None,
        })

    def _run():
        try:
            def _cb(phase, prog):
                with _SYNC_LOCK:
                    _SYNC_STATE['phase'] = phase
                    _SYNC_STATE['progress'] = dict(prog or {})

            res = sync_all(
                calibre=calibre,
                plex=plex,
                audiobookshelf=audiobookshelf,
                limit=limit,
                dry_run=False,
                force=force,
                progress_cb=_cb,
            )
            with _SYNC_LOCK:
                _SYNC_STATE['last_result'] = res
                _SYNC_STATE['phase'] = 'done'
        except Exception as exc:
            logging.exception('Background ratings sync failed')
            with _SYNC_LOCK:
                _SYNC_STATE['error'] = str(exc)
                _SYNC_STATE['phase'] = 'error'
        finally:
            with _SYNC_LOCK:
                _SYNC_STATE['running'] = False
                _SYNC_STATE['finished_at'] = time.time()

    threading.Thread(target=_run, daemon=True, name='bookdozer-ratings-sync').start()
    return True, background_status()


def main():
    p = argparse.ArgumentParser(description='Sync Bookdozer community ratings to Calibre, Audiobookshelf, and Plex.')
    p.add_argument('--limit', type=int, default=500, help='Max Calibre books to sync per run (default 500)')
    p.add_argument('--dry-run', action='store_true', help='Preview counts without writing')
    p.add_argument('--force', action='store_true', help='Re-sync even books already marked synced in Calibre')
    p.add_argument('--no-calibre', action='store_true', help='Skip Calibre sync')
    p.add_argument('--no-plex', action='store_true', help='Skip Plex sync')
    p.add_argument('--no-abs', action='store_true', help='Skip Audiobookshelf metadata.json sync')
    args = p.parse_args()

    res = sync_all(
        calibre=not args.no_calibre,
        plex=not args.no_plex,
        audiobookshelf=not args.no_abs,
        limit=args.limit,
        dry_run=args.dry_run,
        force=args.force,
    )
    print(json.dumps(res, indent=2))


if __name__ == '__main__':
    main()
