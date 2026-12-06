import json
import logging
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from bookdozer import store
from bookdozer.settings import CONFIG, RUNTIME, manifest_path


def enabled():
    return CONFIG.get('delivery') == 'plex' and CONFIG.get('plex_section') is not None


def plex_token():
    """Token from config/BOOKDOZER_PLEX_TOKEN, else (Windows, local plex_url only) the local server's registry entry. Never persisted."""
    token = CONFIG.get('plex_token')
    if token:
        return token
    from urllib.parse import urlsplit
    if urlsplit(CONFIG.get('plex_url') or '').hostname not in {'localhost', '127.0.0.1', '::1'}:
        raise RuntimeError('Set plex_token (or BOOKDOZER_PLEX_TOKEN) to deliver to Plex.')
    try:
        import winreg  # the local server's own token, only ever sent back to that local server
    except ImportError:
        raise RuntimeError('Set plex_token (or BOOKDOZER_PLEX_TOKEN) to deliver to Plex.') from None
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Plex, Inc.\Plex Media Server') as key:
        return winreg.QueryValueEx(key, 'PlexOnlineToken')[0]


def connect():
    from plexapi.server import PlexServer
    return PlexServer(CONFIG['plex_url'], plex_token(), timeout=12)


def _is_windows_path(path):
    text = str(path or '')
    return '\\' in text or (len(text) > 1 and text[1] == ':') or text.startswith('//')


def _windows_paths():
    """Plex reports paths in its own OS's form; infer it from plex_output_root."""
    return _is_windows_path(CONFIG.get('plex_output_root'))


def _sep(path=None):
    windows = _is_windows_path(path) if path is not None else _windows_paths()
    return '\\' if windows else '/'


def normalized(path):
    """Comparable form of a Plex path: Windows-style paths compare case-insensitively with backslashes."""
    text = str(path)
    if _is_windows_path(text):
        return text.replace('/', '\\').rstrip('\\').casefold()
    return text.rstrip('/')


def ensure_location():
    Path(CONFIG['output_root']).mkdir(parents=True, exist_ok=True)
    Path(CONFIG['staging_root']).mkdir(parents=True, exist_ok=True)
    server = connect()
    section = server.library.sectionByID(CONFIG['plex_section'])
    target = normalized(CONFIG['plex_output_root']) if not _windows_paths() else CONFIG['plex_output_root'].replace('/', '\\')
    if normalized(target) not in [normalized(x) for x in section.locations]:
        backup = RUNTIME / 'data' / f'plex-library-before-{int(time.time())}.json'
        backup.write_text(json.dumps({'section': section.key, 'title': section.title, 'agent': section.agent, 'locations': section.locations}, indent=2), encoding='utf-8')
        section.edit(name=section.title, type=section.type, scanner=section.scanner, language=section.language, location=[*section.locations, target])
        actual = next(x for x in server.query('/library/sections') if x.attrib.get('key') == str(CONFIG['plex_section']))
        if normalized(target) not in [normalized(x.attrib['path']) for x in actual.findall('Location')]:
            raise RuntimeError('Plex did not retain the generated-audiobook folder.')
    store.set_meta('plex_connected', '1')
    store.set_meta('plex_library_name', section.title)
    return {'library': section.title, 'locations': section.locations, 'server': server.friendlyName}


def join(folder, name):
    return str(folder).rstrip('/\\') + _sep(folder) + name


def plex_path(relative):
    path = str(CONFIG['plex_output_root']).rstrip('/\\') + '/' + str(relative).replace('\\', '/')
    return path.replace('/', '\\') if _windows_paths() else path


def _tracks_from_container(container, prefix):
    rows = []
    for track in list(container):
        if track.get('type') != 'track':
            continue
        for part in track.findall('./Media/Part'):
            path = part.get('file', '')
            if normalized(path).startswith(prefix):
                if not track.get('ratingKey') or not track.get('parentRatingKey'):
                    raise RuntimeError('Plex returned an incomplete track identity.')
                rows.append((track.get('ratingKey'), track.get('parentRatingKey'), path))
    return rows


def _fast_indexed_tracks(folder, server):
    """Fast-path lookup on large libraries via recentlyAdded albums before falling back to full scan."""
    try:
        from plexapi.server import PlexServer
        if not isinstance(server, PlexServer):
            return None
    except Exception:
        return None
    prefix = normalized(folder) + _sep(folder)
    sec_id = CONFIG['plex_section']
    try:
        recent = server.query(f"/library/sections/{sec_id}/recentlyAdded?type=9&X-Plex-Container-Start=0&X-Plex-Container-Size=60")
        rows = []
        for album_el in list(recent):
            akey = album_el.get('ratingKey')
            if not akey:
                continue
            children = server.query(f"/library/metadata/{akey}/children")
            found = _tracks_from_container(children, prefix)
            if found:
                rows.extend(found)
        if rows:
            return rows
    except Exception:
        logging.debug('Fast recentlyAdded Plex lookup failed; falling back to full scan', exc_info=True)
    return None


