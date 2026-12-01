"""Headless Google Colab Ultra runner using the official google-colab-cli.

Automates the full Colab audiobook batch lifecycle from your host machine with zero
browser clicks after one-time `colab` OAuth sign-in:
1. Spins up a Colab GPU runtime (`colab new -s booksmith --gpu L4|A100`)
2. Uploads colab_worker.py, abs_metadata.py, and Qwen3 golden voice anchors
3. Installs Qwen3-TTS + faster-whisper + mutagen once per session
4. For each queued book in `batch_jobs`:
   - Uploads `packet.json.gz` straight to Colab NVMe (`/content/booksmith`)
   - Synthesizes chapters + runs optional Whisper QA on the Colab GPU
   - Downloads the completed bundle tarball back to your host machine
   - Calls `colab_ingest.ingest_bundle()` to verify SHA-256s, publish to NAS,
     scan Plex Booksmith library, and write Audiobookshelf metadata + ratings
   - Cleans remote book scratch files so VM disk never fills up
5. ALWAYS runs `colab stop -s booksmith` in a finally block so zero Compute
   Units burn idle once the queue drains or the user stops the run.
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

import colab_ingest
import store
from settings import CONFIG, ROOT, RUNTIME

SESSION_NAME = 'booksmith'
ALLOWED_GPUS = ('A100', 'L4', 'T4', 'H100')
DEFAULT_GPU = 'A100'

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_STATE = {
    'running': False,
    'phase': 'idle',
    'gpu': DEFAULT_GPU,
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
import importlib.util, os, subprocess, sys, tarfile, torch
from pathlib import Path

root = Path('/content/booksmith')
root.mkdir(parents=True, exist_ok=True)
tar_path = Path('/content/booksmith-bootstrap.tar.gz')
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

print(f'BOOKSMITH_SETUP_OK gpu={gpu_name} vram_gb={vram_gb:.1f} batch_size={auto_bs}', flush=True)
""".strip()

# Fix missing shutil import inside _REMOTE_SETUP_SCRIPT
_REMOTE_SETUP_SCRIPT = _REMOTE_SETUP_SCRIPT.replace('import importlib.util, os,', 'import importlib.util, os, shutil,')


def _remote_run_one_script(job_id, whisper_model='small.en'):
    return f"""
import hashlib, json, os, shutil, subprocess, sys, tarfile, torch
from pathlib import Path

job_id = {job_id!r}
whisper_model = {whisper_model!r}
root = Path('/content/booksmith')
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

# Move uploaded packet from /content into queue_dir/<job_id>/packet.json.gz
for p in list(queue_dir.iterdir()):
    shutil.rmtree(p, ignore_errors=True)
pkt_src = Path('/content/booksmith-current-packet.json.gz')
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
rc = subprocess.run(cmd, env=env).returncode
if rc != 0:
    raise RuntimeError(f'colab_worker exited with status {{rc}}')

bundle_dir = done_dir / job_id
if not (bundle_dir / 'bundle-complete.json').is_file():
    raise RuntimeError(f'Missing bundle-complete.json in {{bundle_dir}}')

# Pack and split into <=28 MiB chunks so Jupyter Contents API downloads never hit JSON payload limits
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
print('BOOKSMITH_BOOK_OK', json.dumps(manifest), flush=True)
""".strip()


def _remote_cleanup_script(job_id):
    return f"""
import shutil
from pathlib import Path
root = Path('/content/booksmith')
for p in (root / 'queue' / {job_id!r}, root / 'work' / {job_id!r}, root / 'done' / {job_id!r}):
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
out_dir = root / 'out'
if out_dir.is_dir():
    for p in out_dir.glob({f'{job_id}.*'!r}):
        p.unlink(missing_ok=True)
print('BOOKSMITH_CLEAN_OK', {job_id!r}, flush=True)
""".strip()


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
        raise RuntimeError('google-colab-cli is not installed. Expected under C:\\Booksmith\\colab-cli-env.')
    cmd = [cli, *args]
    env = _cli_env()
    if extra_env:
        env.update(extra_env)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        env=env,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    return res


