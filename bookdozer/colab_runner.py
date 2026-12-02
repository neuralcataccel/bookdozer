"""Headless multi-worker Google Colab Ultra runner using the official google-colab-cli.

Automates the full Colab audiobook batch lifecycle from the host machine with zero
browser clicks after one-time `colab` OAuth sign-in:
1. Spins up 1..4 parallel Colab GPU runtimes (`bookdozer-1` .. `bookdozer-N`)
   with automatic A100/H100 -> L4 fallback and 503 retry backoff
2. Uploads colab_worker.py, abs_metadata.py, and Qwen3 golden voice anchors
3. Installs Qwen3-TTS + faster-whisper + mutagen once per session
4. Each worker atomically claims queued books from `batch_jobs`, streams live
   per-chapter `BOOKDOZER_PROGRESS` updates (`chapters_done`, `audio_seconds`,
   `realtime_factor`) straight to SQLite & the Web UI, downloads chunked
   SHA-256-verified bundles, and calls `colab_ingest.ingest_bundle()` to
   publish atomically to the configured audiobook library.
5. ALWAYS runs `colab stop -s <session>` in a finally block on every worker so
   zero Compute Units burn idle once the queue drains or the user stops the run.
"""
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from bookdozer import colab_ingest
from bookdozer import store
from bookdozer.settings import CONFIG, PACKAGE, RUNTIME

SESSION_NAME = 'bookdozer'
ALLOWED_GPUS = ('A100', 'L4', 'T4', 'H100')
DEFAULT_GPU = 'A100'
MAX_WORKERS = 4

_LOCK = threading.Lock()
_CLAIM_LOCK = threading.Lock()
_INGEST_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_STATE = {
    'running': False,
    'phase': 'idle',
    'gpu': DEFAULT_GPU,
    'requested_workers': 1,
    'active_workers': 0,
    'workers': {},
    'current_job_id': None,
    'current_title': '',
    'completed': 0,
    'failed': 0,
    'max_books': 0,
    'started_at': None,
    'finished_at': None,
    'stop_requested': False,
    'last_message': '',
    'error': None,
}
_AUTH_CACHE = {'checked_at': 0.0, 'authenticated': None, 'account': '', 'usage': ''}

_REMOTE_SETUP_SCRIPT = r"""
import importlib.util, os, shutil, subprocess, sys, tarfile, torch
from pathlib import Path

root = Path('/content/bookdozer')
root.mkdir(parents=True, exist_ok=True)
tar_path = Path('/content/bookdozer-bootstrap.tar.gz')
assert tar_path.is_file(), f'Missing bootstrap archive: {tar_path}'
with tarfile.open(tar_path, 'r:gz') as tf:
    tf.extractall(root)
for sub in ('code', 'voices', 'queue', 'work', 'done', 'models', 'out'):
    (root / sub).mkdir(parents=True, exist_ok=True)

assert torch.cuda.is_available(), 'Colab session has no CUDA GPU attached!'
gpu_name = torch.cuda.get_device_name(0)
vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
auto_bs = 28 if vram_gb >= 70 else (20 if vram_gb >= 38 else (12 if vram_gb >= 20 else 6))

if importlib.util.find_spec('qwen_tts') is None or importlib.util.find_spec('mutagen') is None or importlib.util.find_spec('faster_whisper') is None:
    subprocess.run(
        [sys.executable, '-m', 'pip', 'install', '-q', 'qwen-tts', 'soundfile', 'mutagen', 'faster-whisper', 'huggingface_hub'],
        check=True,
    )
if shutil.which('ffmpeg') is None:
    subprocess.run(['apt-get', '-qq', 'update'], check=True)
    subprocess.run(['apt-get', '-qq', 'install', '-y', 'ffmpeg'], check=True)

print(f'BOOKDOZER_SETUP_OK gpu={gpu_name} vram_gb={vram_gb:.1f} batch_size={auto_bs}', flush=True)
""".strip()


