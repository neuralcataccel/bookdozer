import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest
from ebooklib import epub
from fastapi.testclient import TestClient

from bookdozer import catalogue
from bookdozer import plex_delivery
from bookdozer import store
from bookdozer import worker
from bookdozer.extract import html_blocks, read_epub, split_text
from bookdozer.settings import contained


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'jobs.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    # Authentication has independent tests; do not read production family credentials.
    from bookdozer import app
    from bookdozer.access import AccessControl
    monkeypatch.setattr(app, 'AUTH', AccessControl(settings={}))
    monkeypatch.setattr(catalogue,'sync',lambda *a,**kw:None)
    monkeypatch.setattr(worker,'start',lambda:None)
    monkeypatch.setattr(worker,'stop',lambda:None)
    return tmp_path


def test_splitter_keeps_every_word_and_punctuation():
    text = ('Dr. Smith waited. “Why now?” she asked.\n\nThe answer was 42. ' * 50).strip()
    parts = split_text(text)
    assert max(map(len, parts)) <= 360
    assert ' '.join(parts) == re.sub(r'\s+', ' ', text)


def test_notes_are_optional_without_losing_surrounding_text():
    html = '<html><body><p>First sentence.<a epub:type="noteref">1</a> Second sentence.</p><aside epub:type="footnote"><p>A note.</p></aside><p>Final paragraph.</p></body></html>'
    _, without = html_blocks(html, skip_notes=True)
    _, with_notes = html_blocks(html, skip_notes=False)
    assert without == ['First sentence. Second sentence.', 'Final paragraph.']
    assert any('A note.' in b for b in with_notes)


def test_epub_follows_spine_and_skips_only_identified_frontmatter(tmp_path):
    book = epub.EpubBook()
    book.set_identifier('test')
    book.set_title('Test Book')
    book.set_language('en')
    title = epub.EpubHtml(title='Title Page', file_name='front.xhtml')
    title.content = '<p>A Test Book</p>'
    second = epub.EpubHtml(title='Second', file_name='two.xhtml')
    second.content = '<h1>Second chapter</h1><p>This comes second.</p>'
    first = epub.EpubHtml(title='First', file_name='one.xhtml')
    first.content = '<h1>First chapter</h1><p>This comes first.</p>'
    for item in [title, second, first]:
        book.add_item(item)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.toc = [epub.Link('front.xhtml', 'Title Page', 'front'), epub.Link('one.xhtml', 'First chapter', 'first'), epub.Link('two.xhtml', 'Second chapter', 'second')]
    book.spine = [title, first, second]
    path = tmp_path / 'test.epub'
    epub.write_epub(str(path), book)
    chapters = read_epub(path)
    assert [c['title'] for c in chapters] == ['First chapter', 'Second chapter']
    assert len(read_epub(path, skip_frontmatter=False)) == 3


def test_catalog_cannot_escape_library(tmp_path, monkeypatch):
    monkeypatch.setattr(catalogue, 'LIBRARY', tmp_path)
    monkeypatch.setattr(catalogue, 'raw', lambda bid: {'path': '../other', 'formats': json.dumps([{'format':'EPUB','name':'secret'}])})
    with pytest.raises(ValueError, match='outside'):
        catalogue.source_file(1)
    with pytest.raises(ValueError):
        contained(tmp_path, tmp_path.parent / 'private.txt')


def test_queue_deduplicates_and_recovers_interrupted_work(isolated_store):
    b = {'id': 1, 'title': 'A book', 'author': 'An author'}
    a = store.create_job('book', b, {'voice':'af_heart'}, 'edition')
    same = store.create_job('book', b, {'voice':'af_heart'}, 'edition')
    assert a['id'] == same['id']
    running = store.claim_next()
    assert running['status'] == 'running'
    store.update_job(a['id'], done_chunks=5, total_chunks=12)
    store.recover()
    recovered = store.get_job(a['id'])
    assert recovered['status'] == 'queued'
    assert recovered['done_chunks'] == 5


def test_preview_gets_priority_between_books(isolated_store):
    b = {'id':1,'title':'Book','author':'Author'}
    store.create_job('book', b, {}, 'book-edition')
    preview = store.create_job('preview', b, {}, 'preview-edition')
    assert store.claim_next()['id'] == preview['id']


def test_running_extraction_upgrade_preserves_job_and_deduplicates(isolated_store):
    book = {'id':1,'title':'Book','author':'Author'}
    old = store.create_job('book', book, {}, 'old-plan')
    store.claim_next()
    store.rekey_running_job(old['id'], 'old-plan', 'new-plan')
    assert store.create_job('book', book, {}, 'new-plan')['id'] == old['id']
    with pytest.raises(ValueError, match='changed'):
        store.rekey_running_job(old['id'], 'old-plan', 'another-plan')


