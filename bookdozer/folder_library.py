"""Index a plain folder of ebooks (no Calibre needed).

Every EPUB/TXT/MOBI/AZW3 file below library_root becomes one catalog entry. EPUB metadata (title,
authors, language, description, subjects, identifiers, Calibre series tags) is read from the OPF;
other formats use the file name ("Author - Title.ext" or "Title.ext"). Files are opened read-only.
Book ids stay stable across rescans (keyed by relative path).

OPF parsing uses the standard-library expat parser, which does not resolve external entities.
"""
import hashlib
import json
import posixpath
import re
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from bookdozer import store
from bookdozer.settings import LIBRARY, RUNTIME, SUPPORTED, contained

EXTENSIONS = {'.' + f.lower() for f in SUPPORTED}
NS = {'c': 'urn:oasis:names:tc:opendocument:xmlns:container', 'opf': 'http://www.idpf.org/2007/opf',
      'dc': 'http://purl.org/dc/elements/1.1/'}
COVER_CACHE = RUNTIME / 'data' / 'covers'


def ebook_files(root=None):
    root = Path(root or LIBRARY)
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob('*') if p.is_file() and p.suffix.lower() in EXTENSIONS
                  and not any(part.startswith('.') for part in p.relative_to(root).parts))


def stamp(files, root=None):
    root = Path(root or LIBRARY)
    digest = hashlib.sha256()
    for p in files:
        st = p.stat()
        digest.update(f'{p.relative_to(root).as_posix()}|{st.st_size}|{st.st_mtime_ns}\n'.encode('utf-8'))
    return 'folder:' + digest.hexdigest()


def _opf(archive):
    container = ElementTree.fromstring(archive.read('META-INF/container.xml'))
    rootfile = container.find('.//c:rootfile', NS).attrib['full-path']
    return rootfile, ElementTree.fromstring(archive.read(rootfile))


def _text(node):
    return (node.text or '').strip() if node is not None else ''


def epub_metadata(path):
    with zipfile.ZipFile(path) as archive:
        _, opf = _opf(archive)
    meta = opf.find('opf:metadata', NS)
    if meta is None:
        return {}
    result = {
        'title': _text(meta.find('dc:title', NS)),
        'authors': [_text(n) for n in meta.findall('dc:creator', NS) if _text(n)],
        'language': _text(meta.find('dc:language', NS)),
        'description': _text(meta.find('dc:description', NS)),
        'publisher': _text(meta.find('dc:publisher', NS)),
        'pubdate': _text(meta.find('dc:date', NS)),
        'tags': [_text(n) for n in meta.findall('dc:subject', NS) if _text(n)],
        'identifiers': {},
    }
    for node in meta.findall('dc:identifier', NS):
        value = _text(node)
        scheme = next((v for k, v in node.attrib.items() if k.endswith('scheme')), '').lower()
        digits = re.sub(r'[^0-9Xx]', '', value)
        if scheme == 'isbn' or value.lower().startswith('urn:isbn:') or (len(digits) in (10, 13) and scheme in {'', 'isbn'} and digits == value.replace('-', '')):
            result['identifiers']['isbn'] = digits
    for node in meta.findall('opf:meta', NS):
        name, content = node.attrib.get('name', ''), node.attrib.get('content', '')
        if name == 'calibre:series':
            result['series'] = content
        elif name == 'calibre:series_index':
            try:
                result['series_index'] = float(content)
            except ValueError:
                pass
    return result


def name_metadata(path):
    stem = Path(path).stem
    if ' - ' in stem:
        author, title = stem.split(' - ', 1)
        return {'title': title.strip(), 'authors': [author.strip()]}
    return {'title': stem.replace('_', ' ').strip(), 'authors': []}


def _ids(con, relpaths):
    con.execute('CREATE TABLE IF NOT EXISTS folder_ids(relpath TEXT PRIMARY KEY, id INTEGER UNIQUE NOT NULL)')
    known = {r[0]: r[1] for r in con.execute('SELECT relpath, id FROM folder_ids')}
    next_id = max(known.values(), default=0) + 1
    for rel in relpaths:
        if rel not in known:
            known[rel] = next_id
            con.execute('INSERT INTO folder_ids VALUES (?,?)', (rel, next_id))
            next_id += 1
    return known


