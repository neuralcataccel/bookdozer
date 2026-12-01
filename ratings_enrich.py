"""Polite, resumable community-ratings enricher for Booksmith (Open Library + Google Books).

Caches ratings_average, ratings_count, and pages_median inside Booksmith's own
SQLite `book_ratings` table in priority order (Tier 0 -> Tier 1 -> Tier 2 -> Tier 3).
Never writes to Calibre's database or source ebooks.
"""
import argparse
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import store

OL_SEARCH_URL = 'https://openlibrary.org/search.json'
GB_VOLUME_URL = 'https://www.googleapis.com/books/v1/volumes'
USER_AGENT = 'Booksmith/1.0 (self-hosted local audiobook library catalog)'

_BG_LOCK = threading.Lock()
_BG_STATE = {'running': False, 'processed': 0, 'matched': 0, 'target': 0, 'started': None, 'finished': None, 'error': None}


def clean_isbn(raw):
    if not raw:
        return None
    s = re.sub(r'[^0-9Xx]', '', str(raw)).upper()
    if len(s) in (10, 13) and (s[:-1].isdigit() and (s[-1].isdigit() or s[-1] == 'X')):
        return s
    return None


def extract_identifiers(raw_ids):
    if isinstance(raw_ids, str):
        try:
            ids = json.loads(raw_ids)
        except ValueError:
            ids = {}
    elif isinstance(raw_ids, dict):
        ids = raw_ids
    else:
        ids = {}
    isbn = None
    for k in ('isbn', 'isbn13', 'isbn10'):
        isbn = clean_isbn(ids.get(k))
        if isbn:
            break
    google_id = str(ids.get('google') or '').strip() or None
    return isbn, google_id


def _http_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def fetch_openlibrary_batch(isbns, fetch_json=None):
    """Query Open Library search API for up to 15 ISBNs in one HTTP call.

    Returns dict mapping normalized ISBN -> {source, rating_avg, rating_count, pages_median, work_key}.
    """
    isbns = [c for c in (clean_isbn(x) for x in isbns) if c]
    if not isbns:
        return {}
    getter = fetch_json or _http_get_json
    query = 'isbn:(' + ' OR '.join(isbns) + ')'
    url = OL_SEARCH_URL + '?' + urllib.parse.urlencode({
        'q': query,
        'fields': 'key,isbn,ratings_average,ratings_count,number_of_pages_median',
        'limit': max(25, len(isbns) * 2),
    })
    data = getter(url)
    wanted = set(isbns)
    matched = {}
    for doc in data.get('docs') or []:
        avg = doc.get('ratings_average')
        cnt = int(doc.get('ratings_count') or 0)
        pages = doc.get('number_of_pages_median')
        try:
            pages = int(pages) if pages and int(pages) > 0 else None
        except (TypeError, ValueError):
            pages = None
        if avg is not None:
            try:
                avg = round(float(avg), 2)
                if not (0.5 <= avg <= 5.0):
                    avg = None
            except (TypeError, ValueError):
                avg = None
        work_key = str(doc.get('key') or '') or None
        if avg is None and pages is None:
            continue
        doc_isbns = {clean_isbn(x) for x in (doc.get('isbn') or [])}
        for hit in (doc_isbns & wanted):
            prev = matched.get(hit)
            if prev is None or (cnt > prev['rating_count']) or (prev['rating_avg'] is None and avg is not None):
                matched[hit] = {
                    'source': 'openlibrary',
                    'rating_avg': avg,
                    'rating_count': cnt,
                    'pages_median': pages,
                    'work_key': work_key,
                }
    return matched


def fetch_google_book(google_id=None, isbn=None, fetch_json=None):
    """Fallback single-book lookup via Google Books public volumes API."""
    getter = fetch_json or _http_get_json
    if google_id:
        url = f'{GB_VOLUME_URL}/{urllib.parse.quote(google_id)}'
        data = getter(url)
        info = data.get('volumeInfo') or {}
    elif isbn:
        url = GB_VOLUME_URL + '?' + urllib.parse.urlencode({'q': f'isbn:{isbn}', 'maxResults': 1})
        data = getter(url)
        items = data.get('items') or []
        info = (items[0].get('volumeInfo') or {}) if items else {}
    else:
        return None
    avg = info.get('averageRating')
    cnt = int(info.get('ratingsCount') or 0)
    pages = info.get('pageCount')
    try:
        pages = int(pages) if pages and int(pages) > 0 else None
    except (TypeError, ValueError):
        pages = None
    if avg is not None:
        try:
            avg = round(float(avg), 2)
            if not (0.5 <= avg <= 5.0):
                avg = None
        except (TypeError, ValueError):
            avg = None
    if avg is None and pages is None:
        return None
    return {
        'source': 'google',
        'rating_avg': avg,
        'rating_count': cnt,
        'pages_median': pages,
        'work_key': str(data.get('id') or google_id or '') or None,
    }


