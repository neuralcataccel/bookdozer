"""Audiobookshelf metadata.json generation and optional chaptered M4B packaging.

Keeps the delivered chapter MP3s primary while making every
generated folder natively rich in Audiobookshelf without duplicating media.
"""
import json
import re
import subprocess
from pathlib import Path


QWEN3_VOICE_NAMES = {
    'qwen3-baritone-warm': 'Warm Studio Baritone',
    'qwen3-baritone-deep': 'Deep Bass-Baritone',
    'qwen3-baritone-crisp': 'Crisp Broadcast Baritone',
    'qwen3-baritone-classic': 'Distinguished Classic Baritone',
    'qwen3-aiden-baritone': 'Aiden (Baritone)',
}


def _voice_display_name(voice_id):
    vid = str(voice_id or '')
    if vid in QWEN3_VOICE_NAMES:
        return QWEN3_VOICE_NAMES[vid]
    if vid.startswith('qwen3:'):
        return vid.split(':', 1)[1].strip() or 'Warm Studio Baritone'
    try:
        from bookdozer import speech
        return speech.voice_info(vid)['name']
    except Exception:
        return vid.split('_', 1)[-1].title()


def narrator_display(manifest, short=False):
    """Consistent Bookdozer TTS narrator string for ABS, ID3 TCOM, and Plex Style."""
    options = (manifest or {}).get('options') or {}
    engine_str = str((manifest or {}).get('engine') or options.get('tts_engine') or '').lower()
    is_qwen3 = 'qwen3' in engine_str or str(options.get('voice', '')).startswith(('qwen3:', 'qwen3-'))
    voice_id = options.get('voice_ref_id') or options.get('voice') or options.get('speaker') or ('qwen3-baritone-warm' if is_qwen3 else 'am_michael')
    voice_name = _voice_display_name(voice_id)
    if short:
        return f'Bookdozer · {voice_name} (TTS)'
    return f'Bookdozer · {voice_name} (Qwen3-TTS 1.7B)' if is_qwen3 else f'Bookdozer · {voice_name} (Kokoro AI)'


def _split_authors(author_text):
    from bookdozer.settings import normalize_author
    if not author_text:
        return ['Unknown']
    cleaned = normalize_author(author_text)
    parts = [p.strip() for p in re.split(r'\s*(?:&|;|\band\b)\s*', cleaned) if p.strip()]
    return parts or ['Unknown']


def _parse_year(pubdate):
    if not pubdate:
        return None
    m = re.match(r'^(\d{4})', str(pubdate).strip())
    if not m:
        return None
    year = int(m.group(1))
    return str(year) if 1000 <= year <= 2100 else None


def chapter_timings(manifest):
    """Return cumulative chapter start/end timestamps in seconds."""
    chapters_index = manifest.get('render_index', {}).get('chapters') or []
    tracks = manifest.get('tracks') or []
    out = []
    cursor = 0.0
    if len(chapters_index) == len(tracks) and chapters_index:
        for idx, (ch, tr) in enumerate(zip(chapters_index, tracks)):
            dur = sum(float(c.get('duration', 0.0)) for c in ch.get('chunks', []))
            start = round(cursor, 3)
            end = round(cursor + max(0.0, dur), 3)
            out.append({'id': idx, 'start': start, 'end': end, 'title': tr.get('title') or ch.get('title') or f'Chapter {idx + 1}'})
            cursor += max(0.0, dur)
    else:
        for idx, tr in enumerate(tracks):
            dur = float(tr.get('duration_seconds', 0.0))
            start = round(cursor, 3)
            end = round(cursor + max(0.0, dur), 3)
            out.append({'id': idx, 'start': start, 'end': end, 'title': tr.get('title') or f'Chapter {idx + 1}'})
            cursor += max(0.0, dur)
    return out


