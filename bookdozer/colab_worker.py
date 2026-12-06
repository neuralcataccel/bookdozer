"""Self-contained, disconnect-safe Colab GPU worker for Bookdozer packets.

Designed to run in Google Colab (L4 / A100 / T4) with Google Drive staging, OR
locally (--backend local-onnx or --backend fake) for zero-CU
end-to-end validation before touching any Colab quota!

Key properties:
- Zero espeak-ng, Calibre, or kokoro-onnx required on Colab (reads pre-phonemized packet.json.gz).
- Verifies SHA-256 of pinned Kokoro weights & tokenizer vocab before synthesis.
- Multi-worker parallel chapter synthesis (configurable --workers) for high GPU utilization.
- Atomic chapter-level checkpointing: every completed chapter MP3 + meta JSON is flushed
  immediately so Colab disconnects or 24h timeouts resume from chapter N+1 with zero loss.
- Optional GPU-accelerated faster-whisper sampled QA (~1-2s/book on L4/A100).
- Writes both Plex-ready chapter MP3s + bookdozer.json AND Audiobookshelf metadata.json
  (plus optional chaptered M4B).
"""
import sys as _sys
from pathlib import Path as _Path
if __package__ in (None, ''):  # allow running this file directly
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import argparse
import array
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import soundfile as sf

RATE = 24000
NATIVE_MODEL_SHA = '496dba118d1a58f5f3db2efc88dbdc216e0483fc89fe6e47ee1f2c53f18ad1e4'
NATIVE_CONFIG_SHA = '5abb01e2403b072bf03d04fde160443e209d7a0dad49a423be15196b9b43c17f'
COLAB_RUNTIME = 'kokoro-native-0.9.4-colab-1'
QWEN3_COLAB_RUNTIME = 'qwen3-tts-1.7b-customvoice-colab-1'
QWEN3_BASE_COLAB_RUNTIME = 'qwen3-tts-1.7b-base-colab-1'
QWEN3_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice'
QWEN3_BASE_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def safe_name(text, limit=100):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(text)).strip(' .')[:limit].strip(' .')
    return clean or 'Untitled'


def _trim_silence(audio, top_db=42.0, frame_len=512, hop=128):
    """Trim leading/trailing near-silence without clipping speech (standalone mirror of trim)."""
    if len(audio) <= frame_len:
        return audio, (0, len(audio))
    peak = float(np.max(np.abs(audio)))
    if peak <= 1e-6:
        return audio, (0, len(audio))
    thresh = peak * (10.0 ** (-top_db / 20.0))
    idx = np.flatnonzero(np.abs(audio) >= thresh)
    if len(idx) == 0:
        return audio, (0, len(audio))
    head = max(0, int(idx[0]) - hop)
    tail = min(len(audio), int(idx[-1]) + hop)
    return audio[head:tail], (head, tail)


def _token_edges(duration, audio_len):
    total = float(np.sum(duration))
    if total <= 0:
        return np.zeros(len(duration), dtype=np.int64)
    return np.round(np.cumsum(duration) * (audio_len / total)).astype(np.int64)


def _timings_from_edges(phones, edges, rate=RATE):
    rows = []
    for i, ch in enumerate(phones):
        start = int(edges[i]) if i < len(edges) else 0
        end = int(edges[i + 1]) if i + 1 < len(edges) else start
        rows.append({'phoneme': ch, 'start': start / rate, 'end': end / rate})
    return rows


def _apply_rule_pauses_if_available(ch_plan, pcm_list, timings_list, rate=RATE):
    """Apply deterministic rule_pauses if available in import path; otherwise keep engine pauses."""
    try:
        from bookdozer import rule_pauses
    except ImportError:
        return pcm_list, 0
    spans = ch_plan.get('spans') or []
    pieces = [(s, p) for s in spans for p in s['pieces']]
    if len(pieces) != len(pcm_list):
        return pcm_list, 0
    meta = []
    pos = 0
    for data, (span, piece) in zip(pcm_list, pieces):
        meta.append({'span': span, 'piece': piece, 'start': pos, 'samples': len(data)})
        pos += len(data)
    try:
        adj, inserted, _ = rule_pauses.apply_to_chapter_arrays(spans, pcm_list, timings_list, meta, rate=rate)
        return adj, inserted
    except Exception:
        return pcm_list, 0


def _load_kmodel_class():
    """Import kokoro.model.KModel without requiring KPipeline/misaki/spacy on Python 3.13."""
    try:
        from kokoro import KModel
        return KModel
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split('.')[0] == 'kokoro':
            raise
        import importlib.util
        import types
        spec = importlib.util.find_spec('kokoro')
        if not spec or not spec.submodule_search_locations:
            raise
        pkg = types.ModuleType('kokoro')
        pkg.__path__ = list(spec.submodule_search_locations)
        sys.modules['kokoro'] = pkg
        from kokoro.model import KModel
        return KModel


class NativeCudaEngine:
    """Thread-safe pool of Kokoro KModel replicas on CUDA (or CPU Torch)."""

    def __init__(self, model_path, config_path, voices_path, expected_hashes, workers=4, device='cuda'):
        import torch
        KModel = _load_kmodel_class()
        for path, expected, label in [
            (model_path, expected_hashes['kokoro_model_sha256'], 'kokoro-v1_0.pth'),
            (config_path, expected_hashes['kokoro_config_sha256'], 'config.json'),
            (voices_path, expected_hashes['voices_sha256'], 'voices-v1.0.bin'),
        ]:
            actual = sha256_file(path)
            if actual != expected:
                raise ValueError(f'Pinned artifact checksum mismatch for {label}: {actual} != {expected}')
        if device == 'cuda' and not torch.cuda.is_available():
            raise RuntimeError('CUDA requested but no GPU is available.')
        if device == 'cuda':
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
            torch.backends.cudnn.benchmark = False
            self.gpu_name = torch.cuda.get_device_name(0)
        else:
            self.gpu_name = 'cpu'
        self.device = device
        self.torch_version = torch.__version__
        self.cuda_version = str(torch.version.cuda or 'none')
        self.voices = np.load(voices_path, allow_pickle=False)
        self.models = []
        self.locks = []
        for _ in range(max(1, workers)):
            m = KModel(repo_id='hexgrad/Kokoro-82M', config=str(config_path), model=str(model_path)).eval().to(device)
            self.models.append(m)
            self.locks.append(threading.Lock())
        self.vocab_sha256 = hashlib.sha256(json.dumps(self.models[0].vocab, sort_keys=True).encode()).hexdigest()

    def descriptor(self, expected_hashes):
        return {
            'runtime': COLAB_RUNTIME,
            'model': expected_hashes['kokoro_model_sha256'],
            'config': expected_hashes['kokoro_config_sha256'],
            'voices': expected_hashes['voices_sha256'],
            'frontend': 'kokoro-onnx-0.6.1',
            'frontend_model': expected_hashes['frontend_model_sha256'],
            'precision': 'fp32-tf32',
            'gpu': self.gpu_name,
            'torch': self.torch_version,
            'cuda': self.cuda_version,
        }

    def render_batches(self, worker_slot, voice, speed, batches):
        import torch
        slot = worker_slot % len(self.models)
        model = self.models[slot]
        parts, spoken = [], []
        offset = 0
        with self.locks[slot]:
            for phones, pause in batches:
                style = torch.from_numpy(self.voices[voice][len(phones) - 1]).to(self.device)
                with torch.inference_mode():
                    out = model(phones, style, speed=speed, return_output=True)
                    audio = out.audio.float().cpu().numpy()
                    dur = out.pred_dur.cpu().numpy().ravel()
                if not np.isfinite(audio).all() or len(audio) < RATE * 0.05:
                    raise ValueError('Native model produced invalid or empty audio.')
                edges = _token_edges(dur, len(audio))[1:]
                audio, (head, _) = _trim_silence(audio)
                edges = np.clip(edges - head, 0, len(audio))
                if pause:
                    audio = np.concatenate([audio, np.zeros(int(pause * RATE), dtype=np.float32)])
                parts.append(audio)
                spoken.extend(_timings_from_edges(phones, edges + offset, RATE))
                offset += len(audio)
        return np.concatenate(parts).astype(np.float32, copy=False), spoken


