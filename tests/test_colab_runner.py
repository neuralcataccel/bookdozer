import hashlib
import io
import json
import tarfile
import time
from types import SimpleNamespace
from fastapi.testclient import TestClient

from bookdozer import app
from bookdozer import catalogue
from bookdozer import colab_runner
from bookdozer import store
def _seed_runner_env(tmp_path, monkeypatch):
    from bookdozer import worker
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda force=False: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(app.AUTH, 'enabled', False)
    monkeypatch.setattr(colab_runner, 'RUNTIME', tmp_path / 'runtime')
    store.init()

    pkt = tmp_path / 'runtime' / 'data' / 'colab-staging' / 'queue' / 'job1' / 'packet.json.gz'
    pkt.parent.mkdir(parents=True, exist_ok=True)
    pkt.write_bytes(b'dummy-packet-gz')
    now = time.time()
    with store.db() as con:
        con.execute(
            '''INSERT INTO batch_jobs(
                   id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket,
                   status, priority_score, packet_path, drive_bundle,
                   chapters_done, chapters_total, audio_seconds, cu_estimate,
                   qa_summary, error, created, updated
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                'job1', 101, 'ek1', '101', 'Test Space Novel', 'Jane Author',
                'qwen3-baritone-crisp', 'scifi_space_opera', 'queued', 90.0,
                str(pkt), 'gdrive:BookdozerBatch/queue/job1',
                0, 5, 0.0, 0.0, '{}', None, now, now,
            ),
        )
    return pkt


def test_colab_runner_end_to_end_and_auto_stop(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    events = []
    ingested_dirs = []

    # Build a synthetic valid tar archive + manifest that fake download will serve
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode='w') as tf:
        payload = b'{"job_id": "job1"}'
        info = tarfile.TarInfo('bundle-complete.json')
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    tar_bytes = tar_buf.getvalue()
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    manifest_bytes = json.dumps({
        'job_id': 'job1',
        'parts': ['job1.part000'],
        'tar_bytes': len(tar_bytes),
        'tar_sha256': tar_sha,
    }).encode('utf-8')

    def fake_new(gpu):
        events.append(('new', gpu))
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_upload(local, remote):
        events.append(('upload', remote))
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_download(remote, local):
        events.append(('download', remote))
        if remote.endswith('.manifest.json'):
            local.write_bytes(manifest_bytes)
        else:
            local.write_bytes(tar_bytes)
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_exec(script, timeout=0, on_line=None):
        kind = 'setup' if 'BOOKDOZER_SETUP_OK' in script else ('clean' if 'BOOKDOZER_CLEAN_OK' in script else 'run_one')
        events.append(('exec', kind))
        if kind == 'run_one' and on_line:
            on_line('BOOKDOZER_PROGRESS ' + json.dumps({
                'job_id': 'job1', 'chapters_done': 3, 'chapters_total': 5,
                'chapter_title': 'Chapter 3', 'audio_seconds': 620.0, 'realtime_factor': 8.5,
            }))
        return 'ok'

    def fake_stop():
        events.append(('stop',))
        return SimpleNamespace(returncode=0, stdout='stopped', stderr='')

    def fake_ingest(bundle_dir):
        ingested_dirs.append(bundle_dir)
        assert (bundle_dir / 'bundle-complete.json').is_file()
        with store.db() as con:
            con.execute("UPDATE batch_jobs SET status='ready' WHERE id='job1'")
        return {'status': 'ready'}

    started, st = colab_runner.start_worker(
        gpu='L4',
        max_books=1,
        runner_ops={
            'new_session': fake_new,
            'upload': fake_upload,
            'download': fake_download,
            'exec_script': fake_exec,
            'stop_session': fake_stop,
            'ingest': fake_ingest,
        },
    )
    assert started is True
    for _ in range(60):
        cur = colab_runner.status(quick=True)
        if not cur['running']:
            break
        time.sleep(0.05)

    cur = colab_runner.status(quick=True)
    assert cur['running'] is False
    assert cur['completed'] == 1
    assert cur['failed'] == 0
    assert cur['error'] is None
    assert len(ingested_dirs) == 1
    assert ('new', 'L4') in events
    assert ('upload', 'content/bookdozer-bootstrap.tar.gz') in events
    assert ('upload', 'content/bookdozer-current-packet.json.gz') in events
    assert events[-1] == ('stop',)


def test_safe_extract_tar_blocks_traversal(tmp_path):
    bad_tar = tmp_path / 'bad.tar'
    with tarfile.open(bad_tar, 'w') as tf:
        data = b'evil'
        info = tarfile.TarInfo('../escape.txt')
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    try:
        colab_runner._safe_extract_tar(bad_tar, tmp_path / 'out')
        assert False, 'Expected ValueError on path traversal'
    except ValueError as exc:
        assert 'Unsafe archive member' in str(exc)


def test_colab_runner_api_routes(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    monkeypatch.setattr(colab_runner, 'check_auth', lambda force=False: {'installed': True, 'authenticated': True, 'account': '', 'usage': '500 CUs'})
    with TestClient(app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        q = client.get('/api/colab/queue')
        assert q.status_code == 200
        qdata = q.json()
        assert qdata['queued'] == 1
        assert qdata['runner']['authenticated'] is True

        st = client.get('/api/colab/runner')
        assert st.status_code == 200
        assert st.json()['running'] is False


def test_colab_runner_parallel_workers_claim_distinct_books(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    # Add a second queued book so 2 parallel workers each claim a distinct job
    pkt2 = tmp_path / 'runtime' / 'data' / 'colab-staging' / 'queue' / 'job2' / 'packet.json.gz'
    pkt2.parent.mkdir(parents=True, exist_ok=True)
    pkt2.write_bytes(b'dummy-packet-gz-2')
    now = time.time()
    with store.db() as con:
        con.execute(
            '''INSERT INTO batch_jobs(
                   id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket,
                   status, priority_score, packet_path, drive_bundle,
                   chapters_done, chapters_total, audio_seconds, cu_estimate,
                   qa_summary, error, created, updated
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                'job2', 102, 'ek2', '102', 'Second Novel', 'John Author',
                'qwen3-baritone-warm', 'general_fiction', 'queued', 85.0,
                str(pkt2), 'gdrive:BookdozerBatch/queue/job2',
                0, 4, 0.0, 0.0, '{}', None, now, now,
            ),
        )

    ingested = []
    stops = []

    def _tar_for(jid):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w') as tf:
            payload = json.dumps({'job_id': jid}).encode('utf-8')
            info = tarfile.TarInfo('bundle-complete.json')
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        tb = buf.getvalue()
        return tb, hashlib.sha256(tb).hexdigest()

    def fake_download(remote, local):
        jid = 'job2' if 'job2' in remote else 'job1'
        tb, sha = _tar_for(jid)
        if remote.endswith('.manifest.json'):
            local.write_text(json.dumps({'job_id': jid, 'parts': [f'{jid}.part000'], 'tar_bytes': len(tb), 'tar_sha256': sha}), encoding='utf-8')
        else:
            local.write_bytes(tb)
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_exec(script, timeout=0, on_line=None):
        if 'BOOKDOZER_BOOK_OK' in script and on_line:
            jid = 'job2' if "'job2'" in script else 'job1'
            on_line('BOOKDOZER_PROGRESS ' + json.dumps({
                'job_id': jid, 'chapters_done': 2, 'chapters_total': 4,
                'chapter_title': 'Midpoint', 'audio_seconds': 300.0, 'realtime_factor': 3.7,
            }))
        return 'ok'

    def fake_ingest(bundle_dir):
        jid = bundle_dir.name
        ingested.append(jid)
        with store.db() as con:
            con.execute("UPDATE batch_jobs SET status='ready' WHERE id=?", (jid,))
        return {'status': 'ready'}

    started, _ = colab_runner.start_worker(
        gpu='L4',
        workers=2,
        runner_ops={
            'new_session': lambda g: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'upload': lambda local, remote: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'download': fake_download,
            'exec_script': fake_exec,
            'stop_session': lambda: (stops.append(True), SimpleNamespace(returncode=0, stdout='stopped', stderr=''))[1],
            'ingest': fake_ingest,
        },
    )
    assert started is True
    for _ in range(80):
        cur = colab_runner.status(quick=True)
        if not cur['running']:
            break
        time.sleep(0.05)

    cur = colab_runner.status(quick=True)
    assert cur['running'] is False
    assert cur['completed'] == 2
    assert cur['failed'] == 0
    assert sorted(ingested) == ['job1', 'job2']
    assert len(stops) >= 2
    with store.db() as con:
        ch_map = dict(con.execute('SELECT id, chapters_done FROM batch_jobs').fetchall())
    assert ch_map == {'job1': 2, 'job2': 2}


