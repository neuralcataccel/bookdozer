"""Fetch the pinned upstream model files; no book text leaves this machine.

Equivalent to `python -m bookdozer download-models`.
"""
import sys as _sys
from pathlib import Path as _Path
if __package__ in (None, ''):  # allow running this file directly
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))

from bookdozer.models import ensure_kokoro
from bookdozer.settings import prepare_dirs

prepare_dirs()
ensure_kokoro()
