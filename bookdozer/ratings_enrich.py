"""Polite, resumable community-ratings enricher for Bookdozer.

Uses Goodreads (primary) and Audible / Amazon catalog API (fallback) for
high-liquidity community ratings, while keeping Open Library for median page
counts (listen-length estimates) and secondary fallback.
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

from bookdozer import store
from bookdozer.settings import CONFIG
OL_SEARCH_URL = 'https://openlibrary.org/search.json'
GB_VOLUME_URL = 'https://www.googleapis.com/books/v1/volumes'
GR_AUTOCOMPLETE_URL = 'https://www.goodreads.com/book/auto_complete'
AUDIBLE_SEARCH_URL = 'https://api.audible.com/1.0/catalog/products'
USER_AGENT = 'Bookdozer/1.0 (self-hosted local audiobook library catalog)'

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


_KNOCKOFF_PHRASES = (
    'summary of', 'book summary', 'study guide', 'reading guide', 'workbook for',
    'workbook:', 'trivia', 'analysis of', 'box set', 'boxed set', 'complete series',
    'omnibus', 'summary & analysis', 'summary and analysis',
)


def _title_tokens(s):
    return {w for w in re.findall(r'[a-z0-9]+', (s or '').lower()) if len(w) >= 3 and w not in ('the', 'and', 'for', 'with', 'from', 'that', 'this')}


def _clean_search_title(title):
    t = re.sub(r'\s*[\(\[].*?[\)\]]\s*', ' ', str(title or '')).strip()
    t = re.split(r'\s*[:\u2014\u2013]\s*', t, maxsplit=1)[0].strip()
    return re.sub(r'\s+', ' ', t)[:90]


def _author_surname(author):
    first = re.split(r'[;&|]', str(author or ''))[0].strip()
    if not first or first.lower() in ('unknown', 'various', 'anonymous'):
        return ''
    if ',' in first:
        part = first.split(',', 1)[0].strip()
    else:
        tokens = [w for w in re.findall(r"[A-Za-z0-9'-]+", first) if w.lower() not in ('jr', 'sr', 'ii', 'iii', 'phd', 'md', 'dr')]
        part = tokens[-1] if tokens else ''
    return re.sub(r'[^a-z0-9]', '', part.lower())


def _is_knockoff_title(cand_title, target_title):
    clow = str(cand_title or '').lower()
    tlow = str(target_title or '').lower()
    for phrase in _KNOCKOFF_PHRASES:
        if phrase in clow and phrase not in tlow:
            return True
    return False


def _matches_book(cand_title, cand_author, target_title, target_author, isbn_lookup=False):
    if _is_knockoff_title(cand_title, target_title):
        return False
    if isbn_lookup:
        return True
    short_target = _clean_search_title(target_title) or str(target_title or '')
    short_cand = _clean_search_title(cand_title) or str(cand_title or '')
    wt = _title_tokens(short_target)
    ct = _title_tokens(short_cand)
    if wt and ct:
        overlap = len(wt & ct)
        needed = 1 if len(wt) <= 2 else max(2, (len(wt) + 1) // 2)
        if overlap < min(needed, len(wt)):
            return False
    else:
        nt = re.sub(r'[^a-z0-9]', '', short_target.lower())
        nc = re.sub(r'[^a-z0-9]', '', short_cand.lower())
        if nt and nc and nt not in nc and nc not in nt:
            return False
    surname = _author_surname(target_author)
    if len(surname) >= 3:
        cand_auth_norm = re.sub(r'[^a-z0-9]', '', str(cand_author or '').lower())
        if cand_auth_norm and surname not in cand_auth_norm:
            return False
    return True


def fetch_goodreads_book(isbn=None, title='', author='', fetch_json=None):
    """High-liquidity primary rating lookup via Goodreads public JSON auto_complete."""
    getter = fetch_json or _http_get_json
    queries = []
    clean_i = clean_isbn(isbn)
    if clean_i:
        queries.append((clean_i, True))
    short_title = _clean_search_title(title)
    surname = _author_surname(author)
    if short_title:
        if surname:
            queries.append((f'{short_title} {surname}', False))
        queries.append((short_title, False))

    for q, is_isbn in queries:
        url = GR_AUTOCOMPLETE_URL + '?' + urllib.parse.urlencode({'format': 'json', 'q': q})
        try:
            data = getter(url)
        except Exception:
            continue
        if not isinstance(data, list) or not data:
            continue
        best = None
        best_cnt = 0
        for item in data:
            if not isinstance(item, dict):
                continue
            cand_title = item.get('title') or item.get('bookTitleBare') or ''
            cand_author = (item.get('author') or {}).get('name', '') if isinstance(item.get('author'), dict) else str(item.get('author') or '')
            if not _matches_book(cand_title, cand_author, title, author, isbn_lookup=is_isbn):
                continue
            try:
                avg = round(float(item.get('avgRating') or 0), 2)
                cnt = int(item.get('ratingsCount') or 0)
            except (TypeError, ValueError):
                continue
            if not (0.5 <= avg <= 5.0) or cnt <= 0:
                continue
            if cnt > best_cnt:
                best_cnt = cnt
                best = {
                    'source': 'goodreads',
                    'rating_avg': avg,
                    'rating_count': cnt,
                    'pages_median': None,
                    'work_key': f"gr:{item.get('bookId')}" if item.get('bookId') else None,
                }
        if best:
            return best
    return None


def fetch_audible_book(title='', author='', fetch_json=None):
    """High-liquidity Amazon/Audible fallback via Audible's official public catalog API."""
    short_title = _clean_search_title(title)
    if not short_title:
        return None
    getter = fetch_json or _http_get_json
    params = {
        'title': short_title,
        'response_groups': 'rating,product_attrs,contributors',
        'num_results': 5,
    }
    first_auth = re.split(r'[;&|]', str(author or ''))[0].strip()
    if first_auth and first_auth.lower() not in ('unknown', 'various'):
        params['author'] = first_auth
    url = AUDIBLE_SEARCH_URL + '?' + urllib.parse.urlencode(params)
    try:
        data = getter(url)
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('products'), list):
        return None
    best = None
    best_cnt = 0
    for prod in data.get('products') or []:
        if not isinstance(prod, dict):
            continue
        cand_title = prod.get('title') or ''
        authors = prod.get('authors') or []
        cand_author = ' '.join(a.get('name', '') for a in authors if isinstance(a, dict))
        if not _matches_book(cand_title, cand_author, title, author, isbn_lookup=False):
            continue
        overall = (prod.get('rating') or {}).get('overall_distribution') or {}
        try:
            avg = round(float(overall.get('display_average_rating') or overall.get('average_rating') or 0), 2)
            cnt = int(overall.get('num_ratings') or 0)
        except (TypeError, ValueError):
            continue
        if not (0.5 <= avg <= 5.0) or cnt <= 0:
            continue
        if cnt > best_cnt:
            best_cnt = cnt
            best = {
                'source': 'audible',
                'rating_avg': avg,
                'rating_count': cnt,
                'pages_median': None,
                'work_key': f"audible:{prod.get('asin')}" if prod.get('asin') else None,
            }
    return best