def test_auth_accepts_token_file_when_no_keyring(tmp_path, monkeypatch):
    import subprocess as sp
    from types import SimpleNamespace
    (tmp_path / 'python').write_text('', encoding='utf-8')
    token = tmp_path / 'token.json'
    monkeypatch.setattr(colab_runner, 'colab_cli_path', lambda: str(tmp_path / 'colab'))
    monkeypatch.setattr(colab_runner, '_token_file', lambda: token)
    monkeypatch.setattr(sp, 'run', lambda *a, **k: SimpleNamespace(returncode=0, stdout='{"has_token": false}'))
    usage = SimpleNamespace(returncode=0, stdout='Warning: Could not read the OAuth token from the OS keyring\nCurrent balance: 12.5 compute units\n')
    monkeypatch.setattr(colab_runner, '_run_cli', lambda args, timeout=0: usage)
    assert colab_runner.check_auth(force=True)['authenticated'] is False  # no keyring token, no file
    token.write_text('{}', encoding='utf-8')
    auth = colab_runner.check_auth(force=True)
    assert auth['authenticated'] is True and auth['usage'] == 'Current balance: 12.5 compute units'


def test_colab_runner_max_hours_default_and_cap():
    req = app.ColabRunnerStartRequest()
    assert req.max_hours == 48.0
    assert app.ColabRunnerStartRequest(max_hours=168.0).max_hours == 168.0
    try:
        app.ColabRunnerStartRequest(max_hours=168.5)
        raise AssertionError('Expected validation error above 168h cap')
    except Exception as exc:
        assert '168' in str(exc)


