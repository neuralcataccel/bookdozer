# Third-party components

Bookdozer's own source code is licensed under the AGPL-3.0 (see `LICENSE`). Its dependencies, models and tools keep their own licenses. Bookdozer's license does not cover them.

## Models and voices

- **Kokoro-82M** model and voices (Apache-2.0): https://huggingface.co/hexgrad/Kokoro-82M. ONNX packaging from https://github.com/thewh1teagle/kokoro-onnx. Downloaded on first use and verified by SHA-256.
- **Qwen3-TTS 1.7B** Base / CustomVoice / VoiceDesign (Apache-2.0): https://huggingface.co/Qwen. Downloaded from Hugging Face on first use.
- **Bookdozer narrator anchors** (`qwen3-baritone-*`): short synthetic reference clips generated with Qwen3-TTS VoiceDesign from the text briefs in `bookdozer/voices/`. They are published as release assets under the same terms as Bookdozer. They do not imitate any real person.
- **Whisper** models used for optional QA (MIT): https://github.com/openai/whisper, via https://github.com/SYSTRAN/faster-whisper (MIT).

## Libraries and tools

- ebooklib (AGPL-3.0): https://github.com/aerkalov/ebooklib
- eSpeak NG (GPL-3.0), via phonemizer / espeakng-loader: https://github.com/espeak-ng/espeak-ng
- kokoro-onnx (MIT), ONNX Runtime (MIT)
- FastAPI, Starlette, Uvicorn, Pydantic (MIT/BSD)
- Beautiful Soup (MIT), lxml (BSD), Mutagen (GPL-2.0+), Pillow (MIT-CMU), SoundFile (BSD), NumPy (BSD), Requests (Apache-2.0)
- PlexAPI (BSD-3-Clause): https://github.com/pkkid/python-plexapi
- FFmpeg (LGPL/GPL depending on build): https://ffmpeg.org/legal.html
- Calibre (GPL-3.0), optional and not bundled: https://calibre-ebook.com
- qwen-tts, PyTorch, Transformers, Accelerate (Apache-2.0/BSD), in the GPU image only

## Sample media

The README samples and screenshots use public-domain texts from Standard Ebooks (https://standardebooks.org, CC0 dedication for their editions).