class LocalOnnxEngine:
    """Local Bookdozer ONNX CPU backend for zero-CU local dry-run testing."""

    def __init__(self):
        from bookdozer import speech
        self.k = speech.load()
        self.lock = threading.Lock()
        self.vocab_sha256 = hashlib.sha256(json.dumps(self.k.tokenizer.vocab, sort_keys=True).encode()).hexdigest()

    def descriptor(self, expected_hashes):
        return {
            'runtime': 'kokoro-onnx-colab-dryrun',
            'model': expected_hashes['frontend_model_sha256'],
            'voices': expected_hashes['voices_sha256'],
            'gpu': 'local-onnx-cpu',
        }

    def render_batches(self, worker_slot, voice, speed, batches):
        parts, spoken = [], []
        offset = 0
        with self.lock:
            for phones, pause in batches:
                audio, rate, timings = self.k.create_timed(phones, voice=voice, speed=speed, lang='en-us', is_phonemes=True)
                if pause:
                    audio = np.concatenate([audio, np.zeros(int(pause * rate), dtype=np.float32)])
                parts.append(audio.astype(np.float32, copy=False))
                for t in timings:
                    spoken.append({'phoneme': t.phoneme, 'start': t.start + offset / rate, 'end': t.end + offset / rate})
                offset += len(audio)
        return np.concatenate(parts), spoken