def resolve_high_liquidity_rating(isbn, title, author, ol_hit=None, fetch_json=None, sources=None):
    """Combine opt-in Goodreads (primary) + Audible (fallback) while preserving Open Library page counts.

    Both use undocumented endpoints and run only when listed in config `ratings_sources`.
    """
    sources = set(CONFIG.get('ratings_sources') or ['openlibrary']) if sources is None else set(sources)
    gr = fetch_goodreads_book(isbn=isbn, title=title, author=author, fetch_json=fetch_json) if 'goodreads' in sources else None
    chosen = gr
    if 'audible' in sources and (chosen is None or (chosen.get('rating_count') or 0) < 25):
        aud = fetch_audible_book(title=title, author=author, fetch_json=fetch_json)
        if aud and (chosen is None or aud['rating_count'] > chosen['rating_count']):
            chosen = aud
    if chosen:
        pages = ol_hit.get('pages_median') if ol_hit else None
        return {**chosen, 'pages_median': pages}
    return ol_hit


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


def _select_candidates(limit=500, upgrade_thin=True):
    store.init()
    need_sql = (
        "(br.book_id IS NULL OR (br.upgraded_at IS NULL AND br.source NOT IN ('goodreads', 'audible')))"
        if upgrade_thin else 'br.book_id IS NULL'
    )
    cols = (
        'b.id, b.identifiers, b.title, b.author, '
        'br.source AS existing_source, br.rating_avg AS existing_avg, '
        'br.rating_count AS existing_count, br.pages_median AS existing_pages, '
        'br.work_key AS existing_work_key'
    )
    with store.db() as con:
        # 1. Delivered Plex/ABS audiobooks first.
        delivered = con.execute(f'''
            SELECT DISTINCT {cols}
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE {need_sql}
              AND (
                  EXISTS(SELECT 1 FROM jobs j WHERE j.book_id = b.id AND j.kind = 'book' AND j.status IN ('ready', 'awaiting_plex'))
                  OR EXISTS(SELECT 1 FROM batch_jobs bj WHERE bj.book_id = b.id AND bj.status IN ('ready', 'awaiting_plex'))
              )
            ORDER BY b.id ASC
            LIMIT ?
        ''', (int(limit),)).fetchall()
        # 2. Reading-list basket + Tech Leader Books.
        spotlight = con.execute(f'''
            SELECT DISTINCT {cols}
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE {need_sql}
              AND (b.supported = 1 OR b.supported IS NULL)
              AND (
                  coalesce(b.want_list, 0) > 0
                  OR coalesce(b.priority_list, 0) > 0
                  OR EXISTS(SELECT 1 FROM book_tags bt WHERE bt.book_id = b.id AND bt.tag_lower = 'tech leader books')
              )
            ORDER BY coalesce(b.want_list, 0) DESC, b.added DESC, b.id DESC
            LIMIT ?
        ''', (int(limit),)).fetchall()
        # 3. Newest supported acquisitions so the default front page shows high-liquidity ratings.
        recent_new = con.execute(f'''
            SELECT {cols}
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id = b.id
            WHERE {need_sql}
              AND (b.supported = 1 OR b.supported IS NULL)
            ORDER BY b.added DESC, b.id DESC
            LIMIT ?
        ''', (min(int(limit), 180),)).fetchall()
        # 4. Existing thin Open Library / Google ratings ready to upgrade to Goodreads / Audible.
        existing_thin = con.execute(f'''
            SELECT {cols}
            FROM books b
            JOIN book_ratings br ON br.book_id = b.id
            WHERE br.upgraded_at IS NULL
              AND br.source NOT IN ('goodreads', 'audible', 'none')
              AND br.rating_avg IS NOT NULL
            ORDER BY br.rating_count ASC, b.id ASC
            LIMIT ?
        ''', (int(limit),)).fetchall() if upgrade_thin else []
        # 5. Remaining priority catalog (ISBN-bearing works first, then title+author works).
        has_cp = con.execute('SELECT count(*) FROM catalog_priority').fetchone()[0] > 0
        if has_cp:
            rows = con.execute(f'''
                SELECT {cols}
                FROM catalog_priority cp
                JOIN books b ON b.id = cp.book_id
                LEFT JOIN book_ratings br ON br.book_id = b.id
                WHERE cp.status = 'eligible'
                  AND {need_sql}
                ORDER BY CASE WHEN b.identifiers IS NOT NULL AND b.identifiers != '' AND b.identifiers != '{{}}' THEN 0 ELSE 1 END,
                         cp.tier ASC, cp.score DESC, b.id ASC
                LIMIT ?
            ''', (int(limit),)).fetchall()
        else:
            rows = con.execute(f'''
                SELECT {cols}
                FROM books b
                LEFT JOIN book_ratings br ON br.book_id = b.id
                WHERE {need_sql}
                  AND (b.supported = 1 OR b.supported IS NULL)
                ORDER BY CASE WHEN b.identifiers IS NOT NULL AND b.identifiers != '' AND b.identifiers != '{{}}' THEN 0 ELSE 1 END,
                         coalesce(b.rating, 0) DESC, b.id DESC
                LIMIT ?
            ''', (int(limit),)).fetchall()

    def _pack(r, spotlight_flag):
        isbn, gid = extract_identifiers(r['identifiers'])
        existing = None
        if r['existing_source']:
            existing = {
                'source': r['existing_source'],
                'rating_avg': r['existing_avg'],
                'rating_count': int(r['existing_count'] or 0),
                'pages_median': r['existing_pages'],
                'work_key': r['existing_work_key'],
            }
        return {
            'book_id': int(r['id']), 'isbn': isbn, 'google_id': gid,
            'title': r['title'], 'author': r['author'],
            'delivered': spotlight_flag, 'existing': existing,
        }

    out = []
    seen = set()
    for r in (*delivered, *spotlight, *recent_new, *existing_thin):
        if len(out) >= int(limit):
            break
        bid = int(r['id'])
        if bid in seen:
            continue
        seen.add(bid)
        out.append(_pack(r, True))
    for r in rows:
        if len(out) >= int(limit):
            break
        bid = int(r['id'])
        if bid in seen:
            continue
        seen.add(bid)
        out.append(_pack(r, False))
    return out


