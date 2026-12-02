import json

from ebooklib import epub

from bookdozer import catalogue, delivery, folder_library, store


def make_epub(path, title, author, series=None):
    book = epub.EpubBook()
    book.set_identifier('urn:isbn:9780140447095')
    book.set_title(title)
    book.set_language('en')
    book.add_author(author)
    book.add_metadata('DC', 'subject', 'Fables')
    if series:
        book.add_metadata(None, 'meta', '', {'name': 'calibre:series', 'content': series})
        book.add_metadata(None, 'meta', '', {'name': 'calibre:series_index', 'content': '2'})
    chapter = epub.EpubHtml(title='One', file_name='one.xhtml', lang='en')
    chapter.content = '<h1>One</h1><p>Once upon a time there was a fox.</p>'
    book.add_item(chapter)
    book.toc = [chapter]
    book.spine = ['nav', chapter]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    path.parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(path), book)


def test_folder_library_indexes_epub_metadata_and_keeps_ids_stable(tmp_path, monkeypatch):
    library = tmp_path / 'library'
    make_epub(library / 'Aesop' / 'Fables.epub', 'Fables', 'Aesop', series='Classics')
    (library / 'Jane Doe - Short Story.txt').write_text('A short story.\n\nThe end.', encoding='utf-8')
    (library / '.hidden' / 'skip.epub').parent.mkdir(parents=True)
    (library / '.hidden' / 'skip.epub').write_bytes(b'not a book')
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'db.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(folder_library, 'LIBRARY', library)
    monkeypatch.setattr(catalogue, 'LIBRARY', library)
    monkeypatch.setitem(catalogue.CONFIG, 'library_type', 'folder')
    store.init()
    catalogue.sync(force=True)
    with store.db() as con:
        rows = {r['title']: dict(r) for r in con.execute('SELECT * FROM books')}
    assert set(rows) == {'Fables', 'Short Story'}
    fables = rows['Fables']
    assert fables['author'] == 'Aesop' and fables['series'] == 'Classics' and fables['series_index'] == 2.0
    assert json.loads(fables['identifiers']) == {'isbn': '9780140447095'} and fables['supported'] == 1
    assert rows['Short Story']['author'] == 'Jane Doe' and rows['Short Story']['path'] == ''
    assert catalogue.source_file(fables['id']) == library / 'Aesop' / 'Fables.epub'
    assert catalogue.source_file(rows['Short Story']['id']) == library / 'Jane Doe - Short Story.txt'
    # Adding a book later keeps existing ids.
    make_epub(library / 'Zed.epub', 'Zed', 'Someone')
    catalogue.sync(force=True)
    with store.db() as con:
        after = {r['title']: r['id'] for r in con.execute('SELECT id, title FROM books')}
    assert after['Fables'] == fables['id'] and after['Short Story'] == rows['Short Story']['id']


def test_folder_delivery_marks_ready_without_a_media_server(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'db.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setitem(delivery.CONFIG, 'delivery', 'folder')
    store.init()
    job = store.create_job('book', {'id': 1, 'title': 'T', 'author': 'A'}, {'voice': 'am_michael'}, 'k')
    store.update_job(job['id'], status='awaiting_plex')
    assert delivery.scan('A/T') is None
    assert delivery.confirm_import(store.get_job(job['id'])) is True
    assert store.get_job(job['id'])['status'] == 'ready'
    assert delivery.library_label() == 'Audiobook folder'
