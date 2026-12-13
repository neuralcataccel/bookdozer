<p align="center"><img src="bookdozer/web/mark.svg" width="72" alt=""></p>

<h1 align="center">Bookdozer</h1>

<p align="center"><b>Turn your DRM-free ebook library into chaptered, tagged audiobooks with local neural narration.</b><br>
Browse your Calibre library (or any folder of EPUBs), pick a narrator, and get <code>.m4b</code> + chapter MP3s in Audiobookshelf, Plex, or a plain folder.</p>

<p align="center">
<a href="https://neuralcataccel.github.io/bookdozer/#intro"><b>▶ Intro video</b></a> ·
<a href="https://neuralcataccel.github.io/bookdozer/"><b>Website</b></a> ·
<a href="https://neuralcataccel.github.io/bookdozer/listen/"><b>Listen to samples</b></a> ·
<a href="#quick-start">Quick start</a> ·
<a href="#features">Features</a> ·
<a href="docs/configuration.md">Configuration</a> ·
<a href="docs/colab.md">Colab GPU batches</a>
</p>

<p align="center"><a href="https://neuralcataccel.github.io/bookdozer/#intro"><img src="docs/assets/bookdozer-intro-play.jpg" alt="Watch the 40-second Bookdozer intro" width="880"></a></p>

<p align="center"><img src="docs/assets/bookdozer-demo.gif" alt="Bookdozer demo: browsing the catalog, searching by tag and author, opening a book, previewing a narrator and queueing an audiobook" width="880"></p>

## Why

Commercial narration costs $50–$150 per book. Most open-source ebook-to-audio scripts stop at "one EPUB in, one long MP3 out". Bookdozer is the whole loop for a home library:

**library → pick → narrate → check → deliver → listen**

It runs on your own hardware. Ordinary narration makes no cloud calls and costs no API fees.

