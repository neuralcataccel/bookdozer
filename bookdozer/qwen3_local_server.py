"""On-demand local synthesis server for Qwen3-TTS 1.7B Baritone voices, on a CUDA GPU or the CPU.

Runs inside the isolated RUNTIME/qwen3-env interpreter via newline-delimited
JSON on stdin/stdout (no network port needed). Automatically unloads models when switching
between Base voice-clone and CustomVoice so at most one 1.7B model occupies VRAM (~4.5 GB).

BOOKDOZER_QWEN3_DEVICE picks the device: `auto` (default) uses CUDA when PyTorch sees a GPU and the
CPU otherwise, `cuda` requires a GPU, and `cpu` never touches one. The CPU is several times slower
than real time, but it needs no GPU at all, which suits occasional books on a machine without one.
"""
import gc
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

RATE = 24000
MAX_SEG_CHARS = 360
QWEN3_BASE_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'
QWEN3_CUSTOM_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice'


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for blk in iter(lambda: f.read(1 << 20), b''):
            h.update(blk)
    return h.hexdigest()


def split_segments(text, max_chars=MAX_SEG_CHARS):
    cleaned = re.sub(r'\s+', ' ', str(text or '')).strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    sentences = [s.strip() for s in re.findall(r'[^.!?]+[.!?]+["\'\u201d\u2019\)\]]*|[^.!?]+$', cleaned) if s.strip()]
    units = []
    for sent in sentences:
        if len(sent) <= max_chars:
            units.append(sent)
            continue
        clauses = [c.strip() for c in re.split(r'(?<=[;:\u2014,])\s+', sent) if c.strip()]
        buf = ''
        for cl in clauses:
            if len(cl) > max_chars:
                if buf:
                    units.append(buf)
                    buf = ''
                wbuf = ''
                for w in cl.split(' '):
                    if wbuf and len(wbuf) + 1 + len(w) > max_chars:
                        units.append(wbuf)
                        wbuf = w
                    else:
                        wbuf = f'{wbuf} {w}'.strip()
                if wbuf:
                    units.append(wbuf)
            elif buf and len(buf) + 1 + len(cl) > max_chars:
                units.append(buf)
                buf = cl
            else:
                buf = f'{buf} {cl}'.strip()
        if buf:
            units.append(buf)
    merged = []
    cur = ''
    for u in units:
        if cur and len(cur) + 1 + len(u) > max_chars:
            merged.append(cur)
            cur = u
        else:
            cur = f'{cur} {u}'.strip()
    if cur:
        merged.append(cur)
    return merged


def trim_silence(wav, top_db=44.0):
    import numpy as np
    arr = np.asarray(wav, dtype=np.float32).squeeze()
    if arr.ndim != 1 or arr.size == 0:
        return np.zeros(0, dtype=np.float32)
    peak = float(np.max(np.abs(arr)))
    if peak < 1e-5:
        return arr
    thresh = peak * (10.0 ** (-top_db / 20.0))
    idx = np.flatnonzero(np.abs(arr) >= thresh)
    if idx.size == 0:
        return arr
    pad = int(RATE * 0.03)
    s = max(0, int(idx[0]) - pad)
    e = min(arr.size, int(idx[-1]) + pad)
    return arr[s:e]


def segment_audio_ok(text, wav, sr):
    import numpy as np
    arr = np.asarray(wav, dtype=np.float32).squeeze()
    if arr.ndim != 1 or arr.size < int(sr * 0.12):
        return False, 'too_short'
    if not np.isfinite(arr).all():
        return False, 'non_finite'
    if float(np.max(np.abs(arr))) < 0.002:
        return False, 'silent'
    dur = arr.size / float(sr)
    words = max(1, len(re.findall(r"[A-Za-z0-9']+", text)))
    min_dur = max(0.25, words * 0.14) if words >= 6 else 0.15
    max_dur = max(12.0, words * 1.45 + 6.0)
    if dur < min_dur:
        return False, f'truncated ({dur:.2f}s for {words}w)'
    if dur > max_dur:
        return False, f'runaway ({dur:.2f}s for {words}w)'
    return True, 'ok'


