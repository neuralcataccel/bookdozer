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
ALLOWED_GPUS = ('A100', 'L4', 'T4', 'H100', 'LOCAL')
DEFAULT_GPU = 'A100'
MAX_WORKERS = 4
SETUP_TIMEOUT_SEC = 480
MAX_SETUP_ATTEMPTS = 2
ALLOC_COOLDOWN_SEC = 600.0
REPROVISION_COOLDOWN_SEC = 120.0
MAX_BOOK_ATTEMPTS = 2
MAX_CONSEC_VM_FAILURES = 6
CU_LOW_WATERMARK = 5.0
LOCAL_FALLBACK_META_KEY = 'colab_local_fallback'
LOCAL_PARALLEL_META_KEY = 'colab_local_parallel'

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
auto_bs = 48 if vram_gb >= 70 else (36 if vram_gb >= 38 else (24 if vram_gb >= 20 else 10))
print(f'BOOKDOZER_SETUP_STEP gpu={gpu_name} vram_gb={vram_gb:.1f}', flush=True)

if importlib.util.find_spec('qwen_tts') is None or importlib.util.find_spec('mutagen') is None or importlib.util.find_spec('faster_whisper') is None:
    print('BOOKDOZER_SETUP_STEP pip_install', flush=True)
    subprocess.run(
        [sys.executable, '-m', 'pip', 'install', '-q', 'qwen-tts', 'soundfile', 'mutagen', 'faster-whisper', 'huggingface_hub'],
        check=True,
    )
if shutil.which('ffmpeg') is None:
    print('BOOKDOZER_SETUP_STEP apt_ffmpeg', flush=True)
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
auto_bs = 48 if vram_gb >= 70 else (36 if vram_gb >= 38 else (24 if vram_gb >= 20 else 10))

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
    '--max-hours', '48.0',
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
tail = []
for line in proc.stdout:
    print(line, end='', flush=True)
    s = line.strip()
    if s:
        tail.append(s)
        if len(tail) > 15:
            tail = tail[-15:]
rc = proc.wait()
if rc != 0:
    hint = ' | '.join(tail[-3:])[-220:] if tail else ''
    raise RuntimeError(f'colab_worker exited with status {{rc}}' + (f': {{hint}}' if hint else ''))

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


def _exec_remote_script(script_text, timeout=72000, on_line=None, session_name=SESSION_NAME, idle_timeout=900):
    cli = colab_cli_path()
    if not cli:
        raise RuntimeError('google-colab-cli is not installed.')
    with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False, encoding='utf-8') as tf:
        tf.write(script_text)
        tmp_path = Path(tf.name)
    try:
        cli_timeout = str(max(1, int(timeout))) if (timeout and timeout <= 3600) else '0'
        cmd = [cli, 'exec', '-s', session_name, '--timeout', cli_timeout, '-f', str(tmp_path)]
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
        timed_out = threading.Event()
        done_evt = threading.Event()
        last_output = [time.monotonic()]
        timeout_reason = [f'Colab remote script timed out after {timeout}s']
        watchdog = None
        if timeout and timeout > 0:
            def _on_timeout():
                timed_out.set()
                try:
                    proc.kill()
                except Exception:
                    pass
            watchdog = threading.Timer(float(timeout), _on_timeout)
            watchdog.daemon = True
            watchdog.start()

        # Silence/idle watchdog for long-running remote executions: if a Colab VM OOMs or
        # resets its kernel silently, `colab exec --timeout 0` can hang indefinitely with
        # the remote kernel reporting Status: IDLE. Detect that and recycle cleanly.
        idle_thread = None
        if timeout and timeout > 600 and idle_timeout and idle_timeout > 0:
            def _watch_idle():
                poll = min(60.0, max(5.0, float(idle_timeout) / 6.0))
                while not done_evt.wait(poll):
                    silent = time.monotonic() - last_output[0]
                    if silent < float(idle_timeout):
                        continue
                    try:
                        st = _run_cli(['status', '-s', session_name], timeout=25)
                        st_out = f"{st.stdout or ''}\n{st.stderr or ''}"
                        low = st_out.lower()
                        kernel_dead = (
                            st.returncode != 0
                            or 'status: idle' in low
                            or 'not found' in low
                            or 'no active session' in low
                        )
                    except Exception:
                        kernel_dead = False
                    if kernel_dead or silent >= float(idle_timeout) * 4.0:
                        timeout_reason[0] = (
                            f'Colab session {session_name} went idle/silent after {int(silent)}s — recycling'
                        )
                        timed_out.set()
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return
            idle_thread = threading.Thread(target=_watch_idle, daemon=True, name=f'colab-idle-{session_name}')
            idle_thread.start()

        lines = []
        started = time.monotonic()
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                last_output[0] = time.monotonic()
                line = raw.rstrip('\r\n')
                lines.append(line)
                if len(lines) > 200:
                    lines = lines[-200:]
                if on_line:
                    try:
                        on_line(line)
                    except Exception:
                        pass
                if timed_out.is_set() or (timeout and (time.monotonic() - started) > timeout):
                    timed_out.set()
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
        finally:
            done_evt.set()
            if watchdog is not None:
                watchdog.cancel()
        if timed_out.is_set():
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            raise TimeoutError(timeout_reason[0])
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
        cu_balance=_parse_cu_balance(auth.get('usage', '')),
        local_fallback_active=local_fallback_active(),
        parallel_local_active=parallel_local_active(),
        allowed_gpus=list(ALLOWED_GPUS),
        max_workers=MAX_WORKERS,
    )
    return snap


