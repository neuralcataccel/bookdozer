from pathlib import Path

from ebooklib import epub

from bookdozer import catalog_rank as cr
from bookdozer import store
def test_deduplication_collapses_variants_and_prefers_epub_with_merged_signals():
    books = [
        {'id': 1, 'title': 'Where the Crawdads Sing', 'author': 'Delia Owens', 'author_sort': 'Owens, Delia',
         'formats': [{'format': 'MOBI', 'uncompressed_size': 500_000}], 'language': 'eng', 'has_cover': 1,
         'tags': ['Fiction'], 'identifiers': {}, 'rating': 10, 'want_list': None, 'priority_list': None},
        {'id': 2, 'title': 'Where the Crawdads Sing (2018)', 'author': 'Delia Owens', 'author_sort': 'Owens, Delia',
         'formats': [{'format': 'EPUB', 'uncompressed_size': 620_000}], 'language': 'eng', 'has_cover': 1,
         'tags': ['Mystery'], 'identifiers': {'isbn': '9780735219090'}, 'rating': None, 'want_list': 8, 'priority_list': None},
        {'id': 3, 'title': 'The Electrical Code Manual', 'author': 'Mike Holt', 'author_sort': 'Holt, Mike',
         'formats': [{'format': 'PDF', 'uncompressed_size': 9_000_000}], 'language': 'eng', 'has_cover': 1,
         'tags': ['Reference'], 'identifiers': {}, 'rating': None, 'want_list': 10, 'priority_list': None},
        {'id': 4, 'title': 'El Quijote', 'author': 'Cervantes', 'author_sort': 'Cervantes',
         'formats': [{'format': 'EPUB', 'uncompressed_size': 700_000}], 'language': 'spa', 'has_cover': 1,
         'tags': ['Classics'], 'identifiers': {}, 'rating': 10, 'want_list': None, 'priority_list': None},
        {'id': 5, 'title': 'Master and Commander', 'author': "Patrick O'Brian", 'author_sort': "O'Brian, Patrick",
         'series': 'Aubrey-Maturin', 'series_index': 1.0,
         'formats': [{'format': 'EPUB', 'uncompressed_size': 600_000}], 'language': 'eng', 'has_cover': 1,
         'tags': ['Sea Stories', 'Historical'], 'identifiers': {'isbn': '9780393307054'}, 'rating': 10,
         'want_list': None, 'priority_list': None},
    ]
    res = cr.rank_catalog(books, owned_audio_titles={'master and commander'})
    assert res['stats']['raw_records'] == 5
    assert res['stats']['unique_works'] == 4
    assert res['stats']['duplicates_collapsed'] == 1

    by_id = {r['book_id']: r for r in res['ranked']}
    # EPUB id=2 won canonical slot and inherited want_list=8 and Rating=10 from duplicate group!
    assert 2 in by_id and 1 not in by_id
    assert by_id[2]['duplicate_count'] == 2
    assert by_id[2]['tier'] == 0
    assert 'want_list:8' in by_id[2]['reasons']
    assert 'rating:5star' in by_id[2]['reasons']

    # PDF-only manual and Spanish book quarantined even if listed/rated.
    assert by_id[3]['status'] == 'quarantine:unsupported_format'
    assert by_id[4]['status'] == 'quarantine:non_english'

    # Master and Commander is eligible, assigned seafaring voice, and flagged already_owned_audio (not deleted!).
    assert by_id[5]['status'] == 'eligible'
    assert by_id[5]['already_owned_audio'] == 1
    assert by_id[5]['genre_bucket'] == 'seafaring_adventure'
    assert by_id[5]['assigned_voice'] == 'am_michael'


