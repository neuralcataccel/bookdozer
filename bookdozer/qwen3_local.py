"""Host client for local Qwen3-TTS 1.7B Baritone synthesis (0 Colab CUs), on a CUDA GPU or the CPU.

Spawns `qwen3_local_server.py` inside `RUNTIME/qwen3-env/Scripts/python.exe` on demand,
checks the optional GPU guard before each chunk, and auto-terminates after idle timeout
so GPU VRAM drops back to 0 MB whenever Bookdozer is idle. `qwen3_device` chooses the device.
"""
import hashlib
import json
import os
import logging
import subprocess
import threading
import time
from pathlib import Path

from bookdozer import gpu_guard, native_speech
from bookdozer import voice_casting
from bookdozer.settings import CONFIG, PACKAGE, RUNTIME
from bookdozer.speech_engines import QWEN3_BASE_MODEL_ID, QWEN3_MODEL_ID

QWEN3_LOCAL_RUNTIME = 'qwen3-tts-1.7b-local-cuda-1'
QWEN3_LOCAL_CPU_RUNTIME = 'qwen3-tts-1.7b-local-cpu-1'
IDLE_UNLOAD_SECONDS = 180.0

_LOCK = threading.Lock()
_PROC = None
_IDLE_TIMER = None


class Qwen3Unavailable(RuntimeError):
    pass


def env_python():
    configured = CONFIG.get('qwen3_python')
    if configured:
        return Path(configured)
    return RUNTIME / 'qwen3-env' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def voices_dir():
    return Path(CONFIG.get('qwen3_voices_dir', RUNTIME / 'data' / 'voices'))


def hf_cache_dir():
    return Path(CONFIG.get('qwen3_hf_cache', RUNTIME / 'models' / 'hf_cache'))


def configured_device():
    """The configured qwen3_device: "auto" (the default), "cuda" or "cpu"."""
    return str(CONFIG.get('qwen3_device') or 'auto').strip().lower()


def forced_cpu():
    return configured_device() == 'cpu'


# On a CPU, one segment at a time leaves most cores idle. On a 16-core Ryzen AI Max+ 395 with 16
# threads, 1 segment at a time ran at 0.36x real time, 8 at 1.6x, 16 at 2.2x and 32 at 2.5x, so CPU
# runs batch far more than the GPU defaults (2 segments, 4 chunks a request).
CPU_BATCH_SIZE = 32
CPU_CHAPTER_GROUP = 16


def default_batch_size():
    """Segments the worker narrates at once (qwen3_batch_size)."""
    return int(CONFIG.get('qwen3_batch_size') or (CPU_BATCH_SIZE if forced_cpu() else 2))


def chapter_group():
    """Chunks the book worker sends in one request (qwen3_chapter_group), so a batch has segments to fill it."""
    return max(2, int(CONFIG.get('qwen3_chapter_group') or (CPU_CHAPTER_GROUP if forced_cpu() else 4)))


def available():
    """Return True if the isolated local Qwen3 environment and voice anchors are present."""
    py = env_python()
    if not py.is_file():
        return False
    return (voices_dir() / 'qwen3-baritone-warm' / 'ref.wav').is_file()


def _anchor_sha256(voice_ref_id):
    if not voice_ref_id:
        return ''
    ref_wav = voices_dir() / voice_ref_id / 'ref.wav'
    if not ref_wav.is_file():
        return ''
    with ref_wav.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def descriptor(voice_id=None):
    spec = voice_casting.qwen3_voice_spec(voice_id or voice_casting.QWEN3_DEFAULT_VOICE)
    is_base = spec['mode'] == 'base_clone'
    return {
        'runtime': QWEN3_LOCAL_CPU_RUNTIME if forced_cpu() else QWEN3_LOCAL_RUNTIME,
        'model': QWEN3_BASE_MODEL_ID if is_base else QWEN3_MODEL_ID,
        'mode': spec['mode'],
        'voice_id': spec['id'],
        'voice_ref_id': spec.get('voice_ref_id', ''),
        'ref_wav_sha256': _anchor_sha256(spec.get('voice_ref_id', '')) if is_base else '',
        'speaker': spec['speaker'],
        'precision': 'bfloat16',
    }


def _cancel_idle_timer():
    global _IDLE_TIMER
    if _IDLE_TIMER is not None:
        _IDLE_TIMER.cancel()
        _IDLE_TIMER = None


def _schedule_idle_shutdown():
    global _IDLE_TIMER
    _cancel_idle_timer()
    t = threading.Timer(IDLE_UNLOAD_SECONDS, shutdown)
    t.daemon = True
    t.start()
    _IDLE_TIMER = t


def shutdown():
    """Stop the on-demand Qwen3 CUDA subprocess so VRAM returns immediately to 0 MB."""
    global _PROC
    with _LOCK:
        _cancel_idle_timer()
        proc = _PROC
        _PROC = None
    if proc is None:
        return
    try:
        if proc.poll() is None and proc.stdin:
            proc.stdin.write(json.dumps({'cmd': 'quit'}) + '\n')
            proc.stdin.flush()
            proc.wait(timeout=8)
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def server_env(base):
    """Environment for the Qwen3 worker: the host's, plus the device, CPU threads and CUDA allocator settings."""
    env = dict(base)
    env.setdefault('PYTORCH_CUDA_ALLOC_CONF', 'expandable_segments:True,max_split_size_mb:128')
    env['BOOKDOZER_QWEN3_DEVICE'] = configured_device()
    threads = CONFIG.get('qwen3_cpu_threads')
    if threads:
        env['BOOKDOZER_QWEN3_CPU_THREADS'] = str(threads)
    vram_frac = CONFIG.get('qwen3_vram_fraction', 0.48)
    if vram_frac is not None:
        env['BOOKDOZER_QWEN3_VRAM_FRACTION'] = str(vram_frac)
    return env


