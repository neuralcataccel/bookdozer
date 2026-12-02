import json
import time
from fastapi.testclient import TestClient

from bookdozer import app
from bookdozer import basket
from bookdozer import catalogue
from bookdozer import ratings_enrich
from bookdozer import store
def _seed_basket_env(tmp_path, monkeypatch):
    from bookdozer import worker
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda force=False: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(app.AUTH, 'enabled', False)
    store.init()

    cal_root = tmp_path / 'calibre'
    for rel, fname in [('b1', 'iron.epub'), ('b2', 'med.epub'), ('b3', 'tech.epub')]:
        d = cal_root / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / fname).write_bytes(b'PK\x03\x04dummy-epub-content-' + rel.encode())
    monkeypatch.setattr(catalogue, 'LIBRARY', cal_root)

    books = [
        (
            1, 'Iron Gold', 'Pierce Brown', 'Brown, Pierce', 'Red Rising', 4.0, 'b1',
            json.dumps([{'format': 'EPUB', 'name': 'iron', 'uncompressed_size': 620000}]),
            'eng', 1, '2026-11-20', '<p>Sci-fi space opera.</p>',
            8, json.dumps(['Sci-Fi', 'Space Opera']), 'Del Rey', '2018-01-16',
            json.dumps({'isbn': '9780425285916'}), 10, None, 1,
        ),
        (
            2, 'Meditations', 'Marcus Aurelius', 'Aurelius, Marcus', None, None, 'b2',
            json.dumps([{'format': 'EPUB', 'name': 'med', 'uncompressed_size': 120000}]),
            'eng', 1, '2026-11-25', '<p>Stoic philosophy.</p>',
            None, json.dumps(['History', 'Philosophy']), 'Penguin', '1964-01-01',
            json.dumps({'isbn': '9780140449334'}), None, None, 1,
        ),
        (
            3, 'Staff Engineer', 'Will Larson', 'Larson, Will', None, None, 'b3',
            json.dumps([{'format': 'EPUB', 'name': 'tech', 'uncompressed_size': 210000}]),
            'eng', 1, '2026-11-29', '<p>Leadership beyond the management track.</p>',
            None, json.dumps(['Tech Leader Books', 'Management']), 'Independently published', '2021-01-01',
            json.dumps({}), None, None, 1,
        ),
    ]
    with store.db() as con:
        con.executemany(
            '''INSERT INTO books(id,title,author,author_sort,series,series_index,path,formats,language,has_cover,added,description,rating,tags,publisher,pubdate,identifiers,want_list,priority_list,supported)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            books,
        )
        con.executemany(
            'INSERT INTO book_search(rowid,title,author,series) VALUES (?,?,?,?)',
            [(b[0], b[1], b[2], b[4] or '') for b in books],
        )
        con.executemany(
            '''INSERT INTO catalog_priority(book_id,work_key,duplicate_count,tier,score,status,reasons,genre_bucket,assigned_voice,assigned_style,assigned_pace,already_owned_audio,preflight_json,updated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            [
                (1, 'w1', 1, 0, 95.0, 'eligible', '[]', 'scifi_space_opera', 'qwen3-baritone-crisp', 'natural', 1.0, 0, '{}', 1.0),
                (2, 'w2', 1, 1, 88.0, 'eligible', '[]', 'history_nonfiction', 'qwen3-baritone-crisp', 'natural', 1.0, 0, '{}', 1.0),
            ],
        )


def test_toggle_want_list_updates_db_and_calls_calibre_writer(tmp_path, monkeypatch):
    _seed_basket_env(tmp_path, monkeypatch)
    calls = []
    res_on = basket.toggle_want_list(2, saved=True, calibre_writer=calls.append)
    assert res_on['want_list'] is True
    assert res_on['calibre_queued'] is True
    assert calls == [[{'book_id': 2, 'saved': True}]]

    with store.db() as con:
        val = con.execute('SELECT want_list FROM books WHERE id=2').fetchone()[0]
    assert val == 10

    res_off = basket.toggle_want_list(2, saved=False, calibre_writer=calls.append)
    assert res_off['want_list'] is False
    assert calls[-1] == [{'book_id': 2, 'saved': False}]
    with store.db() as con:
        val = con.execute('SELECT want_list FROM books WHERE id=2').fetchone()[0]
    assert val is None


def test_queue_local_batch_and_skip_already_queued(tmp_path, monkeypatch):
    _seed_basket_env(tmp_path, monkeypatch)
    basket.toggle_want_list(2, saved=True, sync_calibre=False)
    woke = []

    res = basket.queue_local_batch(voice='auto', limit=10, skip_owned=True, wake_fn=lambda: woke.append(True))
    assert res['selected'] == 2
    assert res['queued'] == 2
    assert len(woke) == 1
    by_id = {item['book_id']: item for item in res['items']}
    assert set(by_id) == {1, 2}
    assert by_id[1]['voice'].startswith('qwen3-baritone-')

    # Second run skips both because they are now active local jobs
    res2 = basket.queue_local_batch(voice='qwen3-baritone-gravel', limit=10, skip_owned=True)
    assert res2['selected'] == 0
    assert res2['queued'] == 0


def test_start_colab_batch_stages_in_background(tmp_path, monkeypatch):
    _seed_basket_env(tmp_path, monkeypatch)
    staged = []

    def fake_stage(bid, voice):
        staged.append((bid, voice))
        return {'job_id': f'batch-{bid}', 'title': f'Book {bid}', 'voice': voice, 'packet_bytes': 12345}

    started, status = basket.start_colab_batch(voice='qwen3-baritone-warm', limit=5, stager=fake_stage)
    assert started is True
    assert status['total'] == 1
    for _ in range(40):
        st = basket.colab_batch_status()
        if not st['running']:
            break
        time.sleep(0.05)
    st = basket.colab_batch_status()
    assert st['running'] is False
    assert st['staged'] == 1
    assert st['failed'] == 0
    assert staged == [(1, 'qwen3-baritone-warm')]


def test_basket_api_endpoints_and_spotlight_enrichment(tmp_path, monkeypatch):
    _seed_basket_env(tmp_path, monkeypatch)
    calibre_writes = []
    monkeypatch.setattr(basket, '_ensure_calibre_writer', lambda: None)
    monkeypatch.setattr(
        basket,
        'toggle_want_list',
        lambda bid, saved=None, sync_calibre=True, calibre_writer=None: _orig_toggle(
            bid, saved=saved, sync_calibre=sync_calibre, calibre_writer=calibre_writes.append
        ),
    )

    # Verify spotlight enrichment selects reading-list books, Tech Leader Books, and newest books (even without ISBN)
    cands = ratings_enrich._select_candidates(limit=10)
    cand_ids = [c['book_id'] for c in cands]
    assert 1 in cand_ids
    assert 3 in cand_ids  # Tech Leader Books without ISBN included via title+author fallback

    with TestClient(app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        csrf = client.get('/api/config').json()['csrf']
        headers = {'X-Bookdozer-Token': csrf}

        # Star book 3 via API
        r = client.post('/api/books/3/want_list', json={'saved': True}, headers=headers)
        assert r.status_code == 200
        assert r.json()['want_list'] is True
        assert calibre_writes[-1] == [{'book_id': 3, 'saved': True}]

        # Facets expose updated want_list count and basket_batch status
        f = client.get('/api/books/facets')
        assert f.status_code == 200
        fdata = f.json()
        assert fdata['shelves']['want_list'] == 2
        assert 'basket_batch' in fdata

        # Stage Colab batch via API (mocked stager)
        monkeypatch.setattr(basket.colab_packet, 'stage_book_for_colab', lambda bid, voice=None, upload=True: {
            'job_id': f'cb-{bid}', 'title': f'Book {bid}', 'voice': voice, 'packet_bytes': 999
        })
        bc = client.post('/api/basket/batch-colab', json={'voice': 'auto', 'limit': 1}, headers=headers)
        assert bc.status_code == 202
        assert bc.json()['total'] == 1
        for _ in range(40):
            if not basket.colab_batch_status()['running']:
                break
            time.sleep(0.05)

        # Queue local batch via API
        bl = client.post('/api/basket/batch-local', json={'voice': 'qwen3-baritone-deep', 'limit': 5}, headers=headers)
        assert bl.status_code == 202
        assert bl.json()['queued'] == 2


_orig_toggle = basket.toggle_want_list