def test_extraction_upgrade_cannot_collide_with_another_edition(isolated_store):
    book = {'id':1,'title':'Book','author':'Author'}
    old = store.create_job('book', book, {}, 'old-plan')
    store.claim_next()
    store.create_job('book', book, {}, 'new-plan')
    with pytest.raises(ValueError, match='Another conversion'):
        store.rekey_running_job(old['id'], 'old-plan', 'new-plan')
    assert store.get_job(old['id'])['edition_key'] == 'old-plan'


def test_never_marks_ready_until_all_chapters_are_in_plex(isolated_store, monkeypatch):
    root = isolated_store / 'output'
    root.mkdir()
    manifest = {'relative_folder':'Author/Book','tracks':[{'file':'001.mp3'},{'file':'002.mp3'}],'album_title':'A Book','summary':'A summary'}
    (root / 'bookdozer.json').write_text(json.dumps(manifest))
    j = store.create_job('book', {'id':1,'title':'Book','author':'Author'}, {}, 'edition')
    store.update_job(j['id'],status='awaiting_plex',output_path=str(root))
    monkeypatch.setattr(plex_delivery,'indexed_tracks',lambda folder, **kw:[(1,2,str(Path(folder)/'001.mp3'))])
    connect = Mock()
    monkeypatch.setattr(plex_delivery,'connect',connect)
    assert not plex_delivery.confirm_import(store.get_job(j['id']))
    assert store.get_job(j['id'])['status'] == 'awaiting_plex'
    connect.return_value.fetchItem.assert_not_called()
    folder = plex_delivery.plex_path(Path('Author/Book'))
    monkeypatch.setattr(plex_delivery,'indexed_tracks',lambda ignored, **kw:[(1,2,str(Path(folder)/'001.mp3')),(3,2,str(Path(folder)/'002.mp3'))])
    server = Mock(machineIdentifier='test-server')
    connect.return_value = server
    assert plex_delivery.confirm_import(store.get_job(j['id']))
    assert store.get_job(j['id'])['status'] == 'ready'
    server.fetchItem.return_value.editTitle.assert_called_once_with('A Book [TTS]')


def test_web_rejects_cross_site_and_untrusted_hosts(isolated_store, monkeypatch):
    from bookdozer import app
    monkeypatch.setattr(catalogue,'sync',lambda *a,**kw: None)
    monkeypatch.setattr(worker,'start',lambda: None)
    monkeypatch.setattr(worker,'stop',lambda: None)
    with TestClient(app.app,base_url='http://localhost:8787',client=('127.0.0.1',50000)) as client:
        config = client.get('/api/config')
        assert config.status_code == 200
        csrf = config.json()['csrf']
        assert client.post('/api/previews',json={}).status_code == 403
        assert client.post('/api/previews',json={},headers={'X-Bookdozer-Token':csrf,'Origin':'https://example.com'}).status_code == 403
        assert client.get('/api/config',headers={'Host':'evil.example'}).status_code == 400
        assert client.post('/api/previews',json={'voice':'imaginary'},headers={'X-Bookdozer-Token':csrf}).status_code == 422
        assert client.post('/api/previews',json={'pace':9},headers={'X-Bookdozer-Token':csrf}).status_code == 422


def test_web_rejects_non_lan_clients(isolated_store):
    from bookdozer import app
    with TestClient(app.app,base_url='http://localhost:8787',client=('203.0.113.1',50000)) as client:
        assert client.get('/api/config').status_code == 403


def test_layered_config_defaults_file_and_environment(tmp_path):
    from bookdozer.settings import load_config
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'runtime_root': str(tmp_path / 'rt'), 'reading_lists': {'want': {'label': 'Queue'}}}), encoding='utf-8')
    config = load_config(path, environ={'BOOKDOZER_PORT': '9000', 'BOOKDOZER_ALLOWED_HOSTS': 'a.lan, b.lan',
                                        'BOOKDOZER_CONTEXTUAL_PAUSES': 'false', 'BOOKDOZER_PASSWORD': 'not-config'})
    assert config['port'] == 9000 and config['contextual_pauses'] is False
    assert config['allowed_hosts'] == ['a.lan', 'b.lan'] and 'password' not in config
    assert config['output_root'] == str(tmp_path / 'rt' / 'audiobooks')
    assert config['staging_root'].endswith('.bookdozer-staging')
    assert config['reading_lists']['want'] == {'column': 'want_to_read', 'label': 'Queue'}
    assert config['ratings_sources'] == ['openlibrary'] and config['gpu_guard'] == {'type': 'none'}


