import json

from bookdozer import speech
from bookdozer import voice_casting
def test_all_us_male_voices_are_registered_in_speech():
    ids = {v['id'] for v in speech.VOICES}
    ordinary_ids = [v['id'] for v in speech.ORDINARY_VOICES]
    for vid in voice_casting.US_MALE_VOICES:
        assert vid in ids
        assert vid in ordinary_ids
        assert speech.voice_info(vid)['lang'] == 'en-us'
    # Ordinary narrator menu contains strictly the 4 approved US male voices, Michael first.
    assert ordinary_ids == ['am_michael', 'am_echo', 'am_onyx', 'am_liam']
    assert speech.DEFAULT_VOICE == 'am_michael'
    for rejected in ('am_eric', 'am_fenrir', 'am_adam', 'am_puck', 'af_heart', 'bf_emma'):
        assert rejected not in ordinary_ids
        assert rejected not in voice_casting.US_MALE_VOICES


def test_genre_classification_distinguishes_dark_fantasy_seafaring_and_nonfiction():
    assert voice_casting.classify_genre(['Fantasy', 'Dark Fantasy']) == 'dark_fantasy_horror'
    assert voice_casting.classify_genre(['Fiction', 'Sea Stories', 'Historical']) == 'seafaring_adventure'
    assert voice_casting.classify_genre(['History', 'World War I']) == 'history_nonfiction'
    assert voice_casting.classify_genre(['Science Fiction', 'Space Opera']) == 'scifi_space_opera'
    assert voice_casting.classify_genre(['Mystery & Detective', 'Crime']) == 'mystery_thriller'
    assert voice_casting.classify_genre(['Classics', 'Literary']) == 'classics_literary'
    assert voice_casting.classify_genre(['Fiction']) == 'general_fiction'


def test_series_voice_casting_is_consistent_and_respects_manual_override(tmp_path):
    books = [
        {'id': 1, 'title': 'Master and Commander', 'series': 'Aubrey-Maturin', 'tags': ['Historical', 'Sea Stories']},
        {'id': 2, 'title': 'Post Captain', 'series': 'The Aubrey-Maturin', 'tags': ['Fiction']},
        {'id': 3, 'title': 'The Blade Itself', 'series': 'First Law', 'tags': ['Dark Fantasy']},
    ]
    casts = voice_casting.assign_series_voices(books)
    b1 = voice_casting.cast_book(books[0], series_casts=casts)
    b2 = voice_casting.cast_book(books[1], series_casts=casts)
    b3 = voice_casting.cast_book(books[2], series_casts=casts)

    # Book 2 only had generic "Fiction" tag, yet inherits the series seafaring voice.
    assert b1['voice_id'] == b2['voice_id'] == 'am_michael'
    assert b1['series_consistent'] and b2['series_consistent']
    # Dark fantasy gets a distinct voice from seafaring adventure.
    assert b3['voice_id'] == 'am_onyx'
    assert b3['voice_id'] != b1['voice_id']

    # Manual override persists across re-runs.
    manual = {'first law': {'series_key': 'first law', 'series_name': 'First Law',
                            'genre_bucket': 'dark_fantasy_horror', 'voice_id': 'am_echo', 'source': 'manual'}}
    casts2 = voice_casting.assign_series_voices(books, existing_casts=manual)
    assert voice_casting.cast_book(books[2], series_casts=casts2)['voice_id'] == 'am_echo'

    # Runtime override file customizes genre defaults without code changes.
    override = tmp_path / 'voice-casting.json'
    override.write_text(json.dumps({'genres': {'seafaring_adventure': {'voice': 'am_liam'}}}), encoding='utf-8')
    custom = voice_casting.load_genre_cast(override)
    assert custom['seafaring_adventure']['voice'] == 'am_liam'
