"""Verify and ingest completed Colab bundles into Bookdozer NAS + Plex + ABS.

Pulls completed bundles from Google Drive via rclone (or reads a local test dir),
verifies every SHA-256 checksum & reading plan, stores retained plans for future
local chapter repair, and publishes atomically through Bookdozer's existing NAS
staging -> library delivery pipeline.
"""
import argparse
import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

from bookdozer import abs_metadata
from bookdozer import delivery
from bookdozer import plex_delivery
from bookdozer import reading_plan
from bookdozer import retention
from bookdozer import store
from bookdozer import worker
from bookdozer.settings import CONFIG, RUNTIME, WORK, manifest_path, MANIFEST_NAME


def rclone_sync_from_drive(remote_done=None, local_incoming=None):
    remote_done = remote_done or f"gdrive:{CONFIG.get('colab_drive_folder', 'BookdozerBatch')}/done"
    """Pull completed bundles from Google Drive via rclone."""
    local_incoming = Path(local_incoming or (RUNTIME / 'data' / 'colab-staging' / 'incoming'))
    local_incoming.mkdir(parents=True, exist_ok=True)
    if not shutil.which('rclone'):
        raise RuntimeError('rclone is not installed on PATH. Install rclone and configure the "gdrive" remote first.')
    cmd = ['rclone', 'copy', remote_done, str(local_incoming), '--transfers', '4', '--checkers', '8']
    res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                         timeout=3600, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if res.returncode != 0:
        raise RuntimeError('rclone pull failed: ' + res.stderr[-500:])
    return local_incoming


def verify_bundle(bundle_dir, allow_flagged=False):
    """Verify bundle-complete.json, every track/metadata SHA-256, reading plan, and QA gate."""
    bundle_dir = Path(bundle_dir)
    complete_path = bundle_dir / 'bundle-complete.json'
    if not complete_path.is_file():
        raise ValueError(f'Bundle is not complete (missing bundle-complete.json): {bundle_dir}')
    complete = json.loads(complete_path.read_text(encoding='utf-8'))
    files_map = complete.get('files') or {}
    if not files_map:
        raise ValueError('Bundle file manifest is empty.')

    for name, expected_sha in files_map.items():
        if Path(name).name != name or '/' in name or '\\' in name:
            raise ValueError(f'Unsafe filename in bundle: {name}')
        p = bundle_dir / name
        if not p.is_file():
            raise ValueError(f'Missing file in bundle: {name}')
        actual = retention.digest(p)
        if actual != expected_sha:
            raise ValueError(f'Checksum mismatch for {name}: {actual} != {expected_sha}')

    manifest = json.loads(manifest_path(bundle_dir).read_text(encoding='utf-8'))
    plan = reading_plan.validate(json.loads((bundle_dir / 'reading-plan.json').read_text(encoding='utf-8')))
    if manifest.get('reading_plan', {}).get('sha256') != plan['sha256']:
        raise ValueError('Manifest reading-plan SHA-256 does not match reading-plan.json.')
    if manifest.get('edition_key') != complete.get('edition_key') or manifest.get('job_id') != complete.get('job_id'):
        raise ValueError('Bundle metadata does not match booksmith.json.')

    for track in manifest.get('tracks', []):
        tp = bundle_dir / track['file']
        if tp.stat().st_size != track['bytes'] or retention.digest(tp) != track['sha256']:
            raise ValueError(f"Track {track['file']} failed size/checksum check.")

    qa = complete.get('qa') or {}
    if not allow_flagged and qa.get('state') == 'complete' and int(qa.get('flagged_passages') or 0) > 2:
        raise ValueError(f"QA flagged {qa['flagged_passages']} passages; inspect qa-report.json or pass --allow-flagged.")

    return complete, manifest, plan