def test_preflight_catches_bad_ocr_and_passes_clean_prose(tmp_path, monkeypatch):
    monkeypatch.setattr('bookdozer.extract.WORK', tmp_path)
    clean_epub = tmp_path / 'clean.epub'
    book = epub.EpubBook()
    book.set_identifier('clean')
    book.set_title('Clean Novel')
    book.set_language('en')
    prose = ('The wind blew steadily across the harbor while the ship prepared for departure before sunrise. ' * 40)
    c1 = epub.EpubHtml(title='Chapter 1', file_name='c1.xhtml')
    c1.content = f'<h1>Chapter 1</h1><p>{prose}</p>'
    c2 = epub.EpubHtml(title='Chapter 2', file_name='c2.xhtml')
    c2.content = f'<h1>Chapter 2</h1><p>{prose}</p>'
    book.add_item(c1); book.add_item(c2); book.add_item(epub.EpubNcx()); book.add_item(epub.EpubNav())
    book.toc = [epub.Link('c1.xhtml', 'Chapter 1', 'c1'), epub.Link('c2.xhtml', 'Chapter 2', 'c2')]
    book.spine = [c1, c2]
    epub.write_epub(str(clean_epub), book)

    good = cr.preflight_book(clean_epub)
    assert good['passed'] is True
    assert good['chapters'] == 2
    assert good['estimated_hours'] > 0

    bad_txt = tmp_path / 'tables.txt'
    bad_txt.write_text(('12345 67890 44321 99812 | 55.2% | 0x4F2A | 987654321\n' * 200), encoding='utf-8')
    bad = cr.preflight_book(bad_txt)
    assert bad['passed'] is False
    assert 'heavy_numeric_tables' in bad['flags']


def test_persist_ranking_stores_priority_and_preserves_manual_series_cast(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'test.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        con.execute("INSERT INTO series_voice_cast VALUES ('first law','First Law','dark_fantasy_horror','am_echo','unhurried',0.95,'manual',0)")
    books = [{
        'id': 10, 'title': 'The Blade Itself', 'author': 'Joe Abercrombie', 'author_sort': 'Abercrombie, Joe',
        'series': 'First Law', 'series_index': 1.0,
        'formats': [{'format': 'EPUB', 'uncompressed_size': 900_000}], 'language': 'eng', 'has_cover': 1,
        'tags': ['Dark Fantasy'], 'identifiers': {'isbn': '9780575079793'}, 'rating': 10, 'want_list': None, 'priority_list': None,
    }]
    res = cr.rank_catalog(books)
    cr.persist_ranking(res)
    with store.db() as con:
        row = con.execute('SELECT * FROM catalog_priority WHERE book_id=10').fetchone()
        sc = con.execute("SELECT * FROM series_voice_cast WHERE series_key='first law'").fetchone()
    assert row['tier'] == 1 and row['assigned_voice'] == 'am_onyx'
    # Manual series cast was NOT overwritten by auto persist!
    assert sc['source'] == 'manual' and sc['voice_id'] == 'am_echo'


def test_persist_ranking_records_work_members_and_shares_ratings_across_editions(tmp_path, monkeypatch):
    from bookdozer import catalogue
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'works.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        for bid in (10, 11, 12):
            con.execute("INSERT INTO books(id,title,author,path,formats,supported) VALUES (?,?,?,?,?,1)",
                        (bid, 'Basic Economics' if bid < 12 else 'Other Book', 'Thomas Sowell', f'p{bid}', '[]'))
        # The rating lives on edition 10; edition 11 is the canonical one shown in the catalog.
        con.execute("INSERT INTO book_ratings(book_id,source,rating_avg,rating_count,fetched_at) VALUES (10,'goodreads',4.37,15154,1)")
    ranked = [
        {'book_id': 11, 'work_key': 'basic economics|sowell', 'member_ids': [10, 11], 'duplicate_count': 2, 'tier': 1,
         'score': 50, 'status': 'eligible', 'reasons': [], 'genre_bucket': 'history_nonfiction', 'assigned_voice': 'am_michael',
         'assigned_style': 'natural', 'assigned_pace': 1.0, 'already_owned_audio': 0},
        {'book_id': 12, 'work_key': 'other book|sowell', 'member_ids': [12], 'duplicate_count': 1, 'tier': 2,
         'score': 10, 'status': 'eligible', 'reasons': [], 'genre_bucket': 'history_nonfiction', 'assigned_voice': 'am_michael',
         'assigned_style': 'natural', 'assigned_pace': 1.0, 'already_owned_audio': 0},
    ]
    result = {'ranked': ranked, 'series_casts': {}, 'stats': {}}
    cr.persist_ranking(result)
    assert result['stats']['ratings_propagated'] == 1
    with store.db() as con:
        row = con.execute('SELECT source, rating_avg, rating_count FROM book_ratings WHERE book_id=11').fetchone()
        assert tuple(row) == ('goodreads', 4.37, 15154)
        assert {r[0]: r[1] for r in con.execute('SELECT book_id, canonical_id FROM work_members')} == {10: 11, 11: 11, 12: 12}
    counts = catalogue.counts()
    assert counts['total'] == 3 and counts['unique_works'] == 2 and counts['unique_supported'] == 2
    assert catalogue.ranking_stale() is False