def _title_tokens(s):
    return {w for w in re.findall(r'[a-z0-9]+', (s or '').lower()) if len(w) >= 3 and w not in ('the', 'and', 'for', 'with', 'from')}


def fetch_openlibrary_by_title(title, author='', fetch_json=None):
    """Fallback Open Library lookup by title + author for books without ISBNs."""
    t = (title or '').strip()
    if not t:
        return None
    params = {'title': t, 'fields': 'key,title,ratings_average,ratings_count,number_of_pages_median', 'limit': 3}
    a = (author or '').split(';')[0].split('&')[0].strip()
    if a:
        params['author'] = a
    url = OL_SEARCH_URL + '?' + urllib.parse.urlencode(params)
    data = (fetch_json or _http_get_json)(url)
    docs = data.get('docs') or []
    wanted_tokens = _title_tokens(t)
    best = None
    best_cnt = -1
    for doc in docs:
        doc_title = doc.get('title')
        if doc_title:
            doc_tokens = _title_tokens(doc_title)
            if wanted_tokens and doc_tokens and not (wanted_tokens & doc_tokens):
                continue
        avg = doc.get('ratings_average')
        cnt = int(doc.get('ratings_count') or 0)
        pages = doc.get('number_of_pages_median')
        if avg is not None and cnt > best_cnt:
            best = {
                'source': 'openlibrary',
                'rating_avg': round(float(avg), 3),
                'rating_count': cnt,
                'pages_median': int(pages) if pages else None,
                'work_key': doc.get('key'),
            }
            best_cnt = cnt
    return best


def _select_candidates(limit=500):
    store.init()
    with store.db() as con:
        # Always prioritize books already delivered to Plex/ABS so existing audiobooks get rated first.
        delivered = con.execute('''
            SELECT DISTINCT b.id, b.identifiers, b.title, b.author
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE br.book_id IS NULL
              AND (
                  EXISTS(SELECT 1 FROM jobs j WHERE j.book_id = b.id AND j.kind = 'book' AND j.status IN ('ready', 'awaiting_plex'))
                  OR EXISTS(SELECT 1 FROM batch_jobs bj WHERE bj.book_id = b.id AND bj.status IN ('ready', 'awaiting_plex'))
              )
            ORDER BY b.id ASC
            LIMIT ?
        ''', (int(limit),)).fetchall()
        # 2. Prioritize WantToRead / PriorityList basket + newest acquisitions so front-page shelves show ratings fast.
        spotlight = con.execute('''
            SELECT DISTINCT b.id, b.identifiers, b.title, b.author
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE br.book_id IS NULL
              AND (b.supported = 1 OR b.supported IS NULL)
              AND (
                  coalesce(b.want_to_read, 0) > 0
                  OR coalesce(b.priority_list, 0) > 0
                  OR EXISTS(SELECT 1 FROM book_tags bt WHERE bt.book_id = b.id AND bt.tag_lower = 'tech leader books')
              )
            ORDER BY coalesce(b.want_to_read, 0) DESC, b.added DESC, b.id DESC
            LIMIT ?
        ''', (int(limit),)).fetchall()
        recent_new = con.execute('''
            SELECT b.id, b.identifiers, b.title, b.author
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE br.book_id IS NULL
              AND (b.supported = 1 OR b.supported IS NULL)
            ORDER BY b.added DESC, b.id DESC
            LIMIT ?
        ''', (min(int(limit), 180),)).fetchall()
        has_cp = con.execute('SELECT count(*) FROM catalog_priority').fetchone()[0] > 0
        if has_cp:
            rows = con.execute('''
                SELECT b.id, b.identifiers, b.title, b.author
                FROM catalog_priority cp
                JOIN books b ON b.id = cp.book_id
                LEFT JOIN book_ratings br ON br.book_id = b.id
                WHERE cp.status = 'eligible'
                  AND br.book_id IS NULL
                  AND b.identifiers IS NOT NULL AND b.identifiers != '' AND b.identifiers != '{}'
                ORDER BY cp.tier ASC, cp.score DESC, b.id ASC
                LIMIT ?
            ''', (int(limit),)).fetchall()
        else:
            rows = con.execute('''
                SELECT b.id, b.identifiers, b.title, b.author
                FROM books b
                LEFT JOIN book_ratings br ON br.book_id = b.id
                WHERE br.book_id IS NULL
                  AND b.identifiers IS NOT NULL AND b.identifiers != '' AND b.identifiers != '{}'
                ORDER BY coalesce(b.rating, 0) DESC, b.id DESC
                LIMIT ?
            ''', (int(limit),)).fetchall()
    out = []
    seen = set()
    for r in (*delivered, *spotlight, *recent_new):
        if len(out) >= int(limit):
            break
        bid = int(r['id'])
        if bid in seen:
            continue
        seen.add(bid)
        isbn, gid = extract_identifiers(r['identifiers'])
        out.append({
            'book_id': bid, 'isbn': isbn, 'google_id': gid,
            'title': r['title'], 'author': r['author'], 'delivered': True,
        })
    for r in rows:
        if len(out) >= int(limit):
            break
        bid = int(r['id'])
        if bid in seen:
            continue
        isbn, gid = extract_identifiers(r['identifiers'])
        if isbn or gid:
            seen.add(bid)
            out.append({
                'book_id': bid, 'isbn': isbn, 'google_id': gid,
                'title': r['title'], 'author': r['author'], 'delivered': False,
            })
    return out