def check_auth(force=False):
    """Non-blocking check whether google-colab-cli already holds a stored OAuth token."""
    now = time.time()
    ttl = 60.0 if _AUTH_CACHE['authenticated'] else 10.0
    if not force and _AUTH_CACHE['authenticated'] is not None and (now - _AUTH_CACHE['checked_at']) < ttl:
        return {'installed': bool(colab_cli_path()), **_AUTH_CACHE}
    cli = colab_cli_path()
    if not cli:
        return {'installed': False, 'authenticated': False, 'account': '', 'usage': ''}
    # Inspect keyring directly in the colab-cli venv so we NEVER accidentally launch a browser popup from the server!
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
    if has_token:
        try:
            u = _run_cli(['usage'], timeout=12)
            if u.returncode == 0:
                usage_text = ' '.join(ln.strip() for ln in u.stdout.splitlines() if ln.strip())[:180]
        except Exception:
            pass
    _AUTH_CACHE.update(checked_at=now, authenticated=has_token, account=account, usage=usage_text)
    return {'installed': True, 'authenticated': has_token, 'account': account, 'usage': usage_text}


def _build_bootstrap_archive(dest_tar_gz):
    voices_root = RUNTIME / 'data' / 'voices'
    with tarfile.open(dest_tar_gz, 'w:gz') as tf:
        for fname in ('colab_worker.py', 'abs_metadata.py'):
            src = ROOT / fname
            if not src.is_file():
                raise FileNotFoundError(f'Missing required worker script: {src}')
            tf.add(src, arcname=f'code/{fname}')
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


