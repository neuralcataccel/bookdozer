"""Renderer identities shared by the host, local CUDA service, and Colab worker."""
NATIVE_RUNTIME = 'kokoro-native-0.9.4-bookdozer-1'
COLAB_RUNTIME = 'kokoro-native-0.9.4-colab-1'
QWEN3_COLAB_RUNTIME = 'qwen3-tts-1.7b-customvoice-colab-1'
QWEN3_BASE_COLAB_RUNTIME = 'qwen3-tts-1.7b-base-colab-1'
QWEN3_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice'
QWEN3_BASE_MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'
NATIVE_MODEL_SHA = '496dba118d1a58f5f3db2efc88dbdc216e0483fc89fe6e47ee1f2c53f18ad1e4'
NATIVE_CONFIG_SHA = '5abb01e2403b072bf03d04fde160443e209d7a0dad49a423be15196b9b43c17f'
FRONTEND_RUNTIME = 'kokoro-onnx-0.6.1'


def native_descriptor(model_sha, voices_sha):
    return {'runtime': NATIVE_RUNTIME, 'model': NATIVE_MODEL_SHA, 'config': NATIVE_CONFIG_SHA,
            'voices': voices_sha, 'frontend': FRONTEND_RUNTIME, 'frontend_model': model_sha,
            'precision': 'fp32-tf32', 'torch': '2.8.0+cu128', 'cuda': '12.8'}


def colab_descriptor(model_sha, voices_sha, gpu_name='unknown', torch_version='unknown', cuda_version='unknown'):
    return {'runtime': COLAB_RUNTIME, 'model': NATIVE_MODEL_SHA, 'config': NATIVE_CONFIG_SHA,
            'voices': voices_sha, 'frontend': FRONTEND_RUNTIME, 'frontend_model': model_sha,
            'precision': 'fp32-tf32', 'gpu': str(gpu_name), 'torch': str(torch_version), 'cuda': str(cuda_version)}


def qwen3_colab_descriptor(model_id=QWEN3_MODEL_ID, speaker='Ryan', revision='main',
                           gpu_name='unknown', torch_version='unknown', cuda_version='unknown',
                           precision='bfloat16'):
    return {
        'runtime': QWEN3_COLAB_RUNTIME,
        'model': str(model_id),
        'revision': str(revision),
        'speaker': str(speaker),
        'precision': str(precision),
        'gpu': str(gpu_name),
        'torch': str(torch_version),
        'cuda': str(cuda_version),
    }