def read(root=None):
    """Return catalog rows in the same shape catalogue.sync builds from Calibre."""
    root = Path(root or LIBRARY)
    files = ebook_files(root)
    with store.db() as con:
        ids = _ids(con, [p.relative_to(root).as_posix() for p in files])
    rows, formats, tags, identifiers = [], {}, {}, {}
    for p in files:
        rel = p.relative_to(root).as_posix()
        bid = ids[rel]
        meta = name_metadata(p)
        if p.suffix.lower() == '.epub':
            try:
                parsed = epub_metadata(p)
                meta.update({k: v for k, v in parsed.items() if v})
            except (KeyError, AttributeError, zipfile.BadZipFile, ElementTree.ParseError, OSError):
                pass
        authors = meta.get('authors') or ['Unknown']
        parent = Path(rel).parent.as_posix()
        rows.append({'id': bid, 'title': meta.get('title') or p.stem, 'author_sort': authors[0],
                     'path': '' if parent == '.' else parent,
                     'has_cover': int(p.suffix.lower() == '.epub' or (parent != '.' and (p.parent / 'cover.jpg').is_file())),
                     'added': time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(p.stat().st_mtime)),
                     'pubdate': meta.get('pubdate'), 'series_index': meta.get('series_index'),
                     'author': ' & '.join(authors), 'series': meta.get('series'),
                     'language': (meta.get('language') or '')[:3].lower() or None,
                     'description': meta.get('description'), 'rating': None, 'publisher': meta.get('publisher')})
        formats[bid] = [{'book': bid, 'format': p.suffix[1:].upper(), 'name': p.stem, 'ext': p.suffix[1:], 'uncompressed_size': p.stat().st_size}]
        tags[bid] = meta.get('tags') or []
        identifiers[bid] = meta.get('identifiers') or {}
    return rows, formats, tags, identifiers, stamp(files, root)


def cover_path(book):
    """A cover for a folder-library book: a sibling cover.jpg, else the EPUB's cover image (cached)."""
    folder = contained(LIBRARY, book['path'] or '.')
    sibling = folder / 'cover.jpg'
    if sibling.is_file() and book['path']:
        return sibling
    cached = COVER_CACHE / f"{book['id']}.jpg"
    if cached.is_file():
        return cached
    record = next((f for f in json.loads(book['formats']) if f['format'] == 'EPUB'), None)
    if not record:
        return None
    source = folder / f"{record['name']}.{record.get('ext', 'epub')}"
    try:
        with zipfile.ZipFile(source) as archive:
            rootfile, opf = _opf(archive)
            manifest = opf.find('opf:manifest', NS)
            items = manifest.findall('opf:item', NS) if manifest is not None else []
            cover_id = next((m.attrib.get('content') for m in opf.findall('.//opf:meta', NS) if m.attrib.get('name') == 'cover'), None)
            item = (next((i for i in items if 'cover-image' in i.attrib.get('properties', '')), None)
                    or next((i for i in items if cover_id and i.attrib.get('id') == cover_id), None)
                    or next((i for i in items if i.attrib.get('media-type', '').startswith('image/') and 'cover' in i.attrib.get('href', '').lower()), None))
            if item is None:
                return None
            href = posixpath.normpath(posixpath.join(posixpath.dirname(rootfile), item.attrib['href']))
            data = archive.read(href)
    except (KeyError, OSError, zipfile.BadZipFile, ElementTree.ParseError):
        return None
    from io import BytesIO
    from PIL import Image
    COVER_CACHE.mkdir(parents=True, exist_ok=True)
    temporary = cached.with_suffix('.tmp')
    Image.open(BytesIO(data)).convert('RGB').save(temporary, 'JPEG', quality=88)
    temporary.replace(cached)
    return cached
