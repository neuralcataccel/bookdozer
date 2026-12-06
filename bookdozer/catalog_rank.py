"""Deduplication, audio-suitability preflight, and multi-signal priority ranking.

Turns a 50k+ Calibre library into a clean, deduplicated, genre-cast priority
queue for batch audiobook synthesis without modifying Calibre's database.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sqlite3
import time

from bookdozer import catalogue
from bookdozer import extract
from bookdozer import store
from bookdozer import voice_casting
from bookdozer.settings import CONFIG, LIBRARY, RUNTIME, SUPPORTED, reading_list

CHARS_PER_AUDIO_HOUR = 58_000.0  # Calibrated on Eric/Natural 1.0x live novels

# Tags/titles that almost never produce good audiobooks without manual curation.
EXCLUDED_TAG_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    r'\bcomics?\b', r'\bgraphic novels?\b', r'\bmanga\b', r'\bcartoons?\b',
    r'\bcookbooks?\b', r'\bcooking\b', r'\brecipes?\b', r'\bbaking\b',
    r'\bdictionar(?:y|ies)\b', r'\bencyclopedias?\b', r'\bthesaurus\b',
    r'\btextbooks?\b', r'\bstudy guides?\b', r'\bexam prep\b', r'\bworkbooks?\b',
    r'\bmanuals?\b', r'\bprogramming\b', r'\bsoftware engineering\b', r'\bcomputer science\b',
    r'\btravel guides?\b', r'\blonely planet\b', r'\bfrommer', r'\bfodor',
    r'\bmagazines?\b', r'\bperiodicals?\b', r'\bphotography\b', r'\bphoto album\b',
    r'\bcoloring book\b', r'\bcrossword\b', r'\bpuzzles?\b', r'\bpattern book\b',
)]

EXCLUDED_TITLE_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    r'\bnational electrical code\b', r'\billustrated guide to\b',
    r'\bfor dummies\b', r'\bcomplete idiot\'s guide\b', r'\bcookbook\b',
    r'\bdictionary of\b', r'\bencyclopedia of\b', r'\bfield guide to\b',
    r'\btravel guide\b', r'\blonely planet\b', r'\bstudy guide\b',
    r'\buser manual\b', r'\breference manual\b', r'\bowner\'s manual\b',
    r'\bprogramming in\b', r'\blearning python\b', r'\bjavascript:\s',
    r'\b(?:1st|2nd|3rd|\d+th)\s+edition\s+workbook\b',
)]

# Canonical / widely acclaimed authors & series for zero-LLM-cost popularity boosting.
CANON_AUTHORS = {
    'austen, jane', 'tolkien, j r r', 'herbert, frank', 'orwell, george', 'huxley, aldous',
    'dostoevsky, fyodor', 'tolstoy, leo', 'dickens, charles', 'twain, mark', 'melville, herman',
    'hemingway, ernest', 'fitzgerald, f scott', 'steinbeck, john', 'faulkner, william',
    'mccarthy, cormac', 'king, stephen', 'christie, agatha', 'doyle, arthur conan',
    'asimov, isaak', 'asimov, isaac', 'clarke, arthur c', 'heinlein, robert a',
    'dick, philip k', 'le guin, ursula k', 'bradbury, ray', 'vonnegut, kurt',
    'pratchett, terry', 'gaiman, neil', 'martin, george r r', 'sanderson, brandon',
    'jordan, robert', 'abercrombie, joe', 'rothfuss, patrick', 'erikson, steven',
    'obrian, patrick', "o'brian, patrick", 'forester, c s', 'cornwell, bernard',
    'clavell, james', 'follett, ken', 'mantel, hilary', 'caro, robert a',
    'chernow, ron', 'mccullough, david', 'tuchman, barbara w', 'beevor, antony',
    'strachan, hew', 'gibbon, edward', 'plutarch', 'homer', 'virgil', 'dante',
    'shakespeare, william', 'shelley, mary', 'stoker, bram', 'poe, edgar allan',
    'lovecraft, h p', 'stevenson, robert louis', 'verne, jules', 'wells, h g',
    'dumas, alexandre', 'hugo, victor', 'camus, albert', 'kafka, franz',
    'marquez, gabriel garcia', 'garcia marquez, gabriel', 'borges, jorge luis',
    'nabokov, vladimir', 'joyce, james', 'woolf, virginia', 'bronte, charlotte',
    'bronte, emily', 'hardy, thomas', 'conrad, joseph', 'london, jack',
    'chandler, raymond', 'hammett, dashiell', 'le carre, john', 'fleming, ian',
    'clancy, tom', 'crichton, michael', 'weir, andy', 'corey, james s a',
    'liu, cixin', 'stephenson, neal', 'gibson, william', 'simmons, dan',
    'banks, iain m', 'vandermeer, jeff', 'atwood, margaret', 'ishiguro, kazuo',
    'morrison, toni', 'lee, harper', 'salinger, j d', 'heller, joseph',
    'wallace, david foster', 'pynchon, thomas', 'delillo, don', 'tartt, donna',
    'kahneman, daniel', 'taleb, nassim nicholas', 'harari, yuval noah', 'diamond, jared',
    'sagan, carl', 'feynman, richard p', 'dawkins, richard', 'hawking, stephen',
    'bryson, bill', 'gladwell, malcolm', 'lewis, michael', 'larson, erik',
    'grann, david', 'krakauer, jon', 'wright, lawrence', 'halberstam, david',
    'keegan, john', 'holland, tom', 'beard, mary', 'aurelius, marcus',
    'seneca', 'sun tzu', 'machiavelli, niccolo', 'smith, adam', 'darwin, charles',
    'collins, suzanne', 'rowling, j k', 'card, orson scott', 'adams, douglas',
    'butcher, jim', 'hobb, robin', 'lynch, scott', 'cook, glen', 'gemmell, david',
    'leiber, fritz', 'howard, robert e', 'moorcock, michael', 'wolfe, gene',
}

FORMAT_PRIORITY = {'EPUB': 100, 'AZW3': 80, 'MOBI': 70, 'TXT': 20}


def canonical_title(title, author_surname=''):
    """Normalize a book title for duplicate clustering."""
    if not title:
        return ''
    s = str(title).lower().strip()
    # Strip "Author, Name - Actual Title" or "Series 02 - Actual Title" prefixes when author surname leads.
    if ' - ' in s and author_surname and s.startswith(author_surname):
        s = s.split(' - ', 1)[1].strip()
    # Strip trailing edition/series markers like "(2020)", "[1]", "(Book 1)", "(Unabridged)".
    s = re.sub(r'\s*[\[\(][^\]\)]*(?:\d+|novel|book|vol\.?|volume|edition|unabridged|abridged|series|trilogy|vintage|penguin|classic)[^\]\)]*[\]\)]\s*$', '', s)
    # Strip subtitle after ':' or ' - ' only if head is substantial.
    for sep in (':', ' — ', ' - '):
        if sep in s:
            head = s.split(sep, 1)[0].strip()
            if len(head) >= 4:
                s = head
                break
    s = re.sub(r'[^a-z0-9\s]+', ' ', s)
    s = re.sub(r'^(?:the|a|an)\s+', '', s.strip())
    return re.sub(r'\s+', ' ', s).strip()


def canonical_author(author_sort, author=''):
    """Normalize an author name into stable 'last, first' lowercase tokens."""
    raw = (author_sort or author or '').strip()
    if not raw:
        return 'unknown'
    # Calibre exports occasionally use '/' where ',' belonged (e.g. "Martin/ George R. R.").
    raw = re.sub(r'/\s+', ', ', raw)
    # Take primary author if multiple are joined.
    raw = re.split(r'\s*(?:&|;|\band\b)\s*', raw, maxsplit=1)[0].strip()
    s = raw.lower()
    s = re.sub(r'[^a-z0-9,\s]+', ' ', s)
    if ',' not in s:
        parts = s.split()
        if len(parts) >= 2:
            s = f"{parts[-1]}, {' '.join(parts[:-1])}"
    s = re.sub(r'\s*,\s*', ', ', s)
    return re.sub(r'\s+', ' ', s).strip()


def work_key(book):
    a = canonical_author(book.get('author_sort'), book.get('author', ''))
    surname = a.split(',', 1)[0].strip() if ',' in a else a
    t = canonical_title(book.get('title', ''), author_surname=surname)
    return f'{t}||{a}'


def _parse_json_field(value, default):
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _best_format_info(formats_list):
    best = None
    best_prio = -1
    for rec in formats_list:
        fmt = str(rec.get('format', '')).upper()
        prio = FORMAT_PRIORITY.get(fmt, -1)
        if prio > best_prio:
            best_prio = prio
            best = rec
    return best, best_prio


def _edition_quality_score(book):
    """Score individual Calibre copies inside a duplicate group to choose the best canonical copy."""
    formats = _parse_json_field(book.get('formats'), [])
    best, prio = _best_format_info(formats)
    if prio < 0:
        return -1000.0
    score = float(prio)
    size = int((best or {}).get('uncompressed_size') or 0)
    if 30_000 <= size <= 15_000_000:
        score += 20.0
    elif size > 40_000_000 or (0 < size < 10_000):
        score -= 30.0
    if book.get('has_cover'):
        score += 10.0
    if len(str(book.get('description') or '')) > 100:
        score += 8.0
    if book.get('series'):
        score += 5.0
    if book.get('want_list'):
        score += 5.0
    if book.get('priority_list'):
        score += 5.0
    if book.get('rating'):
        score += 4.0
    return score


def _is_english(language):
    if not language:
        return True
    langs = {x.strip().lower() for x in str(language).split(',') if x.strip()}
    return bool(langs & {'eng', 'en', 'en-us', 'en-gb', 'english'})


def _check_metadata_quarantine(book, best_fmt, tags):
    """Return quarantine reason string if unsuitable for automatic audiobook synthesis, else None."""
    if not best_fmt:
        return 'quarantine:unsupported_format'
    if not _is_english(book.get('language')):
        return 'quarantine:non_english'
    title = str(book.get('title') or '')
    if not title.strip() or title.strip().lower() in {'untitled', 'unknown'}:
        return 'quarantine:untitled'
    tag_blob = ' | '.join(str(t) for t in tags)
    for pat in EXCLUDED_TAG_PATTERNS:
        if pat.search(tag_blob):
            return f'quarantine:non_audiobook_tag'
    for pat in EXCLUDED_TITLE_PATTERNS:
        if pat.search(title):
            return 'quarantine:non_audiobook_title'
    size = int(best_fmt.get('uncompressed_size') or 0)
    if 0 < size < 10_000:
        return 'quarantine:too_small_file'
    if size > 40_000_000:
        return 'quarantine:oversized_media_epub'
    return None


def _is_tts_folder(path):
    if re.search(r'\[tts\]\s*$', path.name, re.IGNORECASE):
        return True
    if path.is_dir():
        try:
            return (path / 'bookdozer.json').is_file() or (path / 'booksmith.json').is_file()
        except OSError:
            return False
    return False


def scan_existing_audiobooks(nas_audiobooks_root=None):
    """Read-only scan of an existing audiobook folder (config `owned_audio_root`) to flag already-owned commercial titles.

    Skips Bookdozer TTS folders (containing bookdozer.json/booksmith.json or ending in [TTS]) so a
    consolidated audiobook library cleanly distinguishes commercially owned audio from TTS narrations.
    """
    configured = nas_audiobooks_root or CONFIG.get('owned_audio_root')
    if not configured:
        return {}
    root = Path(configured)
    owned_tokens = set()
    if not root.exists():
        return owned_tokens
    try:
        for entry in root.iterdir():
            if _is_tts_folder(entry):
                continue
            if entry.is_dir():
                non_tts_found = False
                try:
                    for sub in entry.iterdir():
                        if _is_tts_folder(sub):
                            continue
                        if sub.is_dir() or sub.suffix.lower() in {'.m4b', '.mp3'}:
                            non_tts_found = True
                            sub_norm = canonical_title(sub.stem if sub.is_file() else sub.name)
                            if sub_norm and len(sub_norm) >= 4:
                                owned_tokens.add(sub_norm)
                except OSError:
                    pass
                if non_tts_found:
                    norm = canonical_title(entry.name)
                    if norm and len(norm) >= 4:
                        owned_tokens.add(norm)
            elif entry.suffix.lower() in {'.m4b', '.mp3'}:
                norm = canonical_title(entry.stem)
                if norm and len(norm) >= 4:
                    owned_tokens.add(norm)
    except OSError:
        pass
    return owned_tokens


def load_popularity_cache(path=None):
    """Optional offline OpenLibrary/Wikidata popularity boost map keyed by work_key or isbn."""
    target = Path(path) if path else (RUNTIME / 'data' / 'popularity-cache.json')
    if not target.is_file():
        return {}
    try:
        return json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def preflight_book(source_path, options=None):
    """Cheap CPU extraction & text-quality screen before uploading a book to Colab.

    Catches DRM/corrupt files, bad OCR, table/code-heavy reference books,
    and severely broken chapter extraction before spending any GPU compute.
    """
    source_path = Path(source_path)
    opts = {'skip_notes': True, 'skip_frontmatter': True, **(options or {})}
    try:
        extracted = extract.extract_book(source_path, opts, include_structure=True)
    except Exception as exc:
        return {'passed': False, 'flags': ['extraction_failed'], 'error': str(exc)[:300]}

    chapters = extracted.get('chapters') or []
    chars = int(extracted.get('characters') or 0)
    all_chunks = [c for ch in chapters for c in ch.get('chunks', [])]
    text = '\n'.join(all_chunks)
    flags = []

    if chars < 3_000:
        flags.append('too_short')
    if chars > 3_500_000:
        flags.append('mega_omnibus')
    if not chapters:
        flags.append('no_chapters')

    # Sample up to 80,000 chars across start/mid/end for fast OCR & reference-density checks.
    sample = text if len(text) <= 80_000 else (text[:25_000] + text[len(text) // 2 - 15_000:len(text) // 2 + 15_000] + text[-25_000:])
    sample_len = max(1, len(sample))
    non_ascii = sum(1 for ch in sample if ord(ch) > 127 and ch not in '‘’“”—–…éèêëàâäîïôöùûüçñÉÈÊËÀÂÄÎÏÔÖÙÛÜÇÑ°£€')
    digits = sum(1 for ch in sample if ch.isdigit())
    symbols = sum(1 for ch in sample if ch in '{}[]<>|\\^~`@#$%=+*_/')
    words_found = re.findall(r"[A-Za-z]{2,}", sample)
    avg_word_len = sum(len(w) for w in words_found) / max(1, len(words_found))

    non_ascii_ratio = non_ascii / sample_len
    digit_ratio = digits / sample_len
    symbol_ratio = symbols / sample_len

    if non_ascii_ratio > 0.04:
        flags.append('suspect_ocr_or_non_english')
    if digit_ratio > 0.08:
        flags.append('heavy_numeric_tables')
    if symbol_ratio > 0.03:
        flags.append('heavy_code_or_markup')
    if len(words_found) < 400 or avg_word_len < 3.0 or avg_word_len > 8.5:
        flags.append('abnormal_word_distribution')

    max_ch_chars = max((sum(len(c) for c in ch['chunks']) for ch in chapters), default=0)
    if chars > 150_000 and len(chapters) == 1:
        flags.append('single_giant_track_no_toc')
    if max_ch_chars > 300_000:
        flags.append('oversized_chapter')

    hard_fail = bool(set(flags) & {
        'extraction_failed', 'too_short', 'no_chapters',
        'suspect_ocr_or_non_english', 'heavy_numeric_tables', 'heavy_code_or_markup',
    })
    return {
        'passed': not hard_fail,
        'flags': flags,
        'characters': chars,
        'chapters': len(chapters),
        'chunks': len(all_chunks),
        'estimated_hours': round(chars / CHARS_PER_AUDIO_HOUR, 2),
        'non_ascii_ratio': round(non_ascii_ratio, 4),
        'digit_ratio': round(digit_ratio, 4),
        'symbol_ratio': round(symbol_ratio, 4),
        'max_chapter_chars': max_ch_chars,
    }


def load_calibre_rows_readonly(calibre_db_path=None):
    """Load enriched book records directly from Calibre metadata.db (read-only)."""
    db_path = Path(calibre_db_path) if calibre_db_path else (LIBRARY / 'metadata.db')
    con = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.execute('BEGIN')
        custom_cols = {}
        try:
            for cc in con.execute('SELECT id, label FROM custom_columns'):
                custom_cols[str(cc['label']).lower()] = int(cc['id'])
        except sqlite3.OperationalError:
            pass
        rows = [dict(r) for r in con.execute('''SELECT b.id,b.title,b.author_sort,b.path,b.has_cover,b.timestamp AS added,b.pubdate,b.series_index,
            COALESCE((SELECT group_concat(a.name, ' & ') FROM books_authors_link l JOIN authors a ON a.id=l.author WHERE l.book=b.id),'Unknown') AS author,
            (SELECT s.name FROM books_series_link l JOIN series s ON s.id=l.series WHERE l.book=b.id LIMIT 1) AS series,
            (SELECT group_concat(g.lang_code, ',') FROM books_languages_link l JOIN languages g ON g.id=l.lang_code WHERE l.book=b.id) AS language,
            (SELECT text FROM comments c WHERE c.book=b.id LIMIT 1) AS description,
            (SELECT r.rating FROM books_ratings_link l JOIN ratings r ON r.id=l.rating WHERE l.book=b.id LIMIT 1) AS rating,
            (SELECT p.name FROM books_publishers_link l JOIN publishers p ON p.id=l.publisher WHERE l.book=b.id LIMIT 1) AS publisher
            FROM books b''')]
        formats = defaultdict(list)
        for f in con.execute('SELECT book,format,name,uncompressed_size FROM data'):
            formats[f['book']].append(dict(f))
        tags = defaultdict(list)
        try:
            for t in con.execute('SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id=l.tag'):
                tags[t['book']].append(t['name'])
        except sqlite3.OperationalError:
            pass
        identifiers = defaultdict(dict)
        try:
            for ident in con.execute('SELECT book, type, val FROM identifiers'):
                identifiers[ident['book']][ident['type']] = ident['val']
        except sqlite3.OperationalError:
            pass
        want_list, priority_list = {}, {}
        for label, bucket in ((reading_list('want')['column'].lower(), want_list), (reading_list('priority')['column'].lower(), priority_list)):
            cid = custom_cols.get(label)
            if cid:
                try:
                    for cval in con.execute(f'SELECT l.book, v.value FROM books_custom_column_{cid}_link l JOIN custom_column_{cid} v ON v.id=l.value'):
                        bucket[cval['book']] = cval['value']
                except sqlite3.OperationalError:
                    pass
    finally:
        con.close()
    for r in rows:
        r['formats'] = formats.get(r['id'], [])
        r['tags'] = tags.get(r['id'], [])
        r['identifiers'] = identifiers.get(r['id'], {})
        r['want_list'] = want_list.get(r['id'])
        r['priority_list'] = priority_list.get(r['id'])
    return rows


def rank_catalog(books, owned_audio_titles=None, existing_ready_book_ids=None,
                 existing_series_casts=None, popularity_cache=None, genre_cast=None):
    """Deduplicate, classify, cast voices, and rank an entire book catalog.

    Returns {'ranked': [...], 'series_casts': {...}, 'stats': {...}}.
    """
    owned_audio_titles = owned_audio_titles or set()
    existing_ready_book_ids = set(existing_ready_book_ids or ())
    popularity_cache = popularity_cache or {}
    genre_cast = genre_cast or voice_casting.load_genre_cast()

    # 1. Group by canonical work key (and link shared ISBNs when work_key matches closely).
    groups = defaultdict(list)
    for b in books:
        groups[work_key(b)].append(b)

    # 2. Pick one canonical representative per work group and merge group signals.
    representatives = []
    dup_counts = {}
    for wkey, members in groups.items():
        best = max(members, key=_edition_quality_score)
        merged = dict(best)
        merged['formats'] = _parse_json_field(best.get('formats'), [])
        # Merge metadata signals across duplicates so we never lose a rating, tag, or reading-list flag.
        all_tags = []
        seen_tags = set()
        merged_ids = {}
        max_rating = best.get('rating') or 0
        max_w2r = best.get('want_list') or 0
        max_g2r = best.get('priority_list') or 0
        best_series = best.get('series')
        best_series_idx = best.get('series_index')
        for m in members:
            for t in _parse_json_field(m.get('tags'), []):
                tl = str(t).lower()
                if tl not in seen_tags:
                    seen_tags.add(tl)
                    all_tags.append(t)
            for k, v in _parse_json_field(m.get('identifiers'), {}).items():
                merged_ids.setdefault(k, v)
            max_rating = max(max_rating, m.get('rating') or 0)
            max_w2r = max(max_w2r, m.get('want_list') or 0)
            max_g2r = max(max_g2r, m.get('priority_list') or 0)
            if not best_series and m.get('series'):
                best_series = m.get('series')
                best_series_idx = m.get('series_index')
        merged['tags'] = all_tags
        merged['identifiers'] = merged_ids
        merged['rating'] = max_rating or None
        merged['want_list'] = max_w2r or None
        merged['priority_list'] = max_g2r or None
        merged['series'] = best_series
        merged['series_index'] = best_series_idx
        merged['_work_key'] = wkey
        merged['_member_ids'] = [m['id'] for m in members]
        representatives.append(merged)
        dup_counts[wkey] = len(members)

    # 3. Resolve consistent series voice casts across all unique works.
    series_casts = voice_casting.assign_series_voices(representatives, existing_casts=existing_series_casts, genre_cast=genre_cast)

    # 4. Score and tier each unique work.
    ranked = []
    stats = Counter()
    stats['raw_records'] = len(books)
    stats['unique_works'] = len(representatives)
    stats['duplicates_collapsed'] = len(books) - len(representatives)

    for book in representatives:
        wkey = book['_work_key']
        dups = dup_counts[wkey]
        best_fmt, fmt_prio = _best_format_info(book['formats'])
        q_reason = _check_metadata_quarantine(book, best_fmt, book['tags'])
        cast = voice_casting.cast_book(book, series_casts=series_casts, genre_cast=genre_cast)

        norm_title = canonical_title(book.get('title', ''))
        already_owned = (
            norm_title in owned_audio_titles
            or any(mid in existing_ready_book_ids for mid in book['_member_ids'])
        )

        reasons = []
        if q_reason:
            status = q_reason
            tier = 9
            score = -100.0
            reasons.append(q_reason)
            stats[q_reason] += 1
        else:
            status = 'eligible'
            score = 0.0
            # Personal reading lists (Tier 0)
            if book.get('want_list') or book.get('priority_list'):
                tier = 0
                score += 1000.0
                if book.get('want_list'):
                    score += book['want_list'] * 15.0
                    reasons.append(f"want_list:{book['want_list']}")
                if book.get('priority_list'):
                    score += book['priority_list'] * 12.0
                    reasons.append(f"priority_list:{book['priority_list']}")
            else:
                tier = 2

            # Acclaimed / canonical author boost
            auth_norm = canonical_author(book.get('author_sort'), book.get('author', ''))
            if auth_norm in CANON_AUTHORS:
                score += 95.0
                reasons.append('canon_author')

            # Calibre rating boost
            rating = book.get('rating') or 0
            if rating >= 10:
                score += 80.0
                reasons.append('rating:5star')
            elif rating >= 8:
                score += 50.0
                reasons.append(f'rating:{rating/2:.1f}star')
            elif rating >= 6:
                score += 20.0

            # Duplicate acquisition count (organic popularity signal in this Calibre DB)
            if dups >= 2:
                dup_boost = min(dups - 1, 6) * 20.0
                score += dup_boost
                reasons.append(f'multi_import:{dups}x')

            # External offline popularity cache (OpenLibrary / Wikidata if present)
            isbn = book['identifiers'].get('isbn')
            ext = popularity_cache.get(wkey) or (popularity_cache.get(isbn) if isbn else None)
            if isinstance(ext, dict) and ext.get('boost'):
                score += float(ext['boost'])
                reasons.append(f"external:{ext.get('source', 'popularity')}")

            # Identifier & metadata richness
            if 'goodreads' in book['identifiers']:
                score += 25.0
                reasons.append('goodreads_id')
            if isbn:
                score += 12.0
            if 'amazon' in book['identifiers'] or 'mobi-asin' in book['identifiers']:
                score += 8.0
            if book.get('has_cover'):
                score += 5.0
            if len(str(book.get('description') or '')) > 120:
                score += 6.0

            # Classics / award tags
            tag_blob = ' | '.join(str(t).lower() for t in book['tags'])
            if any(k in tag_blob for k in ('classics', 'classic', 'pulitzer', 'booker', 'hugo', 'nebula', 'nobel')):
                score += 45.0
                reasons.append('classic_or_award_tag')

            # Series Book #1 boost (start series cleanly from the beginning)
            s_idx = book.get('series_index')
            if book.get('series') and s_idx is not None:
                try:
                    if float(s_idx) == 1.0:
                        score += 25.0
                        reasons.append('series_book_1')
                    elif 1.0 < float(s_idx) <= 5.0:
                        score += 10.0
                except (TypeError, ValueError):
                    pass

            # Format readiness (EPUB requires no Calibre conversion)
            if fmt_prio >= 100:
                score += 15.0
            elif fmt_prio >= 70:
                score += 5.0

            # Promote high-scoring works into Tier 1; demote sparse metadata into Tier 3.
            if tier != 0:
                if score >= 140.0:
                    tier = 1
                elif score >= 45.0:
                    tier = 2
                else:
                    tier = 3

            if already_owned:
                reasons.append('already_owned_audio')
                stats['eligible_already_owned_audio'] += 1

            stats[f'tier_{tier}'] += 1
            stats[f'genre_{cast["genre_bucket"]}'] += 1
            stats[f'voice_{cast["voice_id"]}'] += 1

        ranked.append({
            'book_id': book['id'],
            'work_key': wkey,
            'title': book.get('title', ''),
            'author': book.get('author', ''),
            'series': book.get('series'),
            'series_index': book.get('series_index'),
            'best_format': best_fmt['format'] if best_fmt else None,
            'duplicate_count': dups,
            'member_ids': list(book['_member_ids']),
            'tier': tier,
            'score': round(score, 2),
            'status': status,
            'reasons': reasons,
            'genre_bucket': cast['genre_bucket'],
            'assigned_voice': cast['voice_id'],
            'assigned_style': cast['style'],
            'assigned_pace': cast['pace'],
            'series_consistent': cast['series_consistent'],
            'already_owned_audio': int(already_owned),
        })

    ranked.sort(key=lambda r: (r['tier'], r['already_owned_audio'], -r['score'], r['book_id']))
    return {'ranked': ranked, 'series_casts': series_casts, 'stats': dict(stats)}


def propagate_work_ratings(con):
    """Give each work's canonical edition the best community rating found on any of its editions.

    Ratings are fetched per catalog record; duplicates of the same work often carry the rating on an
    edition the catalog does not display. Copies only onto canonical editions without their own rating.
    """
    rows = con.execute('''
        SELECT wm.canonical_id AS canonical_id, br.*
        FROM work_members wm JOIN book_ratings br ON br.book_id = wm.book_id
        WHERE wm.book_id <> wm.canonical_id AND br.rating_avg > 0
        ORDER BY wm.canonical_id, br.rating_count DESC
    ''').fetchall()
    best = {}
    for r in rows:
        best.setdefault(r['canonical_id'], r)
    copied = 0
    for canonical_id, r in best.items():
        own = con.execute('SELECT rating_avg FROM book_ratings WHERE book_id=?', (canonical_id,)).fetchone()
        if own and own['rating_avg'] and own['rating_avg'] > 0:
            continue
        con.execute('''INSERT OR REPLACE INTO book_ratings(book_id, source, rating_avg, rating_count, pages_median, work_key, fetched_at, upgraded_at)
                       VALUES (?,?,?,?,?,?,?,?)''',
                    (canonical_id, r['source'], r['rating_avg'], r['rating_count'], r['pages_median'], r['work_key'],
                     r['fetched_at'], r['upgraded_at']))
        copied += 1
    return copied


def persist_ranking(result):
    """Save computed priority queue and series voice casts into Bookdozer's SQLite DB."""
    now = time.time()
    with store.db() as con:
        con.execute('DELETE FROM work_members')
        con.executemany('INSERT OR REPLACE INTO work_members(book_id, work_key, canonical_id) VALUES (?,?,?)',
                        ((mid, r['work_key'], r['book_id']) for r in result['ranked'] for mid in (r.get('member_ids') or [r['book_id']])))
        con.execute('DELETE FROM catalog_priority')
        con.executemany(
            '''INSERT INTO catalog_priority(
                book_id, work_key, duplicate_count, tier, score, status, reasons,
                genre_bucket, assigned_voice, assigned_style, assigned_pace,
                already_owned_audio, preflight_json, updated
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)''',
            (
                (r['book_id'], r['work_key'], r['duplicate_count'], r['tier'], r['score'],
                 r['status'], json.dumps(r['reasons']), r['genre_bucket'], r['assigned_voice'],
                 r['assigned_style'], r['assigned_pace'], r['already_owned_audio'], now)
                for r in result['ranked']
            ),
        )
        for sc in result['series_casts'].values():
            con.execute(
                '''INSERT INTO series_voice_cast(series_key, series_name, genre_bucket, voice_id, style, pace, source, updated)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(series_key) DO UPDATE SET
                       series_name=excluded.series_name,
                       genre_bucket=CASE WHEN series_voice_cast.source='manual' THEN series_voice_cast.genre_bucket ELSE excluded.genre_bucket END,
                       voice_id=CASE WHEN series_voice_cast.source='manual' THEN series_voice_cast.voice_id ELSE excluded.voice_id END,
                       style=CASE WHEN series_voice_cast.source='manual' THEN series_voice_cast.style ELSE excluded.style END,
                       pace=CASE WHEN series_voice_cast.source='manual' THEN series_voice_cast.pace ELSE excluded.pace END,
                       updated=excluded.updated''',
                (sc['series_key'], sc['series_name'], sc['genre_bucket'], sc['voice_id'],
                 sc.get('style', 'natural'), sc.get('pace', 1.0), sc.get('source', 'auto'), now),
            )
        result['stats']['ratings_propagated'] = propagate_work_ratings(con)


