"""Genre-appropriate, series-consistent American male voice casting for Bookdozer."""
import json
import re
import time
from collections import Counter
from pathlib import Path

from bookdozer.settings import RUNTIME

US_MALE_VOICES = ('am_michael', 'am_echo', 'am_onyx', 'am_liam')

# Approved US-male genre-to-voice defaults (listening-audition verdict 2026-11-29):
#   am_michael (best), am_echo, am_onyx, am_liam (acceptable).
# Override any mapping without code changes in RUNTIME/data/voice-casting.json.
DEFAULT_GENRE_CAST = {
    'dark_fantasy_horror': {'voice': 'am_onyx', 'style': 'unhurried', 'pace': 0.96,
                            'label': 'Dark Fantasy & Horror'},
    'epic_fantasy': {'voice': 'am_onyx', 'style': 'natural', 'pace': 0.98,
                     'label': 'Epic & High Fantasy'},
    'seafaring_adventure': {'voice': 'am_michael', 'style': 'natural', 'pace': 1.0,
                            'label': 'Seafaring & Action Adventure'},
    'scifi_space_opera': {'voice': 'am_echo', 'style': 'natural', 'pace': 1.0,
                          'label': 'Sci-Fi & Space Opera'},
    'mystery_thriller': {'voice': 'am_echo', 'style': 'natural', 'pace': 1.0,
                         'label': 'Mystery, Crime & Thriller'},
    'classics_literary': {'voice': 'am_liam', 'style': 'unhurried', 'pace': 0.98,
                          'label': 'Classics & Literary Fiction'},
    'history_nonfiction': {'voice': 'am_michael', 'style': 'natural', 'pace': 1.0,
                           'label': 'History, Biography & Non-Fiction'},
    'general_fiction': {'voice': 'am_michael', 'style': 'natural', 'pace': 1.0,
                        'label': 'General Fiction'},
}

# Ordered by specificity so dark fantasy / true seafaring / sci-fi / epic fantasy
# win cleanly without generic "Adventure" tags overriding Sci-Fi or Fantasy.
GENRE_RULES = [
    ('dark_fantasy_horror', (
        r'\bdark fantasy\b', r'\bgrimdark\b', r'\bhorror\b', r'\bgothic\b', r'\boccult\b',
        r'\bvampire\b', r'\bghost\b', r'\bsupernatural\b', r'\blovecraft\b', r'\bdemon\b',
        r'\bnecromanc',
    )),
    ('seafaring_adventure', (
        r'\bsea\s+stor', r'\bseafaring\b', r'\bmaritime\b', r'\bnaval\b', r'\bpirate\b',
        r'\bsailing\b', r'\bvoyage\b', r'\bprivateer\b', r'\bnautical\b', r'\bhornblower\b',
        r'\baubrey\b', r'\bswashbuckl', r'\bsailor\b', r'\bbuccaneer\b',
    )),
    ('scifi_space_opera', (
        r'\bscience fiction\b', r'\bsci-?fi\b', r'\bspace opera\b', r'\bcyberpunk\b',
        r'\bdystopian\b', r'\bpost-?apocalyptic\b', r'\bhard sf\b', r'\btime travel\b',
        r'\bdoctor who\b', r'\bstar wars\b', r'\bstar trek\b', r'\balien\b',
    )),
    ('epic_fantasy', (
        r'\bfantasy\b', r'\bsword\s*(?:and|&)\s*sorcery\b', r'\bmagic\b', r'\bdragon\b',
        r'\bepic\b', r'\bfairy\s*tales?\b', r'\bmythology\b', r'\barthurian\b',
        r'\bsong of ice and fire\b', r'\bseven kingdoms\b',
    )),
    ('mystery_thriller', (
        r'\bmystery\b', r'\bdetective\b', r'\bsleuth\b', r'\bthriller\b', r'\bsuspense\b',
        r'\bcrime\b', r'\bespionage\b', r'\bspy\b', r'\bnoirs?\b', r'\blegal thriller\b',
        r'\bpolice procedural\b', r'\bhard-?boiled\b',
    )),
    ('history_nonfiction', (
        r'\bnon-?fiction\b', r'\bhistory\b', r'\bbiography\b', r'\bautobiography\b',
        r'\bmemoir\b', r'\bbusiness\b', r'\beconomics\b', r'\bscience\b', r'\bphilosophy\b',
        r'\bpsychology\b', r'\bpolitics\b', r'\bself-?help\b', r'\bessays?\b',
        r'\btrue crime\b', r'\bworld war\b', r'\bmilitary history\b', r'\bjournalism\b',
        r'\bhealth\b', r'\binvesting\b', r'\bfinance\b', r'\bleadership\b',
    )),
    ('classics_literary', (
        r'\bclassics?\b', r'\bliterary\b', r'\bhistorical\b', r'\broman\b',
        r'\b19th century\b', r'\bvictorian\b', r'\bmodernist\b', r'\bpulitzer\b',
        r'\bbooker\b', r'\bnobel\b',
    )),
    ('seafaring_adventure', (
        r'\baction\s*&\s*adventure\b', r'\badventure\b', r'\bwesterns?\b',
        r'\bwar\s+fiction\b', r'\bmilitary\s+fiction\b',
    )),
]

