import numpy as np
import pytest
import soundfile as sf

from bookdozer import context_pauses as cp
from bookdozer import reading_plan
from bookdozer import rule_pauses
def test_batched_policy_packs_paragraph_into_single_jev_call_and_skips_sufficient_commas(tmp_path, monkeypatch):
    root = tmp_path / 'job' / 'audio-v7' / 'chapter-0001'
    root.mkdir(parents=True)
    text = 'First, she waited. Second, she listened! Finally, she stepped through the doorway.'
    blocks = [{'text': text, 'kind': 'p', 'locator': {'i': 0}, 'chunk_start': 0, 'chunk_count': 1}]
    plan = reading_plan.build({'version': '7', 'chapters': [{'title': 'Ch 1', 'chunks': [text], 'blocks': blocks}]}, 'b' * 64, {})
    path = root / '00000.wav'
    sf.write(path, np.ones(24000, dtype=np.float32) * 0.1, 24000)
    row = {'input_sha256': cp.digest({'text': text, 'policy': cp.POLICY_BATCHED}), 'wave_sha256': cp.file_hash(path), 'timings': []}
    row['sha256'] = cp.digest(row)
    cp.write(path.with_suffix('.timings.json'), row)

    # Commas already have 180ms quiet gaps (>= 150ms breath), so batched mode skips them!
    def fake_map(audio, rate, timings, txt, rows):
        out = []
        for i, r in enumerate(rows):
            punct = txt[r['punctuation_offset']]
            out.append({'id': r['id'], 'status': 'mapped', 'sample': 2000 + i * 2000,
                        'existing_ms': 180 if punct == ',' else 100})
        return out

    calls = []
    def fake_decide(payload, owner, choices, **kwargs):
        calls.append(payload)
        return {
            'answer': {'choice': 'reflect', 'confidence': 0.9},
            'request_key': cp.digest(payload),
            'cost': 0.0001,
            'model': 'test',
            'additional_answers': {k: {'choice': 'turn', 'confidence': 0.8} for k in kwargs.get('additional_choices', {})},
        }

    monkeypatch.setattr(cp, 'map_boundaries', fake_map)
    monkeypatch.setattr(cp.jev_client, 'decide', fake_decide)
    opts = cp.attach({'voice': 'am_eric', 'style': 'natural', 'pace': 1.0, 'skip_notes': True, 'skip_frontmatter': True}, mode='batched')
    index = {'chunks': [{'start_seconds': 0.0, 'duration': 1.0}]}
    out, result = cp.chapter({'id': 'job1'}, plan, 0, [path], index, opts)

    # All 3 sentence-end boundaries evaluated in ONE single Jev call (instead of 7+ calls in schema 4)!
    assert len(calls) == 1
    assert len(calls[0]['questions']) == 3  # decision + unique + 1 or 2 additional boundaries? Check exact count:
    # 2 non-chapter-end sentence boundaries (. and !); 3 commas skipped -> decision + boundary_1 + unique = 3 questions!
    assert result['inserted_samples'] > 0
    assert result['policy'] == cp.POLICY_BATCHED
    assert out[0].is_file()


def test_rule_pauses_classify_dialogue_turns_sentences_and_scene_breaks():
    text = 'Dr. Smith paused. "Ready?" he asked. "Always," she replied. "Let us go."'
    rows = rule_pauses.classify_boundaries(text, next_span_text='* * *')
    roles = {text[r['punctuation_offset'] - 3:r['punctuation_offset'] + 2]: r['role'] for r in rows}
    # Abbreviation Dr. and quote attribution "Ready?" he asked must NOT receive sentence pauses.
    assert not any('Dr.' in k for k in roles)
    assert not any('dy?"' in k for k in roles)
    # Final paragraph before "* * *" gets scene break pause.
    assert rows[-1]['role'] == 'scene'
    assert rows[-1]['target_ms'] == rule_pauses.RULE_TARGETS_MS['scene']


def test_rule_pauses_in_memory_inserts_zeros_only_when_gap_is_shorter():
    spans = [{'id': 's1', 'kind': 'p', 'text': 'Wait here. Go now.'}]
    pcm = [np.ones(12000, dtype=np.float32) * 0.1]
    # Put a real 40ms quiet gap around sample 6000 (0.25s) so map_boundaries finds it cleanly.
    pcm[0][5520:6480] = 0.0
    timings = [[{'phoneme': '.', 'start': 0.23, 'end': 0.25}, {'phoneme': '.', 'start': 0.48, 'end': 0.50}]]
    meta = [{'span': spans[0], 'piece': {'text': 'Wait here. Go now.', 'start': 0, 'end': 18}, 'start': 0, 'samples': 12000}]
    adjusted, inserted, count = rule_pauses.apply_to_chapter_arrays(spans, pcm, timings, meta, rate=24000)
    assert count == 1
    assert inserted > 0
    assert len(adjusted[0]) == 12000 + inserted