def build_abs_metadata(manifest, book=None):
    """Build an Audiobookshelf-compatible metadata.json dictionary."""
    book = book or {}
    options = manifest.get('options') or {}
    engine_str = str(manifest.get('engine') or options.get('tts_engine') or '').lower()
    is_qwen3 = 'qwen3' in engine_str or str(options.get('voice', '')).startswith(('qwen3:', 'qwen3-'))
    voice_id = options.get('voice_ref_id') or options.get('voice') or options.get('speaker') or ('qwen3-baritone-warm' if is_qwen3 else 'am_michael')
    voice_name = _voice_display_name(voice_id)
    narrator_label = f'Bookdozer · {voice_name} (Qwen3-TTS 1.7B)' if is_qwen3 else f'Bookdozer · {voice_name} (Kokoro AI)'

    series_entries = []
    series_name = book.get('series')
    if series_name:
        idx = book.get('series_index')
        if idx is not None and idx != '':
            try:
                num = float(idx)
                seq = str(int(num)) if num.is_integer() else f'{num:g}'
                series_entries.append(f'{series_name} #{seq}')
            except (TypeError, ValueError):
                series_entries.append(str(series_name))
        else:
            series_entries.append(str(series_name))

    tags = book.get('tags') or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = [t.strip() for t in tags.split(',') if t.strip()]
    tags = [str(t).strip() for t in tags if str(t).strip()]
    seen_lower = {t.lower() for t in tags}
    for required_tag in ('Bookdozer', 'TTS'):
        if required_tag.lower() not in seen_lower:
            tags.insert(0, required_tag)
            seen_lower.add(required_tag.lower())

    identifiers = book.get('identifiers') or {}
    if isinstance(identifiers, str):
        try:
            identifiers = json.loads(identifiers)
        except ValueError:
            identifiers = {}

    isbn = identifiers.get('isbn') or identifiers.get('isbn13') or identifiers.get('isbn10')
    asin = identifiers.get('amazon') or identifiers.get('asin') or identifiers.get('mobi-asin')

    from bookdozer.settings import ensure_tts_title
    raw_title = manifest.get('title') or book.get('title') or 'Untitled'
    raw_title_clean = re.sub(r'\s*\[tts\]\s*$', '', str(raw_title), flags=re.IGNORECASE).strip() or 'Untitled'
    title = raw_title_clean
    subtitle = None
    if ': ' in title and len(title) > 40:
        head, tail = title.split(': ', 1)
        if len(head) >= 4 and len(tail) >= 4:
            title, subtitle = head.strip(), tail.strip()
    title = ensure_tts_title(title)

    raw_rating = book.get('display_rating')
    if raw_rating is None and book.get('rating'):
        try:
            cal_r = float(book['rating'])
            if cal_r > 0:
                raw_rating = cal_r / 2.0 if cal_r > 5.0 else cal_r
        except (TypeError, ValueError):
            raw_rating = None
    rating_avg = None
    abs_rating = None
    if raw_rating is not None:
        try:
            rv = float(raw_rating)
            if rv > 0:
                rating_avg = round(min(5.0, rv), 2)
                abs_rating = max(0.5, min(5.0, int(rating_avg * 2.0 + 0.5) / 2.0))
        except (TypeError, ValueError):
            rating_avg = None
            abs_rating = None

    rating_count = int(book.get('rating_count') or 0)
    rating_source = book.get('rating_source') or None
    description = (manifest.get('summary') or book.get('description') or '').strip()
    if rating_avg is not None and 'Community rating:' not in description:
        if rating_source and rating_source != 'calibre':
            src_label = 'Open Library' if rating_source == 'openlibrary' else str(rating_source)
            cnt_part = f' ({rating_count:,} ratings · {src_label})' if rating_count > 0 else f' ({src_label})'
            rating_line = f'Community rating: {rating_avg:.2f}★{cnt_part}'
            description = f'{description}\n\n{rating_line}'.strip() if description else rating_line

    return {
        'tags': tags[:20],
        'chapters': chapter_timings(manifest),
        'title': title,
        'subtitle': subtitle,
        'authors': _split_authors(manifest.get('author') or book.get('author')),
        'narrators': [narrator_label],
        'series': series_entries,
        'genres': (['TTS'] + [g for g in tags if g.lower() not in {'tts', 'bookdozer'}][:7]),
        'publishedYear': _parse_year(book.get('pubdate')),
        'publishedDate': None,
        'publisher': book.get('publisher') or None,
        'description': description,
        'isbn': isbn or None,
        'asin': asin or None,
        'language': 'en',
        'explicit': False,
        'abridged': False,
        'rating': abs_rating,
        'bookdozer': {
            'schema': 1,
            'job_id': manifest.get('job_id'),
            'calibre_id': manifest.get('calibre_id'),
            'edition_key': manifest.get('edition_key'),
            'engine': manifest.get('engine'),
            'voice': voice_id,
            'style': options.get('style'),
            'pace': options.get('pace'),
            'audio_seconds': manifest.get('audio_seconds'),
            'rating_avg': rating_avg,
            'rating_count': rating_count,
            'rating_source': rating_source,
        },
    }


