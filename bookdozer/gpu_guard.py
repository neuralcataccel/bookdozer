"""Optional GPU admission guard for machines that share a GPU with other workloads.

Configure with `gpu_guard`:
  {"type": "none"}                                   # default: always admit
  {"type": "frigate", "container": "frigate", "max_skipped_fps": 2}
      Admit GPU narration only while a Frigate NVR container reports few skipped camera frames.
  {"type": "frigate_http", "url": "http://frigate:5000/api/stats", "max_skipped_fps": 2}
      Same check through Frigate's internal API (no Docker socket needed; share a Docker network).
  {"type": "command", "command": ["nvidia-smi", "..."]}
      Admit while the command exits 0.
Results are cached for 15 seconds.
"""
import subprocess
import threading
import time

from bookdozer.settings import CONFIG

_LOCK = threading.Lock()
_CHECKED_AT = -1e9
_OK = False
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
FRIGATE_PROBE = ("import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:5000/api/stats',timeout=3));"
                 "print(sum(float(c.get('skipped_fps',0)) for c in d.get('cameras',{}).values()))")


def _spec():
    spec = CONFIG.get('gpu_guard') or {'type': 'none'}
    return spec if isinstance(spec, dict) else {'type': str(spec)}


def _frigate_stats_ok(stats, spec):
    skipped = sum(float(c.get('skipped_fps', 0)) for c in stats.get('cameras', {}).values())
    if skipped > float(spec.get('max_skipped_fps', 2)):
        return False
    max_inf = spec.get('max_inference_ms', 150)
    if max_inf is not None and float(max_inf) > 0:
        for det in (stats.get('detectors') or {}).values():
            if isinstance(det, dict) and float(det.get('inference_speed', 0) or 0) > float(max_inf):
                return False
    return True


def _strata_idle(spec):
    url = spec.get('strata_health_url')
    if not url:
        return True
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            data = json.load(response)
        return str(data.get('status', 'sleeping')).lower() == 'sleeping'
    except Exception:
        return True


def _probe(spec):
    kind = spec.get('type', 'none')
    if kind == 'none':
        return _strata_idle(spec)
    if not _strata_idle(spec):
        return False
    if kind == 'frigate':
        result = subprocess.run(['docker', 'exec', spec.get('container', 'frigate'), 'python3', '-c', FRIGATE_PROBE],
                                capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW)
        return result.returncode == 0 and float(result.stdout.strip()) <= float(spec.get('max_skipped_fps', 2))
    if kind == 'frigate_http':
        import json
        import urllib.request
        with urllib.request.urlopen(spec.get('url', 'http://frigate:5000/api/stats'), timeout=4) as response:
            stats = json.load(response)
        return _frigate_stats_ok(stats, spec)
    if kind == 'command':
        return subprocess.run(spec['command'], capture_output=True, timeout=10, creationflags=NO_WINDOW).returncode == 0
    raise ValueError(f'Unknown gpu_guard type: {kind}')


def available():
    global _CHECKED_AT, _OK
    spec = _spec()
    if spec.get('type', 'none') == 'none':
        return True
    with _LOCK:
        if time.monotonic() - _CHECKED_AT < 15:
            return _OK
        try:
            _OK = _probe(spec)
        except (OSError, ValueError, KeyError, AttributeError, subprocess.TimeoutExpired):
            _OK = False
        _CHECKED_AT = time.monotonic()
        return _OK
