import json
from pathlib import Path
from types import SimpleNamespace

from ebooklib import epub
import pytest

from bookdozer import colab_ingest
from bookdozer import colab_packet
from bookdozer import colab_worker
from bookdozer import store
from bookdozer import worker
def _make_two_chapter_epub(tmp_path):
    path = tmp_path / 'sample.epub'
    book = epub.EpubBook()
    book.set_identifier('colab-test')
    book.set_title('The Iron Harbor')
    book.set_language('en')
    c1 = epub.EpubHtml(title='Chapter 1', file_name='c1.xhtml')
    c1.content = '<h1>Chapter 1</h1><p>The tide came in steadily across the stone quay. Sailors tightened the ropes before dusk.</p>'
    c2 = epub.EpubHtml(title='Chapter 2', file_name='c2.xhtml')
    c2.content = '<h1>Chapter 2</h1><p>At midnight, the lighthouse beam cut cleanly through the winter fog. Captain Mercer gave the order to sail.</p>'
    book.add_item(c1); book.add_item(c2); book.add_item(epub.EpubNcx()); book.add_item(epub.EpubNav())
    book.toc = [epub.Link('c1.xhtml', 'Chapter 1', 'c1'), epub.Link('c2.xhtml', 'Chapter 2', 'c2')]
    book.spine = [c1, c2]
    epub.write_epub(str(path), book)
    return path


class _FakeTokenizerModel:
    def __init__(self):
        self.tokenizer = SimpleNamespace(vocab={'a': 1, 'b': 2, '.': 3})

    def _prepare(self, text, voice, speed, lang, is_phonemes, p1, p2):
        return None, None, [('ab.', 0.1)]


def test_colab_end_to_end_checkpoint_resume_and_atomic_ingest(tmp_path, monkeypatch):
    (tmp_path / 'extract-work').mkdir()
    monkeypatch.setattr('bookdozer.extract.WORK', tmp_path / 'extract-work')
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(colab_ingest, 'WORK', tmp_path / 'work')
    monkeypatch.setattr(colab_ingest, 'CONFIG', {
        'output_root': str(tmp_path / 'nas_final'),
        'staging_root': str(tmp_path / 'nas_stage'),
    })
    store.init()

    epub_path = _make_two_chapter_epub(tmp_path)
    book = {
        'id': 777,
        'title': 'The Iron Harbor',
        'author': 'J. R. Mercer',
        'series': 'Harbor Chronicles',
        'series_index': 1.0,
        'tags': ['Sea Stories', 'Historical'],
        'publisher': 'Beacon Press',
        'pubdate': '2021-05-01',
        'identifiers': {'isbn': '9780000000777'},
        'description': 'A crisp seafaring adventure.',
    }

    # 1. Prep packet locally (0 Colab CUs).
    packet = colab_packet.build_packet_data(
        book, epub_path,
        {'voice': 'am_michael', 'style': 'natural', 'pace': 1.0, 'clean_title': True, 'build_m4b': True},
        tokenizer_model=_FakeTokenizerModel(),
        genre_bucket='seafaring_adventure',
    )
    queue_dir = tmp_path / 'drive_queue'
    work_dir = tmp_path / 'drive_work'
    done_dir = tmp_path / 'drive_done'
    pkt_path, pkt_sha = colab_packet.write_packet(packet, queue_dir)
    assert pkt_path.is_file() and (pkt_path.parent / 'packet.sha256').read_text().strip() == pkt_sha

    # 2. Simulate Colab disconnect after Chapter 1!
    engine = colab_worker.FakeDryRunEngine(packet['vocab_sha256'])
    partial = colab_worker.process_packet(pkt_path, work_dir, done_dir, engine, workers=1, stop_after_chapters=1)
    assert partial['status'] == 'partial_checkpoint'
    assert partial['chapters_done'] == 1 and partial['chapters_total'] == 2
    ch1_meta = work_dir / packet['job_id'] / 'chapter-0001.meta.json'
    assert ch1_meta.is_file()
    ch1_mtime = ch1_meta.stat().st_mtime_ns

    # 3. Resume on a fresh Colab session -> Chapter 1 reused untouched, Chapter 2 synthesized, M4B + metadata.json built!
    complete = colab_worker.process_packet(pkt_path, work_dir, done_dir, engine, workers=2)
    assert complete['resumed_chapters'] == 1
    assert complete['job_id'] == packet['job_id']
    done_bundle = done_dir / packet['job_id']
    assert (done_bundle / 'bundle-complete.json').is_file()
    assert (done_bundle / 'bookdozer.json').is_file()
    assert (done_bundle / 'metadata.json').is_file()
    assert (done_bundle / 'The Iron Harbor [TTS].m4b').is_file()

    # 4. Dry-run ingest verification passes; corrupting a track must fail closed!
    dry = colab_ingest.ingest_bundle(done_bundle, dry_run=True)
    assert dry['status'] == 'verified_dry_run' and dry['tracks'] == 2

    # 5. Real atomic ingest publishes clean-title folder, ABS metadata.json, omits redundant M4B
    #    alongside chapter MP3s (preventing Plex/ABS doubling), and retains reading-plan.json!
    published = colab_ingest.ingest_bundle(done_bundle, dry_run=False, skip_plex=True)
    assert published['status'] == 'published'
    final_dir = Path(published['output_path'])
    assert final_dir == tmp_path / 'nas_final' / 'J. R. Mercer' / 'The Iron Harbor [TTS]'
    assert (final_dir / '001 - Chapter 1.mp3').is_file()
    assert (final_dir / '002 - Chapter 2.mp3').is_file()
    assert (final_dir / 'metadata.json').is_file()
    assert not (final_dir / 'The Iron Harbor [TTS].m4b').exists()
    assert (tmp_path / 'work' / packet['job_id'] / 'reading-plan.json').is_file()

    # Long titles preserve trailing [TTS] even when truncated by safe_name()
    from bookdozer.settings import ensure_tts_title, safe_name
    long_folder = safe_name(ensure_tts_title('A' * 170), 150)
    assert len(long_folder) <= 150
    assert long_folder.endswith(' [TTS]')

    # Verify ABS metadata contents
    abs_meta = json.loads((final_dir / 'metadata.json').read_text(encoding='utf-8'))
    assert abs_meta['title'] == 'The Iron Harbor [TTS]'
    assert 'TTS' in abs_meta['tags'] and 'Bookdozer' in abs_meta['tags']
    assert abs_meta['series'] == ['Harbor Chronicles #1']
    assert len(abs_meta['chapters']) == 2