def _save_records(records):
    if not records:
        return
    now = time.time()
    with store.db() as con:
        con.executemany(
            '''INSERT INTO book_ratings(book_id, source, rating_avg, rating_count, pages_median, work_key, fetched_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(book_id) DO UPDATE SET
                   source=excluded.source,
                   rating_avg=excluded.rating_avg,
                   rating_count=excluded.rating_count,
                   pages_median=excluded.pages_median,
                   work_key=excluded.work_key,
                   fetched_at=excluded.fetched_at''',
            [(r['book_id'], r['source'], r['rating_avg'], r['rating_count'], r['pages_median'], r['work_key'], now)
             for r in records],
        )


def enrich_priority_books(limit=300, batch_size=15, delay_seconds=0.30, google_fallback=False, fetch_json=None, progress_cb=None):
    """Fetch and cache community ratings + page counts for up to `limit` uncached priority books."""
    candidates = _select_candidates(limit=limit)
    processed = 0
    matched_ratings = 0
    matched_pages = 0
    errors = 0

    with_isbn = [c for c in candidates if c['isbn']]
    without_isbn = [c for c in candidates if not c['isbn'] and c['google_id']]
    delivered_title_only = [c for c in candidates if not c['isbn'] and not c['google_id'] and c.get('delivered')]

    for c in delivered_title_only:
        try:
            hit = fetch_openlibrary_by_title(c.get('title'), c.get('author'), fetch_json=fetch_json)
            if hit:
                _save_records([{**hit, 'book_id': c['book_id']}])
                if hit.get('rating_avg') is not None:
                    matched_ratings += 1
                if hit.get('pages_median'):
                    matched_pages += 1
            else:
                _save_records([{'book_id': c['book_id'], 'source': 'none', 'rating_avg': None,
                                'rating_count': 0, 'pages_median': None, 'work_key': None}])
        except Exception:
            errors += 1
        processed += 1
        if delay_seconds > 0:
            time.sleep(delay_seconds)

    for i in range(0, len(with_isbn), max(1, batch_size)):
        chunk = with_isbn[i:i + max(1, batch_size)]
        try:
            ol_map = fetch_openlibrary_batch([c['isbn'] for c in chunk], fetch_json=fetch_json)
        except Exception as exc:
            logging.warning('Open Library batch failed: %s', exc)
            errors += 1
            if delay_seconds > 0:
                time.sleep(min(2.0, delay_seconds * 3))
            continue

        to_save = []
        for c in chunk:
            hit = ol_map.get(c['isbn'])
            if (hit is None or hit.get('rating_avg') is None) and google_fallback and c['google_id']:
                try:
                    gb = fetch_google_book(google_id=c['google_id'], fetch_json=fetch_json)
                    if gb and (gb.get('rating_avg') is not None or hit is None):
                        hit = {
                            'source': gb['source'],
                            'rating_avg': gb['rating_avg'] if gb['rating_avg'] is not None else (hit['rating_avg'] if hit else None),
                            'rating_count': gb['rating_count'] if gb['rating_avg'] is not None else (hit['rating_count'] if hit else 0),
                            'pages_median': (hit['pages_median'] if hit and hit.get('pages_median') else gb['pages_median']),
                            'work_key': gb['work_key'],
                        }
                except Exception:
                    pass
            if (hit is None or hit.get('rating_avg') is None) and c.get('delivered'):
                try:
                    thit = fetch_openlibrary_by_title(c.get('title'), c.get('author'), fetch_json=fetch_json)
                    if thit and thit.get('rating_avg') is not None:
                        hit = thit
                except Exception:
                    pass
            if hit:
                if hit.get('rating_avg') is not None:
                    matched_ratings += 1
                if hit.get('pages_median'):
                    matched_pages += 1
                to_save.append({'book_id': c['book_id'], **hit})
            else:
                to_save.append({
                    'book_id': c['book_id'], 'source': 'none',
                    'rating_avg': None, 'rating_count': 0, 'pages_median': None, 'work_key': None,
                })
        _save_records(to_save)
        processed += len(chunk)
        if progress_cb:
            progress_cb(processed, matched_ratings)
        if delay_seconds > 0 and i + batch_size < len(with_isbn):
            time.sleep(delay_seconds)

    if google_fallback and without_isbn:
        for c in without_isbn:
            try:
                gb = fetch_google_book(google_id=c['google_id'], fetch_json=fetch_json)
            except Exception:
                errors += 1
                gb = None
            if gb:
                if gb.get('rating_avg') is not None:
                    matched_ratings += 1
                if gb.get('pages_median'):
                    matched_pages += 1
                _save_records([{'book_id': c['book_id'], **gb}])
            else:
                _save_records([{
                    'book_id': c['book_id'], 'source': 'none',
                    'rating_avg': None, 'rating_count': 0, 'pages_median': None, 'work_key': None,
                }])
            processed += 1
            if progress_cb:
                progress_cb(processed, matched_ratings)
            if delay_seconds > 0:
                time.sleep(delay_seconds)

    return {
        'candidates': len(candidates),
        'processed': processed,
        'matched_ratings': matched_ratings,
        'matched_pages': matched_pages,
        'errors': errors,
    }