def test_exec_remote_script_kills_silent_hang(monkeypatch):
    import sys
    import subprocess as sp

    real_popen = sp.Popen

    # Fake CLI: ignores args and sleeps silently with zero stdout
    def fake_popen(cmd, **kwargs):
        assert '--timeout' in cmd
        assert cmd[cmd.index('--timeout') + 1] == '1'
        return real_popen([sys.executable, '-c', 'import time; time.sleep(10)'], **kwargs)

    monkeypatch.setattr(colab_runner, 'colab_cli_path', lambda: 'fake-colab')
    monkeypatch.setattr(colab_runner.subprocess, 'Popen', fake_popen)
    t0 = time.monotonic()
    try:
        colab_runner._exec_remote_script('print("hi")', timeout=0.4, session_name='test-hang')
        raise AssertionError('Expected TimeoutError for silent hung subprocess')
    except TimeoutError:
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0


def test_colab_runner_recycles_wedged_setup_session(tmp_path, monkeypatch):
    from pathlib import Path
    _seed_runner_env(tmp_path, monkeypatch)
    events = []
    setup_calls = {'n': 0}

    class _Res:
        returncode = 0
        stdout = 'ok'
        stderr = ''

    def exec_script(script, timeout=0, on_line=None):
        if 'BOOKDOZER_SETUP_OK' in script:
            setup_calls['n'] += 1
            events.append(f'setup_{setup_calls["n"]}')
            if setup_calls['n'] == 1:
                raise TimeoutError('Colab remote script timed out after 300s')
            return 'BOOKDOZER_SETUP_OK gpu=NVIDIA L4 vram_gb=22.0 batch_size=12'
        events.append('run')
        if on_line:
            on_line('BOOKDOZER_PROGRESS ' + json.dumps({
                'job_id': 'job1', 'chapters_done': 2, 'chapters_total': 2,
                'audio_seconds': 600.0, 'realtime_factor': 4.0, 'done': True,
            }))
        return 'BOOKDOZER_BUNDLE_READY job_id=job1 parts=1 sha256=abc'

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode='w:gz') as tf:
        data = json.dumps({'job_id': 'job1', 'title': 'Test Book'}).encode('utf-8')
        info = tarfile.TarInfo('bundle-complete.json')
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    tar_bytes = tar_buf.getvalue()
    manifest_bytes = json.dumps({
        'job_id': 'job1',
        'parts': ['job1.part000'],
        'tar_bytes': len(tar_bytes),
        'tar_sha256': hashlib.sha256(tar_bytes).hexdigest(),
    }).encode('utf-8')

    def download(remote, local):
        if str(remote).endswith('.manifest.json'):
            Path(local).write_bytes(manifest_bytes)
        else:
            Path(local).write_bytes(tar_bytes)
        return _Res()

    ops = {
        'new_session': lambda gpu: (events.append(f'new:{gpu}'), _Res())[1],
        'upload': lambda local, remote: (events.append('upload'), _Res())[1],
        'exec_script': exec_script,
        'download': download,
        'stop_session': lambda: (events.append('stop'), _Res())[1],
        'ingest': lambda bundle_dir: (events.append('ingest'), {'status': 'ready', 'job_id': 'job1'})[1],
    }

    started, _ = colab_runner.start_worker(gpu='A100', workers=1, max_books=1, runner_ops=ops)
    assert started is True
    for _ in range(100):
        if not colab_runner.status(quick=True)['running']:
            break
        time.sleep(0.05)

    st = colab_runner.status(quick=True)
    assert st['running'] is False
    assert st['completed'] == 1
    assert setup_calls['n'] == 2
    assert events.count('new:A100') == 2
    assert events.count('stop') >= 3  # pre-clean + recycle after hung setup + final stop
    assert st['workers']['bookdozer']['gpu_name'] == 'NVIDIA L4'
    assert st['workers']['bookdozer']['vram_gb'] == 22.0
    assert st['workers']['bookdozer']['batch_size'] == 12