def test_colab_ingest_rejects_tampered_track(tmp_path):
    bundle = tmp_path / 'bad_bundle'
    bundle.mkdir()
    (bundle / '001.mp3').write_bytes(b'real audio')
    (bundle / 'bundle-complete.json').write_text(json.dumps({
        'job_id': '0123456789abcdef',
        'edition_key': 'e' * 64,
        'files': {'001.mp3': '0' * 64},
    }), encoding='utf-8')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        colab_ingest.verify_bundle(bundle)


def test_colab_packet_auto_pronunciation_resolves_and_records_heteronyms(tmp_path, monkeypatch):
    (tmp_path / 'extract-work').mkdir()
    monkeypatch.setattr('bookdozer.extract.WORK', tmp_path / 'extract-work')
    txt = tmp_path / 'heteronym.txt'
    txt.write_text('Yesterday, she read the letter beside a heavy lead pipe.', encoding='utf-8')

    seen_phonemes = []
    class _StubModel:
        def __init__(self):
            self.tokenizer = SimpleNamespace(vocab={'a': 1})
        def _prepare(self, text, voice, speed, lang, is_phonemes, p1, p2):
            seen_phonemes.append((text, is_phonemes))
            return None, None, [('a', 0.1)]

    monkeypatch.setattr('bookdozer.colab_packet.occurrence_phones.align',
                        lambda text, mapped, tok, lang='en-us': ('CUSTOM_PHONES', [{'id': o['id'], 'status': 'applied'} for o in mapped]))

    def fake_decide(payload, owner, choices):
        word = 'past' if 'past' in choices else 'metal'
        return {'answer': {'choice': word, 'confidence': 0.96}, 'unique_probability': 0.95, 'new_cost': 0.00001}

    book = {'id': 99, 'title': 'Letter', 'author': 'Author', 'tags': [], 'identifiers': {}}
    pkt = colab_packet.build_packet_data(
        book, txt, {'voice': 'am_michael', 'style': 'natural', 'pace': 1.0},
        tokenizer_model=_StubModel(), auto_pronunciation=True, decide_fn=fake_decide,
    )
    assert pkt['pronunciation_stats']['checked'] == 2
    assert pkt['pronunciation_stats']['resolved'] == 2
    assert pkt['pronunciation_stats']['applied'] == 2
    assert seen_phonemes == [('CUSTOM_PHONES', True)]