def test_host_allowlist_accepts_ip_literals_and_configured_names(monkeypatch):
    from bookdozer import app
    monkeypatch.setattr(app, 'HOSTS', {'localhost', 'books.lan'})
    assert app.host_allowed('books.lan') and app.host_allowed('192.168.1.20') and app.host_allowed('[::1]')
    assert not app.host_allowed('evil.example') and not app.host_allowed(None)
    monkeypatch.setattr(app, 'HOSTS', {'*'})
    monkeypatch.setattr(app.AUTH, 'enabled', False)
    assert not app.host_allowed('anything.example') and app.host_allowed('10.1.2.3')
    monkeypatch.setattr(app.AUTH, 'enabled', True)
    assert app.host_allowed('anything.example')


def test_password_from_environment_is_hashed_and_verifies(tmp_path):
    import base64
    from bookdozer import access
    settings = access.load_settings(tmp_path / 'missing.json', environ={'BOOKDOZER_PASSWORD': 's3cret'})
    assert settings['username'] == 'bookdozer' and 's3cret' not in json.dumps(settings)
    control = access.AccessControl(settings=settings)
    good = 'Basic ' + base64.b64encode(b'bookdozer:s3cret').decode()
    bad = 'Basic ' + base64.b64encode(b'bookdozer:nope').decode()
    assert control.enabled and control.authenticated(good) and not control.authenticated(bad)


def test_setup_state_reports_progress_and_failures(monkeypatch):
    from bookdozer import setup_state
    monkeypatch.setattr(setup_state, '_STATE', {'tasks': {}, 'started': None})
    setup_state._set('models', state='running', done=50, total=200, message='Downloading')
    snap = setup_state.snapshot()
    assert snap['busy'] is True and snap['tasks']['models']['done'] == 50
    setup_state._set('models', state='failed', message='boom')
    assert setup_state.snapshot()['busy'] is False


def test_starter_shelf_activates_only_for_an_empty_library(tmp_path):
    from bookdozer.settings import _library_is_empty
    assert _library_is_empty(tmp_path / 'missing')
    (tmp_path / 'lib').mkdir()
    assert _library_is_empty(tmp_path / 'lib')
    (tmp_path / 'lib' / 'Book.epub').write_bytes(b'x')
    assert not _library_is_empty(tmp_path / 'lib')
    (tmp_path / 'cal').mkdir()
    (tmp_path / 'cal' / 'metadata.db').write_bytes(b'x')
    assert not _library_is_empty(tmp_path / 'cal')


def test_legacy_booksmith_names_still_work(tmp_path):
    from bookdozer.settings import load_config, manifest_path, env
    path = tmp_path / 'config.json'
    path.write_text('{}', encoding='utf-8')
    config = load_config(path, environ={'BOOKSMITH_PORT': '9001', 'BOOKSMITH_LIBRARY_NAME': 'Old', 'BOOKDOZER_LIBRARY_NAME': 'New'})
    assert config['port'] == 9001 and config['library_name'] == 'New'
    assert env('PASSWORD', {'BOOKSMITH_PASSWORD': 'x'}) == 'x' and env('PASSWORD', {'BOOKDOZER_PASSWORD': 'y', 'BOOKSMITH_PASSWORD': 'x'}) == 'y'
    folder = tmp_path / 'edition'
    folder.mkdir()
    assert manifest_path(folder).name == 'bookdozer.json'
    (folder / 'booksmith.json').write_text('{}', encoding='utf-8')
    assert manifest_path(folder).name == 'booksmith.json'
    (folder / 'bookdozer.json').write_text('{}', encoding='utf-8')
    assert manifest_path(folder).name == 'bookdozer.json'


def test_image_defaults_sit_between_builtin_defaults_and_the_config_file(tmp_path):
    import json as _json
    from bookdozer.settings import load_config
    defaults = tmp_path / 'defaults.json'
    defaults.write_text(_json.dumps({'library_root': '/books', 'port': 8787, 'host': '0.0.0.0'}), encoding='utf-8')
    cfg = tmp_path / 'config.json'
    cfg.write_text(_json.dumps({'library_root': '/mybooks'}), encoding='utf-8')
    config = load_config(cfg, environ={'BOOKDOZER_DEFAULTS_FILE': str(defaults), 'BOOKDOZER_PORT': '9002'})
    assert config['library_root'] == '/mybooks' and config['host'] == '0.0.0.0' and config['port'] == 9002
    assert 'defaults_file' not in config