def resolve_device(requested, cuda_available):
    """Map the configured device (`auto`, `cuda` or `cpu`) to a torch device string."""
    requested = str(requested or 'auto').strip().lower()
    if requested == 'cpu':
        return 'cpu'
    if requested in ('cuda', 'gpu') or requested.startswith('cuda:'):
        if not cuda_available:
            raise RuntimeError('CUDA GPU is not available in qwen3-env (set qwen3_device to "cpu" or "auto").')
        return requested if requested.startswith('cuda:') else 'cuda:0'
    if requested != 'auto':
        raise ValueError(f'Unknown qwen3_device {requested!r}: use "auto", "cuda" or "cpu".')
    return 'cuda:0' if cuda_available else 'cpu'


def cpu_threads(configured=None, cpu_count=None):
    """Threads for CPU synthesis: the configured number, else half the logical CPUs (at least 1)."""
    try:
        n = int(configured or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return n
    return max(1, (cpu_count or os.cpu_count() or 2) // 2)


class LocalQwen3Runner:
    def __init__(self, voices_dir, hf_cache_dir, device=None):
        self.voices_dir = Path(voices_dir)
        self.hf_cache_dir = Path(hf_cache_dir)
        self.hf_cache_dir.mkdir(parents=True, exist_ok=True)
        os.environ['HF_HOME'] = str(self.hf_cache_dir)
        os.environ['HUGGINGFACE_HUB_CACHE'] = str(self.hf_cache_dir / 'hub')
        os.environ.pop('TRANSFORMERS_CACHE', None)
        # Resolved on the first model load, so starting the server never imports torch.
        self.requested_device = device or os.environ.get('BOOKDOZER_QWEN3_DEVICE', 'auto')
        self.device = None
        self.loaded_model_id = None
        self.model = None
        self.prompt_cache = {}
        self.sr = RATE

    def unload(self):
        if self.model is not None:
            del self.model
            self.model = None
            self.loaded_model_id = None
            self.prompt_cache.clear()
            gc.collect()
            self._empty_cuda_cache()

    @property
    def on_cuda(self):
        return bool(self.device and self.device.startswith('cuda'))

    def _empty_cuda_cache(self):
        if self.on_cuda:
            import torch
            torch.cuda.empty_cache()

    def _ensure_model(self, model_id):
        if self.loaded_model_id == model_id and self.model is not None:
            return
        self.unload()
        import torch
        from huggingface_hub import snapshot_download
        from qwen_tts import Qwen3TTSModel
        self.device = resolve_device(self.requested_device, torch.cuda.is_available())
        if self.on_cuda:
            try:
                frac = float(os.environ.get('BOOKDOZER_QWEN3_VRAM_FRACTION', '0.48') or 0)
                if 0.05 < frac < 1.0:
                    torch.cuda.set_per_process_memory_fraction(frac, 0)
            except Exception:
                pass
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        else:
            torch.set_num_threads(cpu_threads(os.environ.get('BOOKDOZER_QWEN3_CPU_THREADS')))
            dtype = torch.bfloat16
        try:
            torch.set_float32_matmul_precision('high')
        except Exception:
            pass
        local_dir = snapshot_download(repo_id=model_id, cache_dir=str(self.hf_cache_dir / 'hub'))
        import importlib.util as _iu
        attn_impl = 'flash_attention_2' if _iu.find_spec('flash_attn') is not None else 'sdpa'
        try:
            self.model = Qwen3TTSModel.from_pretrained(
                local_dir,
                device_map=self.device,
                dtype=dtype,
                attn_implementation=attn_impl,
            )
        except Exception:
            self.model = Qwen3TTSModel.from_pretrained(
                local_dir,
                device_map=self.device,
                dtype=dtype,
            )
        import shutil as _shutil
        has_cc = any(_shutil.which(c) for c in (os.environ.get('CC') or '', 'gcc', 'cc', 'clang', 'cl') if c)
        # Opt-in on local GPUs: WSL2 Docker mounts libcuda.so.1 without an unversioned libcuda.so
        # linker symlink, which breaks Triton/Inductor (-lcuda) and adds ~600 MB VRAM overhead.
        if self.on_cuda and has_cc and os.environ.get('BOOKDOZER_QWEN3_COMPILE', '0') == '1':
            try:
                cp = getattr(getattr(getattr(self.model, 'model', None), 'talker', None), 'code_predictor', None)
                cp_inner = getattr(cp, 'model', None)
                if cp_inner is not None and hasattr(torch, 'compile'):
                    try:
                        import torch._dynamo as _dynamo
                        _dynamo.config.suppress_errors = True
                    except Exception:
                        pass
                    cp.model = torch.compile(cp_inner, mode='default', dynamic=True)
            except Exception:
                pass
        self.loaded_model_id = model_id

    def _voice_prompt(self, voice_ref_id):
        if voice_ref_id in self.prompt_cache:
            return self.prompt_cache[voice_ref_id]
        vdir = self.voices_dir / voice_ref_id
        ref_wav = vdir / 'ref.wav'
        ref_txt_path = vdir / 'ref.txt'
        if not ref_wav.is_file() or not ref_txt_path.is_file():
            raise FileNotFoundError(f'Missing Qwen3 golden voice anchor in {vdir}')
        ref_txt = ref_txt_path.read_text(encoding='utf-8').strip()
        prompt_items = self.model.create_voice_clone_prompt(
            ref_audio=str(ref_wav),
            ref_text=ref_txt,
            x_vector_only_mode=False,
        )
        self.prompt_cache[voice_ref_id] = prompt_items
        return prompt_items

    @staticmethod
    def _batch_max_new_tokens(texts):
        max_words = max((len((t or '').split()) for t in texts), default=20)
        return min(1536, max(192, int(max_words * 15 + 128)))

    def _synth_group(self, texts, mode, voice_ref_id, speaker, instruct, language='English'):
        import torch
        n = len(texts)
        max_toks = self._batch_max_new_tokens(texts)
        with torch.inference_mode():
            if mode == 'base_clone':
                prompt_items = self._voice_prompt(voice_ref_id)
                if n == 1:
                    wavs, sr = self.model.generate_voice_clone(
                        text=texts[0],
                        language=language,
                        voice_clone_prompt=prompt_items,
                        max_new_tokens=max_toks,
                    )
                else:
                    wavs, sr = self.model.generate_voice_clone(
                        text=list(texts),
                        language=[language] * n,
                        voice_clone_prompt=prompt_items,
                        max_new_tokens=max_toks,
                    )
            else:
                if n == 1:
                    wavs, sr = self.model.generate_custom_voice(
                        text=texts[0],
                        language=language,
                        speaker=speaker or 'Aiden',
                        instruct=instruct or '',
                        max_new_tokens=max_toks,
                    )
                else:
                    wavs, sr = self.model.generate_custom_voice(
                        text=list(texts),
                        language=[language] * n,
                        speaker=[speaker or 'Aiden'] * n,
                        instruct=[instruct or ''] * n,
                        max_new_tokens=max_toks,
                    )
        return list(wavs), int(sr)

    def _synth_one(self, seg_text, mode, voice_ref_id, speaker, instruct, language='English'):
        wavs, sr = self._synth_group([seg_text], mode, voice_ref_id, speaker, instruct, language=language)
        return wavs[0], sr

    def _render_segments_batched(self, seg_texts, mode, voice_ref_id, speaker, instruct, language='English', batch_size=2):
        """Length-bucketed batched synthesis with automatic CUDA OOM backoff and sanity retries."""
        import numpy as np
        if not seg_texts:
            return [], RATE, 0
        order = sorted(range(len(seg_texts)), key=lambda i: len(seg_texts[i]))
        out = [None] * len(seg_texts)
        sr = RATE
        cur_bs = max(1, int(batch_size))
        pos = 0
        while pos < len(order):
            b_idx = order[pos:pos + cur_bs]
            b_texts = [seg_texts[i] for i in b_idx]
            try:
                wavs, sr = self._synth_group(b_texts, mode, voice_ref_id, speaker, instruct, language=language)
                for i, w in zip(b_idx, wavs):
                    out[i] = w
                pos += len(b_idx)
            except RuntimeError as exc:
                if 'out of memory' in str(exc).lower() and cur_bs > 1:
                    self._empty_cuda_cache()
                    cur_bs = max(1, cur_bs // 2)
                else:
                    raise

        retries = 0
        for i, (seg, wav) in enumerate(zip(seg_texts, out)):
            ok, _ = segment_audio_ok(seg, wav, sr)
            if not ok:
                retries += 1
                sub_sents = [s.strip() for s in re.findall(r'[^.!?]+[.!?]+|[^.!?]+$', seg) if s.strip()]
                if len(sub_sents) > 1:
                    sub_pieces = []
                    for si, sub in enumerate(sub_sents):
                        sw, sr = self._synth_one(sub, mode, voice_ref_id, speaker, instruct, language=language)
                        sub_pieces.append(trim_silence(sw))
                        if si + 1 < len(sub_sents):
                            sub_pieces.append(np.zeros(int(sr * 0.10), dtype=np.float32))
                    out[i] = np.concatenate(sub_pieces).astype(np.float32, copy=False)
                else:
                    out[i], sr = self._synth_one(seg, mode, voice_ref_id, speaker, instruct, language=language)
        return out, sr, retries

    def _write_chunk_wav(self, seg_wavs, sr, pause_seconds, out_path):
        import numpy as np
        import soundfile as sf
        pieces = []
        for idx, wav in enumerate(seg_wavs):
            trimmed = trim_silence(wav)
            if trimmed.size > 0:
                pieces.append(trimmed)
                if idx + 1 < len(seg_wavs):
                    pieces.append(np.zeros(int(sr * 0.10), dtype=np.float32))
        if not pieces:
            raise RuntimeError('Qwen3 produced empty audio.')
        if pause_seconds > 0:
            pieces.append(np.zeros(int(sr * pause_seconds), dtype=np.float32))
        full_audio = np.concatenate(pieces).astype(np.float32, copy=False)
        if sr != RATE:
            n_out = int(round(full_audio.size * RATE / float(sr)))
            x_old = np.linspace(0.0, 1.0, full_audio.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
            full_audio = np.interp(x_new, x_old, full_audio).astype(np.float32)
            sr = RATE
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix('.tmp.wav')
        sf.write(str(tmp), full_audio, sr, subtype='PCM_16')
        tmp.replace(out_path)
        return full_audio.size / float(sr)

    def render_batch(self, req):
        import torch
        t0 = time.perf_counter()
        items = list(req.get('items') or [])
        if not items:
            return {'ok': True, 'results': [], 'synthesis_seconds': 0.0, 'retries': 0}
        mode = str(req.get('mode') or 'base_clone')
        voice_ref_id = str(req.get('voice_ref_id') or 'qwen3-baritone-warm')
        speaker = str(req.get('speaker') or 'Aiden')
        instruct = str(req.get('instruct') or '')
        language = str(req.get('language') or 'English')
        batch_size = max(1, int(req.get('batch_size') or 2))

        model_id = QWEN3_BASE_MODEL_ID if mode == 'base_clone' else QWEN3_CUSTOM_MODEL_ID
        self._ensure_model(model_id)

        flat_segs = []
        spans = []
        for item in items:
            segs = split_segments(item.get('text', ''), max_chars=MAX_SEG_CHARS)
            if not segs:
                raise ValueError('Empty text for Qwen3 synthesis.')
            start_i = len(flat_segs)
            flat_segs.extend(segs)
            spans.append((item, start_i, len(flat_segs)))

        all_wavs, sr, retries = self._render_segments_batched(
            flat_segs, mode, voice_ref_id, speaker, instruct, language=language, batch_size=batch_size,
        )
        elapsed = time.perf_counter() - t0
        total_audio = 0.0
        results = []
        for item, s_i, e_i in spans:
            dur = self._write_chunk_wav(
                all_wavs[s_i:e_i], sr, max(0.0, float(item.get('pause_seconds') or 0.0)), item['output_wav'],
            )
            total_audio += dur
            results.append({'output_wav': item['output_wav'], 'audio_seconds': dur})
        # Apportion wall time proportionally to audio duration for per-chunk timing logs.
        for r in results:
            share = (r['audio_seconds'] / total_audio) if total_audio > 0 else (1.0 / len(results))
            r['synthesis_seconds'] = elapsed * share
        vram_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 1) if self.on_cuda else 0.0
        self._empty_cuda_cache()
        return {
            'ok': True,
            'results': results,
            'audio_seconds': total_audio,
            'synthesis_seconds': elapsed,
            'sample_rate': RATE,
            'retries': retries,
            'vram_mb': vram_mb,
            'model_id': model_id,
            'device': self.device,
        }

    def render(self, req):
        res = self.render_batch({
            'items': [{
                'text': req.get('text', ''),
                'output_wav': req['output_wav'],
                'pause_seconds': req.get('pause_seconds', 0.0),
            }],
            'mode': req.get('mode', 'base_clone'),
            'voice_ref_id': req.get('voice_ref_id', 'qwen3-baritone-warm'),
            'speaker': req.get('speaker', 'Aiden'),
            'instruct': req.get('instruct', ''),
            'language': req.get('language', 'English'),
            'batch_size': req.get('batch_size', 2),
        })
        first = res['results'][0]
        return {
            'ok': True,
            'audio_seconds': first['audio_seconds'],
            'synthesis_seconds': res['synthesis_seconds'],
            'sample_rate': res['sample_rate'],
            'retries': res['retries'],
            'vram_mb': res['vram_mb'],
            'model_id': res['model_id'],
            'device': res['device'],
        }


def main():
    # The protocol is UTF-8 JSON lines regardless of the OS locale (Windows defaults to cp1252).
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    # Reserve the original stdout strictly for JSON protocol responses; send all library prints to stderr.
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    if len(sys.argv) < 3:
        raise SystemExit('usage: qwen3_local_server.py VOICES_DIR HF_CACHE_DIR')
    voices_dir, hf_cache = sys.argv[1], sys.argv[2]
    runner = LocalQwen3Runner(voices_dir=voices_dir, hf_cache_dir=hf_cache)

    # Signal ready on protocol stdout
    proto_out.write(json.dumps({'ok': True, 'ready': True}) + '\n')
    proto_out.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req.get('cmd')
            if cmd == 'ping':
                import torch
                resp = {
                    'ok': True,
                    'cuda': bool(torch.cuda.is_available()),
                    'gpu': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
                    'device': runner.device,
                    'loaded_model': runner.loaded_model_id,
                }
            elif cmd == 'unload':
                runner.unload()
                resp = {'ok': True, 'unloaded': True}
            elif cmd == 'quit':
                runner.unload()
                proto_out.write(json.dumps({'ok': True, 'bye': True}) + '\n')
                proto_out.flush()
                break
            elif cmd == 'render':
                resp = runner.render(req)
            elif cmd == 'render_batch':
                resp = runner.render_batch(req)
            else:
                resp = {'ok': False, 'error': f'Unknown command: {cmd}'}
        except Exception as exc:
            resp = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        proto_out.write(json.dumps(resp) + '\n')
        proto_out.flush()


if __name__ == '__main__':
    main()
