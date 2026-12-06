import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree.ElementTree import fromstring

import numpy as np
import pytest
import soundfile as sf

from bookdozer import abs_metadata
from bookdozer import plex_delivery
from bookdozer import worker
from bookdozer.qa_novel import verify_final


def _mock_plex_verify(tmp_path, monkeypatch, tracks_meta, render_chapters, encoded_lengths, total_audio):
    import mutagen
    import requests
    header = b'ID3 test header'
    payload = bytes(range(256)) * 400
    local = header + payload
    plex_tracks = []
    lengths_by_name = {}
    for tr, length in zip(tracks_meta, encoded_lengths):
        (tmp_path / tr['file']).write_bytes(local)
        lengths_by_name[tr['file']] = (length, tr)
        part = SimpleNamespace(
            file=str(Path(plex_delivery.plex_path(Path('Author/Novel'))) / tr['file']),
            key=f"/part/{tr['number']}",
        )
        plex_tracks.append(SimpleNamespace(index=tr['number'], title=tr['title'], media=[SimpleNamespace(parts=[part])]))

    server = Mock(_token='test-token')
    server.fetchItem.return_value.tracks.return_value = plex_tracks
    server.query.return_value = fromstring('<MediaContainer><Setting id="enableTrackOffsets" value="true"/></MediaContainer>')
    monkeypatch.setattr(plex_delivery, 'connect', lambda: server)

    def fake_mutagen(path, easy=False):
        length, tr = lengths_by_name[Path(path).name]
        audio = Mock(info=SimpleNamespace(length=length, frame_offset=len(header)))
        audio.get.side_effect = {
            'title': [tr['title']],
            'album': ['Novel'],
            'tracknumber': [f"{tr['number']}/{len(tracks_meta)}"],
        }.get
        return audio

    monkeypatch.setattr(mutagen, 'File', fake_mutagen)
    monkeypatch.setattr(
        requests,
        'get',
        lambda url, headers, **kw: SimpleNamespace(
            status_code=206,
            content=payload[int(headers['Range'].removeprefix('bytes=').split('-')[0]):
                            int(headers['Range'].removeprefix('bytes=').split('-')[1]) + 1],
            headers={'Content-Range': f"bytes {headers['Range'].removeprefix('bytes=')}/{len(payload)}"},
        ),
    )
    manifest = {
        'relative_folder': 'Author/Novel',
        'album_title': 'Novel',
        'audio_seconds': total_audio,
        'tracks': tracks_meta,
        'render_index': {'chapters': render_chapters},
    }
    return verify_final({'plex_key': '7'}, manifest, tmp_path)


def test_per_track_duration_check_accepts_55_track_lame_padding(tmp_path, monkeypatch):
    # Reproduces the 55-track Scott Adams LAME MP3 padding case (~61ms/track = 3.355s total).
    n = 55
    tracks_meta = [{'file': f'{i:03}.mp3', 'title': f'Chapter {i}', 'number': i} for i in range(1, n + 1)]
    render_chapters = [{'chunks': [{'duration': 430.0}]} for _ in range(n)]
    encoded_lengths = [430.061 for _ in range(n)]
    report = _mock_plex_verify(tmp_path, monkeypatch, tracks_meta, render_chapters, encoded_lengths, n * 430.0)
    assert report['duration_difference_seconds'] == pytest.approx(3.355, abs=0.01)
    assert report['per_track_duration_ok'] is True
    assert report['duration_check_passed'] is True
    assert report['max_track_duration_diff_seconds'] == pytest.approx(0.061, abs=0.005)