def _save_records(records):
    if not records:
        return
    now = time.time()
    with store.db() as con:
        con.executemany(
            '''INSERT INTO book_ratings(book_id, source, rating_avg, rating_count, pages_median, work_key, fetched_at, upgraded_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(book_id) DO UPDATE SET
                   source=excluded.source,
                   rating_avg=excluded.rating_avg,
                   rating_count=excluded.rating_count,
                   pages_median=COALESCE(excluded.pages_median, book_ratings.pages_median),
                   work_key=excluded.work_key,
                   fetched_at=excluded.fetched_at,
                   upgraded_at=excluded.upgraded_at''',
            [(r['book_id'], r['source'], r['rating_avg'], r['rating_count'], r['pages_median'], r['work_key'], now, now)
             for r in records],
        )


def enrich_priority_books(limit=300, batch_size=15, delay_seconds=0.25, google_fallback=False, fetch_json=None, progress_cb=None, upgrade_thin=True):
    """Fetch high-liquidity Goodreads/Audible ratings + Open Library page counts for up to `limit` books."""
    candidates = _select_candidates(limit=limit, upgrade_thin=upgrade_thin)
    processed = 0
    matched_ratings = 0
    matched_pages = 0
    errors = 0

    with_isbn = [c for c in candidates if c['isbn']]
    without_isbn = [c for c in candidates if not c['isbn']]

    for c in without_isbn:
        try:
            existing = c.get('existing')
            ol_hit = existing if (existing and existing.get('source') != 'none') else None
            hit = resolve_high_liquidity_rating(None, c.get('title'), c.get('author'), ol_hit=ol_hit, fetch_json=fetch_json)
            if (hit is None or hit.get('rating_avg') is None) and google_fallback and c['google_id']:
                gb = fetch_google_book(google_id=c['google_id'], fetch_json=fetch_json)
                if gb:
                    hit = gb
            if (hit is None or hit.get('rating_avg') is None) and c.get('delivered'):
                thit = fetch_openlibrary_by_title(c.get('title'), c.get('author'), fetch_json=fetch_json)
                if thit:
                    hit = thit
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
        if progress_cb:
            progress_cb(processed, matched_ratings)
        if delay_seconds > 0:
            time.sleep(delay_seconds)

    for i in range(0, len(with_isbn), max(1, batch_size)):
        chunk = with_isbn[i:i + max(1, batch_size)]
        need_ol = [c for c in chunk if not (c.get('existing') and c['existing'].get('pages_median'))]
        ol_map = {}
        if need_ol:
            try:
                ol_map = fetch_openlibrary_batch([c['isbn'] for c in need_ol], fetch_json=fetch_json)
            except Exception as exc:
                logging.warning('Open Library batch failed: %s', exc)
                errors += 1

        to_save = []
        for c in chunk:
            existing = c.get('existing')
            ol_hit = ol_map.get(c['isbn'])
            if ol_hit is None and existing and existing.get('source') != 'none':
                ol_hit = existing
            elif ol_hit and existing and existing.get('pages_median') and not ol_hit.get('pages_median'):
                ol_hit = {**ol_hit, 'pages_median': existing['pages_median']}

            hit = resolve_high_liquidity_rating(c['isbn'], c.get('title'), c.get('author'), ol_hit=ol_hit, fetch_json=fetch_json)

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
            if delay_seconds > 0:
                time.sleep(min(0.20, delay_seconds))
        _save_records(to_save)
        processed += len(chunk)
        if progress_cb:
            progress_cb(processed, matched_ratings)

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

    threading.Thread(target=_run, name='bookdozer-ratings-enrich', daemon=True).start()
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
