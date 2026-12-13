"""Bookdozer command line interface."""
import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler


def _single_instance_lock(path):
    """Hold an exclusive, non-blocking lock for the life of the process; False if already held."""
    handle = path.open('a+b')
    handle.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def serve(args):
    from pathlib import Path
    from bookdozer.settings import CONFIG, DB_PATH, RUNTIME, prepare_dirs
    prepare_dirs()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = _single_instance_lock(DB_PATH.parent / 'service.lock')
    if lock is None:
        print('Bookdozer is already running.', file=sys.stderr)
        return 0
    os.environ.setdefault('OMP_NUM_THREADS', str(CONFIG.get('cpu_threads', 6)))
    # Model/voice downloads and the starter shelf run in the background (bookdozer.setup_state) so the UI is up at once.
    log_path = Path(CONFIG.get('log_path') or RUNTIME / 'logs' / 'bookdozer.log')
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=3, encoding='utf-8')]
    if args.log_stdout:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers, format='%(asctime)s %(levelname)s %(threadName)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('kokoro_onnx').setLevel(logging.WARNING)
    import uvicorn
    host = args.host or CONFIG['host']
    port = args.port or CONFIG['port']
    logging.info('Starting Bookdozer on %s:%s', host, port)
    uvicorn.run('bookdozer.app:app', host=host, port=port, workers=1, log_config=None,
                access_log=False, use_colors=False, proxy_headers=False)
    return 0


def set_password(args):
    import getpass
    from bookdozer import access
    password = getpass.getpass('New password: ')
    if password != getpass.getpass('Repeat password: '):
        print('Passwords did not match; nothing changed.', file=sys.stderr)
        return 1
    existing = access.load_settings(environ={})
    access.save_settings(access.credential_settings(args.username, password, gateway_token=existing.get('gateway_token')))
    print(f'Saved a hashed login for "{args.username}" to {access.default_path()}. Restart Bookdozer to apply it.')
    return 0


def download_models(args):
    from bookdozer.models import ensure_kokoro
    from bookdozer.settings import prepare_dirs
    prepare_dirs()
    ensure_kokoro()
    return 0


def shared_qwen3_env():
    """The main runtime's Qwen3 environment, narrator voices and model cache, as BOOKDOZER_ variables.

    `convert` moves the runtime root to a throwaway folder, and these paths default to inside it, so
    without this the CLI never finds the local Qwen3 engine that `download-voices` and setup installed.
    """
    from bookdozer import qwen3_local
    return {
        'BOOKDOZER_QWEN3_PYTHON': str(qwen3_local.env_python()),
        'BOOKDOZER_QWEN3_VOICES_DIR': str(qwen3_local.voices_dir()),
        'BOOKDOZER_QWEN3_HF_CACHE': str(qwen3_local.hf_cache_dir()),
    }


