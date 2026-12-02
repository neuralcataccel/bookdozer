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