def _remote_run_one_script(job_id, whisper_model='small.en'):
    return f"""
import hashlib, json, os, shutil, subprocess, sys, tarfile, torch
from pathlib import Path

job_id = {job_id!r}
whisper_model = {whisper_model!r}
root = Path('/content/bookdozer')
code_dir = root / 'code'
queue_dir = root / 'queue'
work_dir = root / 'work'
done_dir = root / 'done'
models_dir = root / 'models'
voices_dir = root / 'voices'
out_dir = root / 'out'
hf_cache = models_dir / 'hf_cache'
for d in (queue_dir, work_dir, done_dir, models_dir, voices_dir, out_dir, hf_cache):
    d.mkdir(parents=True, exist_ok=True)

vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
auto_bs = 28 if vram_gb >= 70 else (20 if vram_gb >= 38 else (12 if vram_gb >= 20 else 6))

for p in list(queue_dir.iterdir()):
    shutil.rmtree(p, ignore_errors=True)
pkt_src = Path('/content/bookdozer-current-packet.json.gz')
assert pkt_src.is_file(), f'Missing uploaded packet: {{pkt_src}}'
pkt_dir = queue_dir / job_id
pkt_dir.mkdir(parents=True, exist_ok=True)
shutil.move(str(pkt_src), str(pkt_dir / 'packet.json.gz'))

cmd = [
    sys.executable, str(code_dir / 'colab_worker.py'),
    '--queue-dir', str(queue_dir),
    '--work-dir', str(work_dir),
    '--done-dir', str(done_dir),
    '--models-dir', str(models_dir),
    '--voices-dir', str(voices_dir),
    '--backend', 'auto',
    '--batch-size', str(auto_bs),
    '--max-books', '1',
    '--max-hours', '20.0',
]
if whisper_model:
    cmd += ['--whisper-model', whisper_model]

env = {{
    **os.environ,
    'PYTHONPATH': str(code_dir),
    'PYTHONUNBUFFERED': '1',
    'HF_HOME': str(hf_cache),
    'HUGGINGFACE_HUB_CACHE': str(hf_cache / 'hub'),
}}
# Forward child stdout line-by-line via Python print() so Jupyter streams BOOKDOZER_PROGRESS immediately!
proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
assert proc.stdout is not None
for line in proc.stdout:
    print(line, end='', flush=True)
rc = proc.wait()
if rc != 0:
    raise RuntimeError(f'colab_worker exited with status {{rc}}')

bundle_dir = done_dir / job_id
if not (bundle_dir / 'bundle-complete.json').is_file():
    raise RuntimeError(f'Missing bundle-complete.json in {{bundle_dir}}')

tar_out = out_dir / f'{{job_id}}.tar'
with tarfile.open(tar_out, 'w') as tf:
    for item in sorted(bundle_dir.iterdir()):
        if item.is_file():
            tf.add(item, arcname=item.name)

chunk_size = 28 * 1024 * 1024
parts = []
h = hashlib.sha256()
with tar_out.open('rb') as src:
    idx = 0
    while True:
        buf = src.read(chunk_size)
        if not buf:
            break
        h.update(buf)
        part_name = f'{{job_id}}.part{{idx:03d}}'
        (out_dir / part_name).write_bytes(buf)
        parts.append(part_name)
        idx += 1
tar_size = tar_out.stat().st_size
tar_out.unlink(missing_ok=True)
manifest = {{'job_id': job_id, 'parts': parts, 'tar_bytes': tar_size, 'tar_sha256': h.hexdigest()}}
(out_dir / f'{{job_id}}.manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
print('BOOKDOZER_BOOK_OK', json.dumps(manifest), flush=True)
""".strip()


def _remote_cleanup_script(job_id):
    return f"""
import shutil
from pathlib import Path
root = Path('/content/bookdozer')
for p in (root / 'queue' / {job_id!r}, root / 'work' / {job_id!r}, root / 'done' / {job_id!r}):
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
out_dir = root / 'out'
if out_dir.is_dir():
    for p in out_dir.glob({f'{job_id}.*'!r}):
        p.unlink(missing_ok=True)
print('BOOKDOZER_CLEAN_OK', {job_id!r}, flush=True)
""".strip()