def background_status():
    with _BG_LOCK:
        return dict(_BG_STATE)


def start_background_enrich(limit=600):
    with _BG_LOCK:
        if _BG_STATE['running']:
            return dict(_BG_STATE)
        _BG_STATE.update(running=True, processed=0, matched=0, target=int(limit), started=time.time(), finished=None, error=None)

    def _run():
        def _cb(proc, match):
            with _BG_LOCK:
                _BG_STATE['processed'] = proc
                _BG_STATE['matched'] = match
        try:
            res = enrich_priority_books(limit=limit, progress_cb=_cb)
            with _BG_LOCK:
                _BG_STATE.update(running=False, processed=res['processed'], matched=res['matched_ratings'], finished=time.time())
        except Exception as exc:
            with _BG_LOCK:
                _BG_STATE.update(running=False, error=str(exc)[:200], finished=time.time())

    threading.Thread(target=_run, name='booksmith-ratings-enrich', daemon=True).start()
    return background_status()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, default=500, help='Maximum uncached priority books to fetch')
    parser.add_argument('--batch-size', type=int, default=15, help='ISBNs per Open Library search request')
    parser.add_argument('--delay', type=float, default=0.30, help='Polite delay in seconds between requests')
    parser.add_argument('--google-fallback', action='store_true', help='Also fall back to Google Books for misses')
    args = parser.parse_args()
    summary = enrich_priority_books(
        limit=args.limit,
        batch_size=args.batch_size,
        delay_seconds=args.delay,
        google_fallback=args.google_fallback,
    )
    print(json.dumps(summary, indent=2))