_COMPILED_RULES = [(bucket, [re.compile(pat, re.IGNORECASE) for pat in pats]) for bucket, pats in GENRE_RULES]


def load_genre_cast(override_path=None):
    """Return active genre-to-voice map, merging optional runtime overrides."""
    cast = {k: dict(v) for k, v in DEFAULT_GENRE_CAST.items()}
    path = Path(override_path) if override_path else (RUNTIME / 'data' / 'voice-casting.json')
    if path.is_file():
        try:
            custom = json.loads(path.read_text(encoding='utf-8'))
            for bucket, cfg in custom.get('genres', custom).items():
                if bucket in cast and isinstance(cfg, dict) and cfg.get('voice') in US_MALE_VOICES:
                    cast[bucket].update({k: v for k, v in cfg.items() if k in {'voice', 'style', 'pace', 'label'}})
        except (OSError, ValueError):
            pass
    return cast


def normalize_series_key(series_name):
    if not series_name:
        return None
    cleaned = re.sub(r'[^a-z0-9]+', ' ', str(series_name).lower()).strip()
    cleaned = re.sub(r'^(?:the|a|an)\s+', '', cleaned).strip()
    return cleaned or None


def classify_genre(tags=None, title='', description=''):
    """Classify a book into a narration genre archetype using tags, title, and blurb."""
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = [t.strip() for t in tags.split(',') if t.strip()]
    tag_blob = ' | '.join(str(t) for t in (tags or []))
    # Check tags first (highest precision), then title + description snippet.
    for bucket, patterns in _COMPILED_RULES:
        if any(p.search(tag_blob) for p in patterns):
            return bucket
    text_blob = f"{title or ''} {(description or '')[:600]}"
    for bucket, patterns in _COMPILED_RULES:
        if any(p.search(text_blob) for p in patterns):
            return bucket
    return 'general_fiction'


def assign_series_voices(books, existing_casts=None, genre_cast=None):
    """Compute a consistent genre bucket and voice for every series in a catalog.

    Existing manual casts (source='manual') are never overwritten.
    """
    genre_cast = genre_cast or load_genre_cast()
    existing_casts = existing_casts or {}
    buckets_by_series = {}
    display_names = {}
    for book in books:
        skey = normalize_series_key(book.get('series'))
        if not skey:
            continue
        display_names.setdefault(skey, book['series'])
        bucket = classify_genre(book.get('tags'), book.get('title', ''), book.get('description', ''))
        buckets_by_series.setdefault(skey, Counter())[bucket] += 1

    resolved = {}
    for skey, counts in buckets_by_series.items():
        prior = existing_casts.get(skey)
        if prior and prior.get('source') == 'manual' and prior.get('voice_id') in US_MALE_VOICES:
            resolved[skey] = dict(prior)
            continue
        # Prefer specific genre over general_fiction if any specific tags appear in the series.
        specific = Counter({k: v for k, v in counts.items() if k != 'general_fiction'})
        chosen_bucket = (specific.most_common(1)[0][0] if specific else counts.most_common(1)[0][0])
        spec = genre_cast.get(chosen_bucket, genre_cast['general_fiction'])
        resolved[skey] = {
            'series_key': skey,
            'series_name': display_names[skey],
            'genre_bucket': chosen_bucket,
            'voice_id': spec['voice'],
            'style': spec['style'],
            'pace': spec['pace'],
            'source': 'auto',
            'updated': time.time(),
        }
    return resolved