def test_qwen3_end_to_end_segment_split_retry_checkpoint_resume_and_ingest(tmp_path, monkeypatch):
    (tmp_path / 'extract-work').mkdir()
    monkeypatch.setattr('bookdozer.extract.WORK', tmp_path / 'extract-work')
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    monkeypatch.setattr(colab_ingest, 'WORK', tmp_path / 'work')
    monkeypatch.setattr(colab_ingest, 'CONFIG', {
        'output_root': str(tmp_path / 'nas_final'),
        'staging_root': str(tmp_path / 'nas_stage'),
    })
    store.init()

    epub_path = _make_two_chapter_epub(tmp_path)
    book = {
        'id': 888,
        'title': 'Shadows of the Keep',
        'author': 'A. V. Sterling',
        'series': 'Keep Trilogy',
        'series_index': 2.0,
        'tags': ['Dark Fantasy', 'Horror'],
        'publisher': 'Obsidian Press',
        'pubdate': '2023-09-12',
        'identifiers': {'isbn': '9780000000888'},
        'description': 'A brooding dark fantasy novel.',
    }

    from bookdozer import voice_casting
    cast = voice_casting.cast_qwen3_book(book)
    assert cast['genre_bucket'] == 'dark_fantasy_horror'
    assert cast['voice_id'] == 'qwen3-baritone-deep'
    assert cast['mode'] == 'base_clone'
    assert cast['speaker'] == 'Deep Bass-Baritone'
    assert 'Ryan' not in voice_casting.QWEN3_APPROVED_SPEAKERS
    assert 'qwen3-aiden-baritone' in voice_casting.QWEN3_APPROVED_VOICES

    # 1. Prep Qwen3 Base-clone packet WITHOUT any Kokoro tokenizer/eSpeak!
    packet = colab_packet.build_packet_data(
        book, epub_path,
        {
            'tts_engine': 'qwen3',
            'voice': cast['voice_id'],
            'qwen3_mode': cast['mode'],
            'voice_ref_id': cast['voice_ref_id'],
            'speaker': cast['speaker'],
            'clean_title': True,
            'build_m4b': True,
        },
        genre_bucket=cast['genre_bucket'],
    )
    assert packet['tts_engine'] == 'qwen3'
    assert packet['qwen3_mode'] == 'base_clone'
    assert packet['voice'] == 'qwen3-baritone-deep'
    assert packet['voice_ref_id'] == 'qwen3-baritone-deep'
    assert packet['speaker'] == 'Deep Bass-Baritone'
    assert packet['total_segments'] >= 2
    assert 'segments' in packet['chapters'][0]['chunks'][0]

    queue_dir = tmp_path / 'drive_queue'
    work_dir = tmp_path / 'drive_work'
    done_dir = tmp_path / 'drive_done'
    pkt_path, _ = colab_packet.write_packet(packet, queue_dir)

    # 2. Simulate failure on segment 0 (triggers retry guard) + disconnect after Chapter 1!
    engine = colab_worker.Qwen3FakeDryRunEngine(fail_once_indices={0})
    partial = colab_worker.process_packet(pkt_path, work_dir, done_dir, engine, stop_after_chapters=1)
    assert partial['status'] == 'partial_checkpoint'
    assert partial['chapters_done'] == 1
    assert engine.last_voice_ref_id == 'qwen3-baritone-deep'

    # 3. Resume -> Chapter 1 reused untouched, Chapter 2 synthesized, M4B + ABS metadata built!
    complete = colab_worker.process_packet(pkt_path, work_dir, done_dir, engine)
    assert complete['resumed_chapters'] == 1
    assert complete['tts_engine'] == 'qwen3'
    assert complete['retried_segments'] == 1
    done_bundle = done_dir / packet['job_id']
    assert (done_bundle / 'Shadows of the Keep [TTS].m4b').is_file()

    # Verify ID3 provenance tags on Chapter 1 MP3
    from mutagen.id3 import ID3
    tags = ID3(str(done_bundle / '001 - Chapter 1.mp3'))
    txxx = {frame.desc: frame.text[0] for frame in tags.getall('TXXX')}
    assert txxx['BOOKDOZER_ENGINE'] == 'qwen3'
    assert txxx['BOOKDOZER_VOICE'] == 'qwen3-baritone-deep'

    # 4. Atomic ingest -> clean folder + ABS narrator credits Qwen3-TTS 1.7B Baritone!
    #    Verify explicit publish_m4b=True also publishes & backfills TTS MP4 tags.
    published = colab_ingest.ingest_bundle(done_bundle, dry_run=False, skip_plex=True, publish_m4b=True)
    assert published['status'] == 'published'
    final_dir = Path(published['output_path'])
    assert final_dir == tmp_path / 'nas_final' / 'A. V. Sterling' / 'Shadows of the Keep [TTS]'
    abs_meta = json.loads((final_dir / 'metadata.json').read_text(encoding='utf-8'))
    assert abs_meta['narrators'] == ['Bookdozer · Deep Bass-Baritone (Qwen3-TTS 1.7B)']
    assert abs_meta['series'] == ['Keep Trilogy #2']
    assert (final_dir / 'Shadows of the Keep [TTS].m4b').is_file()
    from mutagen.mp4 import MP4
    mp4 = MP4(str(final_dir / 'Shadows of the Keep [TTS].m4b'))
    assert mp4['\xa9alb'] == ['Shadows of the Keep [TTS]']
    assert mp4['\xa9ART'] == ['A. V. Sterling']
    assert abs_meta['title'] == 'Shadows of the Keep [TTS]'
    assert 'TTS' in abs_meta['tags'] and 'Bookdozer' in abs_meta['tags']