AUTOPILOT_META_KEY = 'colab_autopilot'


def _save_autopilot(enabled, gpu=None, workers=None, max_hours=None, whisper_model=None, fallback_local=True, parallel_local=True):
    try:
        payload = {'enabled': bool(enabled), 'updated': time.time()}
        if enabled:
            payload.update(
                gpu=str(gpu or DEFAULT_GPU).upper().strip(),
                workers=int(workers or 3),
                max_hours=float(max_hours or 168.0),
                whisper_model=str(whisper_model or 'small.en'),
                fallback_local=bool(fallback_local),
                parallel_local=bool(parallel_local),
            )
        store.set_meta(AUTOPILOT_META_KEY, json.dumps(payload))
    except Exception:
        logging.debug('Could not persist colab_autopilot state', exc_info=True)


def local_fallback_active():
    try:
        raw = store.meta(LOCAL_FALLBACK_META_KEY)
        if not raw:
            return False
        return bool(json.loads(raw).get('enabled'))
    except Exception:
        return False


def set_local_fallback_active(enabled, reason=''):
    try:
        store.set_meta(
            LOCAL_FALLBACK_META_KEY,
            json.dumps({'enabled': bool(enabled), 'reason': str(reason or ''), 'updated': time.time()}),
        )
    except Exception:
        logging.debug('Could not persist local fallback state', exc_info=True)


def parallel_local_active():
    try:
        raw = store.meta(LOCAL_PARALLEL_META_KEY)
        if not raw:
            return False
        return bool(json.loads(raw).get('enabled'))
    except Exception:
        return False


def set_parallel_local_active(enabled, reason=''):
    try:
        store.set_meta(
            LOCAL_PARALLEL_META_KEY,
            json.dumps({'enabled': bool(enabled), 'reason': str(reason or ''), 'updated': time.time()}),
        )
    except Exception:
        logging.debug('Could not persist parallel local state', exc_info=True)