def write_abs_metadata(target_path, manifest, book=None):
    """Atomically write Audiobookshelf metadata.json."""
    target = Path(target_path)
    payload = build_abs_metadata(manifest, book=book)
    tmp = target.with_suffix('.tmp.json')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(target)
    return payload


def _ffmeta_escape(value):
    return str(value).replace('\\', '\\\\').replace('=', '\\=').replace(';', '\\;').replace('#', '\\#').replace('\n', ' ')


def write_ffmetadata(target_path, manifest, book=None):
    """Build an FFmpeg FFMETADATA1 file with chapter markers and book tags."""
    from bookdozer.settings import ensure_tts_title
    meta = build_abs_metadata(manifest, book=book)
    album_name = ensure_tts_title(manifest.get('album_title') or meta['title'])
    lines = [
        ';FFMETADATA1',
        f"title={_ffmeta_escape(album_name)}",
        f"album={_ffmeta_escape(album_name)}",
        f"artist={_ffmeta_escape(', '.join(meta['authors']))}",
        f"album_artist={_ffmeta_escape(', '.join(meta['authors']))}",
        f"composer={_ffmeta_escape(', '.join(meta['narrators']))}",
        'genre=Audiobook; TTS',
        'grouping=TTS Generated',
        f"comment={_ffmeta_escape((meta.get('description') or '')[:1000])}",
    ]
    if meta.get('publishedYear'):
        lines.append(f"date={_ffmeta_escape(meta['publishedYear'])}")
    for ch in meta['chapters']:
        start_ms = int(round(ch['start'] * 1000))
        end_ms = max(start_ms + 1, int(round(ch['end'] * 1000)))
        lines.extend([
            '[CHAPTER]',
            'TIMEBASE=1/1000',
            f'START={start_ms}',
            f'END={end_ms}',
            f"title={_ffmeta_escape(ch['title'])}",
        ])
    target = Path(target_path)
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return target


def build_m4b(chapters_root, manifest, cover, output_m4b, book=None, bitrate='64k'):
    """Package chapter MP3s into a single chaptered M4B with embedded cover."""
    chapters_root = Path(chapters_root)
    output_m4b = Path(output_m4b)
    tracks = manifest.get('tracks') or []
    if not tracks:
        raise ValueError('Cannot build M4B without chapter tracks.')

    concat_file = output_m4b.with_suffix('.concat.txt')
    ffmeta_file = output_m4b.with_suffix('.ffmeta.txt')
    tmp_out = output_m4b.with_suffix('.tmp.m4b')
    try:
        concat_lines = []
        for tr in tracks:
            p = (chapters_root / tr['file']).resolve()
            if not p.is_file():
                raise FileNotFoundError(f'Missing chapter track for M4B: {p.name}')
            concat_lines.append("file '" + p.as_posix().replace("'", "'\\''") + "'")
        concat_file.write_text('\n'.join(concat_lines) + '\n', encoding='utf-8')
        write_ffmetadata(ffmeta_file, manifest, book=book)

        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
               '-f', 'concat', '-safe', '0', '-i', str(concat_file),
               '-i', str(ffmeta_file)]
        has_cover = bool(cover and Path(cover).is_file())
        if has_cover:
            cmd.extend(['-i', str(cover), '-map', '0:a:0', '-map', '2:v:0',
                        '-c:v', 'copy', '-disposition:v:0', 'attached_pic'])
        else:
            cmd.extend(['-map', '0:a:0'])
        cmd.extend(['-map_metadata', '1', '-map_chapters', '1',
                    '-c:a', 'aac', '-b:a', bitrate, '-ar', '24000', '-ac', '1',
                    '-movflags', '+faststart', '-f', 'mp4', str(tmp_out)])
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                             timeout=1800, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if res.returncode != 0 or not tmp_out.is_file():
            raise RuntimeError('M4B packaging failed: ' + res.stderr[-500:])
        tmp_out.replace(output_m4b)
        return output_m4b
    finally:
        concat_file.unlink(missing_ok=True)
        ffmeta_file.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