- **Good narration.** Choose between two engines. [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) runs fast on CPU. [Qwen3-TTS 1.7B](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base) runs best on an NVIDIA GPU or Google Colab, also runs on a strong CPU ([setup](docs/configuration.md#qwen3-on-the-cpu)), and clones a fixed narrator voice, so every book in a series sounds the same.
- **Built for big libraries.**
  - It indexes tens of thousands of Calibre books, collapses duplicate editions and flags books you already own as audio.
  - It ranks what to narrate first from your reading lists, ratings and popularity.
  - It can drain that queue on 1–4 Google Colab GPUs while you sleep.
- **Audiobooks, not one long MP3.** Each book is split into real chapters using the EPUB table of contents. You get ID3-tagged chapter MP3s, a chaptered `.m4b`, a cover, and an Audiobookshelf `metadata.json`. Publishing is atomic and every file is checksum-verified.
- **Checked before you hear it.** Local Whisper transcription samples each finished book and flags missing endings or garbled passages. You can repair one chapter without re-rendering the whole book.

## Listen

The same public-domain passage, read by each engine. The [website](https://neuralcataccel.github.io/bookdozer/listen/) plays them inline.

| Engine | Narrator | Sample |
|---|---|---|
| Kokoro-82M (CPU) | Michael | [▶ kokoro-michael.mp3](https://raw.githubusercontent.com/neuralcataccel/bookdozer/main/docs/audio/kokoro-michael.mp3) |
| Qwen3-TTS 1.7B (GPU) | Warm Studio Baritone | [▶ qwen3-baritone-warm.mp3](https://raw.githubusercontent.com/neuralcataccel/bookdozer/main/docs/audio/qwen3-baritone-warm.mp3) |
| Qwen3-TTS 1.7B (GPU) | Deep Bass-Baritone | [▶ qwen3-baritone-deep.mp3](https://raw.githubusercontent.com/neuralcataccel/bookdozer/main/docs/audio/qwen3-baritone-deep.mp3) |

## Quick start

### Docker (recommended)

```bash
git clone https://github.com/neuralcataccel/bookdozer && cd bookdozer
mkdir -p books audiobooks data          # put some .epub files in ./books
BOOKDOZER_PASSWORD=choose-one docker compose up -d
```

Open `http://<host>:8787` and sign in as `bookdozer` with your password.

- The first start downloads the Kokoro model (~340 MB).
- Point Audiobookshelf or Plex at `./audiobooks`.
- If your books are in Calibre, mount the Calibre library folder at `/books` and set `BOOKDOZER_LIBRARY_TYPE=calibre`.

Bookdozer never writes to your library. On a GPU host, run `docker compose --profile gpu up -d bookdozer-gpu` to add the Qwen3 narrators. This needs the NVIDIA Container Toolkit.

### One book from the command line

```bash
pip install git+https://github.com/neuralcataccel/bookdozer    # Python 3.11+, ffmpeg on PATH
bookdozer convert "Pride and Prejudice.epub" -o ~/Audiobooks
```

### From source (Windows/macOS/Linux)

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.lock && pip install --no-deps -e .
cp config.example.json config.local.json         # set library_root, output_root, delivery
bookdozer download-models && bookdozer serve
```

`bookdozer config` prints the effective configuration. Every key can also be set as `BOOKDOZER_<KEY>`; see [docs/configuration.md](docs/configuration.md).

## Features

<p align="center"><img src="docs/images/catalog.png" alt="Discovery catalog with covers, community ratings, genre shelves and the search omnibox" width="880"></p>

<p align="center"><img src="docs/images/drawer.png" alt="Book drawer with narrator, pace, chapter selection and preview" width="300"> <img src="docs/images/recording-room.png" alt="Conversion queue with chapter progress" width="580"></p>

| | |
|---|---|
| **Library** | Calibre `metadata.db` (read-only) or any folder of EPUB/TXT files. MOBI/AZW3 are converted through Calibre's `ebook-convert`, run locally or in a container. Full-text search, genre/era/length/rating filters, series badges, duplicate-edition folding and *Surprise me*. |
| **Ratings** | Optional community ratings and page counts from Open Library, cached locally. Goodreads and Audible lookups exist but are opt-in, because they use undocumented endpoints. Ratings can be written back to Calibre, Audiobookshelf and Plex. |
| **Narration** | Kokoro: 20+ English voices on CPU (or NVIDIA through a resident renderer). Qwen3-TTS: four designed baritone narrators cloned from short reference clips. Genre-aware casting keeps one voice per series. Pace and three pacing styles. |
| **Reading plan** | Chapter detection from the EPUB navigation with fallbacks. Optionally skips footnotes and front matter. Reading the whole book or one story from an anthology. Sentence and paragraph pauses (rule-based, or context-aware with an optional hosted decision model). |
| **Pronunciation** | Book- and series-level dictionaries (`word = spoken form`). Occurrence-level review of ambiguous words (*lead*, *read*, *wind*…), with A/B previews before you approve. |
| **Profiles** | Saved household reading profiles with revision history. Every queued job keeps an immutable snapshot of its settings. |
| **Reliability** | Durable SQLite queue, resumable chunk/chapter cache, cancel/retry, recovery after restart, atomic staging → publish, and checksum-verified cleanup of intermediates. |
| **Quality** | Sampled local Whisper checks with listening flags. Single-chapter repair creates a new edition that you approve after listening. |
| **Delivery** | Plain folder, Audiobookshelf (with an optional scan request) or Plex (scan + per-track import verification + album metadata). |
| **Batch GPU** | Headless Google Colab autopilot: 1–4 parallel GPU sessions, H100/A100 → L4 fallback, live GPU/VRAM/batch/RT telemetry, auto-retry on busy pools and disconnects, boot-resume across restarts, automatic fallback to local Qwen3-TTS GPU when compute units run out, and automatic GPU shutdown. See [docs/colab.md](docs/colab.md). |
| **Access** | Single household login (PBKDF2, rate-limited), private-network allowlist, CSRF protection and strict security headers. It can sit behind a reverse proxy. |

## How it works

```
Calibre / folder ──► catalog (SQLite, read-only source) ──► reading plan (chapters, spans, pauses, pronunciations)
                                                              │
                         Kokoro CPU · Kokoro CUDA · Qwen3 GPU · Colab GPU workers
                                                              │
       chapter WAV cache ─► tagged MP3 + M4B + metadata.json ─► staging ─► checksum verify ─► atomic publish
                                                              │
                              folder / Audiobookshelf / Plex ─► sampled Whisper QA ─► verified cleanup
```

## Performance

Measured on one machine (Ryzen 9 7900X, RTX 4070 Ti). Your numbers will differ.

| Engine | Speed | Notes |
|---|---|---|
| Kokoro ONNX, 6 CPU threads | ~5× real time | A 7h48m novel took 96 minutes |
| Kokoro native CUDA | ~8× the CPU adapter | Resident renderer container |
| Qwen3-TTS 1.7B, Colab A100 | several × real time | Batched by length; see [docs/colab.md](docs/colab.md) for compute-unit estimates |
| Qwen3-TTS 1.7B, CPU (16 threads, Ryzen AI Max+ 395) | ~1.6× real time | An 8.5-minute chapter took 5.3 minutes, model load included; `qwen3_device: cpu`, 32 segments at once |

## Limits

- English narration only. No PDF/OCR.
- Chapter detection depends on the EPUB's navigation. Unusual books may need the single-chapter selection or a repair.
- ASR sampling catches gross errors. It does not replace listening.

## Responsible use

Bookdozer is for **personal listening** of ebooks you're entitled to use.

- **What it's for:** DRM-free purchases, public-domain works and your own writing.
- **What it won't do:**
  - It does not remove DRM and never will. Encrypted files are rejected. Circumventing DRM is illegal in many countries, even for personal use.
  - It doesn't upload your books anywhere. Narration runs on your hardware, or on your own Colab account if you choose that.
- **Sharing:** audiobooks you generate are for you and your household. Don't distribute them.
- **Voices:** the bundled narrators are synthetic voices designed for this project. Please don't clone a real person's voice without their consent.

## Project layout

| Path | Contents |
|---|---|
| `bookdozer/` | The app: web UI, worker, engines, catalog, delivery |
| `colab/` | Colab worker notebook and Google Drive setup |
| `deploy/` | Windows service scripts and the native CUDA Kokoro renderer image |
| `scripts/` | Maintenance tools |
| `experiments/` | Benchmarks, auditions and evaluation harnesses used to choose defaults (not imported by the app) |
| `tests/` | `pytest -q` |

## Support the project

Bookdozer is free and stays free. If it saves you time or money, you can [sponsor development](https://github.com/sponsors/neuralcataccel). Sponsorships pay for GPU testing time, code-signing certificates and new narrator voices.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Your first pull request will ask you to sign a short [Contributor License Agreement](CLA.md). You keep your rights, and the project can keep offering things like signed binaries alongside the open-source code.

## License

Bookdozer is licensed under the [GNU AGPL-3.0](LICENSE). Model weights, voices and third-party tools keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The name "Bookdozer" is covered by a separate [trademark policy](TRADEMARKS.md): forks are welcome under a different name.
