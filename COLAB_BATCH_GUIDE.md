# Booksmith Colab Batch Runbook (Qwen3-TTS 1.7B CustomVoice)

Decoupled 3-stage production pipeline: **Prep on your host machine CPU (`$0` CU) → Batched Qwen3-TTS 1.7B on Colab A100/L4 (`$0` API) → Verify & Ingest on your host machine → Plex Section 9 + Audiobookshelf**.

---

## 1. Sync Worker Modules & Notebook to Google Drive

Run whenever `colab_worker.py`, `abs_metadata.py`, or `Booksmith_Colab_Worker.ipynb` changes:
```powershell
rclone copy colab_worker.py gdrive:BooksmithBatch/code/
rclone copy abs_metadata.py gdrive:BooksmithBatch/code/
rclone copy reading_plan.py gdrive:BooksmithBatch/code/
rclone copy rule_pauses.py gdrive:BooksmithBatch/code/
rclone copy pause_rules.py gdrive:BooksmithBatch/code/
rclone copy Booksmith_Colab_Worker.ipynb gdrive:BooksmithBatch/
```

---

## 2. Prepare Books on your host machine (`$0` Colab CUs)

Qwen3-TTS 1.7B CustomVoice (`Ryan`, genre-directed audiobook prompts, Apache 2.0) is now the default engine for `colab_packet.py`. Prep needs zero eSpeak/ONNX and takes ~0.5s/book:

```powershell
# Queue specific Calibre book IDs (builds chaptered M4B + chapter MP3s by default):
.venv\Scripts\python.exe colab_packet.py 12345 67890

# Or automatically queue your top N eligible Tier 0 (WantToRead / PriorityList) books:
.venv\Scripts\python.exe colab_packet.py --from-priority-top 10 --tier 0

# Push queued packets to Google Drive:
rclone copy C:\Booksmith\data\colab-staging\queue gdrive:BooksmithBatch/queue
```

*(Override genre direction if desired with `--instruct "..."`, or switch back to legacy Kokoro with `--engine kokoro`.)*

---

## 3. Synthesize on Colab A100 / L4 (Unattended, Disconnect-Safe)

1. Open **`Booksmith_Colab_Worker.ipynb`** in Google Colab (`Runtime -> Change runtime type -> A100 GPU` or `L4 GPU`).
2. Leave `MAX_BOOKS = 0` to drain the queue (or set `MAX_BOOKS = 1` for a single-book check) and click **Runtime -> Run all**:
   - Auto-selects `BATCH_SIZE` by GPU VRAM (`H100/A100-80GB -> 12`, `A100-40GB -> 8`, `L4 -> 4`, `T4 -> 2`) with automatic OOM backoff.
   - Caches HuggingFace weights once inside `MyDrive/BooksmithBatch/models/hf_cache/`.
   - Runs length-bucketed batched synthesis per chapter with automatic truncation/silence/runaway-loop detection and sentence-splitting retry.
   - Flushes every chapter immediately (`chapter-NNNN.meta.json` + 128 kbps tagged MP3) so 24h Colab limits or disconnects resume cleanly at chapter `N+1`.
   - Packages `booksmith.json`, Audiobookshelf `metadata.json` (`Booksmith · Ryan (Qwen3-TTS 1.7B)`), chaptered `.m4b`, and `faster-whisper` (`small.en`) sampled QA into `MyDrive/BooksmithBatch/done/<job_id>/`.

---

## 4. Verify & Publish on your host machine

```powershell
# Pull & verify every SHA-256, reading plan, and Whisper QA without touching NAS/Plex:
.venv\Scripts\python.exe colab_ingest.py --pull-remote gdrive:BooksmithBatch/done --dry-run

# Publish atomically to C:\Audiobooks\Booksmith + trigger Plex Booksmith library scan:
.venv\Scripts\python.exe colab_ingest.py
```

Audiobookshelf already mounts `_MEDIA` at `/media`, so pointing an ABS library at `/media/_AudioBooks_Generated` reads `metadata.json`, `cover.jpg`, chapter MP3s, and `.m4b` directly without duplicating audio.
