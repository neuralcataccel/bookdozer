"""Run Calibre command-line tools locally or inside a Calibre container.

Bookdozer reads Calibre's metadata.db directly (read-only). Two optional features need Calibre itself:
- MOBI/AZW3 → EPUB conversion (`ebook-convert`).
- Writing ratings/reading-list flags back to Calibre (`calibre-debug` + `calibredb` through a Content
  Server). Write-back is off unless `calibre_write_back` is true.

With `calibre_container` set, tools run via `docker exec`; otherwise the local binaries on PATH are used.
"""
import shutil
import subprocess
from pathlib import Path

from bookdozer.settings import CONFIG, LIBRARY

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def container():
    return CONFIG.get('calibre_container') or ''


def write_back_enabled():
    return bool(CONFIG.get('calibre_write_back', False))


def server_url():
    return CONFIG.get('calibre_server_url') or 'http://127.0.0.1:8081'


def tool_command(tool, *args, interactive=False):
    name = container()
    if name:
        return ['docker', 'exec', *(['-i'] if interactive else []), name, tool, *args]
    return [CONFIG.get(tool.replace('-', '_')) or tool, *args]


def conversion_available():
    return bool(container()) or bool(shutil.which(CONFIG.get('ebook_convert') or 'ebook-convert'))


def convert_to_epub(source, destination, timeout=240):
    """Convert `source` (inside the library) to EPUB at `destination` (inside calibre_exchange)."""
    source, destination = Path(source), Path(destination)
    if container():
        # Paths as the container sees them: the library and the exchange directory are bind mounts.
        library_mount = CONFIG.get('calibre_container_library', '/books').rstrip('/')
        exchange_mount = CONFIG.get('calibre_container_exchange', '/config/ebook-audio-staging').rstrip('/')
        relative = source.relative_to(LIBRARY).as_posix()
        command = tool_command('ebook-convert', f'{library_mount}/{relative}', f'{exchange_mount}/{destination.name}')
    else:
        command = [CONFIG.get('ebook_convert') or 'ebook-convert', str(source), str(destination)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and destination.is_file()


def run_debug_script(script, payload, timeout=180):
    """Run a calibre-debug Python script with a JSON payload on stdin; returns CompletedProcess."""
    return subprocess.run(tool_command('calibre-debug', '-c', script, interactive=True), input=payload, text=True,
                          capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