def test_per_track_duration_check_rejects_single_truncated_track(tmp_path, monkeypatch):
    # Even if aggregate diff is within 55-track budget, one truncated track must fail!
    n = 55
    tracks_meta = [{'file': f'{i:03}.mp3', 'title': f'Chapter {i}', 'number': i} for i in range(1, n + 1)]
    render_chapters = [{'chunks': [{'duration': 100.0}]} for _ in range(n)]
    encoded_lengths = [100.05 for _ in range(n)]
    encoded_lengths[10] = 97.5  # 2.5s missing in chapter 11
    report = _mock_plex_verify(tmp_path, monkeypatch, tracks_meta, render_chapters, encoded_lengths, n * 100.0)
    assert report['per_track_duration_ok'] is False
    assert report['duration_check_passed'] is False
    assert report['max_track_duration_diff_seconds'] == pytest.approx(2.5, abs=0.01)


def test_clean_title_option_removes_plex_clutter_for_canonical_editions():
    job = {'title': 'Dune', 'author': 'Frank Herbert', 'edition_key': 'abcdef1234567890'}
    clean_opts = {'voice': 'am_eric', 'style': 'natural', 'pace': 1.0, 'clean_title': True}
    album, rel = worker.output_names(job, clean_opts)
    assert album == 'Dune [TTS]'
    assert rel == Path('Frank Herbert') / 'Dune [TTS]'

    # Repairs and legacy editions without clean_title keep distinct suffixes.
    legacy_album, _ = worker.output_names(job, {'voice': 'am_eric', 'style': 'natural', 'pace': 1.0})
    assert '(Eric, Natural, 1x)' in legacy_album
    repair_album, _ = worker.output_names(job, {**clean_opts, '_repair': {'chapter': 0}})
    assert 'Repair' in repair_album


def test_abs_metadata_and_staging_verification(tmp_path):
    manifest = {
        'job_id': '0123456789abcdef',
        'calibre_id': 42,
        'title': 'The Name of the Wind: The Kingkiller Chronicle',
        'author': 'Patrick Rothfuss',
        'album_title': 'The Name of the Wind',
        'summary': 'A tale of Kvothe.',
        'edition_key': 'a' * 64,
        'engine': 'kokoro-native-0.9.4-bookdozer-1',
        'audio_seconds': 150.5,
        'options': {'voice': 'am_eric', 'style': 'natural', 'pace': 1.0},
        'tracks': [
            {'file': '001.mp3', 'title': 'Prologue', 'number': 1},
            {'file': '002.mp3', 'title': 'Chapter 1', 'number': 2},
        ],
        'render_index': {
            'chapters': [
                {'title': 'Prologue', 'chunks': [{'duration': 50.0}]},
                {'title': 'Chapter 1', 'chunks': [{'duration': 100.5}]},
            ]
        },
    }
    book = {
        'series': 'The Kingkiller Chronicle',
        'series_index': 1.0,
        'tags': ['Fantasy', 'Dark Fantasy'],
        'publisher': 'DAW Books',
        'pubdate': '2007-03-27T00:00:00+00:00',
        'identifiers': {'isbn': '9780756404079', 'amazon': 'B0010SKUYM'},
    }
    meta_path = tmp_path / 'metadata.json'
    meta = abs_metadata.write_abs_metadata(meta_path, manifest, book=book)
    assert meta['title'] == 'The Name of the Wind [TTS]'
    assert 'TTS' in meta['tags'] and 'Bookdozer' in meta['tags']
    assert meta['subtitle'] == 'The Kingkiller Chronicle'
    assert meta['authors'] == ['Patrick Rothfuss']
    assert meta['series'] == ['The Kingkiller Chronicle #1']
    assert meta['publishedYear'] == '2007'
    assert meta['isbn'] == '9780756404079'
    assert meta['asin'] == 'B0010SKUYM'
    assert meta['chapters'] == [
        {'id': 0, 'start': 0.0, 'end': 50.0, 'title': 'Prologue'},
        {'id': 1, 'start': 50.0, 'end': 150.5, 'title': 'Chapter 1'},
    ]

    # Verify staging accepts metadata.json when declared in extras and rejects undeclared files.
    (tmp_path / '001.mp3').write_bytes(b'audio1')
    (tmp_path / '002.mp3').write_bytes(b'audio2')
    (tmp_path / 'bookdozer.json').write_text('{}')
    tracks = [
        {'file': '001.mp3', 'bytes': 6, 'sha256': hashlib.sha256(b'audio1').hexdigest()},
        {'file': '002.mp3', 'bytes': 6, 'sha256': hashlib.sha256(b'audio2').hexdigest()},
    ]
    worker.verify_staging(tmp_path, tracks, False, extras=('metadata.json',))
    with pytest.raises(RuntimeError):
        worker.verify_staging(tmp_path, tracks, False)