def indexed_tracks(folder, server=None, page_size=250):
    """Find exact media-part paths through Plex's paginated, section-scoped API."""
    server = server or connect()
    fast = _fast_indexed_tracks(folder, server)
    if fast:
        return fast
    prefix = normalized(folder) + _sep(folder)
    rows, start = [], 0
    while True:
        params = urlencode({'type': 10, 'includeMedia': 1,
                            'X-Plex-Container-Start': start,
                            'X-Plex-Container-Size': page_size})
        container = server.query(f"/library/sections/{CONFIG['plex_section']}/all?{params}")
        if int(container.get('offset', start)) != start:
            raise RuntimeError('Plex returned an unexpected page offset.')
        tracks = list(container)
        for track in tracks:
            if track.get('type') != 'track':
                continue
            for part in track.findall('./Media/Part'):
                path = part.get('file', '')
                if normalized(path).startswith(prefix):
                    if not track.get('ratingKey') or not track.get('parentRatingKey'):
                        raise RuntimeError('Plex returned an incomplete track identity.')
                    rows.append((track.get('ratingKey'), track.get('parentRatingKey'), path))
        start += len(tracks)
        total = container.get('totalSize')
        if total is not None:
            if start >= int(total):
                break
            if not tracks:
                raise RuntimeError('Plex returned an incomplete track listing.')
        elif len(tracks) < page_size:
            break
        if start > 1_000_000:
            raise RuntimeError('Plex track listing exceeded the verification limit.')
    return rows


def scan(relative):
    server = connect()
    server.library.sectionByID(CONFIG['plex_section']).update(path=plex_path(relative))


def apply_tts_metadata(album, manifest):
    """Apply and lock Bookdozer TTS title, labels, collection, genre, and Audnexus narrator Style on Plex."""
    from bookdozer import abs_metadata
    from bookdozer.settings import ensure_tts_title
    album_title = ensure_tts_title(manifest.get('album_title') or manifest.get('title') or getattr(album, 'title', ''))
    album.editTitle(album_title)
    if hasattr(album, 'addLabel'):
        try:
            album.addLabel(['TTS', 'Bookdozer'], locked=True)
        except Exception:
            logging.warning('Could not set Plex TTS labels on %s', getattr(album, 'ratingKey', '?'), exc_info=True)
    if hasattr(album, 'addCollection'):
        try:
            album.addCollection(['TTS Generated'], locked=True)
        except Exception:
            logging.warning('Could not set Plex TTS collection on %s', getattr(album, 'ratingKey', '?'), exc_info=True)
    if hasattr(album, 'addGenre'):
        try:
            album.addGenre(['TTS'], locked=True)
        except Exception:
            logging.warning('Could not set Plex TTS genre on %s', getattr(album, 'ratingKey', '?'), exc_info=True)
    if hasattr(album, 'addStyle'):
        try:
            narrator_style = abs_metadata.narrator_display(manifest, short=True)
            raw_styles = getattr(album, 'styles', None)
            existing_styles = [getattr(s, 'tag', str(s)) for s in raw_styles] if isinstance(raw_styles, (list, tuple)) else []
            stale = [s for s in existing_styles if s != narrator_style]
            if stale and hasattr(album, 'removeStyle'):
                album.removeStyle(stale, locked=True)
            album.addStyle([narrator_style], locked=True)
        except Exception:
            logging.warning('Could not set Plex narrator Style on %s', getattr(album, 'ratingKey', '?'), exc_info=True)


def confirm_import(job):
    output = Path(job['output_path'])
    manifest = json.loads(manifest_path(output).read_text(encoding='utf-8'))
    relative = Path(manifest['relative_folder'])
    folder = plex_path(relative)
    server = connect()
    rows = indexed_tracks(folder, server=server)
    wanted = {normalized(join(folder, x['file'])) for x in manifest['tracks']}
    if not wanted:
        raise ValueError('The completed audiobook has no tracks.')
    found = {normalized(row[2]) for row in rows}
    if not wanted.issubset(found):
        return False
    album_ids = {r[1] for r in rows if normalized(r[2]) in wanted}
    if len(album_ids) != 1:
        raise RuntimeError('Plex imported these chapters into multiple albums; check the generated audio tags.')
    album_id = next(iter(album_ids))
    album = server.fetchItem(int(album_id))
    # Only edit the newly generated album. Leave existing narration and library preferences alone.
    apply_tts_metadata(album, manifest)
    summary = manifest['summary']
    rating_5 = None
    try:
        from bookdozer import catalogue
        cid = manifest.get('calibre_id') or job.get('book_id')
        b = catalogue.get(int(cid)) if cid else None
        if b and b.get('display_rating'):
            rating_5 = float(b['display_rating'])
            if b.get('rating_source') in {'openlibrary', 'google'} and 'Community rating:' not in summary:
                src_name = 'Open Library' if b['rating_source'] == 'openlibrary' else 'Google Books'
                cnt = int(b.get('rating_count') or 0)
                note = f"Community rating: {rating_5:.2f}★ ({cnt:,} ratings · {src_name})" if cnt else f"Community rating: {rating_5:.2f}★ ({src_name})"
                summary = (summary.rstrip() + '\n\n' + note).strip()
    except Exception:
        logging.debug('Optional rating lookup skipped during Plex confirm_import', exc_info=True)
    album.editSummary(summary)
    if rating_5 is not None and 0.5 <= rating_5 <= 5.0:
        try:
            album.rate(round(rating_5 * 2.0, 1))
        except Exception:
            logging.warning('Could not set Plex album rating for %s', album_id, exc_info=True)
    cover = output / 'cover.jpg'
    if cover.is_file():
        album.uploadPoster(filepath=str(cover))
    url = f"{CONFIG['plex_web_url']}#!/server/{server.machineIdentifier}/details?key={quote('/library/metadata/' + str(album_id), safe='')}"
    store.update_job(job['id'], status='ready', message='Ready in Plex', error=None, plex_key=str(album_id), plex_url=url)
    return True


def status():
    return {'configured': store.meta('plex_connected') == '1', 'library': store.meta('plex_library_name', 'Bookdozer')}