def cast_book(book, series_casts=None, genre_cast=None):
    """Return {'genre_bucket', 'voice_id', 'style', 'pace', 'series_consistent'} for one book."""
    genre_cast = genre_cast or load_genre_cast()
    skey = normalize_series_key(book.get('series'))
    if skey and series_casts and skey in series_casts:
        sc = series_casts[skey]
        spec = genre_cast.get(sc['genre_bucket'], genre_cast['general_fiction'])
        return {
            'genre_bucket': sc['genre_bucket'],
            'voice_id': sc['voice_id'],
            'style': sc.get('style', spec['style']),
            'pace': sc.get('pace', spec['pace']),
            'series_consistent': True,
        }
    bucket = classify_genre(book.get('tags'), book.get('title', ''), book.get('description', ''))
    spec = genre_cast.get(bucket, genre_cast['general_fiction'])
    return {
        'genre_bucket': bucket,
        'voice_id': spec['voice'],
        'style': spec['style'],
        'pace': spec['pace'],
        'series_consistent': False,
    }


# ---------------------------------------------------------------------------
# Qwen3-TTS 1.7B Mature American Baritone production casting (2026-11-29)
# ---------------------------------------------------------------------------
# Approved roster (5 mature American male baritones; Ryan excluded):
#   - 4 bespoke VoiceDesign -> Base voice-clone anchors stored under voices/<id>/
#   - 1 CustomVoice baritone-steered alternate (Aiden)
QWEN3_BARITONE_VOICES = {
    'qwen3-baritone-warm': {
        'id': 'qwen3-baritone-warm',
        'name': 'Warm Studio Baritone',
        'mode': 'base_clone',
        'voice_ref_id': 'qwen3-baritone-warm',
        'speaker': 'Warm Studio Baritone',
        'instruct': '',
        'description': '46yo grounded Audible-style warm baritone (VoiceDesign -> Base clone)',
    },
    'qwen3-baritone-deep': {
        'id': 'qwen3-baritone-deep',
        'name': 'Deep Bass-Baritone',
        'mode': 'base_clone',
        'voice_ref_id': 'qwen3-baritone-deep',
        'speaker': 'Deep Bass-Baritone',
        'instruct': '',
        'description': '52yo deep resonant bass-baritone with subtle weathered gravitas (VoiceDesign -> Base clone)',
    },
    'qwen3-baritone-crisp': {
        'id': 'qwen3-baritone-crisp',
        'name': 'Crisp Broadcast Baritone',
        'mode': 'base_clone',
        'voice_ref_id': 'qwen3-baritone-crisp',
        'speaker': 'Crisp Broadcast Baritone',
        'instruct': '',
        'description': '44yo steady low-mid broadcast baritone with crisp documentary clarity (VoiceDesign -> Base clone)',
    },
    'qwen3-baritone-classic': {
        'id': 'qwen3-baritone-classic',
        'name': 'Distinguished Classic Baritone',
        'mode': 'base_clone',
        'voice_ref_id': 'qwen3-baritone-classic',
        'speaker': 'Distinguished Classic Baritone',
        'instruct': '',
        'description': '58yo deep mellow literary baritone with unhurried gravitas (VoiceDesign -> Base clone)',
    },
    'qwen3-aiden-baritone': {
        'id': 'qwen3-aiden-baritone',
        'name': 'Aiden (Baritone)',
        'mode': 'custom_voice',
        'voice_ref_id': '',
        'speaker': 'Aiden',
        'instruct': (
            'Deep, mature American male baritone audiobook narrator in his 40s. '
            'Rich low register, calm authority, crisp studio articulation, measured literary pace.'
        ),
        'description': 'Built-in Qwen3 Aiden steered to deep American baritone (CustomVoice)',
    },
}

QWEN3_APPROVED_VOICES = tuple(QWEN3_BARITONE_VOICES.keys())
QWEN3_DEFAULT_VOICE = 'qwen3-baritone-warm'
QWEN3_APPROVED_SPEAKERS = ('Aiden',)
QWEN3_ALL_ENGLISH_SPEAKERS = ('Aiden',)

QWEN3_DEFAULT_INSTRUCT = QWEN3_BARITONE_VOICES['qwen3-aiden-baritone']['instruct']

