import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from bookdozer import abs_metadata
from bookdozer import app as bookdozer_app
from bookdozer import catalogue
from bookdozer import plex_delivery
from bookdozer import ratings_sync
from bookdozer import store
from bookdozer import worker
def _seed_book(con, bid=101, title='Project Hail Mary', author='Andy Weir',
               cal_rating=None, comm_avg=4.52, comm_count=1280, source='openlibrary'):
    con.execute(
        '''INSERT OR REPLACE INTO books
           (id, title, author, author_sort, series, series_index, tags, formats, has_cover,
            path, description, publisher, pubdate, added, rating, identifiers, want_list, priority_list)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (
            bid, title, author, 'Weir, Andy', None, None,
            json.dumps(['Science Fiction', 'Space']),
            json.dumps([{'format': 'EPUB', 'name': 'book', 'uncompressed_size': 500000}]),
            1, 'Andy Weir/Project Hail Mary (101)', 'A lone astronaut wakes up.', 'Ballantine',
            '2021-05-04', '2025-01-01', cal_rating, json.dumps({'isbn': '9780593135204'}), 1, 0,
        ),
    )
    if comm_avg is not None:
        con.execute(
            '''INSERT OR REPLACE INTO book_ratings
               (book_id, source, rating_avg, rating_count, pages_median, work_key, fetched_at)
               VALUES (?,?,?,?,?,?,?)''',
            (bid, source, comm_avg, comm_count, 476, '/works/OL1W', time.time()),
        )


def test_abs_metadata_includes_native_half_star_rating():
    manifest = {
        'job_id': 'job-1',
        'calibre_id': 101,
        'edition_key': 'ed-1',
        'title': 'Project Hail Mary',
        'author': 'Andy Weir',
        'engine': 'qwen3',
        'options': {'voice': 'qwen3-baritone-warm', 'style': 'natural', 'pace': 1.0},
        'summary': 'A lone astronaut wakes up.',
        'audio_seconds': 36000.0,
        'tracks': [{'chapter': 'Chapter 1', 'audio_seconds': 600.0}],
    }
    book = {
        'title': 'Project Hail Mary',
        'author': 'Andy Weir',
        'tags': ['Science Fiction'],
        'display_rating': 4.52,
        'rating_count': 1280,
        'rating_source': 'openlibrary',
    }
    meta = abs_metadata.build_abs_metadata(manifest, book=book)
    assert meta['rating'] == 4.5
    assert 'Community rating: 4.52★ (1,280 ratings · Open Library)' in meta['description']
    assert meta['bookdozer']['rating_avg'] == 4.52
    assert meta['bookdozer']['rating_count'] == 1280

    # Calling again with an already-annotated summary does not duplicate the rating line
    manifest2 = {**manifest, 'summary': meta['description']}
    meta2 = abs_metadata.build_abs_metadata(manifest2, book=book)
    assert meta2['description'].count('Community rating:') == 1


def test_backup_and_sync_calibre_ratings_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.db')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        _seed_book(con, bid=101, comm_avg=4.52, comm_count=1280)
        _seed_book(con, bid=102, title='Dune', author='Frank Herbert', comm_avg=4.26, comm_count=900)

    # Create a real SQLite mock Calibre metadata.db to verify online backup
    cal_dir = tmp_path / 'calibre'
    cal_dir.mkdir()
    cal_db = cal_dir / 'metadata.db'
    c = sqlite3.connect(str(cal_db))
    c.execute('CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)')
    c.execute("INSERT INTO books VALUES (101, 'Project Hail Mary')")
    c.commit()
    c.close()

    backup_dir = tmp_path / 'backups'
    monkeypatch.setattr(ratings_sync, 'LIBRARY', cal_dir)
    monkeypatch.setattr(ratings_sync, 'BACKUP_DIR', backup_dir)

    seen_calls = []

    def fake_runner(chunk):
        seen_calls.append(chunk)
        return {'ok': [it['book_id'] for it in chunk], 'failed': []}

    # Dry run does not write or call runner
    dry = ratings_sync.sync_calibre_ratings(dry_run=True, runner=fake_runner)
    assert dry['attempted'] == 2
    assert dry['dry_run'] is True
    assert not seen_calls
    assert not backup_dir.exists()

    # Live sync backs up DB first, writes half-star values (4.5 -> 9, 4.5 -> 9; 4.26 -> 4.5), tracks synced state
    res = ratings_sync.sync_calibre_ratings(limit=50, runner=fake_runner)
    assert res['updated'] == 2
    assert res['failed'] == 0
    assert res['backup_path'] and Path(res['backup_path']).is_file()
    assert len(seen_calls) == 1
    by_id = {it['book_id']: it for it in seen_calls[0]}
    assert by_id[101]['rating_str'] == '4.5'
    assert by_id[102]['rating_str'] == '4.5'

    # Verify backup is a valid SQLite DB with intact data
    bcon = sqlite3.connect(res['backup_path'])
    assert bcon.execute('SELECT title FROM books WHERE id=101').fetchone()[0] == 'Project Hail Mary'
    bcon.close()

    # Local mirror updated & second pass skips already-synced items
    with store.db() as con:
        assert con.execute('SELECT rating FROM books WHERE id=101').fetchone()[0] == 9
        assert con.execute('SELECT calibre_synced_rating FROM book_ratings WHERE book_id=101').fetchone()[0] == 4.5

    res2 = ratings_sync.sync_calibre_ratings(limit=50, runner=fake_runner)
    assert res2['attempted'] == 0
    assert res2['updated'] == 0


def test_sync_audiobookshelf_ratings_creates_and_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.db')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        _seed_book(con, bid=101, comm_avg=4.52, comm_count=1280)

    out_root = tmp_path / 'generated'
    book_dir = out_root / 'Andy Weir' / 'Project Hail Mary'
    book_dir.mkdir(parents=True)
    manifest = {
        'job_id': 'job-101',
        'calibre_id': 101,
        'title': 'Project Hail Mary',
        'author': 'Andy Weir',
        'engine': 'qwen3',
        'options': {'voice': 'qwen3-baritone-warm'},
        'summary': 'A lone astronaut wakes up.',
        'audio_seconds': 3600.0,
        'tracks': [{'chapter': 'Ch 1', 'audio_seconds': 600.0}],
    }
    (book_dir / 'bookdozer.json').write_text(json.dumps(manifest), encoding='utf-8')

    # First run creates metadata.json with rating 4.5
    r1 = ratings_sync.sync_audiobookshelf_ratings(output_root=out_root)
    assert r1['scanned'] == 1
    assert r1['created'] == 1
    meta = json.loads((book_dir / 'metadata.json').read_text(encoding='utf-8'))
    assert meta['rating'] == 4.5
    assert 'Community rating: 4.52★' in meta['description']

    # Second run is a clean no-op
    r2 = ratings_sync.sync_audiobookshelf_ratings(output_root=out_root)
    assert r2['skipped'] == 1
    assert r2['updated'] == 0

    # Updating community rating triggers atomic metadata.json update
    with store.db() as con:
        con.execute('UPDATE book_ratings SET rating_avg=3.9, rating_count=1500 WHERE book_id=101')
    r3 = ratings_sync.sync_audiobookshelf_ratings(output_root=out_root)
    assert r3['updated'] == 1
    meta3 = json.loads((book_dir / 'metadata.json').read_text(encoding='utf-8'))
    assert meta3['rating'] == 4.0
    assert 'Community rating: 3.90★ (1,500 ratings · Open Library)' in meta3['description']


def test_sync_plex_ratings_and_confirm_import(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.db')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        _seed_book(con, bid=101, comm_avg=4.4, comm_count=512)

    class FakeAlbum:
        def __init__(self, title, summary='', user_rating=None):
            self.title = title
            self.summary = summary
            self.userRating = user_rating
            self.rated_to = []
            self.summaries = []

        def tracks(self):
            return [SimpleNamespace(media=[SimpleNamespace(parts=[SimpleNamespace(file='/data/Andy Weir/Project Hail Mary/001.mp3')])])]

        def rate(self, val):
            self.rated_to.append(val)
            self.userRating = val

        def editSummary(self, text):
            self.summaries.append(text)
            self.summary = text

    album = FakeAlbum('Project Hail Mary [TTS]', summary='Great sci-fi.')
    commercial = FakeAlbum('Project Hail Mary', summary='Commercial Audible edition.')

    class FakeSection:
        def albums(self):
            return [album, commercial]

    class FakeServer:
        class _Lib:
            def sectionByID(self, sid):
                assert sid == ratings_sync.CONFIG['plex_section']
                return FakeSection()
        library = _Lib()

    r1 = ratings_sync.sync_plex_ratings(server=FakeServer())
    assert r1['scanned'] == 1
    assert r1['matched'] == 1
    assert r1['updated'] == 1
    assert album.rated_to == [8.8]
    assert 'Community rating: 4.40★ (512 ratings · Open Library)' in album.summary
    assert commercial.rated_to == [] and commercial.summaries == []

    # Second pass skips unchanged album
    r2 = ratings_sync.sync_plex_ratings(server=FakeServer())
    assert r2['unchanged'] == 1
    assert r2['updated'] == 0


def test_plex_confirm_import_applies_community_rating(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.db')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        _seed_book(con, bid=101, comm_avg=4.52, comm_count=1280)

    out_dir = tmp_path / 'Andy Weir' / 'Project Hail Mary'
    out_dir.mkdir(parents=True)
    manifest = {
        'title': 'Project Hail Mary',
        'album_title': 'Project Hail Mary',
        'author': 'Andy Weir',
        'relative_folder': 'Andy Weir/Project Hail Mary',
        'summary': 'A lone astronaut wakes up.',
        'tracks': [{'file': '001.mp3'}],
    }
    (out_dir / 'bookdozer.json').write_text(json.dumps(manifest), encoding='utf-8')

    class FakeAlbum:
        def __init__(self):
            self.titles = []
            self.rated = []
            self.summaries = []
        def editTitle(self, t):
            self.titles.append(t)
        def rate(self, v):
            self.rated.append(v)
        def editSummary(self, s):
            self.summaries.append(s)

    fake_album = FakeAlbum()

    class FakeServer:
        machineIdentifier = 'fake-machine'
        def fetchItem(self, aid):
            assert aid == 777
            return fake_album

    folder = plex_delivery.plex_path(Path(manifest['relative_folder']))
    monkeypatch.setattr(plex_delivery, 'connect', lambda: FakeServer())
    monkeypatch.setattr(
        plex_delivery,
        'indexed_tracks',
        lambda f, server=None: [(1, 777, str(Path(folder) / '001.mp3'))],
    )

    job = {'id': 'j1', 'book_id': 101, 'output_path': str(out_dir)}
    with store.db() as con:
        con.execute(
            "INSERT INTO jobs(id,kind,book_id,title,author,edition_key,options,status,output_path,created,updated) "
            "VALUES ('j1','book',101,'Project Hail Mary','Andy Weir','ed1','{}','awaiting_plex',?,0,0)",
            (str(out_dir),),
        )
    assert plex_delivery.confirm_import(job) is True
    assert fake_album.rated == [9.0]
    assert fake_album.summaries and 'Community rating: 4.52★ (1,280 ratings · Open Library)' in fake_album.summaries[0]


def test_sync_ratings_api_and_facets(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.db')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        _seed_book(con, bid=101, comm_avg=4.5, comm_count=100)

    monkeypatch.setattr(catalogue, 'sync', lambda *a, **kw: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(bookdozer_app.AUTH, 'enabled', False)
    called = {}
    monkeypatch.setattr(
        ratings_sync,
        'start_background_sync',
        lambda limit=500, force=False: (
            called.update({'limit': limit, 'force': force}) or (True, {'running': True, 'phase': 'starting'})
        ),
    )

    with TestClient(bookdozer_app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        csrf = store.meta('csrf', 'test-token')
        f = client.get('/api/books/facets')
        assert f.status_code == 200
        body = f.json()
        assert body['ratings']['pending_calibre_sync'] == 1
        assert 'sync' in body

        resp = client.post(
            '/api/catalogue/sync-ratings?limit=250',
            headers={'x-bookdozer-token': csrf},
        )
        assert resp.status_code == 202
        assert resp.json()['started'] is True
        assert called == {'limit': 250, 'force': False}
