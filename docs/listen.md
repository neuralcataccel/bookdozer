# Listen

Every sample reads the same opening of *Pride and Prejudice* (public domain), including a line of dialogue. Nothing was edited after narration; these are straight from the pipeline.

<div class="samples">
  <div class="sample">
    <h3>Kokoro-82M · Michael</h3>
    <p>Runs on any CPU (about 5× real time on a desktop). This is the default in the CPU Docker image.</p>
    <audio controls preload="none" src="../audio/kokoro-michael.mp3"></audio>
  </div>
  <div class="sample">
    <h3>Qwen3-TTS 1.7B · Warm Studio Baritone</h3>
    <p>A cloned narrator voice on an NVIDIA GPU or Colab. Warm and grounded, good for most fiction.</p>
    <audio controls preload="none" src="../audio/qwen3-baritone-warm.mp3"></audio>
  </div>
  <div class="sample">
    <h3>Qwen3-TTS 1.7B · Deep Bass-Baritone</h3>
    <p>Cast automatically for dark fantasy, thrillers and epics.</p>
    <audio controls preload="none" src="../audio/qwen3-baritone-deep.mp3"></audio>
  </div>
</div>

## How narration works

- **Reading plan.** Bookdozer extracts the text in reading order and splits it into chapters using the book's own table of contents. It skips front matter and footnotes when you ask it to.
- **Speech.** Each passage is synthesized and checked for truncation, silence and runaway loops. Problem passages are retried in shorter pieces.
- **Pauses.** Pauses between sentences and paragraphs follow the text's structure, so the narration breathes instead of rushing.
- **Delivery.** Chapters are encoded, tagged and packaged together with a chaptered .m4b. Then:
  - the book is published atomically to your library;
  - Whisper spot-checks sampled passages against the source text.

!!! note "About the voices"
    The Qwen3 narrators are synthetic voices designed for this project with Qwen3-TTS VoiceDesign. They don't imitate any real person.
