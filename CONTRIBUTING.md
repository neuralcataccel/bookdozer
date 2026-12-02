# Contributing

Thanks for helping. Bookdozer is a small project, so focused pull requests with tests are the easiest to review.

## Contributor License Agreement

Your first pull request will ask you to sign the [CLA](CLA.md) by posting a comment. You keep the rights to your work. The CLA lets the project offer the same code under additional terms, such as signed binary builds, while the source stays AGPL-3.0.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.lock && pip install --no-deps -e .
python -m pytest -q
```

The test suite is hermetic. It uses a temporary runtime and needs no models, GPU, Calibre or Plex.

## Guidelines

- Never write to a user's ebook library. Calibre access is read-only unless the user explicitly enables write-back.
- Keep new jobs reproducible. Each job snapshots its settings, and a finished edition is never rewritten in place.
- Publication is staged, checksum-verified and atomic. Keep it that way.
- Book text must not leave the machine unless the user configured a hosted service for that purpose.
- After changing `bookdozer/web/*.js` or `*.css`, run `python scripts/refresh_assets.py`. CI runs it with `--check`.
- Code that only supports a decision (benchmarks, auditions, evaluations) belongs in `experiments/`.

## Reporting bugs

Please include:
- the output of `bookdozer config` (secrets are masked);
- the relevant lines of `runtime_root/logs/bookdozer.log`;
- if possible, a public-domain ebook that reproduces the problem.
