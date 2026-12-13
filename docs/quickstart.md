# Quick start

=== "Docker (recommended)"

    ```bash
    git clone https://github.com/neuralcataccel/bookdozer && cd bookdozer
    mkdir -p books audiobooks data            # put EPUBs in ./books, or mount your Calibre library there
    BOOKDOZER_PASSWORD=choose-one docker compose up -d
    ```

    1. Open `http://<host>:8787` and sign in as `bookdozer`.
    2. The first start downloads the Kokoro speech model (about 340 MB) in the background, with progress shown in the app.
    3. Open **Setup** in the sidebar:
        - choose *Calibre library* or *Folder of ebooks*;
        - choose where audiobooks go (a folder, Audiobookshelf or Plex);
        - press **Test** on each step, then **Save & restart**.
    4. Point Audiobookshelf or Plex at `./audiobooks`.

    **NVIDIA GPU (Qwen3 narrators):** install the NVIDIA Container Toolkit, then run `docker compose --profile gpu up -d bookdozer-gpu`.

=== "One book, command line"

    ```bash
    pip install git+https://github.com/neuralcataccel/bookdozer     # Python 3.11+, ffmpeg on PATH
    bookdozer convert "Pride and Prejudice.epub" -o ~/Audiobooks --voice am_michael
    ```

=== "From source"

    ```bash
    python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
    pip install -r requirements.lock && pip install --no-deps -e .
    bookdozer serve                                     # then use Setup in the app
    ```

## What you need

| | Minimum | Comfortable |
|---|---|---|
| Kokoro (CPU) | 4 cores, 4 GB RAM | 8+ cores |
| Qwen3-TTS (GPU) | NVIDIA, 8 GB VRAM | 12 GB+ VRAM, or Colab L4/A100 |
| Qwen3-TTS (CPU) | A modern multi-core CPU (slow) | 16+ cores with AVX-512 BF16: ~1.6× real time on a Ryzen AI Max+ 395 |
| Disk | 2 GB + your audiobooks | about 1.7 GB of scratch per 10 hours of audio while narrating |

## Next steps

- [Configuration reference](configuration.md): every setting, plus environment variables.
- [Colab GPU batches](colab.md): narrate a queue of books on Colab overnight.
- [FAQ](faq.md): legal use, privacy, formats.
