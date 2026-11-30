import html
import json
import logging
import re
import sqlite3
import threading
import time

from bs4 import BeautifulSoup

import store
from settings import LIBRARY, SUPPORTED, contained

INDEX_LOCK = threading.Lock()


def source_db():
    con = sqlite3.connect((LIBRARY / 'metadata.db').as_uri() + '?mode=ro', uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def sync(force=False):
    with INDEX_LOCK:
        stamp = str((LIBRARY / 'metadata.db').stat().st_mtime_ns)
        if not force and store.meta('catalog_stamp') == stamp:
            return
        started = time.perf_counter()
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
            want_to_read, priority_list = {}, {}
            for label, bucket in (('want_to_read', want_to_read), ('priority_list', priority_list)):
                cid = custom_cols.get(label)
                if cid:
                    try:
                        for cval in src.execute(f'SELECT l.book, v.value FROM books_custom_column_{cid}_link l JOIN custom_column_{cid} v ON v.id=l.value'):
                            bucket[cval['book']] = cval['value']
                    except sqlite3.OperationalError:
                        pass
        finally:
            src.close()
        with store.db() as con:
            con.execute('DELETE FROM books')
            con.execute('DELETE FROM book_search')
            con.executemany('''INSERT INTO books(id,title,author,author_sort,series,series_index,path,formats,language,has_cover,added,pubdate,description,rating,tags,publisher,identifiers,want_to_read,priority_list)
                VALUES (:id,:title,:author,:author_sort,:series,:series_index,:path,:formats,:language,:has_cover,:added,:pubdate,:description,:rating,:tags,:publisher,:identifiers,:want_to_read,:priority_list)''',
                ({**r,
                  'formats': json.dumps(formats.get(r['id'], [])),
                  'tags': json.dumps(tags_by_book.get(r['id'], []), ensure_ascii=False),
                  'identifiers': json.dumps(ids_by_book.get(r['id'], {}), ensure_ascii=False),
                  'want_to_read': want_to_read.get(r['id']),
                  'priority_list': priority_list.get(r['id'])} for r in rows))
            con.executemany('INSERT INTO book_search(rowid,title,author,series) VALUES (?,?,?,?)',
                            ((r['id'], r['title'], r['author'], r['series'] or '') for r in rows))
            con.execute("INSERT OR REPLACE INTO meta VALUES ('catalog_stamp',?)", (stamp,))
            con.execute("INSERT OR REPLACE INTO meta VALUES ('catalog_synced',?)", (str(time.time()),))
        logging.info('Indexed %d books in %.2fs', len(rows), time.perf_counter() - started)


def serialize(row, detail=False):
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
        b.pop('description', None)
    return b


def search(query='', page=1, available_only=True):
    tokens = re.findall(r'\w+', query, re.UNICODE)[:12]
    params = []
    where = []
    join = ''
    if tokens:
        join = 'JOIN book_search ON book_search.rowid=b.id'
        where.append('book_search MATCH ?')
        params.append(' AND '.join('"' + t.replace('"', '""') + '"*' for t in tokens))
    if available_only:
        where.append("EXISTS(SELECT 1 FROM json_each(b.formats) f WHERE json_extract(f.value,'$.format') IN ('EPUB','MOBI','AZW3','TXT'))")
    condition = (' WHERE ' + ' AND '.join(where)) if where else ''
    with store.db() as con:
        total = con.execute(f'SELECT count(*) FROM books b {join}{condition}', params).fetchone()[0]
        order = 'bm25(book_search), b.title' if tokens else 'b.added DESC, b.id DESC'
        rows = con.execute(f'SELECT b.* FROM books b {join}{condition} ORDER BY {order} LIMIT 36 OFFSET ?', (*params, (page - 1) * 36)).fetchall()
    return {'items': [serialize(r) for r in rows], 'total': total, 'page': page, 'pages': max(1, (total + 35) // 36)}


def get(bid, detail=False):
    with store.db() as con:
        row = con.execute('SELECT * FROM books WHERE id=?', (bid,)).fetchone()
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
                p = contained(LIBRARY, b['path'] + '/' + f['name'] + '.' + preferred.lower())
                if p.is_file():
                    return p
    if any(f['format'] in SUPPORTED for f in records):
        raise ValueError('The catalog entry exists, but its ebook file could not be found.')
    raise ValueError('This proof of concept supports EPUB, MOBI, AZW3 and TXT. PDF/OCR comes later.')


def cover_path(bid):
    p = contained(LIBRARY, raw(bid)['path'] + '/cover.jpg')
    return p if p.is_file() else None


def counts():
    with store.db() as con:
        total = con.execute('SELECT count(*) FROM books').fetchone()[0]
        supported = con.execute("SELECT count(*) FROM books b WHERE EXISTS(SELECT 1 FROM json_each(b.formats) f WHERE json_extract(f.value,'$.format') IN ('EPUB','MOBI','AZW3','TXT'))").fetchone()[0]
    return {'total': total, 'supported': supported}
