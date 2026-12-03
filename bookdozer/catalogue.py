import html
import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime

from bs4 import BeautifulSoup

from bookdozer import store
from bookdozer.settings import CONFIG, LIBRARY, SUPPORTED, contained, reading_list

INDEX_LOCK = threading.Lock()
_LAST_SYNC_MONO = 0.0
_CACHE_LOCK = threading.Lock()
_QUERY_CACHE = {}


def _db_version_token():
    """Cheap stat-based DB change fingerprint (main db + WAL file) for zero-staleness read caching."""
    p = store.DB_PATH
    try:
        st = p.stat()
        main_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        main_sig = (0, 0)
    wal = p.with_name(p.name + '-wal')
    try:
        wst = wal.stat()
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    return (str(p), main_sig, wal_sig)


def invalidate_cache():
    with _CACHE_LOCK:
        _QUERY_CACHE.clear()


def _cache_get(key, ttl=15.0):
    ver = _db_version_token()
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _QUERY_CACHE.get(key)
        if entry and entry[0] == ver and (now - entry[1]) < ttl:
            return entry[2]
    return None


def _cache_set(key, value):
    ver = _db_version_token()
    with _CACHE_LOCK:
        if len(_QUERY_CACHE) > 64:
            _QUERY_CACHE.clear()
        _QUERY_CACHE[key] = (ver, time.monotonic(), value)
    return value