def ingest_bundle(bundle_dir, dry_run=False, allow_flagged=False, skip_plex=False):
    """Verify and atomically publish one completed Colab bundle into Bookdozer."""
    bundle_dir = Path(bundle_dir)
    complete, manifest, plan = verify_bundle(bundle_dir, allow_flagged=allow_flagged)
    job_id = manifest['job_id']
    relative = Path(manifest['relative_folder'])
    final = Path(CONFIG['output_root']) / relative

    if dry_run:
        return {
            'status': 'verified_dry_run',
            'job_id': job_id,
            'title': manifest['title'],
            'tracks': len(manifest['tracks']),
            'audio_seconds': manifest['audio_seconds'],
            'target_folder': str(final),
            'qa': complete.get('qa'),
        }

    # Retain reading-plan.json and render-index.json under WORK/<job_id> so local repair works later.
    work_dir = WORK / job_id
    work_dir.mkdir(parents=True, exist_ok=True)
    reading_plan.save(work_dir / 'reading-plan.json', plan)
    (work_dir / 'render-index.json').write_text(json.dumps(manifest['render_index'], ensure_ascii=False), encoding='utf-8')
    shutil.copy2(bundle_dir / 'qa-report.json', work_dir / 'colab-qa-report.json')

    # Stage atomically to NAS staging folder, verify every file, then rename into the output library.
    stage = Path(CONFIG['staging_root']) / f"{job_id}-colab-v{manifest['extraction_version']}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    for track in manifest['tracks']:
        shutil.copy2(bundle_dir / track['file'], stage / track['file'])
    has_cover = (bundle_dir / 'cover.jpg').is_file()
    if has_cover:
        shutil.copy2(bundle_dir / 'cover.jpg', stage / 'cover.jpg')
    shutil.copy2(manifest_path(bundle_dir), stage / MANIFEST_NAME)
    shutil.copy2(bundle_dir / 'metadata.json', stage / 'metadata.json')
    extras = ['metadata.json']
    if manifest.get('m4b_file') and (bundle_dir / manifest['m4b_file']).is_file():
        shutil.copy2(bundle_dir / manifest['m4b_file'], stage / manifest['m4b_file'])
        extras.append(manifest['m4b_file'])

    worker.verify_staging(stage, manifest['tracks'], has_cover, extras=extras)
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        shutil.rmtree(stage, ignore_errors=True)
        raise RuntimeError(f'Target folder already exists: {final}')
    stage.rename(final)

    now = time.time()
    store.init()
    with store.db() as con:
        con.execute(
            '''INSERT OR REPLACE INTO batch_jobs(
                id, book_id, edition_key, work_key, title, author, voice_id, genre_bucket,
                status, priority_score, packet_path, drive_bundle, chapters_done, chapters_total,
                audio_seconds, cu_estimate, qa_summary, error, created, updated
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (job_id, manifest['calibre_id'] or 0, manifest['edition_key'], '',
             manifest['title'], manifest['author'], manifest['options'].get('voice', 'am_eric'),
             complete.get('genre_bucket', 'general_fiction'),
             'awaiting_plex' if not skip_plex else 'ready', 0.0, None, str(bundle_dir),
             len(manifest['tracks']), len(manifest['tracks']), manifest['audio_seconds'],
             0.0, json.dumps(complete.get('qa') or {}), None, now, now),
        )

    if not skip_plex and not delivery.is_plex():
        delivery.scan(relative)
        with store.db() as con:
            con.execute("UPDATE batch_jobs SET status='ready', updated=? WHERE id=? AND status='awaiting_plex'", (time.time(), job_id))
    elif not skip_plex:
        try:
            plex_delivery.scan(relative)
            # Poll briefly so Plex indexes the newly scanned folder and applies the Goodreads/Audible rating
            confirmed = None
            for _ in range(12):
                time.sleep(2.5)
                confirmed = plex_delivery.confirm_import({
                    'id': job_id,
                    'output_path': str(final),
                    'book_id': manifest.get('calibre_id') or 0,
                })
                if confirmed:
                    break
            if confirmed:
                with store.db() as con:
                    con.execute("UPDATE batch_jobs SET status='ready', updated=? WHERE id=?", (time.time(), job_id))
        except Exception:
            logging.exception('Deferred Plex scan/confirm for Colab bundle %s', job_id)

    return {
        'status': 'published',
        'job_id': job_id,
        'title': manifest['title'],
        'tracks': len(manifest['tracks']),
        'audio_seconds': manifest['audio_seconds'],
        'output_path': str(final),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--incoming-dir', type=Path, default=RUNTIME / 'data' / 'colab-staging' / 'incoming')
    parser.add_argument('--pull-remote', help='Optional rclone remote path, e.g. gdrive:BookdozerBatch/done')
    parser.add_argument('--dry-run', action='store_true', help='Verify checksums & QA without touching NAS or Plex')
    parser.add_argument('--allow-flagged', action='store_true')
    parser.add_argument('--skip-plex', action='store_true')
    args = parser.parse_args()

    if args.pull_remote:
        rclone_sync_from_drive(args.pull_remote, args.incoming_dir)

    results = []
    for bundle_complete in sorted(args.incoming_dir.glob('*/bundle-complete.json')):
        results.append(ingest_bundle(bundle_complete.parent, dry_run=args.dry_run,
                                     allow_flagged=args.allow_flagged, skip_plex=args.skip_plex))
    print(json.dumps(results, indent=2))
