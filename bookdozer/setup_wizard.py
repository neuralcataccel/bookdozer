"""In-app setup: read the essentials, test connections, save them, restart to apply.

Settings are written to the active config file (BOOKDOZER_CONFIG, config.local.json or config.json), or, when none
exists, to <runtime_root>/config.json, which Bookdozer reads on the next start. A read-only config (for example a file
mounted :ro in Docker) is reported as managed externally and left untouched.
"""
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import requests

from bookdozer import access
from bookdozer.settings import CONFIG, ENV_PREFIXES, ROOT, RUNTIME, config_path

FIELDS = ('library_type', 'library_root', 'delivery', 'output_root', 'plex_url', 'plex_token', 'plex_section',
          'plex_output_root', 'abs_url', 'abs_token', 'abs_library_id', 'default_voice', 'library_name')
SECRETS = ('plex_token', 'abs_token')
EBOOK_SUFFIXES = {'.epub', '.txt', '.mobi', '.azw3'}


def target_file():
    return config_path() or (RUNTIME / 'config.json')


def _writable(path):
    path = Path(path)
    if path.exists():
        return os.access(path, os.W_OK)
    return os.access(path.parent if path.parent.exists() else ROOT, os.W_OK)


def current():
    values = {k: CONFIG.get(k) for k in FIELDS if k not in SECRETS}
    if CONFIG.get('starter_shelf_active'):
        values['library_root'] = CONFIG.get('configured_library_root') or ''
        values['library_type'] = 'folder'
    target = target_file()
    return {
        'values': values,
        'secrets_set': {k: bool(CONFIG.get(k)) for k in SECRETS},
        'login_enabled': access.AUTH.enabled,
        'config_file': str(target),
        'writable': _writable(target),
        'starter_shelf': bool(CONFIG.get('starter_shelf_active')),
        'in_container': Path('/.dockerenv').exists(),
        'env_overrides': sorted({k for k in FIELDS for p in ENV_PREFIXES if os.environ.get(p + k.upper())}),
    }


def _count_ebooks(root, limit=20000):
    count = 0
    for path in Path(root).rglob('*'):
        if path.suffix.lower() in EBOOK_SUFFIXES:
            count += 1
            if count >= limit:
                break
    return count


def _stored_secret(secret_key, url_key, url):
    """A saved token is only sent back to the server it was saved for (never to a newly typed URL)."""
    saved_url = (CONFIG.get(url_key) or '').rstrip('/')
    return CONFIG.get(secret_key) if saved_url and url == saved_url else None


def test(kind, values):
    """Check one part of the configuration; returns {'ok': bool, 'message': str, ...}."""
    values = values or {}
    try:
        if kind == 'library':
            root = Path(values.get('library_root') or '').expanduser()
            if not str(values.get('library_root') or '').strip() or not root.is_dir():
                return {'ok': False, 'message': f'Folder not found: {root}'}
            if values.get('library_type', 'calibre') == 'calibre':
                db = root / 'metadata.db'
                if not db.is_file():
                    return {'ok': False, 'message': 'No metadata.db here. Pick the Calibre library folder, or choose "Folder of ebooks".'}
                import sqlite3
                con = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
                try:
                    books = con.execute('SELECT count(*) FROM books').fetchone()[0]
                finally:
                    con.close()
                return {'ok': True, 'message': f'Calibre library with {books:,} books.'}
            found = _count_ebooks(root)
            return {'ok': found > 0, 'message': f'Found {found:,} ebook files.' if found else 'No EPUB/TXT/MOBI/AZW3 files found.'}
        if kind == 'output':
            root = Path(values.get('output_root') or '').expanduser()
            if not str(values.get('output_root') or '').strip():
                return {'ok': False, 'message': 'Choose an output folder.'}
            root.mkdir(parents=True, exist_ok=True)
            staging = root / '.bookdozer-staging'
            staging.mkdir(exist_ok=True)
            probe = staging / f'probe-{uuid.uuid4().hex[:8]}'
            probe.write_text('ok', encoding='utf-8')
            final = root / probe.name
            probe.rename(final)  # publication relies on same-filesystem renames
            final.unlink()
            return {'ok': True, 'message': 'Writable, and atomic publishing works.'}
        if kind == 'plex':
            from plexapi.server import PlexServer
            url = (values.get('plex_url') or CONFIG.get('plex_url') or '').rstrip('/')
            token = values.get('plex_token') or _stored_secret('plex_token', 'plex_url', url)
            server = PlexServer(url, token, timeout=8)
            # Audiobook libraries in Plex are music ("artist") libraries.
            sections = [{'id': int(s.key), 'title': s.title, 'type': s.type, 'locations': list(s.locations)}
                        for s in server.library.sections() if s.type == 'artist']
            return {'ok': True, 'message': f'Connected to {server.friendlyName}.', 'sections': sections}
        if kind == 'abs':
            url = (values.get('abs_url') or '').rstrip('/')
            token = values.get('abs_token') or _stored_secret('abs_token', 'abs_url', url)
            if not token:
                return {'ok': False, 'message': 'Enter the Audiobookshelf API token.'}
            response = requests.get(f'{url}/api/libraries', headers={'Authorization': f'Bearer {token}'}, timeout=8,
                                    allow_redirects=False)
            response.raise_for_status()
            libraries = [{'id': x['id'], 'name': x['name'], 'mediaType': x.get('mediaType')}
                         for x in response.json().get('libraries', [])]
            return {'ok': True, 'message': f'Connected; {len(libraries)} libraries.', 'libraries': libraries}
    except Exception as exc:  # report, don't raise: this is a diagnostic endpoint
        return {'ok': False, 'message': f'{type(exc).__name__}: {str(exc)[:200]}'}
    return {'ok': False, 'message': f'Unknown test: {kind}'}


def save(values, username=None, password=None):
    target = target_file()
    if not _writable(target):
        raise PermissionError(f'{target} is read-only (managed outside Bookdozer).')
    saved = json.loads(target.read_text(encoding='utf-8')) if target.is_file() else {}
    for secret, url_key in (('plex_token', 'plex_url'), ('abs_token', 'abs_url')):
        # A stored token belongs to the server it was saved for: never forward it to a new address.
        if url_key in values and not values.get(secret):
            new_url = str(values.get(url_key) or '').rstrip('/')
            if new_url != str(saved.get(url_key) or CONFIG.get(url_key) or '').rstrip('/'):
                saved.pop(secret, None)
    for key in FIELDS:
        if key not in values:
            continue
        value = values[key]
        if key in SECRETS and not value:
            continue  # blank secret field = keep the stored one
        if key == 'plex_section':
            value = int(value) if str(value or '').strip() else None
        saved[key] = value
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(saved, indent=2) + '\n', encoding='utf-8')
    temporary.replace(target)
    if password:
        stored = access.load_settings(environ={})
        access.save_settings(access.credential_settings(username or 'bookdozer', password,
                                                        gateway_token=stored.get('gateway_token')))
    return {'saved': str(target), 'restart_required': True}


def restart(delay=0.8):
    """Replace this process with a fresh one so new settings apply; queued work resumes after restart."""
    def _exec():
        time.sleep(delay)
        os.execv(sys.executable, [sys.executable, '-m', 'bookdozer', *sys.argv[1:]])
    threading.Thread(target=_exec, daemon=True, name='bookdozer-restart').start()
    return {'restarting': True}
