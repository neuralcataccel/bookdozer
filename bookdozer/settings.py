"""Layered configuration.

Precedence (later wins):
  1. Built-in defaults below (safe, generic, single-machine).
  2. A JSON config file: $BOOKDOZER_CONFIG, else ./config.local.json, else ./config.json
     (relative to the repository root). config.example.json documents every key.
  3. Environment variables: BOOKDOZER_<KEY> (upper case), e.g. BOOKDOZER_LIBRARY_ROOT=/books.
     The former BOOKSMITH_ prefix is still read; BOOKDOZER_ wins when both are set.
     Values are parsed as JSON when possible, so lists/numbers/booleans work:
     BOOKDOZER_ALLOWED_HOSTS='["bookdozer.lan"]', BOOKDOZER_PORT=8787, BOOKDOZER_CONTEXTUAL_PAUSES=false.

Paths left empty are derived from runtime_root, so a minimal install needs only library_root.
"""
import json
import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent

# Kokoro-82M ONNX v1.0 release artifacts (upstream constants, verified on download).
KOKORO_MODEL_SHA256 = 'beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a'
KOKORO_VOICES_SHA256 = 'bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d'

DEFAULTS = {
    'name': 'Bookdozer',
    'host': '127.0.0.1',
    'port': 8787,
    'public_url': '',
    # Where Bookdozer keeps its database, models, work files and logs.
    'runtime_root': str(Path.home() / '.bookdozer'),
    # SQLite database (default: runtime_root/data/bookdozer.sqlite). Keep it on a local filesystem.
    'db_path': '',
    # Model weights (default: runtime_root/models). Share one folder between installs to avoid re-downloads.
    'models_root': '',
    # Ebook source: "calibre" (a Calibre library folder containing metadata.db) or "folder".
    'library_type': 'calibre',
    'library_root': '',
    # MOBI/AZW3 conversion: local `ebook-convert` on PATH, or `docker exec` into a Calibre container.
    'calibre_container': '',
    'calibre_exchange': '',
    'ebook_convert': 'ebook-convert',
    # Finished audiobooks. Staging must be on the same filesystem so publication is an atomic rename.
    'delivery': 'folder',
    'output_root': '',
    'staging_root': '',
    # Plex (delivery = "plex"): token from config, BOOKDOZER_PLEX_TOKEN, or (Windows) the local server registry.
    'plex_url': 'http://127.0.0.1:32400',
    'plex_web_url': 'https://app.plex.tv/desktop/',
    'plex_section': None,
    'plex_token': '',
    'plex_output_root': '',
    # Audiobookshelf (delivery = "audiobookshelf"): optional scan trigger after publication.
    'abs_url': '',
    'abs_token': '',
    'abs_library_id': '',
    'cpu_threads': min(6, os.cpu_count() or 2),
    'speech_backend': 'cpu',
    # Local Qwen3-TTS: "auto" uses a CUDA GPU when PyTorch sees one and the CPU otherwise; "cuda" or "cpu" forces one.
    # On the CPU, qwen3_cpu_threads (0 = half the logical CPUs) sets how many threads it uses.
    'qwen3_device': 'auto',
    'qwen3_cpu_threads': 0,
    'intermediate_retention_hours': 0,
    'model_sha256': KOKORO_MODEL_SHA256,
    'voices_sha256': KOKORO_VOICES_SHA256,
    # Hosted decision models for contextual pauses/pronunciation (OpenAI-compatible gateway). Off by default.
    'contextual_pauses': False,
    'jev_url': '',
    'jev_connection_file': '',
    # Network policy. Requests from other networks are refused. IP-literal hosts are always accepted;
    # named hosts must be listed (DNS-rebinding protection). "*" accepts any host name.
    'allowed_networks': ['127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '::1/128', 'fc00::/7'],
    'allowed_hosts': ['localhost'],
    'public_hostname': None,
    'trusted_proxy_peers': [],
    # Optional GPU admission guard: {"type": "none"} or {"type": "frigate", "container": "frigate", "max_skipped_fps": 2}.
    'gpu_guard': {'type': 'none'},
    # Calibre custom columns used as reading lists (missing columns are simply ignored).
    'reading_lists': {
        'want': {'column': 'want_to_read', 'label': 'Want to Read'},
        'priority': {'column': 'priority', 'label': 'Priority'},
    },
    # Community ratings. Open Library is the documented, public default. "goodreads" and "audible"
    # use undocumented endpoints; enable them only if you accept that.
    'ratings_sources': ['openlibrary'],
    # Fetch ratings for newly added, unrated works after each catalog refresh (sends titles/ISBNs to the sources above).
    'auto_enrich_ratings': False,
    # First run without a library: browse a starter shelf of public-domain classics.
    # "auto" = only when library_root has no Calibre library and no ebooks; false = never.
    'starter_shelf': 'auto',
    # Google Drive folder used by the Colab batch runner.
    'colab_drive_folder': 'BookdozerBatch',
    'starter_shelf_url': 'https://github.com/neuralcataccel/bookdozer/releases/download/starter-shelf-v1/starter-shelf-v1.tar.gz',
    # Directory of reference audio for already-owned audiobooks (optional; used to skip duplicates).
    'owned_audio_root': '',
}


ENV_PREFIXES = ('BOOKDOZER_', 'BOOKSMITH_')  # current, legacy


def env(name, environ=None):
    """BOOKDOZER_<name>, falling back to the legacy BOOKSMITH_<name>."""
    environ = os.environ if environ is None else environ
    for prefix in ENV_PREFIXES:
        if environ.get(prefix + name):
            return environ[prefix + name]
    return None


def _parse_env(value):
    try:
        return json.loads(value)
    except ValueError:
        return value


def image_defaults(environ=None):
    """Defaults shipped by a package or container image (BOOKDOZER_DEFAULTS_FILE). The config file and environment win."""
    path = env('DEFAULTS_FILE', environ)
    if path and Path(path).is_file():
        return {k: v for k, v in json.loads(Path(path).read_text(encoding='utf-8')).items() if not k.startswith('_')}
    return {}


def config_path():
    explicit = env('CONFIG')
    if explicit:
        if not Path(explicit).is_file():
            raise FileNotFoundError(f'BOOKDOZER_CONFIG points to a missing file: {explicit}')
        return Path(explicit)
    for name in ('config.local.json', 'config.json'):
        if (ROOT / name).is_file():
            return ROOT / name
    # Written by the in-app setup when no other config file exists (e.g. in Docker: /data/config.json).
    runtime_config = Path(env('RUNTIME_ROOT') or image_defaults().get('runtime_root') or DEFAULTS['runtime_root']).expanduser() / 'config.json'
    if runtime_config.is_file():
        return runtime_config
    return None


def load_config(path=None, environ=None):
    environ = os.environ if environ is None else environ
    config = json.loads(json.dumps(DEFAULTS))
    config.update(image_defaults(environ))
    path = config_path() if path is None else path
    if path and Path(path).is_file():
        loaded = json.loads(Path(path).read_text(encoding='utf-8'))
        config.update({k: v for k, v in loaded.items() if not k.startswith('_')})
    reserved = {'CONFIG', 'DEFAULTS_FILE', 'PASSWORD', 'USERNAME', 'GATEWAY_TOKEN', 'RUN_HIDDEN', 'COLAB_QUEUE'}
    for prefix in ENV_PREFIXES[::-1]:  # legacy prefix first, so BOOKDOZER_ values override
        for key, value in environ.items():
            if key.startswith(prefix) and key[len(prefix):] not in reserved:
                config[key[len(prefix):].lower()] = _parse_env(value)
    runtime = Path(config['runtime_root']).expanduser()
    config['runtime_root'] = str(runtime)
    if not config.get('output_root'):
        config['output_root'] = str(runtime / 'audiobooks')
    if not config.get('staging_root'):
        config['staging_root'] = str(Path(config['output_root']) / '.bookdozer-staging')
    if not config.get('plex_output_root'):
        config['plex_output_root'] = config['output_root']
    if not config.get('calibre_exchange'):
        config['calibre_exchange'] = str(runtime / 'work' / 'convert')
    if isinstance(config.get('allowed_hosts'), str):
        config['allowed_hosts'] = [h.strip() for h in config['allowed_hosts'].split(',') if h.strip()]
    lists = json.loads(json.dumps(DEFAULTS['reading_lists']))
    for role, spec in (config.get('reading_lists') or {}).items():
        lists.setdefault(role, {}).update(spec or {})
    config['reading_lists'] = lists
    return config


CONFIG = load_config()
RUNTIME = Path(CONFIG['runtime_root'])
def _db_path():
    if CONFIG.get('db_path'):
        path = Path(CONFIG['db_path']).expanduser()
    else:
        path = RUNTIME / 'data' / 'bookdozer.sqlite'
    legacy = path.with_name('booksmith.sqlite')  # databases created before the rename
    return legacy if not path.exists() and legacy.exists() else path


DB_PATH = _db_path()
MANIFEST_NAME = 'bookdozer.json'
LEGACY_MANIFEST_NAME = 'booksmith.json'


def manifest_path(folder):
    """The edition manifest inside a published or staged audiobook folder (legacy name honored)."""
    folder = Path(folder)
    current = folder / MANIFEST_NAME
    legacy = folder / LEGACY_MANIFEST_NAME
    return legacy if not current.exists() and legacy.exists() else current
WORK = RUNTIME / 'work'
MODELS = Path(CONFIG['models_root']).expanduser() if CONFIG.get('models_root') else RUNTIME / 'models'
LIBRARY = Path(CONFIG['library_root']) if CONFIG.get('library_root') else RUNTIME / 'library'
STARTER_SHELF = RUNTIME / 'starter-shelf'


def _library_is_empty(root):
    if (root / 'metadata.db').is_file():
        return False
    if not root.is_dir():
        return True
    for path in root.rglob('*'):
        if path.suffix.lower() in {'.epub', '.txt', '.mobi', '.azw3'} and path.is_file():
            return False
    return True


# With no library yet, show the starter shelf (a folder library under the runtime root).
CONFIG['starter_shelf_active'] = bool(CONFIG.get('starter_shelf', 'auto') not in (False, 'false', 'off')
                                      and _library_is_empty(LIBRARY))
if CONFIG['starter_shelf_active']:
    CONFIG['library_type'] = 'folder'
    CONFIG['configured_library_root'] = str(LIBRARY)
    LIBRARY = STARTER_SHELF
SUPPORTED = ('EPUB', 'MOBI', 'AZW3', 'TXT')


def reading_list(role):
    """The configured {'column', 'label'} for a reading-list role ('want' or 'priority')."""
    return CONFIG['reading_lists'][role]


def prepare_dirs():
    for p in (RUNTIME / 'data', RUNTIME / 'logs', WORK, MODELS):
        p.mkdir(parents=True, exist_ok=True)


def contained(root, relative):
    root = Path(root).resolve()
    result = (root / relative).resolve()
    if not result.is_relative_to(root):
        raise ValueError('Invalid path outside the book library.')
    return result


def normalize_author(author):
    """Normalize Calibre-style 'Last| First' author strings into clean display names."""
    import re
    text = str(author or '').strip()
    if not text:
        return 'Unknown'
    if '|' in text:
        parts = [p.strip() for p in text.split('|') if p.strip()]
        if len(parts) == 2 and len(parts[0].split()) == 1:
            text = f'{parts[1]} {parts[0]}'
        else:
            text = ' & '.join(parts)
    text = re.sub(r'\s+', ' ', text).strip()
    return text or 'Unknown'


def ensure_tts_title(title):
    """Ensure a TTS audiobook title/folder carries a trailing [TTS] marker (idempotent)."""
    import re
    text = str(title or '').strip() or 'Untitled'
    if re.search(r'\[tts\]\s*$', text, re.IGNORECASE):
        return text
    return f'{text} [TTS]'


def safe_name(text, limit=95):
    import re
    full = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(text or '')).strip(' .')
    if len(full) > limit:
        m = re.search(r'(\s*\[tts\])$', full, re.IGNORECASE)
        if m and len(m.group(1)) < limit:
            suffix = m.group(1)
            body = full[:m.start()].rstrip(' .')
            clean = body[:max(1, limit - len(suffix))].rstrip(' .') + suffix
        else:
            clean = full[:limit].strip(' .')
    else:
        clean = full
    if not clean:
        return 'Untitled'
    if clean.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        clean = '_' + clean
    return clean