QWEN3_GENRE_CAST = {
    'dark_fantasy_horror': {
        'voice_id': 'qwen3-baritone-deep',
        'paragraph_pause': 0.48,
        'chapter_pause': 0.95,
        'label': 'Dark Fantasy & Horror',
    },
    'epic_fantasy': {
        'voice_id': 'qwen3-baritone-deep',
        'paragraph_pause': 0.44,
        'chapter_pause': 0.95,
        'label': 'Epic & High Fantasy',
    },
    'seafaring_adventure': {
        'voice_id': 'qwen3-baritone-warm',
        'paragraph_pause': 0.38,
        'chapter_pause': 0.85,
        'label': 'Seafaring & Action Adventure',
    },
    'scifi_space_opera': {
        'voice_id': 'qwen3-baritone-crisp',
        'paragraph_pause': 0.40,
        'chapter_pause': 0.88,
        'label': 'Sci-Fi & Space Opera',
    },
    'mystery_thriller': {
        'voice_id': 'qwen3-baritone-deep',
        'paragraph_pause': 0.42,
        'chapter_pause': 0.90,
        'label': 'Mystery, Crime & Thriller',
    },
    'classics_literary': {
        'voice_id': 'qwen3-baritone-classic',
        'paragraph_pause': 0.45,
        'chapter_pause': 0.95,
        'label': 'Classics & Literary Fiction',
    },
    'history_nonfiction': {
        'voice_id': 'qwen3-baritone-crisp',
        'paragraph_pause': 0.42,
        'chapter_pause': 0.90,
        'label': 'History, Biography & Non-Fiction',
    },
    'general_fiction': {
        'voice_id': 'qwen3-baritone-warm',
        'paragraph_pause': 0.42,
        'chapter_pause': 0.90,
        'label': 'General Fiction',
    },
}


def qwen3_voice_spec(voice_id):
    vid = str(voice_id or QWEN3_DEFAULT_VOICE).strip()
    if vid in QWEN3_BARITONE_VOICES:
        return dict(QWEN3_BARITONE_VOICES[vid])
    if vid.lower() in {'aiden', 'qwen3:aiden'}:
        return dict(QWEN3_BARITONE_VOICES['qwen3-aiden-baritone'])
    return dict(QWEN3_BARITONE_VOICES[QWEN3_DEFAULT_VOICE])


def load_qwen3_genre_cast(override_path=None):
    """Return active Qwen3-TTS 1.7B genre casting map, merging optional runtime overrides."""
    cast = {k: dict(v) for k, v in QWEN3_GENRE_CAST.items()}
    path = Path(override_path) if override_path else (RUNTIME / 'data' / 'qwen3-casting.json')
    if path.is_file():
        try:
            custom = json.loads(path.read_text(encoding='utf-8'))
            for bucket, cfg in custom.get('genres', custom).items():
                if bucket in cast and isinstance(cfg, dict):
                    if cfg.get('voice_id') in QWEN3_BARITONE_VOICES:
                        cast[bucket]['voice_id'] = cfg['voice_id']
                    for key in ('instruct', 'paragraph_pause', 'chapter_pause', 'label'):
                        if key in cfg and cfg[key] not in (None, ''):
                            cast[bucket][key] = cfg[key]
        except (OSError, ValueError):
            pass
    return cast


def cast_qwen3_book(book, series_casts=None, genre_cast=None):
    """Return genre-appropriate, series-consistent Qwen3-TTS 1.7B Baritone casting."""
    genre_cast = genre_cast or load_qwen3_genre_cast()
    skey = normalize_series_key(book.get('series'))
    series_consistent = False
    if skey and series_casts and skey in series_casts:
        bucket = series_casts[skey].get('genre_bucket') or 'general_fiction'
        series_consistent = True
    else:
        bucket = classify_genre(book.get('tags'), book.get('title', ''), book.get('description', ''))
    spec = genre_cast.get(bucket, genre_cast['general_fiction'])
    vspec = qwen3_voice_spec(spec.get('voice_id', QWEN3_DEFAULT_VOICE))
    return {
        'genre_bucket': bucket,
        'voice_id': vspec['id'],
        'mode': vspec['mode'],
        'voice_ref_id': vspec['voice_ref_id'],
        'speaker': vspec['speaker'],
        'voice_name': vspec['name'],
        'instruct': spec.get('instruct') or vspec['instruct'],
        'paragraph_pause': float(spec.get('paragraph_pause', 0.42)),
        'chapter_pause': float(spec.get('chapter_pause', 0.90)),
        'series_consistent': series_consistent,
    }
