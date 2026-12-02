import json

from bookdozer import access, setup_wizard


def test_library_and_output_tests(tmp_path):
    lib = tmp_path / 'books'
    lib.mkdir()
    assert setup_wizard.test('library', {'library_type': 'folder', 'library_root': str(lib)})['ok'] is False
    (lib / 'A.epub').write_bytes(b'x')
    assert setup_wizard.test('library', {'library_type': 'folder', 'library_root': str(lib)})['message'] == 'Found 1 ebook files.'
    assert setup_wizard.test('library', {'library_type': 'calibre', 'library_root': str(lib)})['ok'] is False
    out = setup_wizard.test('output', {'output_root': str(tmp_path / 'out')})
    assert out['ok'] and not any((tmp_path / 'out').glob('probe-*'))
    assert setup_wizard.test('nope', {})['ok'] is False


def test_save_merges_into_config_keeps_secrets_and_sets_login(tmp_path, monkeypatch):
    target = tmp_path / 'config.json'
    target.write_text(json.dumps({'plex_token': 'keep-me', 'port': 9000}), encoding='utf-8')
    monkeypatch.setattr(setup_wizard, 'target_file', lambda: target)
    monkeypatch.setattr(access, 'default_path', lambda: tmp_path / 'access.json')
    result = setup_wizard.save({'library_type': 'folder', 'library_root': '/books', 'plex_token': '', 'plex_section': '5',
                                'unknown_key': 'ignored'}, username='me', password='pw')
    saved = json.loads(target.read_text(encoding='utf-8'))
    assert result['restart_required'] and saved['plex_token'] == 'keep-me' and saved['port'] == 9000
    assert saved['library_root'] == '/books' and saved['plex_section'] == 5 and 'unknown_key' not in saved
    stored = json.loads((tmp_path / 'access.json').read_text(encoding='utf-8'))
    assert stored['username'] == 'me' and 'pw' not in json.dumps(stored)


def test_save_refuses_read_only_config(tmp_path, monkeypatch):
    target = tmp_path / 'config.json'
    target.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(setup_wizard, 'target_file', lambda: target)
    monkeypatch.setattr(setup_wizard, '_writable', lambda path: False)
    import pytest
    with pytest.raises(PermissionError):
        setup_wizard.save({'library_root': '/x'})


def test_stored_tokens_are_only_sent_to_their_saved_server(monkeypatch):
    monkeypatch.setitem(setup_wizard.CONFIG, 'abs_url', 'http://abs.lan')
    monkeypatch.setitem(setup_wizard.CONFIG, 'abs_token', 'secret')
    assert setup_wizard._stored_secret('abs_token', 'abs_url', 'http://abs.lan') == 'secret'
    assert setup_wizard._stored_secret('abs_token', 'abs_url', 'http://attacker.example') is None
    seen = []
    monkeypatch.setattr(setup_wizard.requests, 'get', lambda *a, **k: seen.append(k) or (_ for _ in ()).throw(RuntimeError('x')))
    result = setup_wizard.test('abs', {'abs_url': 'http://attacker.example'})
    assert result['ok'] is False and not seen


def test_changing_a_server_address_drops_its_stored_token(tmp_path, monkeypatch):
    target = tmp_path / 'config.json'
    target.write_text(json.dumps({'plex_url': 'http://plex:32400', 'plex_token': 'plex-secret',
                                  'abs_url': 'http://abs', 'abs_token': 'abs-secret'}), encoding='utf-8')
    monkeypatch.setattr(setup_wizard, 'target_file', lambda: target)
    setup_wizard.save({'plex_url': 'http://plex:32400/', 'plex_token': '', 'abs_url': 'http://elsewhere.example', 'abs_token': ''})
    saved = json.loads(target.read_text(encoding='utf-8'))
    assert saved['plex_token'] == 'plex-secret'  # same server: token kept
    assert 'abs_token' not in saved and saved['abs_url'] == 'http://elsewhere.example'
    setup_wizard.save({'abs_url': 'http://other.example', 'abs_token': 'new-token'})
    assert json.loads(target.read_text(encoding='utf-8'))['abs_token'] == 'new-token'
