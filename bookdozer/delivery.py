"""Where finished audiobooks go, selected by config `delivery`.

- "folder" (default): chapter MP3s, cover, metadata.json (Audiobookshelf-compatible) and an optional M4B
  are published atomically into output_root. Any player that watches the folder picks them up.
- "audiobookshelf": as "folder", then (optionally) asks Audiobookshelf to scan its library
  (abs_url + abs_token + abs_library_id).
- "plex": as "folder", then asks Plex to scan and verifies every track was imported before the book is
  marked ready (plex_section + token).

Every mode stages to staging_root first, verifies checksums, then renames into place.
"""
import logging

import requests

from bookdozer import plex_delivery, store
from bookdozer.settings import CONFIG


def mode():
    value = (CONFIG.get('delivery') or 'folder').lower()
    if value not in {'folder', 'audiobookshelf', 'plex'}:
        raise ValueError(f'Unknown delivery mode: {value}')
    return value


def is_plex():
    return mode() == 'plex'


def library_label():
    if is_plex():
        return plex_delivery.status()['library']
    if mode() == 'audiobookshelf':
        return 'Audiobookshelf'
    return CONFIG.get('output_label') or 'Audiobook folder'


def _abs_scan():
    url, token, library = CONFIG.get('abs_url'), CONFIG.get('abs_token'), CONFIG.get('abs_library_id')
    if not (url and token and library):
        return False
    response = requests.post(f"{url.rstrip('/')}/api/libraries/{library}/scan",
                             headers={'Authorization': f'Bearer {token}'}, timeout=15)
    response.raise_for_status()
    return True


def scan(relative):
    """Ask the media server to look at a newly published folder (no-op for plain folders)."""
    if is_plex():
        return plex_delivery.scan(relative)
    if mode() == 'audiobookshelf':
        try:
            _abs_scan()
        except requests.RequestException as exc:
            logging.warning('Audiobookshelf scan request failed: %s', type(exc).__name__)
    return None


def confirm_import(job):
    """True once the book is available to listeners; marks the job ready."""
    if is_plex():
        return plex_delivery.confirm_import(job)
    where = 'Audiobookshelf' if mode() == 'audiobookshelf' else 'your audiobook folder'
    store.update_job(job['id'], status='ready', message=f'Ready in {where}', error=None)
    return True
