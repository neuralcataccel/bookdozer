# Batch narration on Google Colab GPUs

Qwen3-TTS 1.7B sounds noticeably better than Kokoro but wants a modern NVIDIA GPU. If you have a Colab plan with compute units, Bookdozer can narrate a queue of books on Colab GPUs. Everything else stays local:

- preparing packets;
- verifying results;
- publishing to your library.

```
local CPU: book → reading plan → packet.json.gz ──► Google Drive ──► Colab GPU worker(s)
                                                                          │ chapter checkpoints
local: verify SHA-256 + Whisper QA ◄── Drive done/<job> ◄── MP3s + M4B + metadata.json
       └─► atomic publish → folder / Audiobookshelf / Plex
```

## One-time setup

1. Install [rclone](https://rclone.org) and run `colab/setup_colab_gdrive.ps1`. It creates the `gdrive:` remote, uploads the worker code and notebook to `MyDrive/BookdozerBatch/`, and syncs any queued packets.
2. Optional, for fully headless runs: install Google's `google-colab-cli` into `runtime_root/colab-cli-env` (or point `colab_cli` at it) and sign in once by running `colab usage` (it opens the browser sign-in).

## Queue books

From the web UI:
1. Star books into your **Want to Read** shelf.
2. Choose **Send batch to Colab**.

Or from the command line:

```bash
python -m bookdozer.colab_packet 123 456                    # specific catalog ids
python -m bookdozer.colab_packet --from-priority-top 20     # best-ranked unconverted books
```

Packet preparation takes about a second per book. It needs no GPU and no compute units.

## Run

- **Headless:** in **Conversions → Colab Queue**, choose 1–4 workers and **Launch Colab GPUs**. Bookdozer then:
  1. requests A100 GPUs and falls back to L4 when they aren't available;
  2. installs the worker;
  3. streams live chapter progress;
  4. ingests each finished book;
  5. stops every runtime when the queue drains.
- **Notebook:** open `MyDrive/BookdozerBatch/Bookdozer_Colab_Worker.ipynb` in Colab, pick a GPU and run all cells. Then run `python -m bookdozer.colab_ingest --pull-remote gdrive:BookdozerBatch/done` locally.

Every chapter is flushed to Drive as soon as it's done. If a runtime disconnects or reaches its time limit, the next run resumes at the next chapter.

## Cost

Compute-unit prices and GPU availability change, so measure on your own account. Watch `realtime_factor` in the live progress for a few chapters, then estimate:

**compute units per book ≈ (audiobook hours ÷ realtime factor) × the GPU's CU/hour**

A typical novel runs 8–12 audio hours.
