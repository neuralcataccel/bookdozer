"""Local Qwen3-TTS on the CPU: device choice, threads, and a model load that never touches CUDA."""
import sys
import types

import pytest

from bookdozer import qwen3_local
from bookdozer import qwen3_local_server as server


def test_resolve_device():
    assert server.resolve_device('auto', cuda_available=True) == 'cuda:0'
    assert server.resolve_device('auto', cuda_available=False) == 'cpu'
    assert server.resolve_device(None, cuda_available=False) == 'cpu'
    assert server.resolve_device('CPU', cuda_available=True) == 'cpu'
    assert server.resolve_device('cuda', cuda_available=True) == 'cuda:0'
    assert server.resolve_device('cuda:1', cuda_available=True) == 'cuda:1'
    with pytest.raises(RuntimeError):
        server.resolve_device('cuda', cuda_available=False)
    with pytest.raises(ValueError):
        server.resolve_device('tpu', cuda_available=True)


def test_cpu_threads_default_to_half_the_logical_cpus():
    assert server.cpu_threads(8, cpu_count=32) == 8
    assert server.cpu_threads('12', cpu_count=32) == 12
    assert server.cpu_threads(0, cpu_count=32) == 16
    assert server.cpu_threads(None, cpu_count=1) == 1
    assert server.cpu_threads('lots', cpu_count=6) == 3


def test_server_env_carries_device_and_threads(monkeypatch):
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'CPU')
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_cpu_threads', 10)
    env = qwen3_local.server_env({'PATH': 'x'})
    assert env['PATH'] == 'x'
    assert env['BOOKDOZER_QWEN3_DEVICE'] == 'cpu'
    assert env['BOOKDOZER_QWEN3_CPU_THREADS'] == '10'

    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'auto')
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_cpu_threads', 0)
    env = qwen3_local.server_env({})
    assert env['BOOKDOZER_QWEN3_DEVICE'] == 'auto'
    assert 'BOOKDOZER_QWEN3_CPU_THREADS' not in env


def test_cpu_runs_have_their_own_runtime_and_skip_the_gpu_guard(monkeypatch):
    from bookdozer import gpu_guard
    monkeypatch.setattr(gpu_guard, 'available', lambda: False)

    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'auto')
    assert qwen3_local.descriptor('qwen3-baritone-warm')['runtime'] == qwen3_local.QWEN3_LOCAL_RUNTIME
    assert qwen3_local._gpu_guard_blocks()

    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'cpu')
    assert qwen3_local.descriptor('qwen3-baritone-warm')['runtime'] == qwen3_local.QWEN3_LOCAL_CPU_RUNTIME
    assert not qwen3_local._gpu_guard_blocks()


class _NoCuda:
    """A torch.cuda that fails the test if anything but is_available() is called."""

    def __init__(self, calls):
        self.calls = calls

    def is_available(self):
        return False

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(f'torch.cuda.{name} called on the CPU path')
        return fail


def _fake_modules(monkeypatch, loads, threads, cuda_calls):
    torch = types.ModuleType('torch')
    torch.cuda = _NoCuda(cuda_calls)
    torch.bfloat16 = 'bfloat16'
    torch.float16 = 'float16'
    torch.set_num_threads = threads.append
    torch.set_float32_matmul_precision = lambda value: None

    class Model:
        @staticmethod
        def from_pretrained(path, **kwargs):
            loads.append((path, kwargs))
            return types.SimpleNamespace(model=None)

    qwen_tts = types.ModuleType('qwen_tts')
    qwen_tts.Qwen3TTSModel = Model
    hub = types.ModuleType('huggingface_hub')
    hub.snapshot_download = lambda repo_id, cache_dir: f'{cache_dir}/{repo_id}'
    for name, module in (('torch', torch), ('qwen_tts', qwen_tts), ('huggingface_hub', hub)):
        monkeypatch.setitem(sys.modules, name, module)


def test_model_loads_on_the_cpu_without_touching_cuda(tmp_path, monkeypatch):
    loads, threads, cuda_calls = [], [], []
    _fake_modules(monkeypatch, loads, threads, cuda_calls)
    monkeypatch.setenv('BOOKDOZER_QWEN3_DEVICE', 'auto')
    monkeypatch.setenv('BOOKDOZER_QWEN3_CPU_THREADS', '6')
    monkeypatch.setenv('BOOKDOZER_QWEN3_COMPILE', '1')

    runner = server.LocalQwen3Runner(tmp_path / 'voices', tmp_path / 'hf')
    runner._ensure_model(server.QWEN3_BASE_MODEL_ID)
    assert runner.device == 'cpu' and not runner.on_cuda
    assert threads == [6]
    assert loads and loads[0][1]['device_map'] == 'cpu' and loads[0][1]['dtype'] == 'bfloat16'

    runner.unload()
    assert cuda_calls == []


def test_cpu_runs_batch_more_by_default(monkeypatch):
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_batch_size', None)
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_chapter_group', None)
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'auto')
    assert (qwen3_local.default_batch_size(), qwen3_local.chapter_group()) == (2, 4)

    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_device', 'cpu')
    assert (qwen3_local.default_batch_size(), qwen3_local.chapter_group()) == (32, 16)

    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_batch_size', 6)
    monkeypatch.setitem(qwen3_local.CONFIG, 'qwen3_chapter_group', 1)
    assert (qwen3_local.default_batch_size(), qwen3_local.chapter_group()) == (6, 2)


def test_convert_keeps_the_main_runtimes_qwen3_engine(tmp_path, monkeypatch):
    from bookdozer import cli
    monkeypatch.setattr(qwen3_local, 'RUNTIME', tmp_path)
    for key in ('qwen3_python', 'qwen3_voices_dir', 'qwen3_hf_cache'):
        monkeypatch.delitem(qwen3_local.CONFIG, key, raising=False)
    env = cli.shared_qwen3_env()
    assert env['BOOKDOZER_QWEN3_VOICES_DIR'] == str(tmp_path / 'data' / 'voices')
    assert env['BOOKDOZER_QWEN3_HF_CACHE'] == str(tmp_path / 'models' / 'hf_cache')
    assert env['BOOKDOZER_QWEN3_PYTHON'].startswith(str(tmp_path / 'qwen3-env'))