def test_qwen3_segment_splitter_and_audio_sanity_guard():
    import numpy as np
    long_para = ' '.join(f'Sentence number {i} tells another vivid detail of the voyage across the grey northern sea.' for i in range(12))
    segs = colab_packet._split_qwen3_segments(long_para, max_chars=260)
    assert len(segs) >= 3
    assert all(len(s) <= 260 for s, _ in segs)
    assert segs[-1][1] == 0.0 and segs[0][1] > 0.0

    # Normal speech (~0.35s/word) passes
    good = (0.15 * np.sin(np.linspace(0, 200, int(24000 * 3.5), dtype=np.float32))).astype(np.float32)
    assert colab_worker._segment_audio_ok('One two three four five six seven eight nine ten.', good, 24000)[0] is True
    # Truncated speech (0.4s for 10 words = 0.04s/word) fails
    short = (0.15 * np.sin(np.linspace(0, 50, int(24000 * 0.4), dtype=np.float32))).astype(np.float32)
    ok, reason = colab_worker._segment_audio_ok('One two three four five six seven eight nine ten.', short, 24000)
    assert ok is False and 'truncated' in reason
    # Silent audio fails
    silent = np.zeros(24000 * 2, dtype=np.float32)
    ok2, reason2 = colab_worker._segment_audio_ok('Hello world.', silent, 24000)
    assert ok2 is False and reason2 == 'silent'


def test_select_priority_book_ids_respects_tier_owned_and_batch_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB_PATH', tmp_path / 'bookdozer.sqlite')
    monkeypatch.setattr(store, 'prepare_dirs', lambda: None)
    store.init()
    with store.db() as con:
        con.executemany(
            'INSERT INTO catalog_priority(book_id, work_key, duplicate_count, tier, score, status, reasons, genre_bucket, assigned_voice, assigned_style, assigned_pace, already_owned_audio, preflight_json, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            [
                (101, 'w1', 1, 0, 95.0, 'eligible', '[]', 'general_fiction', 'qwen3:Ryan', 'natural', 1.0, 0, '{}', 1.0),
                (102, 'w2', 1, 0, 99.0, 'eligible', '[]', 'general_fiction', 'qwen3:Ryan', 'natural', 1.0, 1, '{}', 1.0),
                (103, 'w3', 1, 0, 92.0, 'quarantined', '[]', 'general_fiction', 'qwen3:Ryan', 'natural', 1.0, 0, '{}', 1.0),
                (104, 'w4', 1, 1, 88.0, 'eligible', '[]', 'epic_fantasy', 'qwen3:Ryan', 'natural', 1.0, 0, '{}', 1.0),
                (105, 'w5', 1, 0, 97.0, 'eligible', '[]', 'general_fiction', 'qwen3:Ryan', 'natural', 1.0, 0, '{}', 1.0),
            ],
        )
        con.execute(
            "INSERT INTO batch_jobs(id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket, status, priority_score, created, updated) VALUES ('done1', 105, 'e', 'w5', 'Done', 'Auth', 'qwen3:Ryan', 'general_fiction', 'ready', 97.0, 1.0, 1.0)"
        )
    assert colab_packet.select_priority_book_ids(5, tier=0, skip_owned=True) == [101]
    assert colab_packet.select_priority_book_ids(5, tier=0, skip_owned=False) == [102, 101]
    assert colab_packet.select_priority_book_ids(5, tier=None, skip_owned=True) == [101, 104]