def _clean_cli_error(text):
    """Extract the concise final error line from Rich/Typer tracebacks."""
    lines = [
        ln.strip()
        for ln in str(text or '').splitlines()
        if ln.strip() and not ln.strip().startswith(('╭', '│', '╰', '┌', '└', '─'))
    ]
    if not lines:
        return str(text or '').strip()[:220]
    tail = ' '.join(lines[-2:]) if len(lines[-1]) < 30 and len(lines) >= 2 else lines[-1]
    return tail[:240]


def colab_cli_path():
    configured = CONFIG.get('colab_cli')
    if configured and Path(configured).is_file():
        return str(configured)
    local_venv = RUNTIME / 'colab-cli-env' / 'Scripts' / 'colab.exe'
    if local_venv.is_file():
        return str(local_venv)
    local_posix = RUNTIME / 'colab-cli-env' / 'bin' / 'colab'
    if local_posix.is_file():
        return str(local_posix)
    return shutil.which('colab')


def _cli_env():
    env = dict(os.environ)
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['NO_COLOR'] = '1'
    env['RICH_NO_COLOR'] = '1'
    return env


def _run_cli(args, timeout=120, extra_env=None):
    cli = colab_cli_path()
    if not cli:
        raise RuntimeError(f'google-colab-cli is not installed. Install it into {RUNTIME / "colab-cli-env"} or set colab_cli in config.')
    cmd = [cli, *args]
    env = _cli_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        env=env,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def _token_file():
    """google-colab-cli's file credential (used when no OS keyring is available)."""
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'colab-cli' / 'token.json'


def check_auth(force=False):
    """Non-blocking check whether google-colab-cli already holds a stored OAuth token."""
    now = time.time()
    ttl = 60.0 if _AUTH_CACHE['authenticated'] else 10.0
    if not force and _AUTH_CACHE['authenticated'] is not None and (now - _AUTH_CACHE['checked_at']) < ttl:
        return {'installed': bool(colab_cli_path()), **_AUTH_CACHE}
    cli = colab_cli_path()
    if not cli:
        return {'installed': False, 'authenticated': False, 'account': '', 'usage': ''}
    py = Path(cli).with_name('python.exe') if cli.lower().endswith('.exe') else Path(cli).with_name('python')
    if not py.is_file():
        return {'installed': True, 'authenticated': False, 'account': '', 'usage': ''}
    probe = (
        "import json, keyring; "
        "raw = keyring.get_password('google-colab-cli', 'oauth_token'); "
        "print(json.dumps({'has_token': bool(raw)}))"
    )
    has_token = False
    try:
        r = subprocess.run(
            [str(py), '-c', probe],
            capture_output=True, text=True, timeout=10, env=_cli_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if r.returncode == 0 and r.stdout.strip():
            has_token = bool(json.loads(r.stdout.strip().splitlines()[-1]).get('has_token'))
    except Exception:
        has_token = False

    account = ''
    usage_text = ''
    # Containers have no OS keyring; there the CLI signs in from its token file instead.
    token_file = has_token or _token_file().is_file()
    if token_file:
        try:
            u = _run_cli(['usage'], timeout=12)
            if u.returncode == 0:
                usage_text = ' '.join(ln.strip() for ln in u.stdout.splitlines()
                                      if ln.strip() and not ln.startswith('Warning:'))[:180]
                has_token = has_token or 'balance' in u.stdout.lower()
        except Exception:
            pass
    _AUTH_CACHE.update(checked_at=now, authenticated=has_token, account=account, usage=usage_text)
    return {'installed': True, 'authenticated': has_token, 'account': account, 'usage': usage_text}


# The worker runs as code/colab_worker.py; helper modules ship as a minimal bookdozer package.
COLAB_CODE_FILES = (
    ('colab_worker.py', 'colab_worker.py'),
    ('__init__.py', 'bookdozer/__init__.py'),
    *((name, f'bookdozer/{name}') for name in ('abs_metadata.py', 'rule_pauses.py', 'pause_rules.py', 'reading_plan.py')),
)


def _build_bootstrap_archive(dest_tar_gz):
    voices_root = RUNTIME / 'data' / 'voices'
    with tarfile.open(dest_tar_gz, 'w:gz') as tf:
        for fname, arcname in COLAB_CODE_FILES:
            src = PACKAGE / fname
            if not src.is_file():
                raise FileNotFoundError(f'Missing required worker script: {src}')
            tf.add(src, arcname=f'code/{arcname}')
        if voices_root.is_dir():
            for p in sorted(voices_root.rglob('*')):
                if p.is_file() and p.name in ('ref.wav', 'ref.txt', 'voice.json'):
                    rel = p.relative_to(voices_root).as_posix()
                    tf.add(p, arcname=f'voices/{rel}')


def _safe_extract_tar(tar_path, dest_dir):
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, 'r') as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = Path(member.name).name
            if not name or '/' in member.name or '\\' in member.name or member.name.startswith('.'):
                raise ValueError(f'Unsafe archive member: {member.name}')
            target = dest_dir / name
            with tf.extractfile(member) as src, target.open('wb') as dst:
                shutil.copyfileobj(src, dst)


