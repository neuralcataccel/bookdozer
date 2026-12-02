import json
from fastapi.testclient import TestClient

from bookdozer import app
from bookdozer import catalogue
from bookdozer import ratings_enrich
from bookdozer import store
from bookdozer.settings import reading_list
def _seed_browse_catalog(tmp_path, monkeypatch):
    from bookdozer import worker
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda force=False: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(app.AUTH, 'enabled', False)
    store.init()
    books = [
        (
            1, 'Iron Gold', 'Pierce Brown', 'Brown, Pierce', 'Red Rising', 4.0, 'b1',
            json.dumps([{'format': 'EPUB', 'name': 'iron', 'uncompressed_size': 620000}]),
            'eng', 1, '2026-11-20', '<p>Ten years after the Rising, Darrow faces a new war across the worlds.</p>',
            8, json.dumps(['Sci-Fi', 'Space Opera']), 'Del Rey', '2018-01-16',
            json.dumps({'isbn': '9780425285916'}), 1, None,
        ),
        (
            2, 'Red Rising', 'Pierce Brown', 'Brown, Pierce', 'Red Rising', 1.0, 'b2',
            json.dumps([{'format': 'EPUB', 'name': 'rr', 'uncompressed_size': 420000}]),
            'eng', 1, '2026-11-10', '<p>Darrow is a Red, a member of the lowest caste in the color-coded society of Mars.</p>',
            10, json.dumps(['Sci-Fi', 'Space Opera']), 'Del Rey', '2014-01-28',
            json.dumps({'isbn': '9780345539786'}), None, 1,
        ),
        (
            3, 'The Name of the Wind', 'Patrick Rothfuss', 'Rothfuss, Patrick', 'Kingkiller', 1.0, 'b3',
            json.dumps([{'format': 'EPUB', 'name': 'notw', 'uncompressed_size': 900000}]),
            'eng', 1, '2026-11-05', '<p>Kvothe tells his own legend from the Waystone Inn.</p>',
            10, json.dumps(['Epic Fantasy']), 'DAW', '2007-03-27',
            json.dumps({'isbn': '9780756404079'}), None, None,
        ),
        (
            4, 'The Name of the Wind (Duplicate)', 'Patrick Rothfuss', 'Rothfuss, Patrick', 'Kingkiller', 1.0, 'b4',
            json.dumps([{'format': 'MOBI', 'name': 'notw2', 'uncompressed_size': 900000}]),
            'eng', 1, '2026-11-01', '<p>Duplicate edition.</p>',
            6, json.dumps(['Epic Fantasy']), 'DAW', '2007-03-27',
            json.dumps({}), None, None,
        ),
        (
            5, 'Meditations', 'Marcus Aurelius', 'Aurelius, Marcus', None, None, 'b5',
            json.dumps([{'format': 'EPUB', 'name': 'med', 'uncompressed_size': 120000}]),
            'eng', 1, '2026-10-01', '<p>Private stoic reflections of the Roman emperor.</p>',
            None, json.dumps(['History', 'Philosophy']), 'Penguin', '1964-01-01',
            json.dumps({'isbn': '9780140449334'}), None, None,
        ),
    ]
    with store.db() as con:
        con.executemany(
            '''INSERT INTO books(id,title,author,author_sort,series,series_index,path,formats,language,has_cover,added,description,rating,tags,publisher,pubdate,identifiers,want_list,priority_list)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            books,
        )
        con.executemany(
            'INSERT INTO book_search(rowid,title,author,series) VALUES (?,?,?,?)',
            [(b[0], b[1], b[2], b[4] or '') for b in books],
        )
        # Deduplicated catalog_priority omits duplicate id=4, marks id=3 already_owned_audio=1
        con.executemany(
            '''INSERT INTO catalog_priority(book_id,work_key,duplicate_count,tier,score,status,reasons,genre_bucket,assigned_voice,assigned_style,assigned_pace,already_owned_audio,preflight_json,updated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            [
                (1, 'w1', 1, 0, 95.0, 'eligible', '[]', 'scifi_space_opera', 'qwen3-baritone-crisp', 'natural', 1.0, 0, '{}', 1.0),
                (2, 'w2', 1, 0, 98.0, 'eligible', '[]', 'scifi_space_opera', 'qwen3-baritone-crisp', 'natural', 1.0, 0, '{}', 1.0),
                (3, 'w3', 2, 1, 92.0, 'eligible', '[]', 'epic_fantasy', 'qwen3-baritone-deep', 'natural', 1.0, 1, '{}', 1.0),
                (5, 'w5', 1, 1, 88.0, 'eligible', '[]', 'history_nonfiction', 'qwen3-baritone-crisp', 'natural', 1.0, 0, '{}', 1.0),
            ],
        )
        # Community ratings for id=1 (Open Library overrides Calibre 4.0) and id=5 (no Calibre rating, gets OL 4.6)
        con.executemany(
            'INSERT INTO book_ratings(book_id,source,rating_avg,rating_count,pages_median,work_key,fetched_at) VALUES (?,?,?,?,?,?,?)',
            [
                (1, 'openlibrary', 4.45, 520, 624, '/works/OL1W', 1.0),
                (5, 'openlibrary', 4.60, 1400, 136, '/works/OL5W', 1.0),
            ],
        )
        # Mark id=2 as ready in Plex
        con.execute(
            "INSERT INTO jobs(id,kind,book_id,title,author,options,edition_key,status,created,updated) VALUES ('job2','book',2,'Red Rising','Pierce Brown','{}','ek2','ready',1.0,1.0)"
        )


def test_browse_community_ratings_precedence_dedupe_filters_and_sorting(tmp_path, monkeypatch):
    _seed_browse_catalog(tmp_path, monkeypatch)

    # Default dedupe=True returns 4 unique works (omits duplicate id=4)
    res = catalogue.search(dedupe=True)
    assert res['deduped'] is True
    assert res['total'] == 4
    by_id = {b['id']: b for b in res['items']}

    # Community rating takes precedence over Calibre rating on id=1
    assert by_id[1]['display_rating'] == 4.45
    assert by_id[1]['rating_source'] == 'openlibrary'
    assert by_id[1]['rating_count'] == 520
    assert by_id[1]['calibre_rating'] == 4.0
    assert by_id[1]['estimated_hours'] == round(624 / 34.0, 1)
    assert reading_list('want')['label'] in by_id[1]['status_badges']

    # Calibre fallback works cleanly on id=2 and id=3
    assert by_id[2]['display_rating'] == 5.0
    assert by_id[2]['rating_source'] == 'calibre'
    assert 'In Plex' in by_id[2]['status_badges']
    assert 'Owned Audio' in by_id[3]['status_badges']

    # Raw editions toggle reveals duplicate id=4
    raw_res = catalogue.search(dedupe=False)
    assert raw_res['total'] == 5

    # Hide owned audio omits id=2 (In Plex) and id=3 (already_owned_audio)
    unheard = catalogue.search(dedupe=True, hide_owned=True)
    assert {b['id'] for b in unheard['items']} == {1, 5}

    # Series filter sorts in book order (Red Rising #1 before #4)
    ser = catalogue.search(series='Red Rising')
    assert [b['id'] for b in ser['items']] == [2, 1]

    # Genre, length, era, and shelf filters
    assert {b['id'] for b in catalogue.search(genre='epic_fantasy')['items']} == {3}
    assert {b['id'] for b in catalogue.search(length='short')['items']} == {5}
    assert {b['id'] for b in catalogue.search(era='classic')['items']} == {5}
    assert {b['id'] for b in catalogue.search(shelf='want_list')['items']} == {1, 2}
    assert {b['id'] for b in catalogue.search(shelf='in_plex')['items']} == {2}
    assert {b['id'] for b in catalogue.search(shelf='unheard_gems')['items']} == {1, 5}

    # Sort by rating ranks high-vote community 4.60 (id=5) and 4.45 (id=1) cleanly
    by_rating = catalogue.search(sort='rating')['items']
    assert by_rating[0]['id'] in {5, 2}
    assert by_rating[0]['display_rating'] >= 4.45

    # Detailed blurb mode strips HTML cleanly
    detailed = catalogue.search(include_blurb=True)
    assert '<p>' not in detailed['items'][0]['blurb']
    assert len(detailed['items'][0]['blurb']) > 10


def test_browse_api_facets_and_surprise(tmp_path, monkeypatch):
    _seed_browse_catalog(tmp_path, monkeypatch)
    with TestClient(app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        f = client.get('/api/books/facets')
        assert f.status_code == 200
        fdata = f.json()
        assert fdata['deduped'] is True
        assert fdata['shelves']['all'] == 4
        assert fdata['shelves']['want_list'] == 2
        assert fdata['shelves']['in_plex'] == 1
        assert fdata['ratings']['community'] == 2
        assert any(g['id'] == 'scifi_space_opera' and g['count'] == 2 for g in fdata['genres'])

        s = client.get('/api/books/surprise?genre=scifi_space_opera&hide_owned=true')
        assert s.status_code == 200
        assert s.json()['id'] == 1


def test_ratings_enrich_openlibrary_batch_and_google_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'enrich.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        con.executemany(
            'INSERT INTO books(id,title,author,path,formats,identifiers,rating) VALUES (?,?,?,?,?,?,?)',
            [
                (10, 'Dune', 'Frank Herbert', 'p1', '[]', json.dumps({'isbn': '978-0-441-17271-9'}), 10),
                (11, 'Obscure Book', 'Author', 'p2', '[]', json.dumps({'isbn': '9780000000011', 'google': 'G123'}), 0),
            ],
        )

    def fake_fetch(url):
        if 'openlibrary.org' in url:
            return {
                'docs': [
                    {
                        'key': '/works/OL893414W',
                        'isbn': ['9780441172719'],
                        'ratings_average': 4.32,
                        'ratings_count': 469,
                        'number_of_pages_median': 688,
                    }
                ]
            }
        return {
            'id': 'G123',
            'volumeInfo': {'averageRating': 4.1, 'ratingsCount': 85, 'pageCount': 312},
        }

    summary = ratings_enrich.enrich_priority_books(limit=10, delay_seconds=0, google_fallback=True, fetch_json=fake_fetch)
    assert summary['processed'] == 2
    assert summary['matched_ratings'] == 2
    assert summary['matched_pages'] == 2

    with store.db() as con:
        rows = {r['book_id']: dict(r) for r in con.execute('SELECT * FROM book_ratings').fetchall()}
    assert rows[10]['source'] == 'openlibrary' and rows[10]['rating_avg'] == 4.32 and rows[10]['pages_median'] == 688
    assert rows[11]['source'] == 'google' and rows[11]['rating_avg'] == 4.1 and rows[11]['pages_median'] == 312


def test_tag_suggestions_demotion_and_multi_tag_and_filter(tmp_path, monkeypatch):
    _seed_browse_catalog(tmp_path, monkeypatch)
    # Add generic 'Fiction' and a comma-containing tag onto book 1 & 2
    with store.db() as con:
        con.execute("UPDATE books SET tags=? WHERE id=1", (json.dumps(['Fiction', 'Sci-Fi', 'Space Opera', 'War, Future']),))
        con.execute("UPDATE books SET tags=? WHERE id=2", (json.dumps(['Fiction', 'Sci-Fi', 'Space Opera']),))
        con.execute("DELETE FROM book_tags")

    # Empty query demotes 'Fiction' behind rich sub-tags
    top = catalogue.tag_suggestions(query='', dedupe=True)['items']
    tags_order = [x['tag'] for x in top]
    assert 'Space Opera' in tags_order and 'Fiction' in tags_order
    assert tags_order.index('Space Opera') < tags_order.index('Fiction')

    # Typing 'fic' explicitly surfaces Fiction
    typed = [x['tag'] for x in catalogue.tag_suggestions(query='fic', dedupe=True)['items']]
    assert 'Fiction' in typed

    # Multi-tag AND filter (including a tag with a comma!) narrows from 2 books -> 1 book
    assert {b['id'] for b in catalogue.search(tags=['Space Opera'])['items']} == {1, 2}
    assert {b['id'] for b in catalogue.search(tags=['Space Opera', 'War, Future'])['items']} == {1}

    # Co-occurring suggestions exclude already-selected tag and only show compatible tags
    co = [x['tag'] for x in catalogue.tag_suggestions(selected_tags=['Space Opera'], dedupe=True)['items']]
    assert 'Space Opera' not in co
    assert 'War, Future' in co
    assert 'Epic Fantasy' not in co

    # API endpoint accepts repeated ?tag= parameters cleanly
    with TestClient(app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        r = client.get('/api/books/tags?q=war')
        assert r.status_code == 200
        assert any(x['tag'] == 'War, Future' and x['count'] == 1 for x in r.json()['items'])

        r2 = client.get('/api/books?tag=Space+Opera&tag=War%2C+Future')
        assert r2.status_code == 200
        assert [b['id'] for b in r2.json()['items']] == [1]


def test_new_acquisitions_visible_and_future_pubdate_demoted(tmp_path, monkeypatch):
    _seed_browse_catalog(tmp_path, monkeypatch)
    with store.db() as con:
        # id=6 added AFTER catalog_priority (max_id=5), plus id=7 with a bogus future year 3008
        con.executemany(
            '''INSERT INTO books(id,title,author,author_sort,series,series_index,path,formats,language,has_cover,added,description,rating,tags,publisher,pubdate,identifiers,want_list,priority_list,supported)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            [
                (
                    6, 'The AI-Driven Leader', 'Geoff Woods', 'Woods, Geoff', None, None, 'b6',
                    json.dumps([{'format': 'EPUB', 'name': 'ai', 'uncompressed_size': 300000}]),
                    'eng', 1, '2026-11-30', 'Leadership with AI.', None,
                    json.dumps(['tech leader books']), 'Wiley', '2025-12-26', '{}', None, None, 1,
                ),
                (
                    7, 'The Samurai Swordsman', 'Stephen Turnbull', 'Turnbull, Stephen', None, None, 'b7',
                    json.dumps([{'format': 'EPUB', 'name': 'sam', 'uncompressed_size': 300000}]),
                    'eng', 1, '2026-11-29', 'Typo year 3008.', None,
                    json.dumps(['History']), 'Tuttle', '3008-02-20 05:00:00+00:00', '{}', None, None, 1,
                ),
            ],
        )
        con.execute('DELETE FROM book_tags')

    # Both newly acquired books appear under dedupe=True while old duplicate id=4 stays hidden
    res = catalogue.search(sort='newest', dedupe=True)
    ids = [b['id'] for b in res['items']]
    assert 6 in ids and 7 in ids and 4 not in ids
    # Real 2025 pubdate outranks bogus 3008 future pubdate
    assert ids[0] == 6
    assert ids[-1] == 7
    assert next(b for b in res['items'] if b['id'] == 7)['pub_year'] is None

    # Tag picker immediately surfaces tags on newly acquired books
    titems = catalogue.tag_suggestions(query='tech leader', dedupe=True)['items']
    assert any(x['tag'] == 'tech leader books' and x['count'] == 1 for x in titems)


def test_goodreads_primary_audible_fallback_and_thin_upgrade(tmp_path, monkeypatch):
    # Goodreads/Audible are opt-in (undocumented endpoints); this test enables them explicitly.
    monkeypatch.setitem(ratings_enrich.CONFIG, 'ratings_sources', ['goodreads', 'audible', 'openlibrary'])
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'gr_enrich.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        con.executemany(
            'INSERT INTO books(id,title,author,path,formats,identifiers,rating,want_list,supported) VALUES (?,?,?,?,?,?,?,?,?)',
            [
                (20, 'Staff Engineer', 'Will Larson', 'p20', '[]', '{}', 0, 10, 1),
                (21, 'Iron Gold', 'Pierce Brown', 'p21', '[]', json.dumps({'isbn': '9780425285916'}), 0, 10, 1),
                (22, 'Audio Only Gem', 'Jane Doe', 'p22', '[]', '{}', 0, 10, 1),
            ],
        )
        # Seed a thin Open Library rating on book 21 with pages_median=624 that should be upgraded
        con.execute(
            "INSERT INTO book_ratings(book_id,source,rating_avg,rating_count,pages_median,work_key,fetched_at) VALUES (21,'openlibrary',4.5,12,624,'/works/OL1W',1.0)"
        )

    def fake_fetch(url):
        if 'goodreads.com' in url:
            if 'Staff+Engineer' in url:
                return [
                    {'title': 'SUMMARY OF STAFF ENGINEER BY WILL LARSON', 'author': {'name': 'Eddie Freeman'}, 'avgRating': '4.9', 'ratingsCount': 50000, 'bookId': 'bad'},
                    {'title': 'Staff Engineer: Leadership beyond the management track', 'author': {'name': 'Will Larson'}, 'avgRating': '4.19', 'ratingsCount': 11840, 'bookId': '56481725'},
                ]
            if '9780425285916' in url:
                return [
                    {'title': 'Iron Gold (Red Rising Saga, #4)', 'author': {'name': 'Pierce Brown'}, 'avgRating': '4.21', 'ratingsCount': 253597, 'bookId': '255632359'},
                ]
            return []
        if 'api.audible.com' in url:
            if 'Audio+Only+Gem' in url:
                return {
                    'products': [
                        {
                            'asin': 'B0999TEST',
                            'title': 'Audio Only Gem',
                            'authors': [{'name': 'Jane Doe'}],
                            'rating': {'overall_distribution': {'display_average_rating': 4.7, 'num_ratings': 4210}},
                        }
                    ]
                }
            return {'products': []}
        return {'docs': []}

    summary = ratings_enrich.enrich_priority_books(limit=10, delay_seconds=0, fetch_json=fake_fetch)
    assert summary['processed'] == 3
    assert summary['matched_ratings'] == 3

    with store.db() as con:
        rows = {r['book_id']: dict(r) for r in con.execute('SELECT * FROM book_ratings').fetchall()}

    # Book 20 rejected the Summary knockoff and matched Will Larson on Goodreads
    assert rows[20]['source'] == 'goodreads'
    assert rows[20]['rating_avg'] == 4.19
    assert rows[20]['rating_count'] == 11840
    assert rows[20]['upgraded_at'] is not None

    # Book 21 upgraded from thin Open Library (12) to Goodreads (253,597) while preserving pages_median=624
    assert rows[21]['source'] == 'goodreads'
    assert rows[21]['rating_avg'] == 4.21
    assert rows[21]['rating_count'] == 253597
    assert rows[21]['pages_median'] == 624

    # Book 22 fell back cleanly to Audible (Amazon)
    assert rows[22]['source'] == 'audible'
    assert rows[22]['rating_avg'] == 4.7
    assert rows[22]['rating_count'] == 4210

    # Re-selecting candidates skips already-upgraded books
    assert ratings_enrich._select_candidates(limit=10) == []


def test_omnibox_suggest_groups_authors_series_tags_and_titles(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'suggest.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        rows = [(1, 'Dune', 'Frank Herbert', 'Dune Chronicles', '["Science fiction"]'),
                (2, 'Dune Messiah', 'Frank Herbert', 'Dune Chronicles', '["Science fiction"]'),
                (3, 'Mystery Road', 'Jane Doe', None, '["Mystery"]')]
        for bid, title, author, series, tags in rows:
            con.execute("INSERT INTO books(id,title,author,series,path,formats,tags,supported) VALUES (?,?,?,?,?,?,?,1)",
                        (bid, title, author, series, f'p{bid}', '[{"format":"EPUB","name":"x"}]', tags))
            con.execute('INSERT INTO book_search(rowid,title,author,series) VALUES (?,?,?,?)', (bid, title, author, series or ''))
    result = catalogue.suggest('dune')
    assert [s['name'] for s in result['series']] == ['Dune Chronicles'] and result['series'][0]['count'] == 2
    assert [t['title'] for t in result['titles']][:2] == ['Dune', 'Dune Messiah']
    assert catalogue.suggest('frank')['authors'] == [{'name': 'Frank Herbert', 'count': 2}]
    tags_only = catalogue.suggest('#myst')
    assert tags_only['tags'] == [{'tag': 'Mystery', 'count': 1}] and not tags_only['titles'] and not tags_only['authors']
