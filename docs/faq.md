# FAQ

## Is this legal?

Bookdozer is a tool for **personal listening** of books you're entitled to use:
- DRM-free purchases;
- public-domain works;
- your own writing.

It does **not** remove DRM, and never will; encrypted files are rejected. Circumventing DRM is illegal in many countries even for personal use. Don't share the audiobooks you generate. This isn't legal advice, and rules differ by country.

## Does my text leave my machine?

Not by default. Narration, quality checks and packaging all run on your hardware, or on your own Colab account if you choose that. Two optional features use the network:
- **Community ratings** look up titles and ISBNs on Open Library.
- **Context-aware pauses** send short passages to a decision-model gateway you configure.

Both are off unless you turn them on.

## Which formats work?

- **EPUB and TXT:** work directly.
- **MOBI and AZW3:** converted through Calibre's `ebook-convert`, either locally or in a Calibre container.
- **PDF, scanned books and comics:** not supported.

## Which languages?

English narration for now.

## How long does a book take?

It depends on the engine:
- **Kokoro on a modern CPU:** about 5× faster than real time, so a 10-hour novel takes about 2 hours.
- **Qwen3 on an RTX-class GPU or a Colab A100:** comparable or faster, with noticeably richer narration.

## Can I use my own voice or a famous narrator's?

Cloning a real person's voice without consent is off-limits. Bookdozer ships synthetic narrator voices designed for the project.

## How is it licensed?

The code is AGPL-3.0. Models and voices keep their own licenses; see THIRD_PARTY_NOTICES.md in the repository. The name "Bookdozer" is covered by a trademark policy: forks are welcome under a different name.

## How can I help?

Report issues, send pull requests (with a short CLA), or [sponsor development](https://github.com/sponsors/neuralcataccel).