def _has_queued_job():
    with store.db() as con:
        row = con.execute("SELECT 1 FROM batch_jobs WHERE status='queued' LIMIT 1").fetchone()
    return row is not None


def _claim_next_queued_job():
    """Atomically claim the next queued batch_job so parallel workers never collide."""
    with _CLAIM_LOCK, store.db() as con:
        row = con.execute(
            "SELECT id, book_id, title, author, voice_id, chapters_total, packet_path, drive_bundle "
            "FROM batch_jobs WHERE status='queued' ORDER BY priority_score DESC, created ASC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        now = time.time()
        cur = con.execute(
            "UPDATE batch_jobs SET status='running', error=NULL, updated=? WHERE id=? AND status='queued'",
            (now, row['id']),
        )
        if cur.rowcount != 1:
            return None
        return dict(row)


def _update_batch_job(job_id, **fields):
    fields['updated'] = time.time()
    cols = ', '.join(f'{k}=?' for k in fields)
    with store.db() as con:
        con.execute(f'UPDATE batch_jobs SET {cols} WHERE id=?', (*fields.values(), job_id))


def _ensure_local_packet(job):
    p = Path(job['packet_path']) if job.get('packet_path') else None
    if p and p.is_file():
        return p
    local_dir = RUNTIME / 'data' / 'colab-staging' / 'queue' / job['id']
    local_dir.mkdir(parents=True, exist_ok=True)
    target = local_dir / 'packet.json.gz'
    if target.is_file():
        return target
    drive_ref = job.get('drive_bundle') or f"gdrive:{CONFIG.get('colab_drive_folder', 'BookdozerBatch')}/queue/{job['id']}"
    if shutil.which('rclone'):
        res = subprocess.run(
            ['rclone', 'copy', drive_ref, str(local_dir)],
            capture_output=True, text=True, timeout=300,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if res.returncode == 0 and target.is_file():
            return target
    raise FileNotFoundError(f"Could not locate packet.json.gz locally or on Drive for job {job['id']}")


def _exec_remote_script(script_text, timeout=72000, on_line=None, session_name=SESSION_NAME):
    cli = colab_cli_path()
    if not cli:
        raise RuntimeError('google-colab-cli is not installed.')
    with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False, encoding='utf-8') as tf:
        tf.write(script_text)
        tmp_path = Path(tf.name)
    try:
        cmd = [cli, 'exec', '-s', session_name, '--timeout', '0', '-f', str(tmp_path)]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            env=_cli_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        lines = []
        started = time.monotonic()
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip('\r\n')
            lines.append(line)
            if len(lines) > 200:
                lines = lines[-200:]
            if on_line:
                try:
                    on_line(line)
                except Exception:
                    pass
            if timeout and (time.monotonic() - started) > timeout:
                proc.kill()
                raise TimeoutError(f'Colab remote script timed out after {timeout}s')
        rc = proc.wait(timeout=30)
        out = '\n'.join(lines)
        if rc != 0:
            raise RuntimeError(_clean_cli_error(out or f'exit {rc}'))
        return out
    finally:
        tmp_path.unlink(missing_ok=True)


def status(quick=False):
    with _LOCK:
        snap = dict(_STATE)
        snap['workers'] = {k: dict(v) for k, v in _STATE['workers'].items()}
    auth = check_auth(force=not quick)
    snap.update(
        cli_installed=auth['installed'],
        authenticated=auth['authenticated'],
        usage=auth.get('usage', ''),
        allowed_gpus=list(ALLOWED_GPUS),
        max_workers=MAX_WORKERS,
    )
    return snap


def stop_worker(force=False):
    _STOP_EVENT.set()
    with _LOCK:
        _STATE['stop_requested'] = True
        active_sessions = list(_STATE['workers'].keys()) or [SESSION_NAME]
        if _STATE['running']:
            _STATE['last_message'] = (
                'Stopping all Colab sessions and releasing GPUs…'
                if force else 'Will stop all Colab workers and release GPUs after active books finish…'
            )
    if force:
        for sname in set(active_sessions + [SESSION_NAME]):
            try:
                _run_cli(['stop', '-s', sname], timeout=30)
            except Exception:
                logging.warning('Force stop of Colab session %s failed', sname, exc_info=True)
    return status(quick=True)


def _make_session_ops(session_name, base_ops=None):
    """Adapt single-session test runner_ops or build real multi-session CLI ops."""
    if base_ops is not None:
        return base_ops
    return {
        'new_session': lambda g: _run_cli(
            ['new', '-s', session_name, '--gpu', g],
            timeout=95,
            extra_env={'COLAB_CLI_ASSIGN_RETRIES': '0', 'COLAB_CLI_REQUEST_TIMEOUT': '85'},
        ),
        'upload': lambda local, remote: _run_cli(['upload', '-s', session_name, str(local), remote], timeout=300),
        'download': lambda remote, local: _run_cli(['download', '-s', session_name, remote, str(local)], timeout=900),
        'exec_script': lambda script, timeout=72000, on_line=None: _exec_remote_script(
            script, timeout=timeout, on_line=on_line, session_name=session_name
        ),
        'stop_session': lambda: _run_cli(['stop', '-s', session_name], timeout=60),
        'ingest': lambda d: colab_ingest.ingest_bundle(d),
    }


def start_worker(gpu=DEFAULT_GPU, workers=1, max_books=0, max_hours=12.0, whisper_model='small.en', runner_ops=None):
    """Launch 1..4 parallel background Colab Ultra GPU workers (single-flight coordinator)."""
    gpu = str(gpu or DEFAULT_GPU).upper().strip()
    if gpu not in ALLOWED_GPUS:
        raise ValueError(f'Unsupported GPU {gpu!r}. Choose one of {", ".join(ALLOWED_GPUS)}.')
    n_workers = max(1, min(MAX_WORKERS, int(workers or 1)))
    max_books = max(0, min(250, int(max_books or 0)))
    max_hours = max(0.5, min(22.0, float(max_hours or 12.0)))

    if runner_ops is None:
        auth = check_auth(force=True)
        if not auth['installed']:
            raise RuntimeError('google-colab-cli is not installed.')
        if not auth['authenticated']:
            raise RuntimeError('Colab CLI is not signed in yet. Run one-time `colab usage` login first.')

    if not _has_queued_job():
        raise ValueError('No queued Colab books found. Add books from your reading-list basket first.')

    # Never spawn more GPUs than queued books (or max_books cap)
    with store.db() as con:
        q_total = int(con.execute("SELECT count(*) FROM batch_jobs WHERE status='queued'").fetchone()[0])
    if max_books:
        n_workers = min(n_workers, max_books)
    n_workers = max(1, min(n_workers, q_total))

    with _LOCK:
        if _STATE['running']:
            return False, status(quick=True)
        _STOP_EVENT.clear()
        _STATE.update(
            running=True,
            phase='provisioning',
            gpu=gpu,
            requested_workers=n_workers,
            active_workers=0,
            workers={},
            current_job_id=None,
            current_title='',
            completed=0,
            failed=0,
            max_books=max_books,
            started_at=time.time(),
            finished_at=None,
            stop_requested=False,
            last_message=f'Provisioning {n_workers} Colab Ultra {gpu} GPU{"s" if n_workers > 1 else ""}…',
            error=None,
        )

    def _refresh_summary_locked():
        wmap = _STATE['workers']
        active = [w for w in wmap.values() if w.get('phase') not in ('stopped', 'failed')]
        _STATE['active_workers'] = len(active)
        synth = [w for w in active if w.get('job_id')]
        if synth:
            _STATE['phase'] = 'synthesizing'
            _STATE['current_job_id'] = synth[0]['job_id']
            _STATE['current_title'] = synth[0]['title']
            parts = [f"{w['gpu']}: {w['message']}" for w in synth]
            _STATE['last_message'] = ' | '.join(parts)
        elif active:
            _STATE['phase'] = active[0].get('phase', 'setup')
            _STATE['last_message'] = active[0].get('message', '')

    def _set_worker(session_name, **kw):
        with _LOCK:
            cur = _STATE['workers'].setdefault(session_name, {
                'session': session_name, 'gpu': gpu, 'phase': 'provisioning',
                'job_id': None, 'title': '', 'chapters_done': 0, 'chapters_total': 0, 'message': '',
            })
            cur.update(**kw)
            _refresh_summary_locked()

    def _run_one_worker(worker_idx):
        session_name = SESSION_NAME if n_workers == 1 else f'{SESSION_NAME}-{worker_idx}'
        ops = _make_session_ops(session_name, base_ops=runner_ops)
        session_created = False
        active_gpu = gpu
        deadline = time.monotonic() + max_hours * 3600.0
        incoming_root = RUNTIME / 'data' / 'colab-staging' / 'incoming'
        incoming_root.mkdir(parents=True, exist_ok=True)

        # Lightly stagger parallel launches so Colab's allocator isn't hit simultaneously
        if worker_idx > 1 and runner_ops is None:
            _STOP_EVENT.wait((worker_idx - 1) * 4.0)
            if _STOP_EVENT.is_set():
                return

        try:
            try:
                ops['stop_session']()
            except Exception:
                pass

            try_gpus = [gpu] + (['L4'] if gpu in ('A100', 'H100') and runner_ops is None else [])
            max_rounds = 4 if runner_ops is None else 1
            last_alloc_err = ''
            for rnd in range(max_rounds):
                if _STOP_EVENT.is_set():
                    break
                for candidate_gpu in try_gpus:
                    if _STOP_EVENT.is_set():
                        break
                    rnd_note = f' (attempt {rnd + 1}/{max_rounds})' if rnd > 0 else ''
                    _set_worker(session_name, gpu=candidate_gpu, phase='provisioning',
                                message=f'Provisioning {candidate_gpu}{rnd_note}…')
                    try:
                        res = ops['new_session'](candidate_gpu)
                        if getattr(res, 'returncode', 0) == 0:
                            active_gpu = candidate_gpu
                            session_created = True
                            break
                        last_alloc_err = _clean_cli_error(getattr(res, 'stderr', '') or getattr(res, 'stdout', ''))
                        if 'too many active sessions' in last_alloc_err.lower() or 'allocation refused' in last_alloc_err.lower():
                            # Account concurrency ceiling reached for this extra worker — don't stall!
                            break
                    except subprocess.TimeoutExpired:
                        last_alloc_err = f'{candidate_gpu} timed out (Colab pool busy)'
                        logging.warning('Colab %s (%s) allocation timed out', session_name, candidate_gpu)
                if session_created:
                    break
                if 'too many active sessions' in last_alloc_err.lower() or 'allocation refused' in last_alloc_err.lower():
                    break
                if rnd + 1 < max_rounds and not _STOP_EVENT.is_set():
                    _set_worker(session_name, phase='waiting', message=f'Colab busy ({last_alloc_err[:70]}) — retrying in 60s…')
                    _STOP_EVENT.wait(60.0)

            if not session_created:
                _set_worker(session_name, phase='failed', message=f'Could not allocate {gpu}: {last_alloc_err}')
                return

            _set_worker(session_name, gpu=active_gpu, phase='setup', message='Uploading Bookdozer worker & voices…')
            with tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False) as tf:
                boot_tar = Path(tf.name)
            try:
                _build_bootstrap_archive(boot_tar)
                up = ops['upload'](boot_tar, 'content/bookdozer-bootstrap.tar.gz')
                if getattr(up, 'returncode', 0) != 0:
                    raise RuntimeError(f"Bootstrap upload failed: {_clean_cli_error(getattr(up, 'stderr', '') or getattr(up, 'stdout', ''))}")
            finally:
                boot_tar.unlink(missing_ok=True)

            _set_worker(session_name, phase='setup', message='Installing Qwen3-TTS 1.7B + Whisper QA…')
            ops['exec_script'](_REMOTE_SETUP_SCRIPT, timeout=900)

            consec_failures = 0
            while not _STOP_EVENT.is_set():
                if time.monotonic() >= deadline:
                    _set_worker(session_name, phase='stopping', message='Reached session time cap.')
                    break
                with _LOCK:
                    if max_books and _STATE['completed'] >= max_books:
                        break
                job = _claim_next_queued_job()
                if not job:
                    break

                jid = job['id']
                title = job['title']
                ctot = int(job.get('chapters_total') or 0)
                _set_worker(session_name, phase='synthesizing', job_id=jid, title=title,
                            chapters_done=0, chapters_total=ctot,
                            message=f'"{title}" — starting (0/{ctot})…')

                try:
                    pkt = _ensure_local_packet(job)
                    up_pkt = ops['upload'](pkt, 'content/bookdozer-current-packet.json.gz')
                    if getattr(up_pkt, 'returncode', 0) != 0:
                        raise RuntimeError(f"Packet upload failed: {_clean_cli_error(getattr(up_pkt, 'stderr', '') or getattr(up_pkt, 'stdout', ''))}")

                    def _on_progress_line(line):
                        idx = line.find('BOOKDOZER_PROGRESS ')
                        if idx < 0:
                            return
                        try:
                            info = json.loads(line[idx + len('BOOKDOZER_PROGRESS '):].strip())
                        except ValueError:
                            return
                        cdone = int(info.get('chapters_done') or 0)
                        total_c = int(info.get('chapters_total') or ctot)
                        asec = float(info.get('audio_seconds') or 0.0)
                        rtf = float(info.get('realtime_factor') or 0.0)
                        ctitle = str(info.get('chapter_title') or '')
                        _update_batch_job(jid, chapters_done=cdone, audio_seconds=asec)
                        speed_txt = f' · {rtf:.1f}× RT' if rtf > 0 else ''
                        ch_txt = f' ({ctitle[:28]})' if ctitle else ''
                        _set_worker(
                            session_name,
                            chapters_done=cdone,
                            chapters_total=total_c,
                            message=f'"{title}" — Ch {cdone}/{total_c}{ch_txt}{speed_txt}',
                        )

                    try:
                        ops['exec_script'](_remote_run_one_script(jid, whisper_model=whisper_model), timeout=72000, on_line=_on_progress_line)
                    except TypeError:
                        ops['exec_script'](_remote_run_one_script(jid, whisper_model=whisper_model), timeout=72000)

                    _set_worker(session_name, phase='ingesting', message=f'Downloading & delivering "{title}" to Plex + ABS…')
                    manifest_local = incoming_root / f'{jid}.manifest.json'
                    dl_m = ops['download'](f'content/bookdozer/out/{jid}.manifest.json', manifest_local)
                    if getattr(dl_m, 'returncode', 0) != 0:
                        raise RuntimeError(f"Manifest download failed: {_clean_cli_error(getattr(dl_m, 'stderr', '') or getattr(dl_m, 'stdout', ''))}")
                    manifest = json.loads(manifest_local.read_text(encoding='utf-8'))
                    manifest_local.unlink(missing_ok=True)

                    local_tar = incoming_root / f'{jid}.tar'
                    h = hashlib.sha256()
                    with local_tar.open('wb') as out_f:
                        for part_name in manifest['parts']:
                            part_local = incoming_root / part_name
                            dl_p = ops['download'](f'content/bookdozer/out/{part_name}', part_local)
                            if getattr(dl_p, 'returncode', 0) != 0:
                                raise RuntimeError(f"Part {part_name} download failed: {_clean_cli_error(getattr(dl_p, 'stderr', '') or getattr(dl_p, 'stdout', ''))}")
                            data = part_local.read_bytes()
                            h.update(data)
                            out_f.write(data)
                            part_local.unlink(missing_ok=True)
                    if manifest.get('tar_sha256') and h.hexdigest() != manifest['tar_sha256']:
                        raise RuntimeError('Downloaded bundle archive SHA-256 mismatch.')

                    bundle_dir = incoming_root / jid
                    if bundle_dir.exists():
                        shutil.rmtree(bundle_dir, ignore_errors=True)
                    _safe_extract_tar(local_tar, bundle_dir)
                    local_tar.unlink(missing_ok=True)

                    with _INGEST_LOCK:
                        ops['ingest'](bundle_dir)
                    with _LOCK:
                        _STATE['completed'] += 1
                    consec_failures = 0
                    _set_worker(session_name, job_id=None, title='', message=f'Delivered "{title}" to Plex + ABS.')
                    try:
                        ops['exec_script'](_remote_cleanup_script(jid), timeout=60)
                    except Exception:
                        pass
                except Exception as exc:
                    msg = _clean_cli_error(exc)
                    logging.warning('Colab worker %s book %s (%s) failed: %s', session_name, jid, title, msg)
                    is_disconnect = any(
                        tok in msg.lower()
                        for tok in ('connection was lost', 'not found', 'websocket', 'broken pipe')
                    )
                    if is_disconnect:
                        _update_batch_job(jid, status='queued', error=None)
                        _set_worker(session_name, phase='failed', job_id=None, title='', message=f'Disconnected on "{title}" (re-queued).')
                        return
                    _update_batch_job(jid, status='failed', error=msg[:400])
                    with _LOCK:
                        _STATE['failed'] += 1
                    consec_failures += 1
                    _set_worker(session_name, job_id=None, title='', message=f'Failed "{title}": {msg[:120]}')
                    if consec_failures >= 3:
                        _set_worker(session_name, phase='failed', message=f'Stopped after 3 consecutive failures: {msg[:120]}')
                        return
        except Exception as exc:
            msg = _clean_cli_error(exc)
            logging.exception('Colab worker %s stopped with error', session_name)
            _set_worker(session_name, phase='failed', job_id=None, title='', message=msg[:160])
        finally:
            if session_created:
                _set_worker(session_name, phase='stopping', message='Shutting down Colab GPU…')
                try:
                    ops['stop_session']()
                except Exception:
                    logging.warning('Failed to stop Colab session %s', session_name, exc_info=True)
            _set_worker(session_name, phase='stopped', job_id=None, title='', message='Stopped')

    def _coordinator():
        threads = [
            threading.Thread(target=_run_one_worker, args=(i,), daemon=True, name=f'bookdozer-colab-{i}')
            for i in range(1, n_workers + 1)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with _LOCK:
            done_n = _STATE['completed']
            fail_n = _STATE['failed']
            worker_msgs = [w.get('message', '') for w in _STATE['workers'].values() if w.get('message') and w.get('message') != 'Stopped']
            err = None
            if done_n == 0 and fail_n == 0 and worker_msgs:
                err = worker_msgs[0]
            _STATE.update(
                running=False,
                phase='idle',
                active_workers=0,
                current_job_id=None,
                current_title='',
                finished_at=time.time(),
                error=err,
                last_message=err or f'Finished: {done_n} delivered{f", {fail_n} failed" if fail_n else ""}. All Colab GPUs released.',
            )
        check_auth(force=True)

    threading.Thread(target=_coordinator, daemon=True, name='bookdozer-colab-coordinator').start()
    return True, status(quick=True)
