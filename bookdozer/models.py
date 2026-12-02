"""Download and verify pinned model artifacts. No book text leaves the machine."""
import hashlib
import urllib.request

from bookdozer.settings import CONFIG, MODELS

KOKORO_BASE = 'https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/'


def kokoro_files():
    return {'kokoro-v1.0.onnx': CONFIG['model_sha256'], 'voices-v1.0.bin': CONFIG['voices_sha256']}


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def kokoro_ready():
    return all((MODELS / name).is_file() for name in kokoro_files())


def ensure_kokoro(log=print):
    """Fetch the Kokoro-82M ONNX model and voices (~340 MB) once; verify SHA-256 every time."""
    MODELS.mkdir(parents=True, exist_ok=True)
    for name, expected in kokoro_files().items():
        destination = MODELS / name
        if not destination.exists():
            log(f'Downloading {name} ...')
            partial = destination.with_suffix('.download')
            urllib.request.urlretrieve(KOKORO_BASE + name, partial)
            if _sha256(partial) != expected:
                partial.unlink(missing_ok=True)
                raise RuntimeError(f'Model checksum mismatch: {name}')
            partial.replace(destination)
        elif _sha256(destination) != expected:
            raise RuntimeError(f'Existing model checksum mismatch: {destination}')
        log(f'Verified {name} ({destination.stat().st_size:,} bytes)')