class FakeDryRunEngine:
    """Fast deterministic sine-wave synthesizer for instant unit & pipeline tests."""
    engine_kind = 'kokoro'

    def __init__(self, vocab_sha256):
        self.vocab_sha256 = vocab_sha256

    def descriptor(self, expected_hashes):
        return {'runtime': 'kokoro-fake-dryrun', 'model': 'fake', 'voices': expected_hashes['voices_sha256'], 'gpu': 'fake'}

    def render_batches(self, worker_slot, voice, speed, batches):
        total = max(1, sum(len(p) for p, _ in batches))
        secs = max(0.35, min(4.0, total * 0.02))
        t = np.linspace(0, secs, int(RATE * secs), endpoint=False, dtype=np.float32)
        audio = (0.12 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        return audio, []


def _segment_audio_ok(text, audio, sr=RATE):
    """Sanity-check autoregressive TTS output to catch truncation, silence, or runaway loops."""
    if audio is None or len(audio) < int(sr * 0.12):
        return False, 'too_short'
    arr = np.asarray(audio, dtype=np.float32).squeeze()
    if arr.ndim != 1 or not np.isfinite(arr).all():
        return False, 'non_finite'
    peak = float(np.max(np.abs(arr)))
    if peak < 0.004:
        return False, 'silent'
    words = len(re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?", str(text or '')))
    secs = len(arr) / float(sr)
    if words >= 6:
        spw = secs / words
        if spw < 0.14:
            return False, f'truncated({spw:.2f}s/w)'
        if spw > 1.35 and secs > 12.0:
            return False, f'runaway({spw:.2f}s/w)'
    return True, 'ok'


def _split_sentences_fallback(text):
    cleaned = str(text or '').strip()
    parts = [s.strip() for s in re.findall(r'[^.!?]+[.!?]+["\'\u201d\u2019\)\]]*|[^.!?]+$', cleaned) if s.strip()]
    if len(parts) > 1:
        return parts
    clauses = [c.strip() for c in re.split(r'(?<=[;:\u2014,])\s+', cleaned) if c.strip()]
    return clauses if len(clauses) > 1 else [cleaned]


class Qwen3CudaEngine:
    """Batched GPU Qwen3-TTS 1.7B CustomVoice narrator with truncation/loop auto-retry."""
    engine_kind = 'qwen3'
    vocab_sha256 = ''

    def __init__(self, model_id=QWEN3_MODEL_ID, models_dir=None, batch_size=4, device='cuda:0'):
        import torch
        if models_dir:
            hf_cache = Path(models_dir) / 'hf_cache'
            hf_cache.mkdir(parents=True, exist_ok=True)
            os.environ.setdefault('HF_HOME', str(hf_cache))
            os.environ.setdefault('HUGGINGFACE_HUB_CACHE', str(hf_cache / 'hub'))
        if device.startswith('cuda') and not torch.cuda.is_available():
            raise RuntimeError('CUDA requested for Qwen3-TTS but no GPU is available.')
        from qwen_tts import Qwen3TTSModel

        self.model_id = str(model_id or QWEN3_MODEL_ID)
        self.device = device
        self.batch_size = max(1, int(batch_size))
        self.torch_version = torch.__version__
        self.cuda_version = str(torch.version.cuda or 'none')
        if device.startswith('cuda'):
            try:
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
                torch.set_float32_matmul_precision('high')
            except Exception:
                pass
            self.gpu_name = torch.cuda.get_device_name(0)
            use_bf16 = bool(torch.cuda.is_bf16_supported())
            self.dtype = torch.bfloat16 if use_bf16 else torch.float16
            self.precision = 'bfloat16' if use_bf16 else 'float16'
        else:
            self.gpu_name = 'cpu'
            self.dtype = torch.float32
            self.precision = 'float32'

        load_kwargs = {'device_map': device, 'dtype': self.dtype}
        if device.startswith('cuda'):
            if importlib.util.find_spec('flash_attn') is not None:
                load_kwargs['attn_implementation'] = 'flash_attention_2'
            else:
                load_kwargs['attn_implementation'] = 'sdpa'

        print(f"Loading {self.model_id} on {self.gpu_name} ({self.precision}, attn={load_kwargs.get('attn_implementation', 'default')}, batch_size={self.batch_size})...", flush=True)
        try:
            self.model = Qwen3TTSModel.from_pretrained(self.model_id, **load_kwargs)
        except Exception:
            if 'attn_implementation' in load_kwargs:
                load_kwargs.pop('attn_implementation', None)
                self.model = Qwen3TTSModel.from_pretrained(self.model_id, **load_kwargs)
            else:
                raise
        self.lock = threading.Lock()
        self.sr = RATE
        self.compiled_subtalker = False
        self._cp_parent = None
        self._cp_orig = None
        has_cc = any(shutil.which(c) for c in (os.environ.get('CC') or '', 'gcc', 'cc', 'clang', 'cl') if c)
        if has_cc and device.startswith('cuda') and os.environ.get('BOOKDOZER_QWEN3_COMPILE', '1') != '0':
            try:
                cp = getattr(getattr(getattr(self.model, 'model', None), 'talker', None), 'code_predictor', None)
                cp_inner = getattr(cp, 'model', None)
                if cp_inner is not None and hasattr(torch, 'compile'):
                    try:
                        import torch._dynamo as _dynamo
                        _dynamo.config.suppress_errors = True
                    except Exception:
                        pass
                    self._cp_parent = cp
                    self._cp_orig = cp_inner
                    cp.model = torch.compile(cp_inner, mode='default', dynamic=True)
                    self.compiled_subtalker = True
                    print('Enabled torch.compile(dynamic=True, suppress_errors=True) on Qwen3 code_predictor', flush=True)
            except Exception as exc:
                print(f'Skipping torch.compile on Qwen3 code_predictor: {exc}', flush=True)

    def _disable_compile_fallback(self, exc):
        if self.compiled_subtalker and self._cp_parent is not None and self._cp_orig is not None:
            self._cp_parent.model = self._cp_orig
            self.compiled_subtalker = False
            print(f'  torch.compile hit runtime error ({type(exc).__name__}); falling back to eager CUDA', flush=True)
            return True
        return False

    @staticmethod
    def _batch_max_new_tokens(texts):
        max_words = max((len((t or '').split()) for t in texts), default=20)
        # ~2.5 words/sec -> ~5 codec frames/word at 12.5 Hz; allow 3x headroom + margin, capped at 1536 (~123s)
        return min(1536, max(192, int(max_words * 15 + 128)))

    def descriptor(self, expected_hashes=None, speaker='Ryan'):
        return {
            'runtime': QWEN3_COLAB_RUNTIME,
            'model': self.model_id,
            'speaker': str(speaker),
            'precision': self.precision,
            'gpu': self.gpu_name,
            'torch': self.torch_version,
            'cuda': self.cuda_version,
        }

    def _generate_batch(self, texts, speaker, language, instruct, voice_ref_id='', ref_wav_sha256='', ref_text=''):
        import torch
        n = len(texts)
        max_toks = self._batch_max_new_tokens(texts)
        with self.lock, torch.inference_mode():
            if n == 1:
                wavs, sr = self.model.generate_custom_voice(
                    text=texts[0],
                    language=language,
                    speaker=speaker,
                    instruct=instruct,
                    max_new_tokens=max_toks,
                )
            else:
                wavs, sr = self.model.generate_custom_voice(
                    text=texts,
                    language=[language] * n,
                    speaker=[speaker] * n,
                    instruct=[instruct] * n,
                    max_new_tokens=max_toks,
                )
        self.sr = int(sr)
        return [np.asarray(w, dtype=np.float32).squeeze() for w in wavs], int(sr)

    def _render_one_with_retry(self, text, speaker, language, instruct, voice_ref_id='', ref_wav_sha256='', ref_text=''):
        """Retry a suspicious single segment cleanly, splitting into sentences on retry #2."""
        wavs, sr = self._generate_batch([text], speaker, language, instruct,
                                        voice_ref_id=voice_ref_id, ref_wav_sha256=ref_wav_sha256, ref_text=ref_text)
        ok, _ = _segment_audio_ok(text, wavs[0], sr)
        if ok:
            return wavs[0], sr
        sub_parts = _split_sentences_fallback(text)
        if len(sub_parts) > 1:
            pieces = []
            for idx, part in enumerate(sub_parts):
                w, sr = self._generate_batch([part], speaker, language, instruct,
                                             voice_ref_id=voice_ref_id, ref_wav_sha256=ref_wav_sha256, ref_text=ref_text)
                trimmed, _ = _trim_silence(w[0], top_db=44.0)
                pieces.append(trimmed)
                if idx + 1 < len(sub_parts):
                    pieces.append(np.zeros(int(sr * 0.10), dtype=np.float32))
            return np.concatenate(pieces).astype(np.float32, copy=False), sr
        return wavs[0], sr

    def render_segments(self, texts, speaker, language, instruct, voice_ref_id='', ref_wav_sha256='', ref_text=''):
        """Length-bucketed batched synthesis across a chapter with OOM fallback and sanity retries."""
        import torch
        if not texts:
            return [], RATE, 0
        # Sort by character length to minimize decoder padding waste inside each batch.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = [None] * len(texts)
        sr = self.sr
        cur_bs = self.batch_size
        pos = 0
        last_hb = time.monotonic()
        while pos < len(order):
            batch_idx = order[pos:pos + cur_bs]
            batch_texts = [texts[i] for i in batch_idx]
            try:
                wavs, sr = self._generate_batch(batch_texts, speaker, language, instruct,
                                                voice_ref_id=voice_ref_id, ref_wav_sha256=ref_wav_sha256, ref_text=ref_text)
                for i, w in zip(batch_idx, wavs):
                    out[i] = w
                pos += len(batch_idx)
                now_t = time.monotonic()
                if len(order) > 24 and (pos == len(order) or (now_t - last_hb) >= 30.0):
                    print(f'BOOKDOZER_HEARTBEAT segments={pos}/{len(order)}', flush=True)
                    last_hb = now_t
            except RuntimeError as exc:
                if 'out of memory' in str(exc).lower() and cur_bs > 1:
                    torch.cuda.empty_cache()
                    cur_bs = max(1, cur_bs // 2)
                    print(f'  CUDA OOM in batch; reducing batch_size -> {cur_bs}', flush=True)
                elif self._disable_compile_fallback(exc):
                    torch.cuda.empty_cache()
                else:
                    raise
            except Exception as exc:
                if self._disable_compile_fallback(exc):
                    torch.cuda.empty_cache()
                else:
                    raise

        retries = 0
        for i, (txt, wav) in enumerate(zip(texts, out)):
            ok, reason = _segment_audio_ok(txt, wav, sr)
            if not ok:
                retries += 1
                print(f'  Retrying segment {i} ({reason}): {txt[:60]!r}', flush=True)
                out[i], sr = self._render_one_with_retry(txt, speaker, language, instruct,
                                                         voice_ref_id=voice_ref_id, ref_wav_sha256=ref_wav_sha256, ref_text=ref_text)
        return out, sr, retries


class Qwen3BaseEngine(Qwen3CudaEngine):
    """Batched GPU Qwen3-TTS 1.7B Base voice-clone narrator locked to Drive golden voice anchors."""
    engine_kind = 'qwen3'

    def __init__(self, voices_dir, model_id=QWEN3_BASE_MODEL_ID, models_dir=None, batch_size=4, device='cuda:0'):
        super().__init__(model_id=model_id, models_dir=models_dir, batch_size=batch_size, device=device)
        self.voices_dir = Path(voices_dir)
        self._prompt_cache = {}

    def descriptor(self, expected_hashes=None, speaker='Warm Studio Baritone'):
        eh = expected_hashes or {}
        return {
            'runtime': QWEN3_BASE_COLAB_RUNTIME,
            'model': self.model_id,
            'voice_ref_id': str(eh.get('voice_ref_id') or ''),
            'ref_wav_sha256': str(eh.get('ref_wav_sha256') or ''),
            'speaker': str(speaker),
            'precision': self.precision,
            'gpu': self.gpu_name,
            'torch': self.torch_version,
            'cuda': self.cuda_version,
        }

    def _voice_prompt(self, voice_ref_id, expected_sha='', ref_text_override=''):
        if not voice_ref_id:
            raise ValueError('Qwen3BaseEngine requires voice_ref_id pointing to voices/<id>/ref.wav.')
        cache_key = (voice_ref_id, expected_sha)
        if cache_key in self._prompt_cache:
            return self._prompt_cache[cache_key]
        vdir = self.voices_dir / voice_ref_id
        ref_wav = vdir / 'ref.wav'
        if not ref_wav.is_file():
            raise FileNotFoundError(f'Missing Qwen3 voice anchor: {ref_wav}')
        actual_sha = sha256_file(ref_wav)
        if expected_sha and actual_sha != expected_sha:
            raise ValueError(f'Voice anchor SHA-256 mismatch for {voice_ref_id}: {actual_sha} != {expected_sha}')
        ref_txt = ref_text_override or ((vdir / 'ref.txt').read_text(encoding='utf-8').strip() if (vdir / 'ref.txt').is_file() else '')
        if not ref_txt:
            raise ValueError(f'Missing ref.txt transcript for Qwen3 voice anchor: {vdir}')
        print(f'Compiling voice clone prompt for {voice_ref_id} ({actual_sha[:12]}...)...', flush=True)
        prompt_items = self.model.create_voice_clone_prompt(
            ref_audio=str(ref_wav),
            ref_text=ref_txt,
            x_vector_only_mode=False,
        )
        self._prompt_cache[cache_key] = prompt_items
        return prompt_items

    def _generate_batch(self, texts, speaker, language, instruct, voice_ref_id='', ref_wav_sha256='', ref_text=''):
        import torch
        n = len(texts)
        max_toks = self._batch_max_new_tokens(texts)
        prompt_items = self._voice_prompt(voice_ref_id, expected_sha=ref_wav_sha256, ref_text_override=ref_text)
        with self.lock, torch.inference_mode():
            if n == 1:
                wavs, sr = self.model.generate_voice_clone(
                    text=texts[0],
                    language=language,
                    voice_clone_prompt=prompt_items,
                    max_new_tokens=max_toks,
                )
            else:
                wavs, sr = self.model.generate_voice_clone(
                    text=texts,
                    language=[language] * n,
                    voice_clone_prompt=prompt_items,
                    max_new_tokens=max_toks,
                )
        self.sr = int(sr)
        return [np.asarray(w, dtype=np.float32).squeeze() for w in wavs], int(sr)


class Qwen3FakeDryRunEngine:
    """Fast deterministic Qwen3 simulator for offline end-to-end tests (including retry-guard tests)."""
    engine_kind = 'qwen3'
    vocab_sha256 = ''

    def __init__(self, fail_once_indices=None):
        self.fail_once_indices = set(fail_once_indices or ())
        self.calls = 0

    def descriptor(self, expected_hashes=None, speaker='Ryan'):
        return {
            'runtime': 'qwen3-fake-dryrun',
            'model': QWEN3_MODEL_ID,
            'speaker': str(speaker),
            'precision': 'fake',
            'gpu': 'fake',
        }

    def _synth_text(self, text):
        words = max(1, len(re.findall(r"[A-Za-z0-9]+", str(text or ''))))
        secs = max(0.35, min(8.0, words * 0.34))
        t = np.linspace(0, secs, int(RATE * secs), endpoint=False, dtype=np.float32)
        return (0.14 * np.sin(2 * np.pi * 210 * t)).astype(np.float32)

    def render_segments(self, texts, speaker, language, instruct, voice_ref_id='', ref_wav_sha256='', ref_text=''):
        self.calls += 1
        self.last_voice_ref_id = voice_ref_id
        self.last_ref_wav_sha256 = ref_wav_sha256
        out = []
        retries = 0
        for i, txt in enumerate(texts):
            if i in self.fail_once_indices:
                self.fail_once_indices.remove(i)
                bad = np.zeros(int(RATE * 0.05), dtype=np.float32)
                ok, _ = _segment_audio_ok(txt, bad, RATE)
                if not ok:
                    retries += 1
                    out.append(self._synth_text(txt))
                    continue
            out.append(self._synth_text(txt))
        return out, RATE, retries


def _ffmpeg(args, input_bytes=None):
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *args]
    res = subprocess.run(
        cmd,
        input=input_bytes,
        capture_output=True,
        timeout=1200,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if res.returncode != 0:
        err_txt = (res.stderr or b'').decode('utf-8', errors='replace')
        raise RuntimeError('ffmpeg failed: ' + err_txt[-500:])


def _encode_pcm_to_mp3(full_audio, sample_rate, bitrate, out_mp3):
    """Pipe PCM-16 directly into ffmpeg stdin — avoids temp WAV disk I/O per chapter."""
    pcm16 = np.clip(np.asarray(full_audio, dtype=np.float32), -1.0, 1.0)
    raw = (pcm16 * 32767.0).astype('<i2', copy=False).tobytes()
    _ffmpeg(
        ['-f', 's16le', '-ar', str(sample_rate), '-ac', '1', '-i', 'pipe:0',
         '-c:a', 'libmp3lame', '-b:a', bitrate, '-ar', str(sample_rate), '-ac', '1', str(out_mp3)],
        input_bytes=raw,
    )


def _tag_mp3(path, packet, chapter_title, ch_num, total_chapters, cover_bytes):
    from mutagen.id3 import ID3, TIT2, TIT1, TPE1, TPE2, TCOM, TALB, TRCK, TCON, COMM, APIC, TXXX
    tags = ID3()
    album_title = str(packet['album_title'] or '').strip()
    if not re.search(r'\[tts\]\s*$', album_title, re.IGNORECASE):
        album_title = f'{album_title} [TTS]'
    narrator = f"Bookdozer · {packet['voice_name']} (TTS)"
    tags.add(TIT2(encoding=3, text=chapter_title))
    tags.add(TPE1(encoding=3, text=packet['author']))
    tags.add(TPE2(encoding=3, text=packet['author']))
    tags.add(TALB(encoding=3, text=album_title))
    tags.add(TRCK(encoding=3, text=f'{ch_num}/{total_chapters}'))
    tags.add(TCON(encoding=3, text=['Audiobook', 'TTS']))
    tags.add(TIT1(encoding=3, text='TTS Generated'))
    tags.add(TCOM(encoding=3, text=narrator))
    engine_label = 'Qwen3-TTS 1.7B' if packet.get('tts_engine') == 'qwen3' else 'Kokoro'
    tags.add(COMM(encoding=3, lang='eng', desc='Narration',
                  text=f"AI narration by {packet['voice_name']} ({engine_label}); generated by Bookdozer."))
    tags.add(TXXX(encoding=3, desc='TTS_GENERATED', text='true'))
    tags.add(TXXX(encoding=3, desc='NARRATOR', text=narrator))
    tags.add(TXXX(encoding=3, desc='BOOKDOZER_ENGINE', text=packet.get('tts_engine', 'kokoro')))
    tags.add(TXXX(encoding=3, desc='BOOKDOZER_VOICE', text=packet['voice']))
    tags.add(TXXX(encoding=3, desc='BOOKDOZER_EDITION', text=packet['edition_key']))
    if packet.get('instruct'):
        tags.add(TXXX(encoding=3, desc='BOOKDOZER_INSTRUCT', text=packet['instruct']))
    if cover_bytes:
        tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=cover_bytes))
    tags.save(str(path), v2_version=3)


def _words(text):
    return re.findall(r"[\w]+(?:'[\w]+)?", str(text).lower().replace('\u2019', "'"))


def _compare_transcript(reference, transcript):
    expected, actual = _words(reference), _words(transcript)
    matcher = difflib.SequenceMatcher(None, expected, actual, autojunk=False)
    score = matcher.ratio()
    blocks = [b for b in matcher.get_matching_blocks() if b.size >= 2]
    tail = len(expected) - (blocks[-1].a + blocks[-1].size) if blocks else len(expected)
    reasons = []
    if score < 0.80:
        reasons.append('low_transcript_agreement')
    if tail >= 5 and tail >= 0.15 * len(expected):
        reasons.append('possible_missing_ending')
    return {'reference_words': len(expected), 'asr_words': len(actual),
            'sequence_similarity': round(score, 4), 'unmatched_reference_tail_words': tail,
            'needs_listening': bool(reasons), 'listening_reasons': reasons}


def _audio_screen_wav(path):
    with wave.open(str(path), 'rb') as wf:
        vals = array.array('h', wf.readframes(wf.getnframes()))
    if sys.byteorder != 'little':
        vals.byteswap()
    if not vals:
        return {'checked': True, 'flags': ['empty_audio']}
    peak = max(abs(x) for x in vals)
    rms = (sum(x * x for x in vals) / len(vals)) ** 0.5
    flags = []
    if peak < 4 or rms < 3:
        flags.append('silent_audio')
    if sum(abs(x) >= 32760 for x in vals) / len(vals) > 0.02:
        flags.append('possible_clipping')
    return {'checked': True, 'flags': flags, 'peak': round(peak / 32768, 4), 'rms': round(rms / 32768, 4)}


def run_whisper_qa(bundle_dir, manifest, packet, whisper_model='small.en', max_samples=12, device='cuda'):
    """Fast GPU/CPU sampled ASR + silence/clipping QA right inside the worker."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return {'state': 'skipped', 'reason': 'faster_whisper_not_installed', 'checked_passages': 0, 'flagged_passages': 0}

    candidates = []
    for ci, (ch_pkt, ch_idx) in enumerate(zip(packet['chapters'], manifest['render_index']['chapters'])):
        track_file = bundle_dir / ch_idx['file']
        idx_chunks = ch_idx.get('chunks') or []
        n_avail = min(len(ch_pkt.get('chunks') or []), len(idx_chunks))
        eligible = [(ti, ch_pkt['chunks'][ti], idx_chunks[ti]) for ti in range(n_avail) if len(_words(ch_pkt['chunks'][ti]['spoken_text'])) >= 12]
        if not eligible and n_avail > 0:
            eligible = [(0, ch_pkt['chunks'][0], idx_chunks[0])]
        if eligible:
            ti, chunk_pkt, timing = eligible[len(eligible) // 2]
            candidates.append({'chapter': ci, 'chunk': ti, 'title': ch_pkt['title'],
                               'file': track_file, 'start': timing['start_seconds'],
                               'duration': timing['duration'], 'text': chunk_pkt['spoken_text']})
    if not candidates:
        return {'state': 'complete', 'checked_passages': 0, 'flagged_passages': 0, 'samples': []}
    if len(candidates) > max_samples:
        candidates = [candidates[round(i * (len(candidates) - 1) / (max_samples - 1))] for i in range(max_samples)]

    active_device = device
    compute_type = 'float16' if active_device == 'cuda' else 'int8'
    try:
        model = WhisperModel(whisper_model, device=active_device, compute_type=compute_type)
    except Exception:
        active_device = 'cpu'
        model = WhisperModel(whisper_model, device='cpu', compute_type='int8')
    qa_tmp = bundle_dir / '_qa_tmp'
    qa_tmp.mkdir(exist_ok=True)
    results = []
    try:
        # Extract all sampled QA clips in parallel before transcribing.
        def _extract_sample(item):
            idx, s = item
            wav = qa_tmp / f'sample-{idx:03}.wav'
            _ffmpeg(['-ss', str(s['start']), '-i', str(s['file']), '-t', str(s['duration']), '-ar', '16000', '-ac', '1', str(wav)])
            return idx, wav

        wav_paths = {}
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(candidates)))) as ex_pool:
            for idx, wav in ex_pool.map(_extract_sample, enumerate(candidates)):
                wav_paths[idx] = wav

        for idx, s in enumerate(candidates):
            wav = wav_paths[idx]
            audio_16k, _ = sf.read(wav, dtype='float32')
            if audio_16k.ndim > 1:
                audio_16k = audio_16k.mean(axis=1)
            beam = 3 if active_device == 'cuda' else 1
            try:
                segs, _ = model.transcribe(audio_16k, language='en', beam_size=beam, vad_filter=False, condition_on_previous_text=False)
                transcript = ' '.join(seg.text.strip() for seg in segs)
            except RuntimeError:
                if active_device != 'cpu':
                    # Colab CUDA 13 runtimes lack libcublas.so.12 required by ctranslate2 GPU; fall back cleanly to CPU int8.
                    active_device = 'cpu'
                    model = WhisperModel(whisper_model, device='cpu', compute_type='int8')
                    segs, _ = model.transcribe(audio_16k, language='en', beam_size=1, vad_filter=False, condition_on_previous_text=False)
                    transcript = ' '.join(seg.text.strip() for seg in segs)
                else:
                    raise
            cmp_res = _compare_transcript(s['text'], transcript)
            screen = _audio_screen_wav(wav)
            reasons = cmp_res['listening_reasons'] + screen['flags']
            results.append({
                'chapter': s['chapter'], 'chunk': s['chunk'], 'title': s['title'],
                'start_seconds': s['start'], 'duration': s['duration'],
                'expected_spoken_form': s['text'], 'transcript': transcript,
                **cmp_res, 'audio_screen': screen,
                'listening_reasons': list(dict.fromkeys(reasons)),
                'needs_listening': bool(reasons),
            })
    finally:
        shutil.rmtree(qa_tmp, ignore_errors=True)

    return {
        'state': 'complete',
        'whisper_model': whisper_model,
        'whisper_device': active_device,
        'checked_passages': len(results),
        'flagged_passages': sum(r['needs_listening'] for r in results),
        'mean_sequence_similarity': round(sum(r['sequence_similarity'] for r in results) / max(1, len(results)), 4),
        'samples': results,
    }


def _finalize_chapter_audio(full_audio, sample_rate, bitrate, packet, ch_pkt, cnum, mp3_name, mp3_path,
                            meta_path, out_dir, cover_bytes, t0, offset, inserted_samples, retried_segments, chunks_index):
    """Encode PCM directly via ffmpeg stdin pipe (no temp WAV), ID3-tag, hash, and flush atomic checkpoint."""
    tmp_mp3 = out_dir / f'chapter-{cnum:04}.tmp.mp3'
    try:
        _encode_pcm_to_mp3(full_audio, sample_rate, bitrate, tmp_mp3)
        _tag_mp3(tmp_mp3, packet, ch_pkt['title'], cnum, packet['total_chapters'], cover_bytes)
        tmp_mp3.replace(mp3_path)
    finally:
        tmp_mp3.unlink(missing_ok=True)

    synth_seconds = time.perf_counter() - t0
    meta = {
        'schema': 1,
        'edition_key': packet['edition_key'],
        'number': cnum,
        'title': ch_pkt['title'],
        'file': mp3_name,
        'bytes': mp3_path.stat().st_size,
        'sha256': sha256_file(mp3_path),
        'audio_seconds': offset,
        'synthesis_seconds': round(synth_seconds, 3),
        'inserted_pause_samples': inserted_samples,
        'retried_segments': retried_segments,
        'chunks': chunks_index,
    }
    tmp_meta = meta_path.with_suffix('.tmp.json')
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
    tmp_meta.replace(meta_path)
    print(f"  [ch {cnum}/{packet['total_chapters']}] {ch_pkt['title']}: {offset:.1f}s audio in {synth_seconds:.1f}s ({offset/max(0.01, synth_seconds):.2f}x RT, retries={retried_segments})", flush=True)
    return meta


def _synthesize_chapter(ch_pkt, ch_plan, packet, engine, slot, out_dir, cover_bytes, engine_desc, encode_pool=None):
    """Render one chapter, apply optional rule pauses, encode MP3, tag, and flush checkpoint."""
    cnum = ch_pkt['number']
    mp3_name = f"{cnum:03} - {safe_name(ch_pkt['title'], 100)}.mp3"
    mp3_path = out_dir / mp3_name
    meta_path = out_dir / f'chapter-{cnum:04}.meta.json'

    # Resume check: if atomic chapter checkpoint + MP3 hash match, skip synthesis completely!
    if meta_path.is_file() and mp3_path.is_file():
        try:
            prior = json.loads(meta_path.read_text(encoding='utf-8'))
            if (prior.get('file') == mp3_name and prior.get('bytes') == mp3_path.stat().st_size
                    and prior.get('sha256') == sha256_file(mp3_path)
                    and prior.get('edition_key') == packet['edition_key']):
                return prior, True
        except (OSError, ValueError, KeyError):
            pass

    t0 = time.perf_counter()
    pcm_list, timings_list = [], []
    is_qwen3 = getattr(engine, 'engine_kind', 'kokoro') == 'qwen3' or packet.get('tts_engine') == 'qwen3'
    sample_rate = RATE
    retried_segments = 0

    if is_qwen3:
        speaker = packet.get('speaker') or packet.get('voice_name') or 'Ryan'
        language = packet.get('language') or 'English'
        instruct = packet.get('instruct') or ''
        flat_texts = []
        chunk_spans = []
        for chunk in ch_pkt['chunks']:
            segs = chunk.get('segments') or [[chunk['spoken_text'], 0.0]]
            start_i = len(flat_texts)
            for seg_text, _ in segs:
                flat_texts.append(seg_text)
            chunk_spans.append((chunk, segs, start_i, len(flat_texts)))

        rendered_wavs, sample_rate, retried_segments = engine.render_segments(
            flat_texts, speaker, language, instruct,
            voice_ref_id=packet.get('voice_ref_id', ''),
            ref_wav_sha256=packet.get('ref_wav_sha256', ''),
            ref_text=packet.get('ref_text', ''),
        )
        for chunk, segs, start_i, end_i in chunk_spans:
            parts = []
            for wav, (_, intra_pause) in zip(rendered_wavs[start_i:end_i], segs):
                trimmed, _ = _trim_silence(np.asarray(wav, dtype=np.float32).squeeze(), top_db=44.0)
                parts.append(trimmed)
                if intra_pause and float(intra_pause) > 0:
                    parts.append(np.zeros(int(sample_rate * float(intra_pause)), dtype=np.float32))
            trailing = float(chunk.get('trailing_pause', 0.0))
            if trailing > 0:
                parts.append(np.zeros(int(sample_rate * trailing), dtype=np.float32))
            pcm_list.append(np.concatenate(parts).astype(np.float32, copy=False) if parts else np.zeros(int(sample_rate * 0.2), dtype=np.float32))
            timings_list.append([])
    else:
        voice = packet['voice']
        speed = packet['effective_speed']
        for chunk in ch_pkt['chunks']:
            audio, spoken = engine.render_batches(slot, voice, speed, chunk['batches'])
            trailing = float(chunk.get('trailing_pause', 0.0))
            if trailing > 0:
                audio = np.concatenate([audio, np.zeros(int(RATE * trailing), dtype=np.float32)])
            pcm_list.append(audio)
            timings_list.append(spoken)

    inserted_samples = 0
    if not is_qwen3 and (packet.get('options') or {}).get('_pause_policy', {}).get('name') == 'rule-enhanced-v1':
        pcm_list, inserted_samples = _apply_rule_pauses_if_available(ch_plan, pcm_list, timings_list, sample_rate)

    chunks_index = []
    offset = 0.0
    for chunk, pcm in zip(ch_pkt['chunks'], pcm_list):
        dur = len(pcm) / float(sample_rate)
        chunks_index.append({
            'span_id': chunk['span_id'],
            'piece': chunk['piece'],
            'start_seconds': offset,
            'duration': dur,
            'engine': engine_desc,
        })
        offset += dur

    full_audio = np.concatenate(pcm_list)
    bitrate = '128k' if is_qwen3 else '96k'
    args = (full_audio, sample_rate, bitrate, packet, ch_pkt, cnum, mp3_name, mp3_path,
            meta_path, out_dir, cover_bytes, t0, offset, inserted_samples, retried_segments, chunks_index)
    if encode_pool is not None:
        return encode_pool.submit(_finalize_chapter_audio, *args), False
    return _finalize_chapter_audio(*args), False


def _build_abs_metadata_inline(manifest, book_meta):
    """Standalone ABS metadata.json builder (works on Colab even without importing abs_metadata)."""
    try:
        from bookdozer import abs_metadata
        return abs_metadata.build_abs_metadata(manifest, book=book_meta)
    except ImportError:
        pass
    chapters = []
    cursor = 0.0
    for idx, ch in enumerate(manifest['render_index']['chapters']):
        dur = sum(float(c['duration']) for c in ch['chunks'])
        chapters.append({'id': idx, 'start': round(cursor, 3), 'end': round(cursor + dur, 3), 'title': ch['title']})
        cursor += dur
    series = []
    if book_meta.get('series'):
        sidx = book_meta.get('series_index')
        series.append(f"{book_meta['series']} #{int(sidx)}" if sidx is not None and float(sidx).is_integer() else book_meta['series'])
    ids = book_meta.get('identifiers') or {}
    is_qwen3 = 'qwen3' in str(manifest.get('engine') or '').lower() or str(manifest['options'].get('voice', '')).startswith('qwen3:')
    vlabel = manifest['options'].get('speaker') or str(manifest['options'].get('voice', 'Ryan' if is_qwen3 else 'am_michael')).split(':', 1)[-1]
    narrator_str = f'Bookdozer · {vlabel} (Qwen3-TTS 1.7B)' if is_qwen3 else f'Bookdozer · {vlabel} (Kokoro AI)'
    raw_r = book_meta.get('display_rating')
    abs_rating = None
    if raw_r is not None:
        try:
            rv = float(raw_r)
            if rv > 0:
                abs_rating = max(0.5, min(5.0, int(min(5.0, rv) * 2.0 + 0.5) / 2.0))
        except (TypeError, ValueError):
            abs_rating = None
    base_tags = list(book_meta.get('tags') or [])
    seen_t = {str(t).strip().lower() for t in base_tags}
    for req in ('Bookdozer', 'TTS'):
        if req.lower() not in seen_t:
            base_tags.insert(0, req)
            seen_t.add(req.lower())
    title_out = str(manifest['title'] or 'Untitled').strip()
    if not re.search(r'\[tts\]\s*$', title_out, re.IGNORECASE):
        title_out = f'{title_out} [TTS]'
    return {
        'tags': base_tags[:20],
        'chapters': chapters,
        'title': title_out,
        'subtitle': None,
        'authors': [a.strip() for a in re.split(r'\s*(?:&|;)\s*', manifest['author']) if a.strip()] or ['Unknown'],
        'narrators': [narrator_str],
        'series': series,
        'genres': ['TTS'] + [g for g in base_tags if str(g).strip().lower() not in {'tts', 'bookdozer'}][:7],
        'publishedYear': str(book_meta['pubdate'])[:4] if book_meta.get('pubdate') and str(book_meta['pubdate'])[:4].isdigit() else None,
        'publisher': book_meta.get('publisher'),
        'description': manifest.get('summary', ''),
        'isbn': ids.get('isbn'),
        'asin': ids.get('amazon') or ids.get('asin') or ids.get('mobi-asin'),
        'language': 'en',
        'explicit': False,
        'abridged': False,
        'rating': abs_rating,
    }


MAX_QWEN3_CHAPTER_CHUNKS = 220


def _split_oversized_chapters(chapters, plan_chapters, max_chunks=MAX_QWEN3_CHAPTER_CHUNKS):
    """Split mega-chapters (e.g. unsplit 1-chapter EPUBs) into bounded checkpointed parts.

    Prevents multi-hour uncheckpointed runs and multi-GB float32 PCM OOMs on Colab VMs.
    Chapters at or below max_chunks pass through unchanged (renumbered only if an earlier
    chapter was split).
    """
    if not chapters or max_chunks <= 0 or all(len(c.get('chunks') or []) <= max_chunks for c in chapters):
        return chapters, plan_chapters
    new_chs = []
    new_plans = []
    next_num = 1
    for idx, ch in enumerate(chapters):
        ch_plan = plan_chapters[idx] if idx < len(plan_chapters) else {}
        chunks = ch.get('chunks') or []
        if len(chunks) <= max_chunks:
            cp = dict(ch)
            cp['number'] = next_num
            new_chs.append(cp)
            new_plans.append(ch_plan)
            next_num += 1
            continue
        n_parts = (len(chunks) + max_chunks - 1) // max_chunks
        part_size = (len(chunks) + n_parts - 1) // n_parts
        base_title = str(ch.get('title') or f'Chapter {ch.get("number", idx + 1)}').strip()
        for pi in range(n_parts):
            sl = chunks[pi * part_size:(pi + 1) * part_size]
            if not sl:
                continue
            cp = dict(ch)
            cp['number'] = next_num
            cp['title'] = f'{base_title} (Part {pi + 1}/{n_parts})'
            cp['chunks'] = sl
            new_chs.append(cp)
            new_plans.append(ch_plan)
            next_num += 1
    return new_chs, new_plans


def process_packet(packet_path, work_root, done_root, engine, workers=4,
                   whisper_model=None, whisper_device='cuda', stop_after_chapters=None):
    """Process one packet.json.gz with atomic chapter checkpoints and optional GPU QA."""
    packet_path = Path(packet_path)
    sha_file = packet_path.with_suffix('').with_suffix('.sha256')
    if sha_file.is_file():
        expected_sha = sha_file.read_text(encoding='utf-8').strip()
        if sha256_file(packet_path) != expected_sha:
            raise ValueError(f'Packet checksum mismatch for {packet_path}')

    with gzip.open(packet_path, 'rb') as gz:
        packet = json.loads(gz.read().decode('utf-8'))

    is_qwen3 = packet.get('tts_engine') == 'qwen3' or getattr(engine, 'engine_kind', 'kokoro') == 'qwen3'
    if not is_qwen3 and engine.vocab_sha256 != packet['vocab_sha256']:
        raise ValueError('Frontend phoneme vocabulary SHA-256 mismatch between prep and worker!')

    job_id = packet['job_id']
    bundle_dir = Path(work_root) / job_id
    bundle_dir.mkdir(parents=True, exist_ok=True)
    cover_bytes = base64.b64decode(packet['cover_jpg_b64']) if packet.get('cover_jpg_b64') else None
    if cover_bytes:
        (bundle_dir / 'cover.jpg').write_bytes(cover_bytes)

    if is_qwen3:
        engine_desc = engine.descriptor(packet.get('pinned_artifacts'), speaker=packet.get('speaker', 'Ryan'))
    else:
        engine_desc = engine.descriptor(packet['pinned_artifacts'])

    chapters = packet['chapters']
    plan_chapters = packet['reading_plan']['chapters']
    if is_qwen3:
        orig_ch_count = len(chapters)
        chapters, plan_chapters = _split_oversized_chapters(chapters, plan_chapters)
        if len(chapters) != orig_ch_count:
            packet['chapters'] = chapters
            print(
                f'Auto-split oversized chapters: {orig_ch_count} -> {len(chapters)} parts '
                f'(max {MAX_QWEN3_CHAPTER_CHUNKS} chunks/part)',
                flush=True,
            )
    limit = stop_after_chapters if stop_after_chapters is not None else len(chapters)

    chapter_metas = {}
    resumed_count = 0
    started = time.perf_counter()
    print(f"Starting {packet['title']} ({job_id}, engine={packet.get('tts_engine', 'kokoro')}, speaker={packet.get('voice_name')}, chapters={len(chapters)})", flush=True)

    def _emit_progress(meta):
        done_n = len(chapter_metas)
        tot_audio = sum(m.get('audio_seconds', 0.0) for m in chapter_metas.values())
        tot_synth = sum(m.get('synthesis_seconds', 0.0) for m in chapter_metas.values())
        rtf = round(tot_audio / tot_synth, 2) if tot_synth > 0 else 0.0
        print(
            'BOOKDOZER_PROGRESS ' + json.dumps({
                'job_id': job_id,
                'chapters_done': done_n,
                'chapters_total': len(chapters),
                'chapter_title': meta.get('title', ''),
                'audio_seconds': round(tot_audio, 1),
                'synthesis_seconds': round(tot_synth, 1),
                'realtime_factor': rtf,
            }),
            flush=True,
        )

    # For Qwen3, GPU parallelism comes from batched segment inference inside each chapter
    # (one 1.7B model instance avoids duplicating 4 GB VRAM per worker), while CPU MP3 encoding,
    # ID3 tagging, and SHA-256 hashing overlap asynchronously in a 2-thread background pool so
    # the GPU immediately starts the next chapter with zero idle gap!
    effective_workers = 1 if is_qwen3 else workers
    if effective_workers <= 1 or len(chapters) <= 1:
        n_run = min(limit, len(chapters))
        if is_qwen3 and n_run > 1:
            pending_enc = []
            with ThreadPoolExecutor(max_workers=2) as enc_pool:
                for idx in range(n_run):
                    res_or_fut, resumed = _synthesize_chapter(
                        chapters[idx], plan_chapters[idx], packet, engine, 0,
                        bundle_dir, cover_bytes, engine_desc, encode_pool=enc_pool,
                    )
                    if resumed:
                        chapter_metas[res_or_fut['number']] = res_or_fut
                        resumed_count += 1
                        _emit_progress(res_or_fut)
                    else:
                        pending_enc.append(res_or_fut)
                    # Drain completed encoders & cap in-flight memory to at most 2 chapters
                    while pending_enc and (pending_enc[0].done() or len(pending_enc) >= 2):
                        meta = pending_enc.pop(0).result()
                        chapter_metas[meta['number']] = meta
                        _emit_progress(meta)
                for fut in pending_enc:
                    meta = fut.result()
                    chapter_metas[meta['number']] = meta
                    _emit_progress(meta)
        else:
            for idx in range(n_run):
                meta, resumed = _synthesize_chapter(chapters[idx], plan_chapters[idx], packet, engine, 0, bundle_dir, cover_bytes, engine_desc)
                chapter_metas[meta['number']] = meta
                resumed_count += int(resumed)
                _emit_progress(meta)
    else:
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futs = {
                pool.submit(_synthesize_chapter, chapters[idx], plan_chapters[idx], packet, engine, idx, bundle_dir, cover_bytes, engine_desc): idx
                for idx in range(min(limit, len(chapters)))
            }
            for fut in as_completed(futs):
                meta, resumed = fut.result()
                chapter_metas[meta['number']] = meta
                resumed_count += int(resumed)
                _emit_progress(meta)

    if len(chapter_metas) < len(chapters):
        return {
            'status': 'partial_checkpoint',
            'job_id': job_id,
            'chapters_done': len(chapter_metas),
            'chapters_total': len(chapters),
            'resumed_chapters': resumed_count,
            'bundle_dir': str(bundle_dir),
        }

    ordered = [chapter_metas[i] for i in range(1, len(chapters) + 1)]
    tracks = [{'file': m['file'], 'title': m['title'], 'number': m['number'], 'sha256': m['sha256'], 'bytes': m['bytes']} for m in ordered]
    render_index = {
        'schema': 1,
        'plan_sha256': packet['reading_plan']['sha256'],
        'chapters': [{'number': m['number'], 'title': m['title'], 'file': m['file'], 'chunks': m['chunks']} for m in ordered],
    }
    total_audio = sum(m['audio_seconds'] for m in ordered)
    total_synth = sum(m['synthesis_seconds'] for m in ordered)
    total_retries = sum(int(m.get('retried_segments') or 0) for m in ordered)
    book_meta = packet.get('book_meta') or {}
    engine_credit = 'Qwen3-TTS 1.7B' if is_qwen3 else 'Kokoro'
    summary = ((book_meta.get('description') or '') + f"\n\nAI narration generated by Bookdozer ({packet['voice_name']} · {engine_credit}).").strip()

    manifest = {
        'schema': 1,
        'job_id': job_id,
        'calibre_id': packet['calibre_id'],
        'title': packet['title'],
        'author': packet['author'],
        'album_title': packet['album_title'],
        'summary': summary,
        'options': packet['options'],
        'edition_key': packet['edition_key'],
        'engine': engine_desc['runtime'],
        'model_sha256': engine_desc['model'],
        'renderer': engine_desc,
        'source_sha256': packet['source_sha256'],
        'extraction_version': packet['extraction_version'],
        'characters': packet['characters'],
        'tracks': tracks,
        'audio_seconds': total_audio,
        'synthesis_seconds': total_synth,
        'retried_segments': total_retries,
        'relative_folder': packet['relative_folder'],
        'created': time.time(),
        'reading_plan': {
            'schema': packet['reading_plan']['schema'],
            'sha256': packet['reading_plan']['sha256'],
            'profile': packet['reading_plan']['profile'],
        },
        'render_index': render_index,
    }
    if packet['options'].get('_pause_policy'):
        manifest['contextual_pauses'] = packet['options']['_pause_policy']

    # Emit periodic heartbeats during M4B packaging & Whisper QA so colab_runner's
    # idle watchdog never mistakes long CPU packaging on 30+ hour books for a dead kernel.
    pkg_done = threading.Event()
    def _pkg_heartbeat():
        while not pkg_done.wait(60.0):
            print(f'BOOKDOZER_HEARTBEAT stage=packaging job_id={job_id}', flush=True)
    threading.Thread(target=_pkg_heartbeat, daemon=True).start()
    try:
        # Optional M4B packaging
        m4b_name = None
        if packet['options'].get('build_m4b'):
            try:
                from bookdozer import abs_metadata
                m4b_name = f"{safe_name(packet['album_title'], 120)}.m4b"
                abs_metadata.build_m4b(bundle_dir, manifest, bundle_dir / 'cover.jpg' if cover_bytes else None,
                                       bundle_dir / m4b_name, book=book_meta)
                manifest['m4b_file'] = m4b_name
                manifest['m4b_sha256'] = sha256_file(bundle_dir / m4b_name)
            except Exception as exc:
                manifest['m4b_error'] = str(exc)[:300]

        (bundle_dir / 'bookdozer.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        (bundle_dir / 'reading-plan.json').write_text(json.dumps(packet['reading_plan'], ensure_ascii=False), encoding='utf-8')
        abs_meta = _build_abs_metadata_inline(manifest, book_meta)
        (bundle_dir / 'metadata.json').write_text(json.dumps(abs_meta, ensure_ascii=False, indent=2), encoding='utf-8')

        qa_report = {'state': 'skipped', 'checked_passages': 0, 'flagged_passages': 0}
        if whisper_model:
            try:
                qa_report = run_whisper_qa(bundle_dir, manifest, packet, whisper_model=whisper_model, device=whisper_device)
            except Exception as exc:
                qa_report = {'state': 'error', 'error': f'{type(exc).__name__}: {exc}'[:300], 'checked_passages': 0, 'flagged_passages': 0}
        (bundle_dir / 'qa-report.json').write_text(json.dumps(qa_report, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        pkg_done.set()

    wall_seconds = round(time.perf_counter() - started, 2)
    bundle_complete = {
        'schema': 1,
        'job_id': job_id,
        'edition_key': packet['edition_key'],
        'calibre_id': packet['calibre_id'],
        'title': packet['title'],
        'author': packet['author'],
        'tts_engine': packet.get('tts_engine', 'kokoro'),
        'voice': packet['voice'],
        'genre_bucket': packet.get('genre_bucket', 'general_fiction'),
        'audio_seconds': round(total_audio, 3),
        'synthesis_seconds': round(total_synth, 3),
        'wall_seconds': wall_seconds,
        'realtime_factor': round(total_audio / max(0.01, wall_seconds), 2),
        'resumed_chapters': resumed_count,
        'retried_segments': total_retries,
        'engine': engine_desc,
        'qa': {k: qa_report.get(k) for k in ('state', 'checked_passages', 'flagged_passages', 'mean_sequence_similarity')},
        'files': {
            **{tr['file']: tr['sha256'] for tr in tracks},
            'bookdozer.json': sha256_file(bundle_dir / 'bookdozer.json'),
            'reading-plan.json': sha256_file(bundle_dir / 'reading-plan.json'),
            'metadata.json': sha256_file(bundle_dir / 'metadata.json'),
            'qa-report.json': sha256_file(bundle_dir / 'qa-report.json'),
            **({'cover.jpg': sha256_file(bundle_dir / 'cover.jpg')} if cover_bytes else {}),
            **({m4b_name: manifest['m4b_sha256']} if m4b_name and manifest.get('m4b_sha256') else {}),
        },
        'completed_at': time.time(),
    }
    tmp_done = bundle_dir / 'bundle-complete.tmp.json'
    tmp_done.write_text(json.dumps(bundle_complete, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp_done.replace(bundle_dir / 'bundle-complete.json')

    final_done = Path(done_root) / job_id
    if final_done.resolve() != bundle_dir.resolve():
        final_done.parent.mkdir(parents=True, exist_ok=True)
        if final_done.exists():
            shutil.rmtree(final_done)
        shutil.move(str(bundle_dir), str(final_done))
    return bundle_complete


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue-dir', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--done-dir', type=Path, required=True)
    parser.add_argument('--backend', choices=['auto', 'qwen3-base', 'qwen3-cuda', 'qwen3-fake', 'cuda', 'cpu-torch', 'local-onnx', 'fake'], default='auto')
    parser.add_argument('--models-dir', type=Path, help='Cache directory for Qwen3 HF weights (hf_cache/) and/or Kokoro weights')
    parser.add_argument('--voices-dir', type=Path, help='Directory containing Qwen3 Base golden voice anchors (<voice_id>/ref.wav + ref.txt)')
    parser.add_argument('--workers', type=int, default=4, help='Kokoro parallel chapter workers (ignored for Qwen3 which uses --batch-size)')
    parser.add_argument('--batch-size', type=int, default=4, help='Qwen3 GPU batch size (4 for T4/L4, 8 for A100 40GB, 12 for A100 80GB/H100)')
    parser.add_argument('--whisper-model', default='', help='e.g. small.en (empty to skip ASR QA)')
    parser.add_argument('--max-books', type=int, default=0, help='Stop after N books (0 = drain queue)')
    parser.add_argument('--max-hours', type=float, default=48.0, help='Graceful stop deadline in hours (default: 48.0)')
    args = parser.parse_args()

    packets = sorted(args.queue_dir.glob('*/packet.json.gz'))
    pending = [p for p in packets if not (args.done_dir / p.parent.name / 'bundle-complete.json').is_file()]
    if not pending:
        print(f'No pending packets in queue ({len(packets)} total already completed).', flush=True)
        sys.exit(0)

    voices_dir = args.voices_dir or (args.models_dir.parent / 'voices' if args.models_dir else args.queue_dir.parent / 'voices')
    engine_cache = {}

    def get_engine(pkt_data):
        pkt_kind = pkt_data.get('tts_engine', 'kokoro')
        qmode = pkt_data.get('qwen3_mode') or pkt_data.get('pinned_artifacts', {}).get('qwen3_mode') or 'base_clone'
        if args.backend == 'qwen3-base' or (args.backend == 'auto' and pkt_kind == 'qwen3' and qmode == 'base_clone'):
            key = ('qwen3-base', pkt_data.get('pinned_artifacts', {}).get('qwen3_model_id', QWEN3_BASE_MODEL_ID))
            if key not in engine_cache:
                engine_cache[key] = Qwen3BaseEngine(
                    voices_dir=voices_dir,
                    model_id=key[1],
                    models_dir=args.models_dir,
                    batch_size=args.batch_size,
                    device='cuda:0',
                )
            return engine_cache[key]
        if args.backend == 'qwen3-cuda' or (args.backend == 'auto' and pkt_kind == 'qwen3'):
            key = ('qwen3-cuda', pkt_data.get('pinned_artifacts', {}).get('qwen3_model_id', QWEN3_MODEL_ID))
            if key not in engine_cache:
                engine_cache[key] = Qwen3CudaEngine(
                    model_id=key[1],
                    models_dir=args.models_dir,
                    batch_size=args.batch_size,
                    device='cuda:0',
                )
            return engine_cache[key]
        if args.backend == 'qwen3-fake':
            engine_cache.setdefault('qwen3-fake', Qwen3FakeDryRunEngine())
            return engine_cache['qwen3-fake']
        if args.backend in {'cuda', 'cpu-torch'} or (args.backend == 'auto' and pkt_kind == 'kokoro'):
            if not args.models_dir:
                parser.error('--models-dir is required for Kokoro cuda/cpu-torch backends.')
            key = ('kokoro', args.backend)
            if key not in engine_cache:
                engine_cache[key] = NativeCudaEngine(
                    args.models_dir / 'kokoro-v1_0.pth',
                    args.models_dir / 'config.json',
                    args.models_dir / 'voices-v1.0.bin',
                    pkt_data['pinned_artifacts'],
                    workers=args.workers,
                    device='cpu' if args.backend == 'cpu-torch' else 'cuda',
                )
            return engine_cache[key]
        if args.backend == 'local-onnx':
            engine_cache.setdefault('local-onnx', LocalOnnxEngine())
            return engine_cache['local-onnx']
        engine_cache.setdefault('fake', FakeDryRunEngine(pkt_data.get('vocab_sha256', '')))
        return engine_cache['fake']

    deadline = time.monotonic() + args.max_hours * 3600
    done_count = 0
    for pkt in pending:
        if time.monotonic() >= deadline:
            print('Approaching session time limit; stopping cleanly.', flush=True)
            break
        if args.max_books and done_count >= args.max_books:
            break
        with gzip.open(pkt, 'rb') as gz:
            pkt_header = json.loads(gz.read().decode('utf-8'))
        engine = get_engine(pkt_header)
        use_cuda_whisper = args.backend in {'auto', 'qwen3-base', 'qwen3-cuda', 'cuda'}
        res = process_packet(
            pkt, args.work_dir, args.done_dir, engine,
            workers=args.workers,
            whisper_model=(args.whisper_model or None),
            whisper_device=('cuda' if use_cuda_whisper else 'cpu'),
        )
        done_count += 1
        print(json.dumps({k: res.get(k) for k in ('job_id', 'title', 'tts_engine', 'audio_seconds', 'wall_seconds', 'realtime_factor', 'retried_segments', 'qa')}), flush=True)