def refresh():
    """Re-rank the whole Calibre catalog (dedupe works, tiers, casts) and persist it. ~15 s for 60k records."""
    books = load_calibre_rows_readonly()
    owned = scan_existing_audiobooks()
    with store.db() as con:
        ready_ids = {r[0] for r in con.execute("SELECT DISTINCT book_id FROM jobs WHERE kind='book' AND status='ready' AND book_id IS NOT NULL")}
    result = rank_catalog(books, owned_audio_titles=owned, existing_ready_book_ids=ready_ids,
                          popularity_cache=load_popularity_cache())
    persist_ranking(result)
    return result['stats']


def write_audit_report(result, output_dir, top_n=500):
    """Write JSON + human-readable Markdown ranking & quarantine reports."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    eligible = [r for r in result['ranked'] if r['status'] == 'eligible']
    missing_audio = [r for r in eligible if not r['already_owned_audio']]
    quarantined = [r for r in result['ranked'] if r['status'] != 'eligible']

    summary = {
        'generated_at': time.time(),
        'stats': result['stats'],
        'eligible_total': len(eligible),
        'eligible_not_owned_audio': len(missing_audio),
        'quarantined_total': len(quarantined),
        'series_cast_count': len(result['series_casts']),
        'top_missing': missing_audio[:top_n],
        'top_tier_0': [r for r in eligible if r['tier'] == 0],
        'quarantine_sample': quarantined[:100],
    }
    (out / 'catalog-audit-report.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')

    lines = [
        '# Bookdozer Catalog Priority & Voice-Casting Audit',
        '',
        '## Summary',
        f"- Raw Calibre records: **{result['stats'].get('raw_records', 0):,}**",
        f"- Unique works after deduplication: **{result['stats'].get('unique_works', 0):,}** "
        f"(collapsed **{result['stats'].get('duplicates_collapsed', 0):,}** duplicate records)",
        f"- Eligible English audiobook candidates: **{len(eligible):,}** "
        f"(**{len(missing_audio):,}** not yet in your owned audiobooks; **{len(eligible) - len(missing_audio):,}** match existing audiobooks and are flagged `already_owned_audio`)",
        f"- Quarantined (PDF-only, non-English, comics/cookbooks/manuals, suspect size): **{len(quarantined):,}**",
        f"- Series locked to consistent voices: **{len(result['series_casts']):,}**",
        '',
        '## Tier Breakdown (Eligible)',
        f"- **Tier 0 (reading lists `{reading_list('want')['label']}` / `{reading_list('priority')['label']}`):** {result['stats'].get('tier_0', 0):,}",
        f"- **Tier 1 (Canonical / High-Popularity):** {result['stats'].get('tier_1', 0):,}",
        f"- **Tier 2 (Mainstream Fiction & Narrative Non-Fiction):** {result['stats'].get('tier_2', 0):,}",
        f"- **Tier 3 (Long Tail):** {result['stats'].get('tier_3', 0):,}",
        '',
        '## Quarantine Breakdown',
    ]
    for k, v in sorted(result['stats'].items()):
        if k.startswith('quarantine:'):
            lines.append(f'- `{k}`: {v:,}')
    lines.extend(['', '## Genre & Provisional US-Male Voice Distribution (Eligible)'])
    for k, v in sorted(result['stats'].items()):
        if k.startswith('genre_'):
            lines.append(f'- `{k.removeprefix("genre_")}`: {v:,}')
    lines.extend(['', '## Top 60 Priority Queue (Not Already Owned)', '',
                  '| # | Tier | Score | Calibre ID | Title | Author | Fmt | Genre | Voice | Signals |',
                  '|---:|---:|---:|---:|---|---|---|---|---|---|'])
    for idx, r in enumerate(missing_audio[:60], 1):
        title = r['title'].replace('|', '/')[:55]
        author = r['author'].replace('|', '/')[:28]
        sigs = ', '.join(r['reasons'][:4])
        lines.append(f"| {idx} | T{r['tier']} | {r['score']:.0f} | {r['book_id']} | {title} | {author} | {r['best_format']} | {r['genre_bucket']} | `{r['assigned_voice']}` | {sigs} |")
    (out / 'catalog-audit-report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--calibre-db', type=Path, help='Path to Calibre metadata.db (read-only)')
    parser.add_argument('--report-dir', type=Path, default=RUNTIME / 'data' / 'batch', help='Directory for audit JSON/MD output')
    parser.add_argument('--persist', action='store_true', help='Persist ranking into Bookdozer SQLite DB')
    parser.add_argument('--top', type=int, default=500, help='Number of top entries to include in JSON report')
    args = parser.parse_args()

    books = load_calibre_rows_readonly(args.calibre_db)
    owned = scan_existing_audiobooks()
    ready_ids = set()
    try:
        with store.db() as con:
            ready_ids = {r[0] for r in con.execute("SELECT DISTINCT book_id FROM jobs WHERE kind='book' AND status='ready' AND book_id IS NOT NULL")}
    except Exception:
        pass
    res = rank_catalog(books, owned_audio_titles=owned, existing_ready_book_ids=ready_ids,
                       popularity_cache=load_popularity_cache())
    if args.persist:
        store.init()
        persist_ranking(res)
    summary = write_audit_report(res, args.report_dir, top_n=args.top)
    print(json.dumps({
        'raw_records': summary['stats']['raw_records'],
        'unique_works': summary['stats']['unique_works'],
        'eligible_total': summary['eligible_total'],
        'eligible_not_owned_audio': summary['eligible_not_owned_audio'],
        'quarantined_total': summary['quarantined_total'],
        'tier_0': summary['stats'].get('tier_0', 0),
        'tier_1': summary['stats'].get('tier_1', 0),
        'tier_2': summary['stats'].get('tier_2', 0),
        'tier_3': summary['stats'].get('tier_3', 0),
        'report_dir': str(args.report_dir),
    }, indent=2))