def convert(args):
    """Narrate one ebook file without the web app: a private, throwaway catalog around the file."""
    from pathlib import Path
    source = Path(args.ebook).expanduser().resolve()
    if not source.is_file():
        print(f'No such file: {source}', file=sys.stderr)
        return 2
    from bookdozer import settings as _settings
    runtime = Path(_settings.CONFIG['runtime_root'])
    # Isolate the catalog/queue from any running server, but share downloaded models.
    for key, value in shared_qwen3_env().items():
        os.environ.setdefault(key, value)
    os.environ.update({
        'BOOKDOZER_RUNTIME_ROOT': str(runtime / 'cli' / source.stem[:40].replace(' ', '_')),
        'BOOKDOZER_MODELS_ROOT': str(_settings.MODELS),
        'BOOKDOZER_LIBRARY_TYPE': 'folder', 'BOOKDOZER_LIBRARY_ROOT': str(source.parent),
        'BOOKDOZER_DELIVERY': 'folder',
        'BOOKDOZER_OUTPUT_ROOT': str(Path(args.output).expanduser().resolve() if args.output
                                     else Path(os.environ['BOOKDOZER_OUTPUT_ROOT']) if os.environ.get('BOOKDOZER_OUTPUT_ROOT')
                                     else Path.cwd() / 'audiobooks'),
        'BOOKDOZER_STAGING_ROOT': '', 'BOOKDOZER_CONTEXTUAL_PAUSES': 'false',
    })
    import importlib
    for name in list(sys.modules):
        if name.startswith('bookdozer.') and name not in {'bookdozer.cli', 'bookdozer.__main__'}:
            del sys.modules[name]
    settings = importlib.import_module('bookdozer.settings')
    settings.prepare_dirs()
    from bookdozer.models import ensure_kokoro
    from bookdozer import catalogue, speech, store, worker
    from bookdozer.app import BookRequest, convert as submit
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    if speech.is_qwen3({'voice': args.voice}):
        from bookdozer import qwen3_local
        if not qwen3_local.available():
            print('Qwen3 voices need the local Qwen3 engine, on a GPU or the CPU (see docs/configuration.md); try a Kokoro voice.', file=sys.stderr)
            return 2
    else:
        ensure_kokoro(log=lambda m: print(m, flush=True))
    store.init()
    catalogue.sync(force=True)
    import json
    with store.db() as con:
        candidates = con.execute("SELECT id, formats FROM books WHERE path=''").fetchall()
    row = next((r for r in candidates if any(f['name'] == source.stem and f['format'] == source.suffix[1:].upper()
                                             for f in json.loads(r['formats']))), None)
    if not row:
        print('Could not read that ebook. Supported: EPUB, TXT (MOBI/AZW3 need Calibre).', file=sys.stderr)
        return 2
    request = BookRequest(book_id=row[0], voice=args.voice, style=args.style, pace=args.pace, contextual_pauses=False)
    job = submit(request)
    print(f"Narrating \"{job['title']}\" with {speech.voice_info(args.voice)['name']} -> {settings.CONFIG['output_root']}", flush=True)
    last = None
    while True:
        current = store.get_job(job['id'])
        if current['status'] in {'ready', 'failed', 'cancelled'}:
            break
        if current['status'] == 'awaiting_plex':
            worker.verify_pending()
            continue
        claimed = store.claim_next()
        if claimed:
            worker.run_job(claimed)
        current = store.get_job(job['id'])
        if claimed and claimed['id'] == job['id'] and current['status'] == 'queued':
            print(f"Cannot narrate now: {current['message']}", file=sys.stderr)
            return 1
        line = f"{current['status']}: {current['message']}"
        if line != last:
            print(line, flush=True)
            last = line
    if current['status'] != 'ready':
        print(f"Conversion {current['status']}: {current.get('error') or current['message']}", file=sys.stderr)
        return 1
    print(f"Done: {current['output_path']}")
    return 0


def download_voices(args):
    from bookdozer.voices import ensure_anchors
    ensure_anchors()
    return 0


def show_config(args):
    import json
    from bookdozer.settings import CONFIG, config_path
    secret = {'plex_token', 'abs_token', 'gateway_token', 'password'}
    print(f'# config file: {config_path() or "(none; defaults + environment)"}')
    print(json.dumps({k: ('***' if k in secret and v else v) for k, v in CONFIG.items()}, indent=2))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog='bookdozer', description='Turn DRM-free ebooks into chaptered audiobooks.')
    sub = parser.add_subparsers(dest='command')
    p = sub.add_parser('serve', help='Run the web app and narration worker (default).')
    p.add_argument('--host')
    p.add_argument('--port', type=int)
    p.add_argument('--log-stdout', action='store_true', help='Also log to stdout (useful in containers).')
    p.set_defaults(func=serve)
    p = sub.add_parser('set-password', help='Require a login for the web app (stored hashed in the runtime folder).')
    p.add_argument('--username', default='bookdozer')
    p.set_defaults(func=set_password)
    p = sub.add_parser('config', help='Print the effective configuration (secrets masked).')
    p.set_defaults(func=show_config)
    p = sub.add_parser('download-models', help='Download and verify the Kokoro speech model (~340 MB).')
    p.set_defaults(func=download_models)
    p = sub.add_parser('download-voices', help='Install the Qwen3 narrator voice anchors (needs the local Qwen3 engine or Colab to use).')
    p.set_defaults(func=download_voices)
    p = sub.add_parser('convert', help='Narrate a single EPUB/TXT file to a chaptered audiobook folder.')
    p.add_argument('ebook')
    p.add_argument('-o', '--output', help='Output folder (default: ./audiobooks).')
    p.add_argument('--voice', default='am_michael', help='Kokoro voice id (default: am_michael).')
    p.add_argument('--style', default='natural', choices=['natural', 'unhurried', 'brisk'])
    p.add_argument('--pace', type=float, default=1.0)
    p.set_defaults(func=convert)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, 'func', None):
        args = parser.parse_args(['serve', *(argv or sys.argv[1:])])
    return args.func(args)