def test_gpu_fallback_ladder_and_telemetry_helpers():
    from bookdozer.colab_worker import Qwen3CudaEngine
    assert colab_runner._candidate_gpus_for_round('H100', 0) == ['H100', 'A100']
    assert colab_runner._candidate_gpus_for_round('H100', 1) == ['H100', 'A100', 'L4']
    assert colab_runner._candidate_gpus_for_round('A100', 0) == ['A100', 'H100']
    assert colab_runner._candidate_gpus_for_round('A100', 1) == ['A100', 'H100', 'L4']
    assert colab_runner._candidate_gpus_for_round('L4', 1) == ['L4']

    info = colab_runner._parse_setup_telemetry(
        'BOOKDOZER_SETUP_STEP pip_install\nBOOKDOZER_SETUP_OK gpu=NVIDIA H100 80GB HBM3 vram_gb=79.2 batch_size=48\n'
    )
    assert info == {'gpu_name': 'NVIDIA H100 80GB HBM3', 'vram_gb': 79.2, 'batch_size': 48}

    assert Qwen3CudaEngine._batch_max_new_tokens(['Short sentence.']) == 192
    assert Qwen3CudaEngine._batch_max_new_tokens(['word ' * 30]) == 578
    assert Qwen3CudaEngine._batch_max_new_tokens(['word ' * 500]) == 1536


def _make_fake_bundle(job_id='job1'):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as tf:
        payload = json.dumps({'job_id': job_id}).encode('utf-8')
        info = tarfile.TarInfo('bundle-complete.json')
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    tb = buf.getvalue()
    manifest = json.dumps({
        'job_id': job_id,
        'parts': [f'{job_id}.part000'],
        'tar_bytes': len(tb),
        'tar_sha256': hashlib.sha256(tb).hexdigest(),
    }).encode('utf-8')
    return tb, manifest