def _next_queued_job():
    with store.db() as con:
        row = con.execute(
            "SELECT id, book_id, title, author, voice_id, packet_path, drive_bundle "
            "FROM batch_jobs WHERE status='queued' ORDER BY priority_score DESC, created ASC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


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
    drive_ref = job.get('drive_bundle') or f"gdrive:BooksmithBatch/queue/{job['id']}"
    if shutil.which('rclone'):
        res = subprocess.run(
            ['rclone', 'copy', drive_ref, str(local_dir)],
            capture_output=True, text=True, timeout=300,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if res.returncode == 0 and target.is_file():
            return target
    raise FileNotFoundError(f"Could not locate packet.json.gz locally or on Drive for job {job['id']}")


def _exec_remote_script(script_text, timeout=7200, on_line=None):
    cli = colab_cli_path()
    if not cli:
        raise RuntimeError('google-colab-cli is not installed.')
    with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False, encoding='utf-8') as tf:
        tf.write(script_text)
        tmp_path = Path(tf.name)
    try:
        cmd = [cli, 'exec', '-s', SESSION_NAME, '--timeout', '0', '-f', str(tmp_path)]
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
            raise RuntimeError((out or f'exit {rc}').strip()[-400:])
        return out
    finally:
        tmp_path.unlink(missing_ok=True)


def status(quick=False):
    with _LOCK:
        snap = dict(_STATE)
    auth = check_auth(force=not quick)
    snap.update(
        cli_installed=auth['installed'],
        authenticated=auth['authenticated'],
        usage=auth.get('usage', ''),
        allowed_gpus=list(ALLOWED_GPUS),
    )
    return snap


def stop_worker(force=False):
    _STOP_EVENT.set()
    with _LOCK:
        _STATE['stop_requested'] = True
        if _STATE['running']:
            _STATE['last_message'] = 'Stopping Colab session and releasing GPU…' if force else 'Will stop and release GPU after current book…'
    if force:
        try:
            _run_cli(['stop', '-s', SESSION_NAME], timeout=30)
        except Exception:
            logging.warning('Force stop of Colab session failed', exc_info=True)
    return status(quick=True)


def start_worker(gpu=DEFAULT_GPU, max_books=0, max_hours=12.0, whisper_model='small.en', runner_ops=None):
    """Launch the background Colab Ultra GPU runner (single-flight)."""
    gpu = str(gpu or DEFAULT_GPU).upper().strip()
    if gpu not in ALLOWED_GPUS:
        raise ValueError(f'Unsupported GPU {gpu!r}. Choose one of {", ".join(ALLOWED_GPUS)}.')
    max_books = max(0, min(250, int(max_books or 0)))
    max_hours = max(0.5, min(22.0, float(max_hours or 12.0)))

    if runner_ops is None:
        auth = check_auth(force=True)
        if not auth['installed']:
            raise RuntimeError('google-colab-cli is not installed.')
        if not auth['authenticated']:
            raise RuntimeError('Colab CLI is not signed in yet. Run one-time `colab usage` login first.')

    if _next_queued_job() is None:
        raise ValueError('No queued Colab books found. Add books from your WantToRead basket first.')

    with _LOCK:
        if _STATE['running']:
            return False, status(quick=True)
        _STOP_EVENT.clear()
        _STATE.update(
            running=True,
            phase='provisioning',
            gpu=gpu,
            current_job_id=None,
            current_title='',
            completed=0,
            failed=0,
            max_books=max_books,
            started_at=time.time(),
            finished_at=None,
            stop_requested=False,
            last_message=f'Provisioning Colab Ultra {gpu} GPU…',
            error=None,
        )

    def _set(**kw):
        with _LOCK:
            _STATE.update(**kw)

    def _default_ops():
        return {
            'new_session': lambda g: _run_cli(
                ['new', '-s', SESSION_NAME, '--gpu', g],
                timeout=95,
                extra_env={'COLAB_CLI_ASSIGN_RETRIES': '0', 'COLAB_CLI_REQUEST_TIMEOUT': '85'},
            ),
            'upload': lambda local, remote: _run_cli(['upload', '-s', SESSION_NAME, str(local), remote], timeout=300),
            'download': lambda remote, local: _run_cli(['download', '-s', SESSION_NAME, remote, str(local)], timeout=900),
            'exec_script': _exec_remote_script,
            'stop_session': lambda: _run_cli(['stop', '-s', SESSION_NAME], timeout=60),
            'ingest': lambda d: colab_ingest.ingest_bundle(d),
        }

    ops = runner_ops or _default_ops()

    def _run():
        session_created = False
        active_gpu = gpu
        deadline = time.monotonic() + max_hours * 3600.0
        incoming_root = RUNTIME / 'data' / 'colab-staging' / 'incoming'
        incoming_root.mkdir(parents=True, exist_ok=True)
        try:
            # Ensure any stale session with the same name is cleared cleanly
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
                    _set(gpu=candidate_gpu, last_message=f'Provisioning Colab Ultra {candidate_gpu} GPU{rnd_note}…')
                    try:
                        res = ops['new_session'](candidate_gpu)
                        if getattr(res, 'returncode', 0) == 0:
                            active_gpu = candidate_gpu
                            session_created = True
                            break
                        last_alloc_err = (getattr(res, 'stderr', '') or getattr(res, 'stdout', '')).strip()[:260]
                    except subprocess.TimeoutExpired:
                        last_alloc_err = f'{candidate_gpu} allocation timed out (Google Colab pool busy)'
                        logging.warning('Colab %s allocation timed out; trying fallback if available', candidate_gpu)
                if session_created:
                    break
                if rnd + 1 < max_rounds and not _STOP_EVENT.is_set():
                    _set(last_message=f'Google Colab GPU pool temporarily busy ({last_alloc_err[:80]}) — retrying in 60s…')
                    _STOP_EVENT.wait(60.0)
            if not session_created:
                raise RuntimeError(f'Failed to start Colab {gpu}: {last_alloc_err}')

            _set(phase='setup', last_message='Uploading Booksmith worker & golden voice anchors…')
            with tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False) as tf:
                boot_tar = Path(tf.name)
            try:
                _build_bootstrap_archive(boot_tar)
                up = ops['upload'](boot_tar, 'content/booksmith-bootstrap.tar.gz')
                if getattr(up, 'returncode', 0) != 0:
                    raise RuntimeError(f"Bootstrap upload failed: {(getattr(up, 'stderr', '') or getattr(up, 'stdout', '')).strip()[:240]}")
            finally:
                boot_tar.unlink(missing_ok=True)

            _set(phase='setup', last_message='Installing Qwen3-TTS 1.7B + Whisper QA on Colab GPU…')
            ops['exec_script'](_REMOTE_SETUP_SCRIPT, timeout=900)

            done_cnt = 0
            fail_cnt = 0
            consec_failures = 0

            while not _STOP_EVENT.is_set():
                if time.monotonic() >= deadline:
                    _set(last_message='Reached session time cap; stopping cleanly and releasing GPU.')
                    break
                if max_books and done_cnt >= max_books:
                    _set(last_message=f'Reached batch cap ({max_books} books); releasing GPU.')
                    break
                job = _next_queued_job()
                if not job:
                    _set(last_message='All queued Colab books complete! Releasing GPU.')
                    break

                jid = job['id']
                title = job['title']
                _set(phase='synthesizing', current_job_id=jid, current_title=title,
                     last_message=f'Synthesizing "{title}" on Colab {active_gpu}…')
                _update_batch_job(jid, status='running', error=None)

                try:
                    pkt = _ensure_local_packet(job)
                    up_pkt = ops['upload'](pkt, 'content/booksmith-current-packet.json.gz')
                    if getattr(up_pkt, 'returncode', 0) != 0:
                        raise RuntimeError(f"Packet upload failed: {(getattr(up_pkt, 'stderr', '') or getattr(up_pkt, 'stdout', '')).strip()[:200]}")

                    def _on_progress_line(line):
                        idx = line.find('BOOKSMITH_PROGRESS ')
                        if idx < 0:
                            return
                        try:
                            info = json.loads(line[idx + len('BOOKSMITH_PROGRESS '):].strip())
                        except ValueError:
                            return
                        cdone = int(info.get('chapters_done') or 0)
                        ctot = int(info.get('chapters_total') or 0)
                        asec = float(info.get('audio_seconds') or 0.0)
                        rtf = float(info.get('realtime_factor') or 0.0)
                        ctitle = str(info.get('chapter_title') or '')
                        _update_batch_job(jid, chapters_done=cdone, audio_seconds=asec)
                        speed_txt = f' · {rtf:.1f}× RT' if rtf > 0 else ''
                        ch_txt = f' ({ctitle[:32]})' if ctitle else ''
                        _set(last_message=f'"{title}" — Ch {cdone}/{ctot}{ch_txt}{speed_txt}')

                    try:
                        ops['exec_script'](_remote_run_one_script(jid, whisper_model=whisper_model), timeout=7200, on_line=_on_progress_line)
                    except TypeError:
                        ops['exec_script'](_remote_run_one_script(jid, whisper_model=whisper_model), timeout=7200)

                    _set(phase='ingesting', last_message=f'Downloading & delivering "{title}" to Plex + ABS…')
                    manifest_local = incoming_root / f'{jid}.manifest.json'
                    dl_m = ops['download'](f'content/booksmith/out/{jid}.manifest.json', manifest_local)
                    if getattr(dl_m, 'returncode', 0) != 0:
                        raise RuntimeError(f"Manifest download failed: {(getattr(dl_m, 'stderr', '') or getattr(dl_m, 'stdout', '')).strip()[:200]}")
                    manifest = json.loads(manifest_local.read_text(encoding='utf-8'))
                    manifest_local.unlink(missing_ok=True)

                    local_tar = incoming_root / f'{jid}.tar'
                    h = hashlib.sha256()
                    with local_tar.open('wb') as out_f:
                        for part_name in manifest['parts']:
                            part_local = incoming_root / part_name
                            dl_p = ops['download'](f'content/booksmith/out/{part_name}', part_local)
                            if getattr(dl_p, 'returncode', 0) != 0:
                                raise RuntimeError(f"Part {part_name} download failed: {(getattr(dl_p, 'stderr', '') or getattr(dl_p, 'stdout', '')).strip()[:200]}")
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

                    ops['ingest'](bundle_dir)
                    done_cnt += 1
                    consec_failures = 0
                    _set(completed=done_cnt, last_message=f'Delivered "{title}" to Plex + ABS ({done_cnt} done).')
                    try:
                        ops['exec_script'](_remote_cleanup_script(jid), timeout=60)
                    except Exception:
                        pass
                except Exception as exc:
                    msg = str(exc)
                    logging.warning('Colab runner book %s (%s) failed: %s', jid, title, msg)
                    is_disconnect = any(
                        tok in msg.lower()
                        for tok in ('connection was lost', 'session \'booksmith\' not found', 'websocket', 'broken pipe')
                    )
                    if is_disconnect:
                        # Session dropped (or manually stopped) — leave book queued cleanly rather than failing it!
                        _update_batch_job(jid, status='queued', error=None)
                        raise RuntimeError(f'Colab session disconnected while synthesizing "{title}": {msg[:180]}')
                    _update_batch_job(jid, status='failed', error=msg[:400])
                    fail_cnt += 1
                    consec_failures += 1
                    _set(failed=fail_cnt, last_message=f'Failed "{title}": {msg[:140]}')
                    if consec_failures >= 3:
                        raise RuntimeError(f'Stopped after 3 consecutive failures (last: {msg})')
        except Exception as exc:
            logging.exception('Colab Ultra runner stopped with error')
            _set(error=str(exc)[:300], last_message=f'Stopped: {str(exc)[:180]}')
        finally:
            if session_created:
                _set(phase='stopping', last_message='Shutting down Colab GPU to stop Compute Unit burn…')
                try:
                    ops['stop_session']()
                except Exception:
                    logging.warning('Failed to stop Colab session %s', SESSION_NAME, exc_info=True)
            _set(
                running=False,
                phase='idle',
                current_job_id=None,
                current_title='',
                finished_at=time.time(),
            )
            check_auth(force=True)

    threading.Thread(target=_run, daemon=True, name='booksmith-colab-runner').start()
    return True, status(quick=True)
