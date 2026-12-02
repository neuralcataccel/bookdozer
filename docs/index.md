---
hide:
  - navigation
  - toc
---

<div class="hero" markdown>

# Bookdozer

<p class="tagline">Your ebook library becomes your audiobook library: chaptered, tagged and narrated on your own hardware, delivered to Audiobookshelf, Plex or a folder.</p>

[▶ Watch the intro (40s)](#intro){ .md-button .md-button--primary }
[Listen to samples](listen.md){ .md-button }
[Quick start](quickstart.md){ .md-button }

</div>

<video id="intro" class="shot" src="assets/bookdozer-intro.mp4" poster="assets/bookdozer-intro.jpg" controls preload="metadata" playsinline width="100%" aria-label="Bookdozer: 40-second intro, narrated by Bookdozer's own Qwen3 voice"></video>
<p class="caption">The voiceover is Bookdozer's own Qwen3-TTS baritone. <a href="assets/bookdozer-intro.mp4" download>Download the MP4</a></p>

## Built for whole libraries

Most ebook-to-audio tools turn one EPUB into one long MP3. Bookdozer runs a household library:

- it browses thousands of books;
- it decides what to narrate first;
- it narrates on your GPU, your CPU or a few Colab GPUs;
- it checks the result and files the audiobook where you already listen.

<div class="features" markdown>
<div><strong>Real audiobooks</strong>Chapters from the table of contents, tagged MP3s, a chaptered .m4b, cover art, Audiobookshelf metadata, and atomic, checksum-verified publishing.</div>
<div><strong>Narrators that stay put</strong>Kokoro voices on CPU, or cloned Qwen3-TTS baritones on a GPU. The same series always gets the same narrator.</div>
<div><strong>Library-scale</strong>Calibre or a folder, duplicate editions folded together, ratings, reading lists, and a priority queue for 50,000+ books.</div>
<div><strong>Checked before you hear it</strong>Local Whisper samples every book, flags missing endings and garbled passages, and lets you repair a single chapter.</div>
<div><strong>Batch on Colab</strong>One to four Colab GPUs drain your queue overnight. Progress is checkpointed per chapter, finished books are ingested after verification, and the GPUs shut down when the queue is empty.</div>
<div><strong>Yours, at home</strong>No cloud narration and no accounts. An optional household login, and a DRM-free, personal-use design.</div>
</div>

## A minute in the app

<video class="shot" src="assets/bookdozer-demo.mp4" poster="images/catalog.png" autoplay muted loop playsinline width="100%" aria-label="Bookdozer demo: browsing, searching, opening a book and queueing an audiobook"></video>

## One command to try it

```bash
git clone https://github.com/neuralcataccel/bookdozer && cd bookdozer
docker compose up -d        # then open http://localhost:8787
```

The first start opens a starter shelf of public-domain classics, so you can hear Bookdozer before connecting anything. Then use **Setup** to point it at your library. See the [quick start](quickstart.md) for details.

![Book drawer](images/drawer.png){ width="300" .shot } ![Conversion queue](images/recording-room.png){ width="560" .shot }