def test_colab_runner_auto_reprovisions_after_mid_book_disconnect(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    tar_bytes, manifest_bytes = _make_fake_bundle('job1')
    events = []
    run_calls = {'n': 0}

    def fake_new(gpu):
        events.append(('new', gpu))
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_exec(script, timeout=0, on_line=None):
        if 'BOOKDOZER_SETUP_OK' in script:
            events.append(('setup',))
            return 'BOOKDOZER_SETUP_OK gpu=NVIDIA A100-SXM4-40GB vram_gb=40.0 batch_size=36'
        if 'BOOKDOZER_CLEAN_OK' in script:
            return 'ok'
        run_calls['n'] += 1
        events.append(('run', run_calls['n']))
        if run_calls['n'] == 1:
            raise RuntimeError('WebSocket connection was lost unexpectedly')
        if on_line:
            on_line('BOOKDOZER_PROGRESS ' + json.dumps({
                'job_id': 'job1', 'chapters_done': 5, 'chapters_total': 5,
                'audio_seconds': 900.0, 'realtime_factor': 5.2,
            }))
        return 'BOOKDOZER_BOOK_OK'

    def fake_download(remote, local):
        local.write_bytes(manifest_bytes if remote.endswith('.manifest.json') else tar_bytes)
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_ingest(bundle_dir):
        events.append(('ingest', bundle_dir.name))
        with store.db() as con:
            con.execute("UPDATE batch_jobs SET status='ready' WHERE id='job1'")
        return {'status': 'ready'}

    started, _ = colab_runner.start_worker(
        gpu='A100',
        workers=1,
        max_books=1,
        runner_ops={
            'new_session': fake_new,
            'upload': lambda local, remote: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'download': fake_download,
            'exec_script': fake_exec,
            'stop_session': lambda: (events.append(('stop',)), SimpleNamespace(returncode=0, stdout='ok', stderr=''))[1],
            'ingest': fake_ingest,
        },
    )
    assert started is True
    for _ in range(100):
        cur = colab_runner.status(quick=True)
        if not cur['running']:
            break
        time.sleep(0.05)

    cur = colab_runner.status(quick=True)
    assert cur['running'] is False
    assert cur['completed'] == 1
    assert cur['failed'] == 0
    assert cur['error'] is None
    assert run_calls['n'] == 2
    assert events.count(('new', 'A100')) == 2
    assert events.count(('stop',)) >= 3  # pre-clean + disconnect recycle + final shutdown
    assert ('ingest', 'job1') in events


def test_colab_runner_retries_503_and_preserves_stop_reason_on_412(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    tar_bytes, manifest_bytes = _make_fake_bundle('job1')
    alloc_calls = {'n': 0}

    # Case 1: Transient 503 twice, then succeeds on 3rd attempt
    def flaky_503_new(gpu):
        alloc_calls['n'] += 1
        if alloc_calls['n'] <= 2:
            return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 503 Service Unavailable: pool busy')
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_download(remote, local):
        local.write_bytes(manifest_bytes if remote.endswith('.manifest.json') else tar_bytes)
        return SimpleNamespace(returncode=0, stdout='ok', stderr='')

    def fake_ingest(bundle_dir):
        with store.db() as con:
            con.execute("UPDATE batch_jobs SET status='ready' WHERE id='job1'")
        return {'status': 'ready'}

    started, _ = colab_runner.start_worker(
        gpu='H100',
        workers=1,
        max_books=1,
        runner_ops={
            'new_session': flaky_503_new,
            'upload': lambda local, remote: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'download': fake_download,
            'exec_script': lambda script, timeout=0, on_line=None: 'BOOKDOZER_SETUP_OK gpu=NVIDIA H100 80GB HBM3 vram_gb=79.2 batch_size=48' if 'BOOKDOZER_SETUP_OK' in script else 'ok',
            'stop_session': lambda: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'ingest': fake_ingest,
        },
    )
    assert started is True
    for _ in range(100):
        cur = colab_runner.status(quick=True)
        if not cur['running']:
            break
        time.sleep(0.05)

    cur = colab_runner.status(quick=True)
    assert cur['running'] is False
    assert cur['completed'] == 1
    assert alloc_calls['n'] == 3

    # Case 2: Hard 412 concurrency cap stops immediately and preserves the real reason
    with store.db() as con:
        con.execute("UPDATE batch_jobs SET status='queued', error=NULL WHERE id='job1'")
    cap_calls = {'n': 0}

    def cap_412_new(gpu):
        cap_calls['n'] += 1
        return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 412 Precondition Failed: too many active sessions')

    started2, _ = colab_runner.start_worker(
        gpu='H100',
        workers=1,
        runner_ops={
            'new_session': cap_412_new,
            'upload': lambda local, remote: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'download': fake_download,
            'exec_script': lambda script, timeout=0, on_line=None: 'ok',
            'stop_session': lambda: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'ingest': fake_ingest,
        },
    )
    assert started2 is True
    for _ in range(100):
        cur2 = colab_runner.status(quick=True)
        if not cur2['running']:
            break
        time.sleep(0.05)

    cur2 = colab_runner.status(quick=True)
    assert cur2['running'] is False
    assert cap_calls['n'] == 1
    wmsg = cur2['workers']['bookdozer']['message']
    assert 'concurrency cap' in wmsg.lower()
    assert '412' in wmsg
    assert cur2['workers']['bookdozer']['phase'] == 'failed'
    assert cur2['error'] == wmsg


def test_colab_autopilot_boot_resume_requeues_orphaned_running(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    # Mark job1 as orphaned 'running' from a prior container crash and persist autopilot config
    with store.db() as con:
        con.execute("UPDATE batch_jobs SET status='running' WHERE id='job1'")
    colab_runner._save_autopilot(True, gpu='H100', workers=3, max_hours=168.0, whisper_model='small.en')

    started_calls = []
    monkeypatch.setattr(colab_runner, 'check_auth', lambda force=False: {'installed': True, 'authenticated': True, 'account': '', 'usage': ''})
    monkeypatch.setattr(colab_runner, 'start_worker', lambda **kw: (started_calls.append(kw), (True, {}))[1])

    resumed = colab_runner.maybe_resume_autopilot(delay_sec=0.0)
    assert resumed is True
    for _ in range(40):
        if started_calls:
            break
        time.sleep(0.02)

    assert len(started_calls) == 1
    assert started_calls[0]['gpu'] == 'H100'
    assert started_calls[0]['workers'] == 3
    assert started_calls[0]['max_hours'] == 168.0
    with store.db() as con:
        assert con.execute("SELECT status FROM batch_jobs WHERE id='job1'").fetchone()[0] == 'queued'


def test_colab_quota_exhaustion_falls_back_to_local_qwen3_never_kokoro(tmp_path, monkeypatch):
    from bookdozer import qwen3_local, worker
    _seed_runner_env(tmp_path, monkeypatch)
    epub = tmp_path / 'book101.epub'
    epub.write_bytes(b'fake-epub-bytes')
    monkeypatch.setattr(catalogue, 'get', lambda bid, detail=False: {'id': bid, 'title': 'Test Space Novel', 'author': 'Jane Author', 'available': True})
    monkeypatch.setattr(catalogue, 'source_file', lambda bid: epub)
    monkeypatch.setattr(qwen3_local, 'available', lambda: True)
    monkeypatch.setattr(qwen3_local, 'descriptor', lambda v=None: {'runtime': 'qwen3-tts-1.7b-local-cuda-1', 'model': 'Qwen/Qwen3-TTS-12Hz-1.7B-Base', 'voice_id': v or 'qwen3-baritone-crisp'})
    woke = []
    monkeypatch.setattr(worker.WAKE, 'set', lambda: woke.append(True))

    started, _ = colab_runner.start_worker(
        gpu='H100',
        workers=1,
        fallback_local=True,
        runner_ops={
            'new_session': lambda g: SimpleNamespace(returncode=1, stdout='', stderr='Insufficient compute units to assign GPU'),
            'upload': lambda l, r: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'download': lambda r, l: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'exec_script': lambda s, timeout=0, on_line=None: 'ok',
            'stop_session': lambda: SimpleNamespace(returncode=0, stdout='ok', stderr=''),
            'ingest': lambda d: {'status': 'ready'},
        },
    )
    assert started is True
    for _ in range(100):
        cur = colab_runner.status(quick=True)
        if not cur['running']:
            break
        time.sleep(0.05)

    cur = colab_runner.status(quick=True)
    assert cur['running'] is False
    assert cur['error'] is None
    assert 'local rtx (qwen3-tts 1.7b)' in cur['last_message'].lower()
    assert woke
    with store.db() as con:
        bj = con.execute("SELECT status FROM batch_jobs WHERE id='job1'").fetchone()[0]
        lj = con.execute("SELECT title, options FROM jobs WHERE kind='book'").fetchone()
    assert bj == 'local_fallback'
    assert lj is not None and lj['title'] == 'Test Space Novel'
    opts = json.loads(lj['options'])
    assert opts['tts_engine'] == 'qwen3'
    assert opts['voice'] == 'qwen3-baritone-crisp'


def test_colab_direct_local_selection_and_refuses_kokoro_when_qwen3_missing(tmp_path, monkeypatch):
    from bookdozer import qwen3_local, worker
    _seed_runner_env(tmp_path, monkeypatch)
    epub = tmp_path / 'book101.epub'
    epub.write_bytes(b'fake-epub-bytes')
    monkeypatch.setattr(catalogue, 'get', lambda bid, detail=False: {'id': bid, 'title': 'Test Space Novel', 'author': 'Jane Author', 'available': True})
    monkeypatch.setattr(catalogue, 'source_file', lambda bid: epub)
    monkeypatch.setattr(qwen3_local, 'descriptor', lambda v=None: {'runtime': 'qwen3-tts-1.7b-local-cuda-1', 'model': 'Qwen/Qwen3-TTS-12Hz-1.7B-Base', 'voice_id': v or 'qwen3-baritone-crisp'})
    woke = []
    monkeypatch.setattr(worker.WAKE, 'set', lambda: woke.append(True))

    # Case 1: If local Qwen3 is unavailable, NEVER fall back to Kokoro
    monkeypatch.setattr(qwen3_local, 'available', lambda: False)
    started_no, st_no = colab_runner.start_worker(gpu='LOCAL')
    assert started_no is False
    assert 'refused kokoro' in st_no['last_message'].lower()
    with store.db() as con:
        assert con.execute("SELECT count(*) FROM jobs WHERE kind='book'").fetchone()[0] == 0

    # Case 2: With local Qwen3 available, GPU='LOCAL' queues directly on local RTX without touching Colab CLI
    monkeypatch.setattr(qwen3_local, 'available', lambda: True)
    started_ok, st_ok = colab_runner.start_worker(gpu='LOCAL')
    assert started_ok is True
    assert 'qwen3-tts 1.7b' in st_ok['last_message'].lower()
    assert woke
    with store.db() as con:
        assert con.execute("SELECT count(*) FROM jobs WHERE kind='book'").fetchone()[0] == 1
        assert con.execute("SELECT status FROM batch_jobs WHERE id='job1'").fetchone()[0] == 'local_fallback'


def test_status_and_colab_queue_differentiate_colab_and_local_completed(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    monkeypatch.setattr(colab_runner, 'check_auth', lambda force=False: {'installed': True, 'authenticated': True, 'account': '', 'usage': 'Current balance: 1200.0 compute units'})
    now = time.time()
    with store.db() as con:
        # 1 completed Colab book (10 hours) + 1 completed local book
        con.execute(
            '''INSERT INTO batch_jobs(
                   id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket,
                   status, priority_score, packet_path, drive_bundle,
                   chapters_done, chapters_total, audio_seconds, cu_estimate,
                   qa_summary, error, created, updated
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                'done1', 202, 'ek2', '202', 'Finished Colab Book', 'Colab Author',
                'qwen3-baritone-warm', 'nonfiction', 'ready', 80.0,
                '', 'gdrive:BookdozerBatch/queue/done1',
                20, 20, 36000.0, 5.0, '{}', None, now, now,
            ),
        )
        con.execute(
            '''INSERT INTO jobs(id, kind, book_id, title, author, options, edition_key, status, created, updated, message)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
            ('loc1', 'book', 303, 'Legacy Local Book', 'Old Author', json.dumps({'voice': 'am_eric'}), 'lek1', 'ready', now, now, 'Ready'),
        )

    with TestClient(app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        st = client.get('/api/status').json()
        assert st['local_ready'] == 1
        assert st['colab_ready'] == 1
        assert st['ready'] == 2

        q = client.get('/api/colab/queue').json()
        assert q['queued'] == 1
        assert q['ready'] == 1
        assert q['ready_audio_seconds'] == 36000.0
        assert len(q['completed']) == 1
        assert q['completed'][0]['title'] == 'Finished Colab Book'


def test_split_oversized_chapters_and_idle_disconnect():
    from bookdozer import colab_worker

    # Normal chapters pass through untouched
    small_chs = [
        {'number': 1, 'title': 'Ch 1', 'chunks': [{'index': i} for i in range(50)]},
        {'number': 2, 'title': 'Ch 2', 'chunks': [{'index': i} for i in range(80)]},
    ]
    small_plans = [{'spans': [1]}, {'spans': [2]}]
    out_c, out_p = colab_worker._split_oversized_chapters(small_chs, small_plans, max_chunks=220)
    assert out_c is small_chs
    assert out_p is small_plans

    # Single 9,689-chunk mega-chapter (e.g. unsplit EPUB) splits into <=220-chunk checkpointed parts
    mega = [{'number': 1, 'title': 'Behave', 'chunks': [{'index': i} for i in range(9689)]}]
    split_c, split_p = colab_worker._split_oversized_chapters(mega, [{'spans': []}], max_chunks=220)
    assert len(split_c) == 45
    assert len(split_p) == 45
    assert sum(len(c['chunks']) for c in split_c) == 9689
    assert all(len(c['chunks']) <= 220 for c in split_c)
    assert [c['number'] for c in split_c] == list(range(1, 46))
    assert split_c[0]['title'] == 'Behave (Part 1/45)'
    assert split_c[-1]['title'] == 'Behave (Part 45/45)'

    # Idle/silent watchdog error is treated as a clean disconnect recycle
    assert colab_runner._is_disconnect_error('Colab session bookdozer-3 went idle/silent after 912s — recycling') is True


def test_verify_pending_promotes_awaiting_plex_batch_jobs(tmp_path, monkeypatch):
    from pathlib import Path
    from bookdozer import delivery, settings, worker
    _seed_runner_env(tmp_path, monkeypatch)

    bundle = tmp_path / 'incoming' / 'job1'
    bundle.mkdir(parents=True)
    rel = 'Jane Author/Test Space Novel'
    out_dir = Path(settings.CONFIG['output_root']) / rel
    out_dir.mkdir(parents=True)
    (bundle / settings.MANIFEST_NAME).write_text(json.dumps({'relative_folder': rel}), encoding='utf-8')

    with store.db() as con:
        con.execute("UPDATE batch_jobs SET status='awaiting_plex', drive_bundle=? WHERE id='job1'", (str(bundle),))

    seen = []
    monkeypatch.setattr(delivery, 'confirm_import', lambda job: (seen.append(job), True)[1])
    worker.verify_pending()

    assert len(seen) == 1
    assert seen[0]['id'] == 'job1'
    assert Path(seen[0]['output_path']) == out_dir
    with store.db() as con:
        assert con.execute("SELECT status FROM batch_jobs WHERE id='job1'").fetchone()[0] == 'ready'


def test_parallel_local_mode_and_remote_traceback_preservation(tmp_path, monkeypatch):
    _seed_runner_env(tmp_path, monkeypatch)
    assert colab_runner.parallel_local_active() is False
    colab_runner.set_parallel_local_active(True, reason='All 4 processors')
    assert colab_runner.parallel_local_active() is True
    assert colab_runner.status(quick=True)['parallel_local_active'] is True

    # Remote script includes stderr/stdout tail hint on non-zero colab_worker exit
    script = colab_runner._remote_run_one_script('job1')
    assert "hint = ' | '.join(tail[-3:])" in script
    assert 'colab_worker exited with status' in script

    # Stopping clears parallel_local_active cleanly
    colab_runner.stop_worker(force=False)
    assert colab_runner.parallel_local_active() is False
