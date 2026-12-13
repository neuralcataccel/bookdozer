# Configuration

Bookdozer reads settings in this order. Later sources win.

1. Built-in defaults in [`bookdozer/settings.py`](https://github.com/neuralcataccel/bookdozer/blob/main/bookdozer/settings.py).
2. A JSON file. Bookdozer uses `$BOOKDOZER_CONFIG` if it is set. Otherwise it looks for `config.local.json`, then `config.json`, in the repository root. [`config.example.json`](https://github.com/neuralcataccel/bookdozer/blob/main/config.example.json) shows the common keys.
3. Environment variables named `BOOKDOZER_<KEY>`, for example `BOOKDOZER_LIBRARY_ROOT=/books`. Values are parsed as JSON when possible, so `BOOKDOZER_PORT=8787`, `BOOKDOZER_CONTEXTUAL_PAUSES=false` and `BOOKDOZER_ALLOWED_HOSTS='["books.lan"]'` all work. A comma-separated list also works for `allowed_hosts`.

Run `bookdozer config` to print the effective configuration, with secrets masked.

## Paths

| Key | Default | Meaning |
|---|---|---|
| `runtime_root` | `~/.bookdozer` | Database, work files, logs, cached covers. |
| `models_root` | `runtime_root/models` | Kokoro ONNX files and the Hugging Face cache. Share this folder between installs. |
| `library_root` | — | Your Calibre library folder (the one containing `metadata.db`), or a folder of ebooks. |
| `output_root` | `runtime_root/audiobooks` | Where finished audiobooks are published: `Author/Title (Narrator, Style, Pace)/`. |
| `staging_root` | `output_root/.bookdozer-staging` | Must be on the same filesystem as `output_root`, so publishing is an atomic rename. |

## Library

| Key | Values |
|---|---|
| `library_type` | `calibre` (default) or `folder`. A Calibre library is opened read-only. A folder is scanned recursively for EPUB/TXT/MOBI/AZW3; dot-folders are ignored. |
| `calibre_container` | Name of a Docker container with Calibre. MOBI/AZW3 conversion and write-back then run through `docker exec`. If empty, Bookdozer uses the local `ebook-convert`/`calibre-debug`. |
| `calibre_write_back` | `false`. When `true`, ratings and reading-list stars are written back to Calibre through `calibredb` and a Content Server (`calibre_server_url`). A backup of `metadata.db` is taken first. |
| `reading_lists` | Maps Calibre custom columns to the two shelves, for example `{"want": {"column": "want_to_read", "label": "Want to Read"}, "priority": {"column": "priority", "label": "Priority"}}`. Missing columns are ignored. |
| `ratings_sources` | `["openlibrary"]`. Add `"goodreads"` and/or `"audible"` to also query those services' undocumented endpoints. Use them at your own discretion. |
| `auto_enrich_ratings` | `false`. When `true`, ratings are fetched after each catalog refresh for newly added works that have none, up to `auto_enrich_limit` (300) per run. Calibre libraries are also re-deduplicated automatically when books are added. |
| `owned_audio_root` | Optional folder of audiobooks you already own. Matching titles are flagged so batch runs skip them. |

## Delivery

| `delivery` | Behavior |
|---|---|
| `folder` (default) | Writes the files. Any player that watches the folder picks them up. |
| `audiobookshelf` | Writes the files, then calls `POST /api/libraries/<abs_library_id>/scan` when `abs_url` and `abs_token` are set. |
| `plex` | Writes the files, asks Plex to scan the folder, and verifies that every track was imported into one album before marking the book ready. Requires `plex_section` and a token. The token comes from `plex_token` or `BOOKDOZER_PLEX_TOKEN`; on a Windows host running Plex, the registry is used as a fallback. Set `plex_output_root` to the path Plex sees, if it differs from `output_root`. |

Each book folder contains:
- chapter MP3s (ID3 title/album/track/cover);
- `cover.jpg`;
- `metadata.json` (Audiobookshelf);
- `booksmith.json` (the full manifest with checksums);
- optionally, a chaptered `.m4b`.

## Speech

| Key | Default | Meaning |
|---|---|---|
| `speech_backend` | `cpu` | `cpu` (Kokoro ONNX) or `native_cuda` (the resident Kokoro CUDA renderer; see `scripts/deploy_native_speech.py`). |
| `cpu_threads` | `min(6, cores)` | ONNX Runtime threads. |
| `web_voices` | `auto` | `auto` shows the Qwen3 narrators when the local Qwen3 engine is installed and Kokoro voices otherwise. Other values: `qwen3`, `kokoro`, `all`. |
| `default_voice` | — | Preselected narrator. |
| `qwen3_python` | `runtime_root/qwen3-env/.../python` | Interpreter with `qwen-tts` and PyTorch (CUDA, or CPU-only for `qwen3_device: cpu`). In the GPU image this is the system Python. |
| `qwen3_device` | `auto` | Where local Qwen3 runs: `auto` uses a CUDA GPU when PyTorch sees one and the CPU otherwise; `cuda` or `cpu` forces one. See [Qwen3 on the CPU](#qwen3-on-the-cpu). |
| `qwen3_cpu_threads` | half the logical CPUs | Threads Qwen3 uses on the CPU. |
| `qwen3_batch_size` | 2 (32 with `qwen3_device: cpu`) | Segments the local Qwen3 worker narrates at once. |
| `qwen3_chapter_group` | 4 (16 with `qwen3_device: cpu`) | Chunks of a chapter sent to the worker together, so a batch has segments to fill it. |
| `qwen3_voices_dir` | `runtime_root/data/voices` | Narrator anchors (`bookdozer download-voices`). |
| `gpu_guard` | `{"type": "none"}` | Holds GPU work while another workload needs the card. Options: `{"type": "frigate", "container": "frigate", "max_skipped_fps": 2}`, or `{"type": "command", "command": [...]}`, which admits work while the command exits 0. |
| `contextual_pauses`, `jev_url`, `jev_connection_file` | off | Optional hosted decision model for context-aware pauses and pronunciation review. It is called through an OpenAI-compatible gateway, and only when all three are set. |
| `auto_download_models`, `auto_download_voices` | off (on in Docker) | Fetch and verify model files on start. |

### Qwen3 on the CPU

Without an NVIDIA GPU, the Qwen3 narrators can run on the CPU. It's slow, well under real time, so it suits an occasional book left to run overnight rather than a whole library. Install a CPU-only Qwen3 environment and the narrator voices:

```bash
python -m venv ~/.bookdozer/qwen3-env              # Python 3.12 (Windows: ...\.bookdozer\qwen3-env)
~/.bookdozer/qwen3-env/bin/pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
~/.bookdozer/qwen3-env/bin/pip install qwen-tts==0.1.1 transformers==4.57.3 accelerate==1.12.0
bookdozer download-voices
```

Then set `qwen3_device` to `cpu` and pick a Qwen3 narrator. Leaving it `auto` also runs on the CPU when PyTorch sees no GPU, but keeps the GPU's small batches, and narrating many segments at once is what makes the CPU usable. The model runs in bfloat16, which is fastest on CPUs with AVX-512 BF16 (AMD Zen 4 and later, recent Intel Xeons). Set `qwen3_device` to `cpu` explicitly when PyTorch reports a GPU it can't use, such as a Radeon whose ROCm driver fails.

## Access

| Key | Default | Meaning |
|---|---|---|
| `host`, `port` | `127.0.0.1`, `8787` | Listen address. Docker uses `0.0.0.0`. |
| `BOOKDOZER_PASSWORD` (+ `BOOKDOZER_USERNAME`) | — | Requires a login. The password is hashed in memory with PBKDF2. Alternatively, `bookdozer set-password` stores a hashed login in `runtime_root/data/access.json`. |
| `allowed_networks` | loopback + RFC 1918 + ULA | Client networks that may connect. |
| `allowed_hosts` | `["localhost"]` | Host names accepted when no login is configured. IP addresses are always accepted. With a login, any host name is accepted. |
| `public_hostname`, `trusted_proxy_peers` | — | For HTTPS through a reverse proxy. Requests for the public host must come from a trusted proxy peer and carry the `X-Booksmith-Gateway` secret stored in `access.json`. |