def test_build_m4b_produces_valid_chaptered_file(tmp_path):
    # Generate two real short chapter MP3s using ffmpeg, then package into M4B.
    wav = tmp_path / 'tone.wav'
    t = np.linspace(0, 1.0, 24000, endpoint=False, dtype=np.float32)
    sf.write(wav, 0.1 * np.sin(2 * np.pi * 440 * t), 24000, subtype='PCM_16')
    for name in ('001.mp3', '002.mp3'):
        worker.ffmpeg(['-i', str(wav), '-c:a', 'libmp3lame', '-b:a', '96k', '-ar', '24000', '-ac', '1', str(tmp_path / name)])
    manifest = {
        'title': 'Sample Book',
        'album_title': 'Sample Book',
        'author': 'Test Author',
        'summary': 'Test summary',
        'options': {'voice': 'am_eric', 'style': 'natural', 'pace': 1.0},
        'tracks': [
            {'file': '001.mp3', 'title': 'Chapter 1', 'number': 1},
            {'file': '002.mp3', 'title': 'Chapter 2', 'number': 2},
        ],
        'render_index': {
            'chapters': [
                {'title': 'Chapter 1', 'chunks': [{'duration': 1.0}]},
                {'title': 'Chapter 2', 'chunks': [{'duration': 1.0}]},
            ]
        },
    }
    m4b = abs_metadata.build_m4b(tmp_path, manifest, None, tmp_path / 'Sample Book.m4b')
    assert m4b.is_file() and m4b.stat().st_size > 1000
    import mutagen
    info = mutagen.File(m4b)
    assert info is not None and info.info.length == pytest.approx(2.0, abs=0.3)


def test_tts_consolidation_helpers_and_owned_audio_skip(tmp_path):
    from bookdozer import catalog_rank
    from bookdozer.settings import normalize_author, ensure_tts_title

    assert normalize_author('Yancey| Rick') == 'Rick Yancey'
    assert normalize_author('Kahneman| Daniel') == 'Daniel Kahneman'
    assert normalize_author('Mortimer J. Adler| Charles Van Doren') == 'Mortimer J. Adler & Charles Van Doren'
    assert ensure_tts_title('Elon Musk') == 'Elon Musk [TTS]'
    assert ensure_tts_title('Elon Musk [TTS]') == 'Elon Musk [TTS]'

    # Consolidated library with both human-narrated and TTS versions side-by-side
    human = tmp_path / 'Walter Isaacson' / 'Elon Musk'
    human.mkdir(parents=True)
    (human / 'Elon Musk.mp3').write_bytes(b'audio')

    tts_same_author = tmp_path / 'Walter Isaacson' / 'Elon Musk [TTS]'
    tts_same_author.mkdir(parents=True)
    (tts_same_author / 'bookdozer.json').write_text('{}', encoding='utf-8')

    tts_only_author = tmp_path / 'Ali Almossawi' / 'Bad Arguments [TTS]'
    tts_only_author.mkdir(parents=True)
    (tts_only_author / 'bookdozer.json').write_text('{}', encoding='utf-8')

    tokens = catalog_rank.scan_existing_audiobooks(tmp_path)
    assert 'elon musk' in tokens
    assert 'bad arguments' not in tokens
    assert 'ali almossawi' not in tokens
