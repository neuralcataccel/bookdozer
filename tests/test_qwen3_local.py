import json
from pathlib import Path
from fastapi.testclient import TestClient

from bookdozer import app as bookdozer_app
from bookdozer import catalogue
from bookdozer import qwen3_local
from bookdozer import qwen3_local_server
from bookdozer import speech
from bookdozer import store
from bookdozer import worker
def test_web_config_exposes_only_qwen3_baritone_voices(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'qwen3.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda *a, **kw: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(bookdozer_app.AUTH, 'enabled', False)
    monkeypatch.setattr(qwen3_local, 'available', lambda: True)
    store.init()

    with TestClient(bookdozer_app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        cfg = client.get('/api/config')
        assert cfg.status_code == 200
        body = cfg.json()
        vids = [v['id'] for v in body['voices']]
        assert vids == [
            'qwen3-baritone-warm',
            'qwen3-baritone-deep',
            'qwen3-baritone-crisp',
            'qwen3-baritone-classic',
            'qwen3-aiden-baritone',
        ]
        assert body['default_voice'] == 'qwen3-baritone-warm'
        for legacy in ('am_michael', 'am_echo', 'am_onyx', 'am_liam', 'af_heart'):
            assert legacy not in vids


def test_speech_generate_routes_qwen3_to_local_cuda_with_pronunciation(tmp_path, monkeypatch):
    calls = []

    def fake_render(text, options, out_path, pause_seconds=0.0):
        calls.append({'text': text, 'voice': options['voice'], 'out': Path(out_path), 'pause': pause_seconds})
        return 4.2, 1.1

    monkeypatch.setattr(qwen3_local, 'render', fake_render)
    opts = {
        'voice': 'qwen3-baritone-deep',
        'style': 'natural',
        'pace': 1.0,
        'skip_notes': True,
        'skip_frontmatter': True,
        'pronunciations': [{'word': 'Cthulhu', 'spoken': 'kuh-THOO-loo'}],
    }
    assert speech.is_qwen3(opts)
    out_wav = tmp_path / 'chunk.wav'
    dur, elapsed = speech.generate('Cthulhu waits dreaming.', opts, out_wav)
    assert dur == 4.2 and elapsed == 1.1
    assert len(calls) == 1
    assert 'kuh-THOO-loo' in calls[0]['text']
    assert calls[0]['voice'] == 'qwen3-baritone-deep'
    assert calls[0]['pause'] > 0

    snap = speech.profile_snapshot(opts)
    assert snap['engine']['id'] == 'qwen3'
    assert snap['renderer']['runtime'] == qwen3_local.QWEN3_LOCAL_RUNTIME
    k1 = speech.cache_key(1, opts, 'abc')
    k2 = speech.cache_key(1, {**opts, 'voice': 'qwen3-baritone-crisp'}, 'abc')
    assert k1 != k2


def test_qwen3_local_server_segment_splitting_and_audio_guard():
    import numpy as np

    long_text = ' '.join([f'Sentence number {i} has plenty of clear words for narration.' for i in range(15)])
    segs = qwen3_local_server.split_segments(long_text, max_chars=200)
    assert len(segs) >= 3
    assert all(len(s) <= 200 for s in segs)

    # Silent audio is rejected; normal tone of expected duration passes
    ok_silent, reason = qwen3_local_server.segment_audio_ok('Hello world this is a test sentence.', np.zeros(24000, dtype=np.float32), 24000)
    assert not ok_silent and reason == 'silent'

    t = np.linspace(0, 2.0, 48000, dtype=np.float32)
    tone = 0.2 * np.sin(2 * np.pi * 220 * t)
    ok_tone, reason2 = qwen3_local_server.segment_audio_ok('Hello world this is a test sentence.', tone, 24000)
    assert ok_tone and reason2 == 'ok'


def test_colab_stage_and_queue_api(tmp_path, monkeypatch):
    from bookdozer import colab_packet
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'colab_stage.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda *a, **kw: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(bookdozer_app.AUTH, 'enabled', False)
    store.init()

    seen = {}

    def fake_stage(book_id, voice=None, style=None, pace=None, upload=True):
        seen.update({'book_id': book_id, 'voice': voice, 'upload': upload})
        with store.db() as con:
            con.execute(
                '''INSERT INTO batch_jobs
                   (id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket, status,
                    priority_score, packet_path, drive_bundle, chapters_done, chapters_total,
                    audio_seconds, cu_estimate, qa_summary, error, created, updated)
                   VALUES ('j-colab-1',?,'j-colab-1','42','Dune','Frank Herbert',?,'scifi_space_opera','queued',
                           0,'/tmp/p.gz','gdrive:BookdozerBatch/queue/j-colab-1',0,20,0,0,'{}',NULL,1,1)''',
                (book_id, voice),
            )
        return {
            'job_id': 'j-colab-1',
            'book_id': book_id,
            'title': 'Dune',
            'author': 'Frank Herbert',
            'voice': voice,
            'chapters': 20,
            'packet_bytes': 1234567,
            'uploaded': True,
        }

    monkeypatch.setattr(colab_packet, 'stage_book_for_colab', fake_stage)

    with TestClient(bookdozer_app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        csrf = store.meta('csrf', 'test-token')
        r = client.post(
            '/api/colab/stage',
            json={'book_id': 42, 'voice': 'qwen3-baritone-crisp'},
            headers={'x-bookdozer-token': csrf},
        )
        assert r.status_code == 202
        assert r.json()['uploaded'] is True
        assert seen == {'book_id': 42, 'voice': 'qwen3-baritone-crisp', 'upload': True}

        q = client.get('/api/colab/queue')
        assert q.status_code == 200
        assert q.json()['queued'] == 1
        assert q.json()['items'][0]['title'] == 'Dune'


def test_web_config_falls_back_to_kokoro_voices_without_qwen3(tmp_path, monkeypatch):
    from bookdozer import speech
    monkeypatch.setattr(qwen3_local, 'available', lambda: False)
    voices = [v['id'] for v in speech.web_voices()]
    assert voices and not set(voices) & speech.QWEN3_VOICE_IDS and 'am_michael' in voices
    assert speech.web_default_voice() == 'am_michael'



def test_qwen3_requests_are_ascii_safe_on_the_wire(monkeypatch):
    sent = []

    class Pipe:
        def write(self, line): sent.append(line)
        def flush(self): pass

    class Out:
        @staticmethod
        def readline(): return '{"ok": true}\n'

    class Proc:
        stdin, stdout = Pipe(), Out()
        def poll(self): return None

    monkeypatch.setattr(qwen3_local, '_ensure_process', lambda: Proc())
    monkeypatch.setattr(qwen3_local, '_schedule_idle_shutdown', lambda: None)
    qwen3_local._send_request({'text': '“Hello,” he said — it’s late.'})
    assert sent and sent[0].isascii() and json.loads(sent[0])['text'].startswith('\u201cHello')


def test_gpu_guard_rejects_slow_frigate_detector_and_unloads_qwen3(monkeypatch):
    from bookdozer import gpu_guard

    slow_stats = {
        'cameras': {'Camera_16': {'skipped_fps': 0.0}},
        'detectors': {'onnx': {'inference_speed': 1152.7}},
    }
    healthy_stats = {
        'cameras': {'Camera_16': {'skipped_fps': 0.0}},
        'detectors': {'onnx': {'inference_speed': 10.4}},
    }
    assert not gpu_guard._frigate_stats_ok(slow_stats, {'max_skipped_fps': 2, 'max_inference_ms': 150})
    assert gpu_guard._frigate_stats_ok(healthy_stats, {'max_skipped_fps': 2, 'max_inference_ms': 150})

    shutdown_called = []
    monkeypatch.setattr(gpu_guard, 'available', lambda: False)
    monkeypatch.setattr(qwen3_local, 'shutdown', lambda: shutdown_called.append(True))
    try:
        qwen3_local.render_batch([{'text': 'Hi', 'output_wav': 'a.wav'}], {'voice': 'qwen3-baritone-warm'})
        assert False, 'Expected Qwen3Unavailable'
    except qwen3_local.Qwen3Unavailable:
        pass
    assert shutdown_called == [True]
