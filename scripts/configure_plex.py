"""Idempotently configure only the dedicated Bookdozer library."""
import sys as _sys
from pathlib import Path as _Path
if __package__ in (None, ''):  # allow running this file directly
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import json
from pathlib import Path

from bookdozer import plex_delivery
from bookdozer import store
from bookdozer.settings import CONFIG, ROOT, config_path


def configure():
    store.init()
    target = plex_delivery.normalized(CONFIG['plex_output_root']) if not plex_delivery._windows_paths() else CONFIG['plex_output_root'].replace('/', '\\')
    Path(CONFIG['output_root']).mkdir(parents=True, exist_ok=True)
    Path(CONFIG['staging_root']).mkdir(parents=True, exist_ok=True)
    server = plex_delivery.connect()
    matches = [x for x in server.query('/library/sections') if x.attrib.get('title') == 'Bookdozer']
    if not matches:
        server.library.add(name='Bookdozer', type='artist', agent='tv.plex.agents.music', scanner='Plex Music', location=target, language='en-US')
        matches = [x for x in server.query('/library/sections') if x.attrib.get('title') == 'Bookdozer']
    if len(matches) != 1:
        raise RuntimeError('Could not identify a unique Bookdozer library in Plex.')
    match = matches[0]
    paths = [x.attrib['path'] for x in match.findall('Location')]
    if {plex_delivery.normalized(x) for x in paths} != {plex_delivery.normalized(target)}:
        raise RuntimeError('The existing Bookdozer library points elsewhere. No changes were made to it.')
    section_id = int(match.attrib['key'])
    section = server.library.sectionByID(section_id)
    preferences = {'respectTags': 1, 'enableTrackOffsets': 1, 'albumPosters': 3, 'genres': 2, 'artistBios': 0, 'albumReviews': 0, 'popularTracks': 0, 'useExternalLyrics': 0, 'concerts': 0, 'augmentWithSharedContent': 0}
    section.edit(name=section.title, type=section.type, scanner=section.scanner, language=section.language, **{'prefs[' + k + ']': v for k, v in preferences.items()})
    actual = {x.id: x.value for x in section.settings()}
    if not actual.get('respectTags') or not actual.get('enableTrackOffsets') or actual.get('albumPosters') != 3:
        raise RuntimeError('Plex did not retain the audiobook library preferences.')
    CONFIG['plex_section'] = section_id
    # Persist only the new key; never dump the merged configuration (it may include env secrets).
    path = config_path() or ROOT / 'config.local.json'
    saved = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    saved['plex_section'] = section_id
    path.write_text(json.dumps(saved, indent=2) + '\n', encoding='utf-8')
    plex_delivery.ensure_location()
    section.update()
    print(f'Plex Bookdozer library ready: section {section_id}; local metadata, covers and resume enabled.')


if __name__ == '__main__':
    configure()