def _gpu_guard_blocks():
    """The GPU guard holds Qwen3 work while another workload needs the card; it has no say over the CPU."""
    if forced_cpu():
        return False
    return CONFIG.get('qwen3_check_gpu_guard', CONFIG.get('qwen3_check_frigate', True)) and not gpu_guard.available()


def _ensure_process():
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    py = env_python()
    if not py.is_file():
        raise Qwen3Unavailable('Local Qwen3 environment is not installed.')
    server_script = PACKAGE / 'qwen3_local_server.py'
    log_dir = RUNTIME / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / 'qwen3-local.log'
    log_fh = log_path.open('a', encoding='utf-8')
    env = server_env(os.environ)
    try:
        proc = subprocess.Popen(
            [str(py), str(server_script), str(voices_dir()), str(hf_cache_dir())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log_fh,
            env=env,
            text=True,
            encoding='utf-8',
            bufsize=1,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    finally:
        log_fh.close()
    ready_line = proc.stdout.readline()
    if not ready_line:
        proc.kill()
        raise Qwen3Unavailable(f'Local Qwen3 worker failed to start (see {log_path}).')
    try:
        ready = json.loads(ready_line)
    except ValueError as exc:
        proc.kill()
        raise Qwen3Unavailable(f'Local Qwen3 worker sent invalid handshake: {ready_line[:200]}') from exc
    if not ready.get('ok'):
        proc.kill()
        raise Qwen3Unavailable(f'Local Qwen3 worker startup error: {ready.get("error")}')
    _PROC = proc
    return _PROC


def _send_request(payload):
    with _LOCK:
        _cancel_idle_timer()
        proc = _ensure_process()
        try:
            # ASCII-only JSON: the server's stdin may use a legacy locale codec (cp1252 on Windows),
            # which corrupts curly quotes and other non-ASCII book text.
            proc.stdin.write(json.dumps(payload, ensure_ascii=True) + '\n')
            proc.stdin.flush()
            resp_line = proc.stdout.readline()
        except OSError as exc:
            logging.warning('Local Qwen3 worker pipe broken; restarting: %s', exc)
            try:
                proc.kill()
            except Exception:
                pass
            globals()['_PROC'] = None
            raise Qwen3Unavailable('Local Qwen3 worker disconnected; will retry safely.') from exc
        if not resp_line:
            globals()['_PROC'] = None
            raise Qwen3Unavailable('Local Qwen3 worker exited unexpectedly (see logs/qwen3-local.log).')
        resp = json.loads(resp_line)
        _schedule_idle_shutdown()
    if not resp.get('ok'):
        raise RuntimeError(f"Qwen3 local synthesis failed: {resp.get('error', 'unknown error')}")
    return resp


def render(text, options, out_path, pause_seconds=0.0):
    """Render one text chunk to `out_path` (24 kHz PCM-16 WAV) on the local GPU or CPU."""
    if _gpu_guard_blocks():
        shutdown()
        raise Qwen3Unavailable('Waiting for camera/GPU headroom; completed audio is retained.')

    spec = voice_casting.qwen3_voice_spec(options.get('voice'))
    payload = {
        'cmd': 'render',
        'text': str(text),
        'mode': spec['mode'],
        'voice_ref_id': spec.get('voice_ref_id', ''),
        'speaker': spec['speaker'],
        'instruct': options.get('instruct') or spec.get('instruct', ''),
        'language': options.get('language', 'English'),
        'pause_seconds': float(pause_seconds or 0.0),
        'output_wav': str(Path(out_path)),
        'batch_size': default_batch_size(),
    }
    t0 = time.perf_counter()
    resp = _send_request(payload)
    return float(resp['audio_seconds']), float(resp.get('synthesis_seconds') or (time.perf_counter() - t0))


def render_batch(items, options, batch_size=None):
    """Render a batch of chunks `[{text, output_wav, pause_seconds}]` using length-bucketed batching."""
    if not items:
        return []
    if _gpu_guard_blocks():
        shutdown()
        raise Qwen3Unavailable('Waiting for camera/GPU headroom; completed audio is retained.')

    spec = voice_casting.qwen3_voice_spec(options.get('voice'))
    payload = {
        'cmd': 'render_batch',
        'items': [
            {
                'text': str(it['text']),
                'output_wav': str(Path(it['output_wav'])),
                'pause_seconds': float(it.get('pause_seconds') or 0.0),
            }
            for it in items
        ],
        'mode': spec['mode'],
        'voice_ref_id': spec.get('voice_ref_id', ''),
        'speaker': spec['speaker'],
        'instruct': options.get('instruct') or spec.get('instruct', ''),
        'language': options.get('language', 'English'),
        'batch_size': int(batch_size or default_batch_size()),
    }
    resp = _send_request(payload)
    return [(float(r['audio_seconds']), float(r['synthesis_seconds'])) for r in resp['results']]