def _parse_cu_balance(usage_text):
    import re as _re
    m = _re.search(r'balance:\s*([0-9]+(?:\.[0-9]+)?)', usage_text or '', flags=_re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _is_quota_exhausted_error(err_text):
    low = (err_text or '').lower()
    return any(tok in low for tok in (
        'insufficient compute units',
        'out of compute units',
        'no compute units',
        'usage limit',
        'quota exceeded',
    ))


def fallback_queued_to_local(limit=15, wake_fn=None, reason='Colab quota exhausted'):
    """Move queued Colab batch_jobs onto the local RTX GPU strictly using Qwen3-TTS 1.7B (never Kokoro)."""
    from bookdozer import catalogue, profiles, qwen3_local, speech

    if not qwen3_local.available():
        msg = 'Local Qwen3-TTS 1.7B GPU environment is unavailable; refused Kokoro fallback.'
        logging.warning('Colab -> local fallback aborted: %s', msg)
        set_local_fallback_active(False, reason=msg)
        return {'moved': 0, 'remaining_queued': _count_queued_jobs(), 'skipped': 0, 'errors': [msg], 'items': []}

    with store.db() as con:
        active_local = int(con.execute(
            "SELECT count(*) FROM jobs WHERE kind<>'quality' AND status IN ('queued','running','delivering','awaiting_plex','review')"
        ).fetchone()[0])
        free_slots = max(0, min(int(limit or 15), 25 - active_local))
        if free_slots <= 0:
            return {'moved': 0, 'remaining_queued': _count_queued_jobs(), 'skipped': 0, 'errors': [], 'items': []}
        rows = [
            dict(r) for r in con.execute(
                "SELECT id, book_id, title, author, voice_id FROM batch_jobs "
                "WHERE status='queued' ORDER BY priority_score DESC, created ASC LIMIT ?",
                (free_slots,),
            ).fetchall()
        ]

    moved = []
    skipped = 0
    errors = []
    for row in rows:
        jid = row['id']
        bid = int(row['book_id'])
        try:
            detail = catalogue.get(bid, detail=True)
            if not detail or not detail.get('available'):
                skipped += 1
                continue
            source = catalogue.source_file(bid)
            with source.open('rb') as stream:
                source_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            chosen_voice = row.get('voice_id') if row.get('voice_id') in speech.QWEN3_VOICE_IDS else speech.WEB_DEFAULT_VOICE
            opts = {
                'voice': chosen_voice,
                'style': 'natural',
                'pace': 1.0,
                'skip_notes': True,
                'skip_frontmatter': True,
                'clean_title': True,
                'tts_engine': 'qwen3',
                'speaker': speech.voice_info(chosen_voice)['name'],
                '_engine': speech.default_engine(chosen_voice),
                '_fallback_from_colab': jid,
                'source_sha256': source_sha,
            }
            opts = profiles.resolve(opts, detail)
            key = speech.cache_key(bid, opts, source_sha)
            local_job = store.create_job('book', detail, opts, key)
            _update_batch_job(jid, status='local_fallback', error=None)
            moved.append({'batch_job_id': jid, 'local_job_id': local_job['id'], 'book_id': bid, 'title': detail['title'], 'voice': chosen_voice})
        except ValueError as exc:
            errors.append(f"{row['title']}: {exc}")
            if 'queue is full' in str(exc).lower():
                break
        except Exception as exc:
            errors.append(f"{row['title']}: {type(exc).__name__}: {exc}"[:200])

    remaining = _count_queued_jobs()
    if remaining == 0:
        set_local_fallback_active(False, reason='All queued books moved to local RTX (Qwen3-TTS 1.7B).')
        set_parallel_local_active(False, reason='All queued books claimed.')
    if moved and wake_fn:
        wake_fn()
    logging.info(
        'Colab -> local Qwen3-TTS 1.7B handoff (%s): moved=%d remaining_queued=%d errors=%d',
        reason, len(moved), remaining, len(errors),
    )
    return {'moved': len(moved), 'remaining_queued': remaining, 'skipped': skipped, 'errors': errors, 'items': moved}


def _count_queued_jobs():
    with store.db() as con:
        return int(con.execute("SELECT count(*) FROM batch_jobs WHERE status='queued'").fetchone()[0])


def maybe_resume_autopilot(delay_sec=12.0):
    """Resume Colab autopilot on container boot if enabled and queued/orphaned books remain."""
    try:
        raw = store.meta(AUTOPILOT_META_KEY)
        if not raw:
            return False
        cfg = json.loads(raw)
        if not cfg.get('enabled'):
            return False
    except Exception:
        return False

    # Re-queue any batch jobs left stranded in 'running' by a container restart
    try:
        with store.db() as con:
            requeued = con.execute(
                "UPDATE batch_jobs SET status='queued', updated=? WHERE status='running'",
                (time.time(),),
            ).rowcount
        if requeued:
            logging.info('Colab autopilot boot recovery: re-queued %d interrupted book(s)', requeued)
    except Exception:
        logging.warning('Colab autopilot boot recovery failed to reset running jobs', exc_info=True)

    if not _has_queued_job():
        _save_autopilot(False)
        return False

    def _boot_launch():
        if delay_sec > 0:
            time.sleep(delay_sec)
        try:
            auth = check_auth(force=True)
            if not auth.get('authenticated'):
                logging.warning('Colab autopilot boot resume skipped: CLI not authenticated')
                return
            if not _has_queued_job():
                _save_autopilot(False)
                return
            start_worker(
                gpu=cfg.get('gpu', 'H100'),
                workers=int(cfg.get('workers', 3)),
                max_books=0,
                max_hours=float(cfg.get('max_hours', 168.0)),
                whisper_model=cfg.get('whisper_model', 'small.en'),
                fallback_local=bool(cfg.get('fallback_local', True)),
                parallel_local=bool(cfg.get('parallel_local', True)),
            )
            logging.info(
                'Colab autopilot resumed on boot (%s × %s, parallel_local=%s)',
                cfg.get('gpu', 'H100'), cfg.get('workers', 3), bool(cfg.get('parallel_local', True)),
            )
        except Exception:
            logging.warning('Colab autopilot boot resume failed', exc_info=True)

    threading.Thread(target=_boot_launch, daemon=True, name='bookdozer-colab-boot-resume').start()
    return True


def stop_worker(force=False):
    _STOP_EVENT.set()
    _save_autopilot(False)
    set_local_fallback_active(False, reason='Stopped by user.')
    set_parallel_local_active(False, reason='Stopped by user.')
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


def _candidate_gpus_for_round(requested_gpu, rnd, allow_fallback=True):
    """Prefer H100/A100 on Round 1; only include economy L4 fallback from Round 2 onward."""
    g = str(requested_gpu or DEFAULT_GPU).upper().strip()
    if not allow_fallback or g not in ('H100', 'A100'):
        return [g]
    fast_pair = ['H100', 'A100'] if g == 'H100' else ['A100', 'H100']
    return fast_pair if rnd == 0 else fast_pair + ['L4']


def _parse_setup_telemetry(out_text):
    """Extract actual CUDA GPU name, VRAM GB, and batch_size from BOOKDOZER_SETUP_OK line."""
    import re as _re
    m = _re.search(r'BOOKDOZER_SETUP_OK\s+gpu=(.+?)\s+vram_gb=([0-9.]+)\s+batch_size=(\d+)', out_text or '')
    if not m:
        return {}
    return {
        'gpu_name': m.group(1).strip(),
        'vram_gb': float(m.group(2)),
        'batch_size': int(m.group(3)),
    }


def _is_hard_alloc_stop(err_text):
    low = (err_text or '').lower()
    return any(tok in low for tok in (
        'too many active sessions',
        'allocation refused',
        '412',
        'insufficient compute units',
        'out of compute units',
        'usage limit',
    ))


def _is_disconnect_error(err_text):
    low = (err_text or '').lower()
    return any(tok in low for tok in (
        'connection was lost',
        'not found',
        'websocket',
        'broken pipe',
        'timed out',
        'went idle',
        'silent',
        'remote end closed',
        '502 bad gateway',
        '503 service unavailable',
        '504 gateway',
    ))


def start_worker(gpu=DEFAULT_GPU, workers=1, max_books=0, max_hours=48.0, whisper_model='small.en', fallback_local=True, parallel_local=True, runner_ops=None):
    """Launch 1..4 parallel background Colab Ultra GPU workers (single-flight coordinator), or route to local RTX Qwen3-TTS 1.7B."""
    gpu = str(gpu or DEFAULT_GPU).upper().strip()
    if gpu not in ALLOWED_GPUS:
        raise ValueError(f'Unsupported GPU {gpu!r}. Choose one of {", ".join(ALLOWED_GPUS)}.')
    n_workers = max(1, min(MAX_WORKERS, int(workers or 1)))
    max_books = max(0, min(250, int(max_books or 0)))
    max_hours = max(0.5, min(168.0, float(max_hours or 48.0)))
    fallback_local = bool(fallback_local)
    parallel_local = bool(parallel_local)

    if not _has_queued_job():
        raise ValueError('No queued Colab books found. Add books from your reading-list basket first.')

    # Direct Local RTX selection from the get-go (Qwen3-TTS 1.7B only — never Kokoro)
    if gpu == 'LOCAL':
        from bookdozer import worker as local_worker
        _save_autopilot(False)
        lim = max_books if max_books else 15
        res = fallback_queued_to_local(limit=lim, wake_fn=local_worker.WAKE.set, reason='Selected Local RTX (Qwen3-TTS 1.7B)')
        if not max_books and res['remaining_queued'] > 0:
            set_local_fallback_active(True, reason='Selected Local RTX (Qwen3-TTS 1.7B)')
        msg = (
            f"Queued {res['moved']} book(s) on local RTX (Qwen3-TTS 1.7B)"
            + (f" ({res['remaining_queued']} more will auto-feed as slots free)." if res['remaining_queued'] else '.')
            if res['moved'] else (res['errors'][0] if res['errors'] else 'Local RTX queue is currently full.')
        )
        with _LOCK:
            _STATE.update(
                running=False,
                phase='idle',
                gpu='LOCAL',
                requested_gpu='LOCAL',
                active_workers=0,
                error=None if res['moved'] else msg,
                last_message=msg,
            )
        return bool(res['moved']), status(quick=True)

    auth = None
    if runner_ops is None:
        auth = check_auth(force=True)
        if not auth['installed']:
            raise RuntimeError('google-colab-cli is not installed.')
        if not auth['authenticated']:
            raise RuntimeError('Colab CLI is not signed in yet. Run one-time `colab usage` login first.')
        cu_bal = _parse_cu_balance(auth.get('usage', ''))
        if cu_bal is not None and cu_bal < CU_LOW_WATERMARK and fallback_local:
            from bookdozer import worker as local_worker
            _save_autopilot(False)
            res = fallback_queued_to_local(limit=15, wake_fn=local_worker.WAKE.set, reason=f'Colab quota exhausted ({cu_bal:.2f} CU)')
            if res['remaining_queued'] > 0:
                set_local_fallback_active(True, reason=f'Colab quota exhausted ({cu_bal:.2f} CU)')
            msg = (
                f"Colab quota low ({cu_bal:.2f} CU) — handed off {res['moved']} book(s) to local RTX (Qwen3-TTS 1.7B)."
                if res['moved'] else (res['errors'][0] if res['errors'] else f'Colab quota exhausted ({cu_bal:.2f} CU).')
            )
            with _LOCK:
                _STATE.update(running=False, phase='idle', active_workers=0, error=None if res['moved'] else msg, last_message=msg)
            return bool(res['moved']), status(quick=True)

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
            requested_gpu=gpu,
            requested_workers=n_workers,
            active_workers=0,
            actual_gpus_summary='',
            workers={},
            current_job_id=None,
            current_title='',
            completed=0,
            failed=0,
            max_books=max_books,
            started_at=time.time(),
            finished_at=None,
            stop_requested=False,
            quota_exhausted=False,
            fallback_local=fallback_local,
            parallel_local=parallel_local,
            last_message=f'Provisioning {n_workers} Colab Ultra {gpu} GPU{"s" if n_workers > 1 else ""}…',
            error=None,
        )
    set_local_fallback_active(False)
    if runner_ops is None:
        _save_autopilot(
            True, gpu=gpu, workers=n_workers, max_hours=max_hours,
            whisper_model=whisper_model, fallback_local=fallback_local, parallel_local=parallel_local,
        )
        if parallel_local:
            from bookdozer import qwen3_local, worker as local_worker
            if qwen3_local.available():
                set_parallel_local_active(True, reason='Parallel Local RTX (Qwen3-TTS 1.7B)')
                local_worker.WAKE.set()
            else:
                set_parallel_local_active(False, reason='Local Qwen3-TTS 1.7B unavailable')
        else:
            set_parallel_local_active(False, reason='Parallel local disabled')

    def _refresh_summary_locked():
        wmap = _STATE['workers']
        live = [w for w in wmap.values() if w.get('phase') not in ('stopped', 'failed')]
        allocated = [w for w in live if w.get('phase') not in ('provisioning', 'waiting') or w.get('gpu_name')]
        _STATE['active_workers'] = len(allocated)
        # Summarize actual allocated GPUs (e.g. "2× NVIDIA L4 (22GB · bs=24)")
        by_hw = {}
        for w in allocated:
            hw = w.get('gpu_name') or w.get('gpu') or ''
            if not hw:
                continue
            detail = []
            if w.get('vram_gb'):
                detail.append(f"{int(round(w['vram_gb']))}GB")
            if w.get('batch_size'):
                detail.append(f"bs={w['batch_size']}")
            label = f"{hw} ({' · '.join(detail)})" if detail else hw
            by_hw[label] = by_hw.get(label, 0) + 1
        _STATE['actual_gpus_summary'] = ' + '.join(f'{cnt}× {lbl}' for lbl, cnt in by_hw.items())
        synth = [w for w in live if w.get('job_id')]
        if synth:
            _STATE['phase'] = 'synthesizing'
            _STATE['current_job_id'] = synth[0]['job_id']
            _STATE['current_title'] = synth[0]['title']
            parts = [f"{w.get('gpu_name') or w['gpu']}: {w['message']}" for w in synth]
            _STATE['last_message'] = ' | '.join(parts)
        elif live:
            _STATE['phase'] = live[0].get('phase', 'setup')
            _STATE['last_message'] = live[0].get('message', '')

    def _set_worker(session_name, **kw):
        with _LOCK:
            cur = _STATE['workers'].setdefault(session_name, {
                'session': session_name, 'gpu': gpu, 'requested_gpu': gpu,
                'gpu_name': '', 'vram_gb': 0.0, 'batch_size': 0, 'realtime_factor': 0.0,
                'phase': 'provisioning',
                'job_id': None, 'title': '', 'chapters_done': 0, 'chapters_total': 0, 'message': '',
            })
            cur.update(**kw)
            _refresh_summary_locked()

    book_attempts = {}

    def _run_one_worker(worker_idx):
        session_name = SESSION_NAME if n_workers == 1 else f'{SESSION_NAME}-{worker_idx}'
        ops = _make_session_ops(session_name, base_ops=runner_ops)
        session_created = False
        active_gpu = gpu
        deadline = time.monotonic() + max_hours * 3600.0
        incoming_root = RUNTIME / 'data' / 'colab-staging' / 'incoming'
        incoming_root.mkdir(parents=True, exist_ok=True)
        final_reason = ''
        consec_vm_failures = 0
        alloc_cooldown = ALLOC_COOLDOWN_SEC if runner_ops is None else 0.0
        reprov_cooldown = REPROVISION_COOLDOWN_SEC if runner_ops is None else 0.0
        setup_retry_wait = 10.0 if runner_ops is None else 0.0
        round_wait = 60.0 if runner_ops is None else 0.0

        def _stop_current_session():
            nonlocal session_created
            if not session_created:
                return
            session_created = False
            try:
                ops['stop_session']()
            except Exception:
                logging.warning('Failed to stop Colab session %s', session_name, exc_info=True)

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

            max_rounds = 3 if runner_ops is None else 1
            while not _STOP_EVENT.is_set():
                if time.monotonic() >= deadline:
                    final_reason = 'Reached session time cap.'
                    break
                with _LOCK:
                    if max_books and _STATE['completed'] >= max_books:
                        final_reason = f'Completed {max_books} book{"s" if max_books != 1 else ""}.'
                        break
                if not _has_queued_job():
                    final_reason = 'Queue empty.'
                    break

                # ---- Stage A: Provision GPU (auto-retry on 503/pool-busy; hard stop on 412/quota) ----
                session_created = False
                last_alloc_err = ''
                hard_stop = False
                for rnd in range(max_rounds):
                    if _STOP_EVENT.is_set():
                        break
                    try_gpus = _candidate_gpus_for_round(gpu, rnd, allow_fallback=(runner_ops is None))
                    for candidate_gpu in try_gpus:
                        if _STOP_EVENT.is_set():
                            break
                        rnd_note = f' (round {rnd + 1}/{max_rounds})' if rnd > 0 else ''
                        _set_worker(
                            session_name,
                            gpu=candidate_gpu, gpu_name='', vram_gb=0.0, batch_size=0, realtime_factor=0.0,
                            phase='provisioning',
                            message=f'Provisioning {candidate_gpu}{rnd_note}…',
                        )
                        try:
                            res = ops['new_session'](candidate_gpu)
                            if getattr(res, 'returncode', 0) == 0:
                                active_gpu = candidate_gpu
                                session_created = True
                                break
                            last_alloc_err = _clean_cli_error(getattr(res, 'stderr', '') or getattr(res, 'stdout', ''))
                            if _is_quota_exhausted_error(last_alloc_err):
                                hard_stop = True
                                break
                            if _is_hard_alloc_stop(last_alloc_err):
                                # In production, 412 / concurrency cap can be per-GPU-tier or
                                # transient while a stopped VM releases; try remaining GPU tiers
                                # and retry after cooldown instead of permanently killing this slot.
                                if runner_ops is not None:
                                    hard_stop = True
                                    break
                                logging.warning(
                                    'Colab %s (%s) allocation capped (%s) — trying fallback tier',
                                    session_name, candidate_gpu, last_alloc_err[:90],
                                )
                        except subprocess.TimeoutExpired:
                            last_alloc_err = f'{candidate_gpu} timed out (Colab pool busy)'
                            logging.warning('Colab %s (%s) allocation timed out', session_name, candidate_gpu)
                    if session_created or hard_stop:
                        break
                    if rnd + 1 < max_rounds and not _STOP_EVENT.is_set():
                        _set_worker(session_name, phase='waiting', message=f'Colab busy ({last_alloc_err[:60]}) — retrying in 60s…')
                        _STOP_EVENT.wait(round_wait)

                if _STOP_EVENT.is_set():
                    final_reason = 'Stopped by user.'
                    break

                if not session_created:
                    if hard_stop:
                        if _is_quota_exhausted_error(last_alloc_err):
                            with _LOCK:
                                _STATE['quota_exhausted'] = True
                            final_reason = f'Colab quota exhausted ({last_alloc_err[:75]})'
                        else:
                            final_reason = f'Colab concurrency cap ({last_alloc_err[:75]})'
                        _set_worker(session_name, phase='failed', message=final_reason)
                        return
                    consec_vm_failures += 1
                    if runner_ops is not None and consec_vm_failures >= MAX_CONSEC_VM_FAILURES:
                        final_reason = f'Could not allocate {gpu}: {last_alloc_err[:90]}'
                        _set_worker(session_name, phase='failed', message=final_reason)
                        return
                    wait_sec = min(alloc_cooldown, max(0.0, deadline - time.monotonic()))
                    if wait_sec <= 0 and runner_ops is None:
                        final_reason = 'Reached session time cap while waiting for GPU.'
                        break
                    mins = max(1, int(round(wait_sec / 60.0)))
                    _set_worker(
                        session_name,
                        phase='waiting',
                        message=f'Colab pool busy ({last_alloc_err[:50]}) — auto-retrying in {mins}m…',
                    )
                    _STOP_EVENT.wait(wait_sec)
                    continue

                # ---- Stage B: Upload bootstrap + install Qwen3-TTS 1.7B + Whisper QA ----
                try:
                    _set_worker(session_name, gpu=active_gpu, phase='setup', message=f'Uploading Bookdozer worker & voices to {active_gpu}…')
                    with tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False) as tf:
                        boot_tar = Path(tf.name)
                    try:
                        _build_bootstrap_archive(boot_tar)
                        up = ops['upload'](boot_tar, 'content/bookdozer-bootstrap.tar.gz')
                        if getattr(up, 'returncode', 0) != 0:
                            raise RuntimeError(f"Bootstrap upload failed: {_clean_cli_error(getattr(up, 'stderr', '') or getattr(up, 'stdout', ''))}")
                    finally:
                        boot_tar.unlink(missing_ok=True)

                    _set_worker(session_name, phase='setup', message=f'Installing Qwen3-TTS 1.7B + Whisper QA on {active_gpu}…')
                    setup_out = ops['exec_script'](_REMOTE_SETUP_SCRIPT, timeout=SETUP_TIMEOUT_SEC)
                    hw_info = _parse_setup_telemetry(setup_out)
                    if hw_info:
                        _set_worker(session_name, **hw_info)
                except Exception as setup_exc:
                    setup_msg = _clean_cli_error(setup_exc)
                    logging.warning(
                        'Colab %s (%s) setup failed (%s) — recycling session',
                        session_name, active_gpu, setup_msg,
                    )
                    _stop_current_session()
                    consec_vm_failures += 1
                    if consec_vm_failures >= MAX_CONSEC_VM_FAILURES or _STOP_EVENT.is_set():
                        if runner_ops is not None or _STOP_EVENT.is_set():
                            final_reason = f'Setup failed {consec_vm_failures}×: {setup_msg[:100]}'
                            _set_worker(session_name, phase='failed', message=final_reason)
                            return
                        wait_sec = min(alloc_cooldown, max(0.0, deadline - time.monotonic()))
                        if wait_sec <= 0:
                            final_reason = 'Reached session time cap after setup retries.'
                            break
                        consec_vm_failures = 0
                        mins = max(1, int(round(wait_sec / 60.0)))
                        logging.warning('Colab %s setup failed repeatedly — cooling down %dm before auto-retry', session_name, mins)
                        _set_worker(
                            session_name,
                            gpu_name='', vram_gb=0.0, batch_size=0, realtime_factor=0.0,
                            phase='waiting',
                            message=f'Setup hiccups ({setup_msg[:45]}) — auto-retrying in {mins}m…',
                        )
                        _STOP_EVENT.wait(wait_sec)
                        continue
                    _set_worker(
                        session_name,
                        gpu_name='', vram_gb=0.0, batch_size=0, realtime_factor=0.0,
                        phase='waiting',
                        message=f'Setup failed ({setup_msg[:55]}) — recycling VM…',
                    )
                    _STOP_EVENT.wait(setup_retry_wait)
                    continue

                # ---- Stage C: Synthesize queued books on this VM ----
                consec_book_failures = 0
                need_reprovision = False
                while not _STOP_EVENT.is_set():
                    if time.monotonic() >= deadline:
                        final_reason = 'Reached session time cap.'
                        _set_worker(session_name, phase='stopping', message=final_reason)
                        break
                    with _LOCK:
                        if max_books and _STATE['completed'] >= max_books:
                            final_reason = f'Completed {max_books} book{"s" if max_books != 1 else ""}.'
                            break
                    job = _claim_next_queued_job()
                    if not job:
                        final_reason = 'Queue empty.'
                        break

                    jid = job['id']
                    title = job['title']
                    ctot = int(job.get('chapters_total') or 0)
                    _set_worker(session_name, phase='synthesizing', job_id=jid, title=title,
                                chapters_done=0, chapters_total=ctot, realtime_factor=0.0,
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
                            _update_batch_job(jid, chapters_done=cdone, chapters_total=total_c, audio_seconds=asec)
                            speed_txt = f' · {rtf:.1f}× RT' if rtf > 0 else ''
                            ch_txt = f' ({ctitle[:28]})' if ctitle else ''
                            _set_worker(
                                session_name,
                                chapters_done=cdone,
                                chapters_total=total_c,
                                realtime_factor=round(rtf, 2) if rtf > 0 else 0.0,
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
                        consec_book_failures = 0
                        consec_vm_failures = 0
                        _set_worker(session_name, job_id=None, title='', message=f'Delivered "{title}" to Plex + ABS.')
                        try:
                            ops['exec_script'](_remote_cleanup_script(jid), timeout=60)
                        except Exception:
                            pass
                    except Exception as exc:
                        msg = _clean_cli_error(exc)
                        logging.warning('Colab worker %s book %s (%s) failed: %s', session_name, jid, title, msg)
                        if _is_disconnect_error(msg):
                            _update_batch_job(jid, status='queued', error=None)
                            consec_vm_failures += 1
                            need_reprovision = True
                            _set_worker(
                                session_name,
                                gpu_name='', vram_gb=0.0, batch_size=0, realtime_factor=0.0,
                                phase='waiting', job_id=None, title='',
                                message=f'VM disconnected on "{title}" (re-queued) — reprovisioning…',
                            )
                            break
                        with _LOCK:
                            attempts = book_attempts.get(jid, 0) + 1
                            book_attempts[jid] = attempts
                        if attempts < MAX_BOOK_ATTEMPTS:
                            _update_batch_job(jid, status='queued', error=None)
                            consec_book_failures += 1
                            _set_worker(
                                session_name, job_id=None, title='',
                                message=f'Retrying "{title}" later (attempt {attempts}/{MAX_BOOK_ATTEMPTS}): {msg[:80]}',
                            )
                            if runner_ops is None:
                                _STOP_EVENT.wait(10.0)
                        else:
                            _update_batch_job(jid, status='failed', error=msg[:400])
                            with _LOCK:
                                _STATE['failed'] += 1
                            consec_book_failures += 1
                            _set_worker(session_name, job_id=None, title='', message=f'Failed "{title}": {msg[:120]}')
                        if consec_book_failures >= 3:
                            consec_vm_failures += 1
                            need_reprovision = True
                            _set_worker(
                                session_name,
                                gpu_name='', vram_gb=0.0, batch_size=0, realtime_factor=0.0,
                                phase='waiting', job_id=None, title='',
                                message='3 consecutive book errors — recycling Colab VM…',
                            )
                            break

                if need_reprovision and not _STOP_EVENT.is_set():
                    _stop_current_session()
                    if consec_vm_failures >= MAX_CONSEC_VM_FAILURES:
                        if runner_ops is not None:
                            final_reason = f'Stopped after {consec_vm_failures} VM disconnects/recycles.'
                            _set_worker(session_name, phase='failed', message=final_reason)
                            return
                        wait_sec = min(alloc_cooldown, max(0.0, deadline - time.monotonic()))
                        if wait_sec <= 0:
                            final_reason = 'Reached session time cap after VM recycles.'
                            break
                        consec_vm_failures = 0
                        mins = max(1, int(round(wait_sec / 60.0)))
                        logging.warning('Colab %s hit repeated VM recycles — cooling down %dm before auto-retry', session_name, mins)
                        _set_worker(session_name, phase='waiting', message=f'Colab unstable — cooling down {mins}m before auto-retry…')
                        _STOP_EVENT.wait(wait_sec)
                        continue
                    wait_sec = min(reprov_cooldown, max(0.0, deadline - time.monotonic()))
                    if wait_sec > 0:
                        mins = max(1, int(round(wait_sec / 60.0)))
                        _set_worker(session_name, phase='waiting', message=f'Reprovisioning fresh GPU in {mins}m…')
                        _STOP_EVENT.wait(wait_sec)
                    continue
                break
        except Exception as exc:
            msg = _clean_cli_error(exc)
            logging.exception('Colab worker %s stopped with error', session_name)
            final_reason = msg[:160]
            _set_worker(session_name, phase='failed', job_id=None, title='', message=final_reason)
        finally:
            if session_created:
                _set_worker(session_name, phase='stopping', message='Shutting down Colab GPU…')
                _stop_current_session()
            if not final_reason and _STOP_EVENT.is_set():
                final_reason = 'Stopped by user.'
            with _LOCK:
                cur_phase = _STATE['workers'].get(session_name, {}).get('phase')
            end_phase = 'failed' if cur_phase == 'failed' else 'stopped'
            logging.warning('Colab worker %s exiting (%s): %s', session_name, end_phase, final_reason or 'Stopped')
            _set_worker(session_name, phase=end_phase, job_id=None, title='', message=final_reason or 'Stopped')

    def _coordinator():
        threads = [
            threading.Thread(target=_run_one_worker, args=(i,), daemon=True, name=f'bookdozer-colab-{i}')
            for i in range(1, n_workers + 1)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        auth_after = check_auth(force=True) if runner_ops is None else {}
        cu_after = _parse_cu_balance(auth_after.get('usage', ''))
        with _LOCK:
            done_n = _STATE['completed']
            fail_n = _STATE['failed']
            quota_hit = bool(_STATE.get('quota_exhausted')) or (cu_after is not None and cu_after < CU_LOW_WATERMARK)
            fail_msgs = [w.get('message', '') for w in _STATE['workers'].values() if w.get('phase') == 'failed' and w.get('message')]
            err = None
            if done_n == 0 and fail_n == 0 and fail_msgs:
                err = fail_msgs[0]

        handoff_msg = ''
        if fallback_local and not _STOP_EVENT.is_set() and quota_hit and _has_queued_job():
            from bookdozer import worker as local_worker
            _save_autopilot(False)
            fb = fallback_queued_to_local(limit=15, wake_fn=local_worker.WAKE.set, reason='Colab quota exhausted')
            if fb['remaining_queued'] > 0 and fb['moved'] > 0:
                set_local_fallback_active(True, reason='Colab quota exhausted')
            if fb['moved'] > 0:
                handoff_msg = (
                    f"Colab quota exhausted — handed off {fb['moved']} queued book(s) to local RTX (Qwen3-TTS 1.7B)"
                    + (f" ({fb['remaining_queued']} more queued for local auto-feed)." if fb['remaining_queued'] else '.')
                )
                err = None
            elif fb['errors']:
                handoff_msg = f"Colab quota exhausted; local Qwen3 fallback unavailable: {fb['errors'][0]}"

        with _LOCK:
            _STATE.update(
                running=False,
                phase='idle',
                active_workers=0,
                current_job_id=None,
                current_title='',
                finished_at=time.time(),
                error=err,
                last_message=handoff_msg or err or f'Finished: {done_n} delivered{f", {fail_n} failed" if fail_n else ""}. All Colab GPUs released.',
            )
        if runner_ops is None and not _has_queued_job():
            _save_autopilot(False)

    threading.Thread(target=_coordinator, daemon=True, name='bookdozer-colab-coordinator').start()
    return True, status(quick=True)
