from pathlib import Path
from fastapi.testclient import TestClient

import app as booksmith_app
import catalogue
import qwen3_local
import qwen3_local_server
import speech
import store
import worker


def test_web_config_exposes_only_qwen3_baritone_voices(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'qwen3.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda *a, **kw: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(booksmith_app.AUTH, 'enabled', False)
    store.init()

    with TestClient(booksmith_app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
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
    import colab_packet
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'colab_stage.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(catalogue, 'sync', lambda *a, **kw: None)
    monkeypatch.setattr(worker, 'start', lambda: None)
    monkeypatch.setattr(worker, 'stop', lambda: None)
    monkeypatch.setattr(booksmith_app.AUTH, 'enabled', False)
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
                           0,'/tmp/p.gz','gdrive:BooksmithBatch/queue/j-colab-1',0,20,0,0,'{}',NULL,1,1)''',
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

    with TestClient(booksmith_app.app, base_url='http://127.0.0.1:8787', client=('127.0.0.1', 50000)) as client:
        csrf = store.meta('csrf', 'test-token')
        r = client.post(
            '/api/colab/stage',
            json={'book_id': 42, 'voice': 'qwen3-baritone-crisp'},
            headers={'x-booksmith-token': csrf},
        )
        assert r.status_code == 202
        assert r.json()['uploaded'] is True
        assert seen == {'book_id': 42, 'voice': 'qwen3-baritone-crisp', 'upload': True}

        q = client.get('/api/colab/queue')
        assert q.status_code == 200
        assert q.json()['queued'] == 1
        assert q.json()['items'][0]['title'] == 'Dune'
