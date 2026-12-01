"""On-demand local RTX CUDA synthesis server for Qwen3-TTS 1.7B Baritone voices.

Runs inside C:\\Booksmith\\qwen3-env\\Scripts\\python.exe via newline-delimited
JSON on stdin/stdout (no network port needed). Automatically unloads models when switching
between Base voice-clone and CustomVoice so at most one 1.7B model occupies VRAM (~4.5 GB).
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


class LocalQwen3Runner:
    def __init__(self, voices_dir, hf_cache_dir, device='cuda:0'):
        self.voices_dir = Path(voices_dir)
        self.hf_cache_dir = Path(hf_cache_dir)
        self.hf_cache_dir.mkdir(parents=True, exist_ok=True)
        os.environ['HF_HOME'] = str(self.hf_cache_dir)
        os.environ['HUGGINGFACE_HUB_CACHE'] = str(self.hf_cache_dir / 'hub')
        os.environ.pop('TRANSFORMERS_CACHE', None)
        self.device = device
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
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def _ensure_model(self, model_id):
        if self.loaded_model_id == model_id and self.model is not None:
            return
        self.unload()
        import torch
        from huggingface_hub import snapshot_download
        from qwen_tts import Qwen3TTSModel
        if not torch.cuda.is_available():
            raise RuntimeError('CUDA GPU is not available in qwen3-env.')
        local_dir = snapshot_download(repo_id=model_id, cache_dir=str(self.hf_cache_dir / 'hub'))
        dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        self.model = Qwen3TTSModel.from_pretrained(
            local_dir,
            device_map=self.device,
            dtype=dtype,
        )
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

    def _synth_one(self, seg_text, mode, voice_ref_id, speaker, instruct, language='English'):
        import torch
        with torch.inference_mode():
            if mode == 'base_clone':
                prompt_items = self._voice_prompt(voice_ref_id)
                wavs, sr = self.model.generate_voice_clone(
                    text=seg_text,
                    language=language,
                    voice_clone_prompt=prompt_items,
                )
            else:
                wavs, sr = self.model.generate_custom_voice(
                    text=seg_text,
                    language=language,
                    speaker=speaker or 'Aiden',
                    instruct=instruct or '',
                )
        return wavs[0], int(sr)

    def render(self, req):
        import numpy as np
        import soundfile as sf
        import torch

        t0 = time.perf_counter()
        text = str(req.get('text') or '').strip()
        mode = str(req.get('mode') or 'base_clone')
        voice_ref_id = str(req.get('voice_ref_id') or 'qwen3-baritone-warm')
        speaker = str(req.get('speaker') or 'Aiden')
        instruct = str(req.get('instruct') or '')
        language = str(req.get('language') or 'English')
        pause_seconds = max(0.0, float(req.get('pause_seconds') or 0.0))
        out_path = Path(req['output_wav'])

        model_id = QWEN3_BASE_MODEL_ID if mode == 'base_clone' else QWEN3_CUSTOM_MODEL_ID
        self._ensure_model(model_id)

        segments = split_segments(text, max_chars=MAX_SEG_CHARS)
        if not segments:
            raise ValueError('Empty text for Qwen3 synthesis.')

        pieces = []
        retries = 0
        sr = RATE
        for idx, seg in enumerate(segments):
            wav, sr = self._synth_one(seg, mode, voice_ref_id, speaker, instruct, language=language)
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
                    wav = np.concatenate(sub_pieces).astype(np.float32, copy=False)
                else:
                    wav, sr = self._synth_one(seg, mode, voice_ref_id, speaker, instruct, language=language)
            trimmed = trim_silence(wav)
            if trimmed.size > 0:
                pieces.append(trimmed)
                if idx + 1 < len(segments):
                    pieces.append(np.zeros(int(sr * 0.10), dtype=np.float32))

        if not pieces:
            raise RuntimeError('Qwen3 produced empty audio.')
        if pause_seconds > 0:
            pieces.append(np.zeros(int(sr * pause_seconds), dtype=np.float32))
        full_audio = np.concatenate(pieces).astype(np.float32, copy=False)
        if sr != RATE:
            # Linear resample fallback if model sample rate ever differs from 24 kHz
            n_out = int(round(full_audio.size * RATE / float(sr)))
            x_old = np.linspace(0.0, 1.0, full_audio.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
            full_audio = np.interp(x_new, x_old, full_audio).astype(np.float32)
            sr = RATE

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix('.tmp.wav')
        sf.write(str(tmp), full_audio, sr, subtype='PCM_16')
        tmp.replace(out_path)

        vram_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 1) if torch.cuda.is_available() else 0.0
        elapsed = time.perf_counter() - t0
        return {
            'ok': True,
            'audio_seconds': full_audio.size / float(sr),
            'synthesis_seconds': elapsed,
            'sample_rate': sr,
            'retries': retries,
            'vram_mb': vram_mb,
            'model_id': model_id,
        }


def main():
    # Reserve the original stdout strictly for JSON protocol responses; send all library prints to stderr.
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    voices_dir = sys.argv[1] if len(sys.argv) > 1 else r'C:\Booksmith\data\voices'
    hf_cache = sys.argv[2] if len(sys.argv) > 2 else r'C:\Booksmith\models\hf_cache'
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
            else:
                resp = {'ok': False, 'error': f'Unknown command: {cmd}'}
        except Exception as exc:
            resp = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        proto_out.write(json.dumps(resp) + '\n')
        proto_out.flush()


if __name__ == '__main__':
    main()