def source_db():
    con = sqlite3.connect((LIBRARY / 'metadata.db').as_uri() + '?mode=ro', uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _read_calibre():
    """Read rows from Calibre metadata.db in one consistent, read-only transaction."""
    src = source_db()
    try:
        # Read the source in one consistent transaction. Never change Calibre.
        src.execute('BEGIN')
        custom_cols = {}
        try:
            for cc in src.execute('SELECT id, label FROM custom_columns'):
                custom_cols[str(cc['label']).lower()] = int(cc['id'])
        except sqlite3.OperationalError:
            pass
        rows = [dict(r) for r in src.execute('''SELECT b.id,b.title,b.author_sort,b.path,b.has_cover,b.timestamp AS added,b.pubdate,b.series_index,
            COALESCE((SELECT group_concat(a.name, ' & ') FROM books_authors_link l JOIN authors a ON a.id=l.author WHERE l.book=b.id),'Unknown') AS author,
            (SELECT s.name FROM books_series_link l JOIN series s ON s.id=l.series WHERE l.book=b.id LIMIT 1) AS series,
            (SELECT group_concat(g.lang_code, ',') FROM books_languages_link l JOIN languages g ON g.id=l.lang_code WHERE l.book=b.id) AS language,
            (SELECT text FROM comments c WHERE c.book=b.id LIMIT 1) AS description,
            (SELECT r.rating FROM books_ratings_link l JOIN ratings r ON r.id=l.rating WHERE l.book=b.id LIMIT 1) AS rating,
            (SELECT p.name FROM books_publishers_link l JOIN publishers p ON p.id=l.publisher WHERE l.book=b.id LIMIT 1) AS publisher
            FROM books b''')]
        formats = {}
        for f in src.execute('SELECT book,format,name,uncompressed_size FROM data'):
            formats.setdefault(f['book'], []).append(dict(f))
        tags_by_book = {}
        try:
            for t in src.execute('SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id=l.tag'):
                tags_by_book.setdefault(t['book'], []).append(t['name'])
        except sqlite3.OperationalError:
            pass
        ids_by_book = {}
        try:
            for ident in src.execute('SELECT book, type, val FROM identifiers'):
                ids_by_book.setdefault(ident['book'], {})[ident['type']] = ident['val']
        except sqlite3.OperationalError:
            pass
        want_list, priority_list = {}, {}
        for label, bucket in ((reading_list('want')['column'].lower(), want_list), (reading_list('priority')['column'].lower(), priority_list)):
            cid = custom_cols.get(label)
            if cid:
                try:
                    for cval in src.execute(f'SELECT l.book, v.value FROM books_custom_column_{cid}_link l JOIN custom_column_{cid} v ON v.id=l.value'):
                        bucket[cval['book']] = cval['value']
                except sqlite3.OperationalError:
                    pass
    finally:
        src.close()
    return rows, formats, tags_by_book, ids_by_book, want_list, priority_list


_RANK_LOCK = threading.Lock()


def ranking_stale():
    """True when books exist that the work-dedupe ranking has not seen yet."""
    with store.db() as con:
        ranked_max = con.execute('SELECT max(book_id) FROM work_members').fetchone()[0] or 0
        books_max = con.execute('SELECT max(id) FROM books').fetchone()[0] or 0
        ranked = con.execute('SELECT count(*) FROM work_members').fetchone()[0]
        total = con.execute('SELECT count(*) FROM books').fetchone()[0]
    return books_max > ranked_max or ranked < total


def _ranking_worker():
    if not _RANK_LOCK.acquire(blocking=False):
        return
    try:
        from bookdozer import catalog_rank
        started = time.perf_counter()
        stats = catalog_rank.refresh()
        logging.info('Ranked %d records into %d unique works (%d ratings shared across editions) in %.1fs',
                     stats.get('raw_records', 0), stats.get('unique_works', 0), stats.get('ratings_propagated', 0),
                     time.perf_counter() - started)
        if CONFIG.get('auto_enrich_ratings'):
            from bookdozer import ratings_enrich
            ratings_enrich.start_background_enrich(limit=int(CONFIG.get('auto_enrich_limit', 300)))
    except Exception:
        logging.exception('Catalog ranking refresh failed')
    finally:
        _RANK_LOCK.release()


def schedule_ranking_refresh(force=False):
    """Refresh work dedupe/priority in the background (Calibre libraries only)."""
    if not CONFIG.get('auto_rank', True):
        return False
    if CONFIG.get('library_type', 'calibre') != 'calibre' or not (LIBRARY / 'metadata.db').is_file():
        _maybe_enrich()  # folder libraries have no work ranking, but still get ratings
        return False
    if not force and not ranking_stale():
        _maybe_enrich()
        return False
    threading.Thread(target=_ranking_worker, daemon=True, name='bookdozer-rank').start()
    return True


def _maybe_enrich():
    """Hourly catch-up: keep fetching ratings for unrated works in bounded batches."""
    if not CONFIG.get('auto_enrich_ratings'):
        return
    try:
        from bookdozer import ratings_enrich
        if not ratings_enrich.background_status().get('running'):
            ratings_enrich.start_background_enrich(limit=int(CONFIG.get('auto_enrich_limit', 300)))
    except Exception:
        logging.exception('Automatic rating enrichment could not start')


def sync(force=False):
    global _LAST_SYNC_MONO
    with INDEX_LOCK:
        if force and (time.monotonic() - _LAST_SYNC_MONO) < 5.0:
            return
        if CONFIG.get('library_type', 'calibre') == 'folder':
            from bookdozer import folder_library
            files = folder_library.ebook_files()
            stamp = folder_library.stamp(files)
            if not force and store.meta('catalog_stamp') == stamp:
                schedule_ranking_refresh()
                return
            started = time.perf_counter()
            rows, formats, tags_by_book, ids_by_book, stamp = folder_library.read()
            want_list, priority_list = {}, {}
        else:
            if not (LIBRARY / 'metadata.db').is_file():
                logging.warning('No Calibre library at %s (metadata.db missing); set library_root or library_type="folder".', LIBRARY)
                return
            stamp = str((LIBRARY / 'metadata.db').stat().st_mtime_ns)
            if not force and store.meta('catalog_stamp') == stamp:
                schedule_ranking_refresh()
                return
            started = time.perf_counter()
            rows, formats, tags_by_book, ids_by_book, want_list, priority_list = _read_calibre()
        with store.db() as con:
            con.execute('DELETE FROM books')
            con.execute('DELETE FROM book_search')
            con.execute('DELETE FROM book_tags')
            con.executemany('''INSERT INTO books(id,title,author,author_sort,series,series_index,path,formats,language,has_cover,added,pubdate,description,rating,tags,publisher,identifiers,want_list,priority_list,supported)
                VALUES (:id,:title,:author,:author_sort,:series,:series_index,:path,:formats,:language,:has_cover,:added,:pubdate,:description,:rating,:tags,:publisher,:identifiers,:want_list,:priority_list,:supported)''',
                ({**r,
                  'formats': json.dumps(formats.get(r['id'], [])),
                  'tags': json.dumps(tags_by_book.get(r['id'], []), ensure_ascii=False),
                  'identifiers': json.dumps(ids_by_book.get(r['id'], {}), ensure_ascii=False),
                  'want_list': want_list.get(r['id']),
                  'priority_list': priority_list.get(r['id']),
                  'supported': 1 if any(f['format'] in SUPPORTED for f in formats.get(r['id'], [])) else 0} for r in rows))
            con.executemany('INSERT INTO book_search(rowid,title,author,series) VALUES (?,?,?,?)',
                            ((r['id'], r['title'], r['author'], r['series'] or '') for r in rows))
            tag_rows = []
            for r in rows:
                bid = r['id']
                seen_t = set()
                for t in tags_by_book.get(bid, []):
                    s = str(t).strip()
                    low = s.lower()
                    if s and low not in seen_t:
                        seen_t.add(low)
                        tag_rows.append((bid, s, low))
            if tag_rows:
                con.executemany('INSERT OR IGNORE INTO book_tags(book_id,tag,tag_lower) VALUES (?,?,?)', tag_rows)
            con.execute("INSERT OR REPLACE INTO meta VALUES ('catalog_stamp',?)", (stamp,))
            con.execute("INSERT OR REPLACE INTO meta VALUES ('catalog_synced',?)", (str(time.time()),))
        _LAST_SYNC_MONO = time.monotonic()
        invalidate_cache()
        logging.info('Indexed %d books in %.2fs', len(rows), time.perf_counter() - started)
    schedule_ranking_refresh()


GENERIC_DEMOTED_TAGS = frozenset({
    'fiction', 'general', 'non-fiction', 'nonfiction', 'novels',
    'books', 'ebook', 'ebooks', 'english', 'literature', 'stories',
})


def ensure_tag_index(con):
    """Lazily populate book_tags from books.tags if not yet built (e.g. after schema upgrade or test seed)."""
    if con.execute('SELECT 1 FROM book_tags LIMIT 1').fetchone():
        return
    rows = con.execute("SELECT id, tags FROM books WHERE tags IS NOT NULL AND tags != '' AND tags != '[]'").fetchall()
    if not rows:
        return
    tag_rows = []
    for r in rows:
        bid = r['id']
        try:
            items = json.loads(r['tags'])
        except ValueError:
            continue
        seen = set()
        for t in items:
            s = str(t).strip()
            low = s.lower()
            if s and low not in seen:
                seen.add(low)
                tag_rows.append((bid, s, low))
    if tag_rows:
        con.executemany('INSERT OR IGNORE INTO book_tags(book_id,tag,tag_lower) VALUES (?,?,?)', tag_rows)


GENRE_LABELS = {
    'mystery_thriller': 'Mystery & Thriller',
    'scifi_space_opera': 'Sci-Fi',
    'history_nonfiction': 'History & Non-Fiction',
    'epic_fantasy': 'Epic Fantasy',
    'classics_literary': 'Classics & Literary',
    'dark_fantasy_horror': 'Dark Fantasy & Horror',
    'seafaring_adventure': 'Adventure & Sea',
    'general_fiction': 'General Fiction',
}

_EST_HOURS_SQL = (
    "COALESCE("
    "CASE WHEN br.pages_median > 0 THEN br.pages_median / 34.0 END, "
    "CASE WHEN json_extract(b.formats, '$[0].uncompressed_size') > 0 "
    "THEN MIN(42.0, MAX(0.5, json_extract(b.formats, '$[0].uncompressed_size') / "
    "CASE WHEN json_extract(b.formats, '$[0].format') = 'EPUB' THEN 42000.0 "
    "WHEN json_extract(b.formats, '$[0].format') = 'TXT' THEN 60000.0 ELSE 75000.0 END)) END"
    ")"
)

_EFF_RATING_SQL = "COALESCE(br.rating_avg, CASE WHEN b.rating > 0 THEN b.rating / 2.0 END)"

_IN_PLEX_SQL = (
    "(EXISTS(SELECT 1 FROM jobs j WHERE j.book_id=b.id AND j.kind='book' AND j.status='ready') "
    "OR EXISTS(SELECT 1 FROM batch_jobs bj WHERE bj.book_id=b.id AND bj.status IN ('ready','awaiting_plex')))"
)

_SUPPORTED_SQL = (
    "(b.supported = 1 OR (b.supported IS NULL AND EXISTS("
    "SELECT 1 FROM json_each(b.formats) f WHERE json_extract(f.value,'$.format') IN ('EPUB','MOBI','AZW3','TXT'))))"
)

_TAG_RE = re.compile(r'<[^>]+>')


def _parse_pub_year(pubdate):
    if not pubdate:
        return None
    m = re.match(r'^(\d{4})', str(pubdate).strip())
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1000 <= yr <= (datetime.now().year + 1) else None


def _estimate_hours(records, pages_median=None):
    if pages_median and pages_median > 0:
        return round(max(0.3, float(pages_median) / 34.0), 1)
    by_fmt = {f.get('format'): f.get('uncompressed_size') for f in (records or []) if f.get('uncompressed_size')}
    for fmt, divisor in (('EPUB', 42000.0), ('TXT', 60000.0), ('AZW3', 75000.0), ('MOBI', 75000.0)):
        sz = by_fmt.get(fmt)
        if sz and sz > 0:
            return round(min(42.0, max(0.5, float(sz) / divisor)), 1)
    return None


def _clean_blurb(raw_desc, limit=240):
    if not raw_desc:
        return ''
    txt = re.sub(r'\s+', ' ', _TAG_RE.sub(' ', str(raw_desc))).strip()
    if len(txt) <= limit:
        return txt
    cut = txt[:limit].rsplit(' ', 1)[0].rstrip(' ,;:')
    return cut + '…'


def serialize(row, detail=False, include_blurb=False):
    b = dict(row)
    records = json.loads(b['formats'])
    b['formats'] = list(dict.fromkeys(f['format'] for f in records))
    b['supported'] = any(f in SUPPORTED for f in b['formats'])
    b['cover'] = f"/api/books/{b['id']}/cover" if b['has_cover'] else None
    for json_field, default in (('tags', []), ('identifiers', {})):
        if json_field in b and isinstance(b[json_field], str):
            try:
                b[json_field] = json.loads(b[json_field])
            except ValueError:
                b[json_field] = default

    # Community-first ratings (Open Library / Google Books), falling back to Calibre rating (0-10 -> 0-5).
    comm_avg = b.pop('br_rating_avg', None)
    comm_cnt = int(b.pop('br_rating_count', 0) or 0)
    comm_src = b.pop('br_source', None)
    pages_med = b.pop('br_pages_median', None)
    raw_cal = b.get('rating')
    cal_stars = round(float(raw_cal) / 2.0, 1) if raw_cal and float(raw_cal) > 0 else None
    if comm_avg is not None and float(comm_avg) > 0:
        b['display_rating'] = round(float(comm_avg), 2)
        b['rating_count'] = comm_cnt
        b['rating_source'] = comm_src or 'openlibrary'
    elif cal_stars is not None:
        b['display_rating'] = cal_stars
        b['rating_count'] = 0
        b['rating_source'] = 'calibre'
    else:
        b['display_rating'] = None
        b['rating_count'] = 0
        b['rating_source'] = None
    b['calibre_rating'] = cal_stars
    b['pages_median'] = int(pages_med) if pages_med else None
    b['pub_year'] = _parse_pub_year(b.get('pubdate'))
    b['estimated_hours'] = _estimate_hours(records, pages_median=pages_med)

    gb = b.pop('cp_genre_bucket', None)
    if not gb:
        from bookdozer import voice_casting
        gb = voice_casting.classify_genre(b.get('tags'), b.get('title', ''), b.get('description', ''))
    b['genre_bucket'] = gb
    b['genre_label'] = GENRE_LABELS.get(gb, 'General Fiction')
    b['priority_tier'] = b.pop('cp_tier', None)
    b['priority_score'] = b.pop('cp_score', None)
    b['duplicate_count'] = int(b.pop('cp_duplicate_count', 1) or 1)
    owned = bool(b.pop('cp_already_owned_audio', 0))
    in_plex = bool(b.pop('in_plex', 0))
    b['already_owned_audio'] = owned
    b['in_plex'] = in_plex

    badges = []
    if in_plex:
        badges.append('In Plex')
    elif owned:
        badges.append('Owned Audio')
    if b.get('want_list'):
        badges.append(reading_list('want')['label'])
    if b.get('priority_list'):
        badges.append(reading_list('priority')['label'])
    b['status_badges'] = badges

    b.pop('path', None)
    if detail:
        b['description'] = BeautifulSoup(b.get('description') or '', 'lxml').get_text(' ', strip=True)
        try:
            f = source_file(b['id'])
            b['source_format'] = f.suffix.upper()[1:]
            b['available'] = True
        except ValueError as exc:
            b['available'] = False
            b['availability_note'] = str(exc)
    else:
        if include_blurb:
            b['blurb'] = _clean_blurb(b.get('description'))
        b.pop('description', None)
    return b


def _build_browse_query(con, query='', available_only=True, shelf='all', genre='', sort='',
                        min_rating=0.0, length='', era='', series='', tags=None, dedupe=True, hide_owned=False):
    cp_row = con.execute('SELECT count(*) AS cnt, max(book_id) AS max_id FROM catalog_priority').fetchone()
    has_cp = bool(cp_row['cnt'])
    cp_max_id = int(cp_row['max_id'] or 0)
    clean_tags = [str(t).strip().lower() for t in (tags or []) if str(t).strip()]
    if clean_tags:
        ensure_tag_index(con)
    tokens = re.findall(r'\w+', query, re.UNICODE)[:12]
    params = []
    joins = []
    where = []

    if tokens:
        joins.append('JOIN book_search ON book_search.rowid=b.id')
        where.append('book_search MATCH ?')
        params.append(' AND '.join('"' + t.replace('"', '""') + '"*' for t in tokens))

    joins.append('LEFT JOIN catalog_priority cp ON cp.book_id=b.id')
    if dedupe and has_cp:
        if available_only:
            where.append("(cp.status='eligible' OR b.id > ?)")
        else:
            where.append('(cp.book_id IS NOT NULL OR b.id > ?)')
        params.append(cp_max_id)

    joins.append('LEFT JOIN book_ratings br ON br.book_id=b.id')

    if available_only:
        where.append(_SUPPORTED_SQL)

    shelf = (shelf or 'all').strip().lower()
    if shelf == 'want_list':
        where.append('(coalesce(b.want_list, 0) > 0 OR coalesce(b.priority_list, 0) > 0)')
    elif shelf == 'top_rated':
        where.append(f'{_EFF_RATING_SQL} >= 4.0')
    elif shelf == 'unheard_gems':
        where.append(f'coalesce(cp.already_owned_audio, 0) = 0 AND NOT {_IN_PLEX_SQL}')
        where.append(f'({_EFF_RATING_SQL} >= 4.0 OR coalesce(cp.tier, 9) <= 1)')
    elif shelf == 'in_plex':
        where.append(_IN_PLEX_SQL)

    if genre and genre in GENRE_LABELS:
        if has_cp:
            where.append('cp.genre_bucket = ?')
            params.append(genre)

    if series:
        where.append('b.series = ?')
        params.append(series)

    for tag_low in clean_tags[:10]:
        where.append('EXISTS(SELECT 1 FROM book_tags bt WHERE bt.book_id=b.id AND bt.tag_lower=?)')
        params.append(tag_low)

    if min_rating and float(min_rating) > 0:
        where.append(f'{_EFF_RATING_SQL} >= ?')
        params.append(float(min_rating))

    if length == 'short':
        where.append(f'{_EST_HOURS_SQL} < 5.0')
    elif length == 'medium':
        where.append(f'{_EST_HOURS_SQL} >= 5.0 AND {_EST_HOURS_SQL} < 12.0')
    elif length == 'long':
        where.append(f'{_EST_HOURS_SQL} >= 12.0 AND {_EST_HOURS_SQL} < 20.0')
    elif length == 'epic':
        where.append(f'{_EST_HOURS_SQL} >= 20.0')

    if era == '2020s':
        where.append("substr(b.pubdate,1,4) BETWEEN '2020' AND '2029'")
    elif era == '2010s':
        where.append("substr(b.pubdate,1,4) BETWEEN '2010' AND '2019'")
    elif era == '2000s':
        where.append("substr(b.pubdate,1,4) BETWEEN '2000' AND '2009'")
    elif era == '1990s':
        where.append("substr(b.pubdate,1,4) BETWEEN '1990' AND '1999'")
    elif era == 'classic':
        where.append("substr(b.pubdate,1,4) > '0101' AND substr(b.pubdate,1,4) < '1990'")

    if hide_owned:
        where.append(f'coalesce(cp.already_owned_audio, 0) = 0 AND NOT {_IN_PLEX_SQL}')

    eff_sort = (sort or '').strip().lower()
    if not eff_sort:
        if tokens:
            eff_sort = 'relevance'
        elif series:
            eff_sort = 'series'
        elif shelf in {'top_rated', 'unheard_gems'}:
            eff_sort = 'rating'
        elif shelf == 'want_list':
            eff_sort = 'priority'
        else:
            eff_sort = 'recent'

    # Bayesian-smoothed community rating (prior m=20, C=3.85) so widely loved 4.4★+ books
    # outrank 3-vote 5.0★ outliers, while still surfacing high-rated Calibre picks gracefully.
    rating_order = (
        f"({_EFF_RATING_SQL} IS NULL) ASC, "
        f"CASE WHEN br.rating_avg IS NOT NULL AND br.rating_count > 0 "
        f"THEN (br.rating_count * br.rating_avg + 20.0 * 3.85) / (br.rating_count + 20.0) "
        f"WHEN br.rating_avg IS NOT NULL THEN br.rating_avg - 0.35 "
        f"ELSE COALESCE(b.rating / 2.0, 0) - 0.55 END DESC, "
        f"coalesce(br.rating_count, 0) DESC, coalesce(cp.score, 0) DESC, b.id DESC"
    )
    max_pub_year = str(datetime.now().year)
    order_map = {
        'relevance': 'bm25(book_search), b.title' if tokens else 'b.added DESC, b.id DESC',
        'recent': 'b.added DESC, b.id DESC',
        'rating': rating_order,
        'popular': f"coalesce(br.rating_count, 0) DESC, coalesce({_EFF_RATING_SQL}, 0) DESC, coalesce(cp.score, 0) DESC, b.id DESC",
        'priority': f"coalesce(cp.tier, 9) ASC, coalesce(cp.score, 0) DESC, coalesce({_EFF_RATING_SQL}, 0) DESC, b.id DESC",
        'newest': f"CASE WHEN substr(b.pubdate,1,4) BETWEEN '1000' AND '{max_pub_year}' THEN substr(b.pubdate,1,10) ELSE '' END DESC, b.id DESC",
        'oldest': f"CASE WHEN substr(b.pubdate,1,4) BETWEEN '1000' AND '{max_pub_year}' THEN 0 ELSE 1 END ASC, substr(b.pubdate,1,10) ASC, b.id ASC",
        'title': 'b.title COLLATE NOCASE ASC, b.id ASC',
        'author': 'coalesce(b.author_sort, b.author) COLLATE NOCASE ASC, b.title COLLATE NOCASE ASC',
        'shortest': f"({_EST_HOURS_SQL} IS NULL) ASC, {_EST_HOURS_SQL} ASC, b.id ASC",
        'longest': f"({_EST_HOURS_SQL} IS NULL) ASC, {_EST_HOURS_SQL} DESC, b.id DESC",
        'series': 'coalesce(b.series_index, 99999) ASC, b.title COLLATE NOCASE ASC',
    }
    order_sql = order_map.get(eff_sort, order_map['recent'])
    join_sql = ' '.join(joins)
    cond_sql = (' WHERE ' + ' AND '.join(where)) if where else ''
    select_cols = (
        f"b.*, br.rating_avg AS br_rating_avg, br.rating_count AS br_rating_count, "
        f"br.source AS br_source, br.pages_median AS br_pages_median, "
        f"cp.genre_bucket AS cp_genre_bucket, cp.tier AS cp_tier, cp.score AS cp_score, "
        f"cp.duplicate_count AS cp_duplicate_count, cp.already_owned_audio AS cp_already_owned_audio, "
        f"{_IN_PLEX_SQL} AS in_plex"
    )
    return select_cols, join_sql, cond_sql, order_sql, params, has_cp


def search(query='', page=1, available_only=True, shelf='all', genre='', sort='',
           min_rating=0.0, length='', era='', series='', tags=None, dedupe=True, hide_owned=False,
           include_blurb=False, page_size=36):
    page = max(1, int(page))
    page_size = max(12, min(60, int(page_size)))
    with store.db() as con:
        select_cols, join_sql, cond_sql, order_sql, params, has_cp = _build_browse_query(
            con, query=query, available_only=available_only, shelf=shelf, genre=genre,
            sort=sort, min_rating=min_rating, length=length, era=era, series=series,
            tags=tags, dedupe=dedupe, hide_owned=hide_owned,
        )
        total = con.execute(f'SELECT count(*) FROM books b {join_sql}{cond_sql}', params).fetchone()[0]
        rows = con.execute(
            f'SELECT {select_cols} FROM books b {join_sql}{cond_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?',
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    return {
        'items': [serialize(r, include_blurb=include_blurb) for r in rows],
        'total': total,
        'page': page,
        'pages': max(1, (total + page_size - 1) // page_size),
        'deduped': bool(dedupe and has_cp),
    }


def tag_suggestions(query='', selected_tags=None, available_only=True, shelf='all', genre='',
                    min_rating=0.0, length='', era='', series='', dedupe=True, hide_owned=False, limit=20):
    """Return fast typeahead tag suggestions with live co-occurring book counts.

    When query is empty, ultra-generic tags (Fiction, General, etc.) are demoted so
    rich sub-genres appear first; typing any substring matches all tags cleanly.
    """
    q = str(query or '').strip().lower()
    selected = [str(t).strip().lower() for t in (selected_tags or []) if str(t).strip()]
    limit = max(5, min(50, int(limit)))
    with store.db() as con:
        ensure_tag_index(con)
        _, join_sql, cond_sql, _, params, _ = _build_browse_query(
            con, available_only=available_only, shelf=shelf, genre=genre,
            min_rating=min_rating, length=length, era=era, series=series,
            tags=selected, dedupe=dedupe, hide_owned=hide_owned,
        )
        tag_conds = []
        tag_params = list(params)
        if q:
            tag_conds.append('t.tag_lower LIKE ?')
            tag_params.append(f'%{q}%')
        if selected:
            ph = ','.join('?' for _ in selected)
            tag_conds.append(f't.tag_lower NOT IN ({ph})')
            tag_params.extend(selected)
        extra_where = ''
        if tag_conds:
            extra_where = (' AND ' if cond_sql else ' WHERE ') + ' AND '.join(tag_conds)
        if q:
            order_sql = 'CASE WHEN t.tag_lower LIKE ? THEN 0 ELSE 1 END ASC, cnt DESC, t.tag COLLATE NOCASE ASC'
            tag_params.append(f'{q}%')
        else:
            demoted_ph = ','.join('?' for _ in GENERIC_DEMOTED_TAGS)
            order_sql = f'CASE WHEN t.tag_lower IN ({demoted_ph}) THEN 1 ELSE 0 END ASC, cnt DESC, t.tag COLLATE NOCASE ASC'
            tag_params.extend(sorted(GENERIC_DEMOTED_TAGS))
        rows = con.execute(
            f'''SELECT t.tag AS tag, count(DISTINCT t.book_id) AS cnt
                FROM books b {join_sql}
                JOIN book_tags t ON t.book_id=b.id
                {cond_sql}{extra_where}
                GROUP BY t.tag_lower
                ORDER BY {order_sql}
                LIMIT ?''',
            (*tag_params, limit),
        ).fetchall()
    return {'items': [{'tag': r['tag'], 'count': int(r['cnt'])} for r in rows]}


def facets(available_only=True, dedupe=True, hide_owned=False):
    """Return live genre pill counts, shelf counts, and rating enrichment coverage."""
    cache_key = ('facets', bool(available_only), bool(dedupe), bool(hide_owned))
    cached = _cache_get(cache_key, ttl=20.0)
    if cached is not None:
        return json.loads(cached)
    with store.db() as con:
        cp_row = con.execute('SELECT count(*) AS cnt, max(book_id) AS max_id FROM catalog_priority').fetchone()
        has_cp = bool(cp_row['cnt'])
        cp_max_id = int(cp_row['max_id'] or 0)
        base_join = 'LEFT JOIN catalog_priority cp ON cp.book_id=b.id LEFT JOIN book_ratings br ON br.book_id=b.id'
        conds = []
        fparams = []
        if dedupe and has_cp:
            if available_only:
                conds.append("(cp.status='eligible' OR b.id > ?)")
            else:
                conds.append('(cp.book_id IS NOT NULL OR b.id > ?)')
            fparams.append(cp_max_id)
        if available_only:
            conds.append(_SUPPORTED_SQL)
        if hide_owned:
            conds.append(f'coalesce(cp.already_owned_audio, 0) = 0 AND NOT {_IN_PLEX_SQL}')
        where_sql = (' WHERE ' + ' AND '.join(conds)) if conds else ''

        srow = con.execute(
            f'''SELECT
                count(*) AS c_all,
                coalesce(sum(CASE WHEN (coalesce(b.want_list,0)>0 OR coalesce(b.priority_list,0)>0) THEN 1 ELSE 0 END), 0) AS c_w2r,
                coalesce(sum(CASE WHEN {_EFF_RATING_SQL} >= 4.0 THEN 1 ELSE 0 END), 0) AS c_top,
                coalesce(sum(CASE WHEN coalesce(cp.already_owned_audio,0)=0 AND NOT {_IN_PLEX_SQL} AND ({_EFF_RATING_SQL} >= 4.0 OR coalesce(cp.tier,9) <= 1) THEN 1 ELSE 0 END), 0) AS c_gems,
                coalesce(sum(CASE WHEN {_IN_PLEX_SQL} THEN 1 ELSE 0 END), 0) AS c_plex
            FROM books b {base_join}{where_sql}''',
            fparams,
        ).fetchone()
        shelves = {
            'all': int(srow['c_all'] or 0),
            'want_list': int(srow['c_w2r'] or 0),
            'top_rated': int(srow['c_top'] or 0),
            'unheard_gems': int(srow['c_gems'] or 0),
            'in_plex': int(srow['c_plex'] or 0),
        }

        genres = []
        if has_cp:
            grows = con.execute(
                f'SELECT cp.genre_bucket, count(*) AS cnt FROM books b {base_join}{where_sql} GROUP BY cp.genre_bucket ORDER BY cnt DESC',
                fparams,
            ).fetchall()
            for r in grows:
                gb = r['genre_bucket']
                if gb in GENRE_LABELS:
                    genres.append({'id': gb, 'label': GENRE_LABELS[gb], 'count': int(r['cnt'])})

        comm_rated = con.execute("SELECT count(*) FROM book_ratings WHERE rating_avg IS NOT NULL").fetchone()[0]
        cal_rated = con.execute("SELECT count(*) FROM books WHERE rating IS NOT NULL AND rating > 0").fetchone()[0]
        pending_calibre = con.execute(
            "SELECT count(*) FROM book_ratings WHERE rating_avg IS NOT NULL "
            "AND (calibre_synced_rating IS NULL OR ABS(calibre_synced_rating - ROUND(rating_avg * 2.0) / 2.0) > 0.01)"
        ).fetchone()[0]
    result = {
        'deduped': bool(dedupe and has_cp),
        'shelves': shelves,
        'genres': genres,
        'ratings': {
            'community': int(comm_rated),
            'calibre': int(cal_rated),
            'pending_calibre_sync': int(pending_calibre),
        },
    }
    _cache_set(cache_key, json.dumps(result))
    return result


def surprise(available_only=True, shelf='all', genre='', min_rating=3.5, length='', era='', tags=None, dedupe=True, hide_owned=True):
    """Pick one random high-rated book matching the active filters for 'Surprise me'."""
    with store.db() as con:
        select_cols, join_sql, cond_sql, _, params, _ = _build_browse_query(
            con, available_only=available_only, shelf=shelf, genre=genre,
            min_rating=min_rating, length=length, era=era, tags=tags, dedupe=dedupe, hide_owned=hide_owned,
        )
        row = con.execute(
            f'SELECT {select_cols} FROM books b {join_sql}{cond_sql} ORDER BY RANDOM() LIMIT 1',
            params,
        ).fetchone()
        if not row and min_rating > 0:
            # Relax min_rating if a narrow filter slice has no rated items yet
            select_cols, join_sql, cond_sql, _, params, _ = _build_browse_query(
                con, available_only=available_only, shelf=shelf, genre=genre,
                min_rating=0.0, length=length, era=era, tags=tags, dedupe=dedupe, hide_owned=hide_owned,
            )
            row = con.execute(
                f'SELECT {select_cols} FROM books b {join_sql}{cond_sql} ORDER BY RANDOM() LIMIT 1',
                params,
            ).fetchone()
    return serialize(row, include_blurb=True) if row else None


def get(bid, detail=False):
    with store.db() as con:
        row = con.execute(f'''
            SELECT b.*, br.rating_avg AS br_rating_avg, br.rating_count AS br_rating_count,
                   br.source AS br_source, br.pages_median AS br_pages_median,
                   cp.genre_bucket AS cp_genre_bucket, cp.tier AS cp_tier, cp.score AS cp_score,
                   cp.duplicate_count AS cp_duplicate_count, cp.already_owned_audio AS cp_already_owned_audio,
                   {_IN_PLEX_SQL} AS in_plex
            FROM books b
            LEFT JOIN book_ratings br ON br.book_id=b.id
            LEFT JOIN catalog_priority cp ON cp.book_id=b.id
            WHERE b.id=?
        ''', (bid,)).fetchone()
    if not row:
        return None
    return serialize(row, detail=detail)


def raw(bid):
    with store.db() as con:
        row = con.execute('SELECT * FROM books WHERE id=?', (bid,)).fetchone()
    if not row:
        raise ValueError('This book is no longer in the catalog.')
    return dict(row)


def source_file(bid):
    b = raw(bid)
    records = json.loads(b['formats'])
    for preferred in SUPPORTED:
        for f in records:
            if f['format'] == preferred:
                p = contained(LIBRARY, (b['path'] + '/' if b['path'] else '') + f['name'] + '.' + f.get('ext', preferred.lower()))
                if p.is_file():
                    return p
    if any(f['format'] in SUPPORTED for f in records):
        raise ValueError('The catalog entry exists, but its ebook file could not be found.')
    raise ValueError('Bookdozer converts EPUB, MOBI, AZW3 and TXT. PDF is not supported yet.')


def cover_path(bid):
    book = raw(bid)
    if CONFIG.get('library_type', 'calibre') == 'folder':
        from bookdozer import folder_library
        return folder_library.cover_path(book)
    p = contained(LIBRARY, book['path'] + '/cover.jpg')
    return p if p.is_file() else None


def counts():
    cached = _cache_get(('counts',), ttl=15.0)
    if cached is not None:
        return dict(cached)
    with store.db() as con:
        total = con.execute('SELECT count(*) FROM books').fetchone()[0]
        has_null = con.execute('SELECT 1 FROM books WHERE supported IS NULL LIMIT 1').fetchone()
        if has_null:
            supported = con.execute(f'SELECT count(*) FROM books b WHERE {_SUPPORTED_SQL}').fetchone()[0]
        else:
            supported = con.execute('SELECT count(*) FROM books WHERE supported=1').fetchone()[0]
        # Unique works: one per dedupe group; records not yet ranked count individually.
        works = con.execute('SELECT count(DISTINCT canonical_id) FROM work_members').fetchone()[0]
        if works:
            unranked = con.execute('SELECT count(*) FROM books b LEFT JOIN work_members w ON w.book_id=b.id WHERE w.book_id IS NULL').fetchone()[0]
            eligible = con.execute("SELECT count(*) FROM catalog_priority WHERE status='eligible'").fetchone()[0]
            unranked_supported = con.execute('SELECT count(*) FROM books b LEFT JOIN work_members w ON w.book_id=b.id WHERE b.supported=1 AND w.book_id IS NULL').fetchone()[0]
        else:
            unranked = eligible = unranked_supported = 0
    result = {'total': int(total), 'supported': int(supported),
              'unique_works': int(works + unranked) if works else int(total),
              'unique_supported': int(eligible + unranked_supported) if works else int(supported)}
    _cache_set(('counts',), result)
    return dict(result)


_CANONICAL_JOIN = 'LEFT JOIN work_members wm ON wm.book_id=b.id'
_CANONICAL_COND = '(wm.book_id IS NULL OR wm.canonical_id=b.id)'


def suggest(query='', limit=5, available_only=True):
    """Grouped omnibox suggestions: authors, series, tags and titles matching the typed text.

    "#text" restricts suggestions to tags. Counts are unique works.
    Uses FTS5 prefix lookup first (~2-15ms on 50k books) and falls back to substring LIKE
    only when FTS returns fewer than `limit` hits.
    """
    raw = str(query or '').strip()
    tags_only = raw.startswith('#')
    q = raw.lstrip('#').strip().lower()
    out = {'query': raw, 'authors': [], 'series': [], 'tags': [], 'titles': []}
    if not q and not tags_only:
        return out
    like = f'%{q}%'
    prefix = f'{q}%'
    base = _CANONICAL_COND + (f' AND {_SUPPORTED_SQL}' if available_only else '')
    with store.db() as con:
        ensure_tag_index(con)
        tag_rows = con.execute(
            f'''SELECT t.tag AS tag, count(DISTINCT t.book_id) AS cnt
                FROM book_tags t
                JOIN books b ON b.id=t.book_id
                {_CANONICAL_JOIN}
                WHERE t.tag_lower LIKE ? AND {base}
                GROUP BY t.tag_lower
                ORDER BY CASE WHEN t.tag_lower LIKE ? THEN 0 ELSE 1 END, cnt DESC LIMIT ?''',
            (like, prefix, limit + (3 if tags_only else 1))).fetchall()
        out['tags'] = [{'tag': r['tag'], 'count': r['cnt']} for r in tag_rows]
        if tags_only or len(q) < 2:
            return out

        tokens = re.findall(r'\w+', q, re.UNICODE)[:8]
        fts_match = ' AND '.join('"' + t.replace('"', '""') + '"*' for t in tokens) if tokens else ''

        # Fast FTS5 path for authors; fall back to substring LIKE only if FTS returns < limit
        authors = []
        if fts_match:
            authors = [{'name': r['author'], 'count': r['cnt']} for r in con.execute(
                f'''SELECT b.author AS author, count(*) AS cnt
                    FROM book_search
                    JOIN books b ON b.id=book_search.rowid
                    {_CANONICAL_JOIN}
                    WHERE book_search.author MATCH ? AND lower(b.author) LIKE ? AND {base}
                    GROUP BY lower(b.author)
                    ORDER BY CASE WHEN lower(b.author) LIKE ? THEN 0 ELSE 1 END, cnt DESC LIMIT ?''',
                (fts_match, like, prefix, limit))]
        if len(authors) < limit:
            authors = [{'name': r['author'], 'count': r['cnt']} for r in con.execute(
                f'''SELECT b.author AS author, count(*) AS cnt
                    FROM books b {_CANONICAL_JOIN}
                    WHERE lower(b.author) LIKE ? AND {base}
                    GROUP BY lower(b.author)
                    ORDER BY CASE WHEN lower(b.author) LIKE ? THEN 0 ELSE 1 END, cnt DESC LIMIT ?''',
                (like, prefix, limit))]
        out['authors'] = authors

        # Fast FTS5 path for series; fall back to substring LIKE only if FTS returns < limit
        series = []
        if fts_match:
            series = [{'name': r['series'], 'count': r['cnt']} for r in con.execute(
                f'''SELECT b.series AS series, count(*) AS cnt
                    FROM book_search
                    JOIN books b ON b.id=book_search.rowid
                    {_CANONICAL_JOIN}
                    WHERE book_search.series MATCH ? AND b.series IS NOT NULL AND lower(b.series) LIKE ? AND {base}
                    GROUP BY lower(b.series)
                    ORDER BY CASE WHEN lower(b.series) LIKE ? THEN 0 ELSE 1 END, cnt DESC LIMIT ?''',
                (fts_match, like, prefix, limit))]
        if len(series) < limit:
            series = [{'name': r['series'], 'count': r['cnt']} for r in con.execute(
                f'''SELECT b.series AS series, count(*) AS cnt
                    FROM books b {_CANONICAL_JOIN}
                    WHERE b.series IS NOT NULL AND lower(b.series) LIKE ? AND {base}
                    GROUP BY lower(b.series)
                    ORDER BY CASE WHEN lower(b.series) LIKE ? THEN 0 ELSE 1 END, cnt DESC LIMIT ?''',
                (like, prefix, limit))]
        out['series'] = series

        if fts_match:
            out['titles'] = [{'id': r['id'], 'title': r['title'], 'author': r['author']} for r in con.execute(
                f'''SELECT b.id, b.title, b.author
                    FROM book_search
                    JOIN books b ON b.id=book_search.rowid
                    {_CANONICAL_JOIN}
                    WHERE book_search.title MATCH ? AND {base}
                    ORDER BY bm25(book_search) LIMIT ?''',
                (fts_match, limit))]
    return out
