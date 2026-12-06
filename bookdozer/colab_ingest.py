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


def ingest_bundle(bundle_dir, dry_run=False, allow_flagged=False, skip_plex=False, publish_m4b=False):
    """Verify and atomically publish one completed Colab bundle into Bookdozer."""
    bundle_dir = Path(bundle_dir)
    complete, manifest, plan = verify_bundle(bundle_dir, allow_flagged=allow_flagged)
    from bookdozer.settings import normalize_author, ensure_tts_title, safe_name
    job_id = manifest['job_id']
    clean_author = normalize_author(manifest.get('author'))
    clean_album = ensure_tts_title(manifest.get('album_title') or manifest.get('title'))
    manifest = dict(manifest)
    manifest['author'] = clean_author
    manifest['album_title'] = clean_album
    orig_rel = Path(manifest['relative_folder'])
    if (orig_rel.parent.name != safe_name(clean_author, 70)) or ('[tts]' not in orig_rel.name.lower()):
        relative = Path(safe_name(clean_author, 70)) / safe_name(clean_album, 150)
        manifest['relative_folder'] = relative.as_posix()
    else:
        relative = orig_rel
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
    from mutagen.id3 import ID3, TIT1, TPE1, TPE2, TCOM, TALB, TCON, TXXX
    narrator_short = abs_metadata.narrator_display(manifest, short=True)
    updated_tracks = []
    for track in manifest['tracks']:
        dst_track = stage / track['file']
        shutil.copy2(bundle_dir / track['file'], dst_track)
        if dst_track.suffix.lower() == '.mp3':
            try:
                id3 = ID3(str(dst_track))
                has_tts = any(f.desc == 'TTS_GENERATED' for f in id3.getall('TXXX'))
                cur_alb = str(id3.get('TALB') or '')
                if not has_tts or '[tts]' not in cur_alb.lower() or str(id3.get('TPE1') or '') != clean_author:
                    id3.setall('TPE1', [TPE1(encoding=3, text=clean_author)])
                    id3.setall('TPE2', [TPE2(encoding=3, text=clean_author)])
                    id3.setall('TALB', [TALB(encoding=3, text=clean_album)])
                    id3.setall('TCON', [TCON(encoding=3, text=['Audiobook', 'TTS'])])
                    id3.setall('TIT1', [TIT1(encoding=3, text='TTS Generated')])
                    id3.setall('TCOM', [TCOM(encoding=3, text=narrator_short)])
                    id3.delall('TXXX:TTS_GENERATED')
                    id3.add(TXXX(encoding=3, desc='TTS_GENERATED', text='true'))
                    id3.delall('TXXX:NARRATOR')
                    id3.add(TXXX(encoding=3, desc='NARRATOR', text=narrator_short))
                    id3.save(str(dst_track), v2_version=3)
                    track = {**track, 'bytes': dst_track.stat().st_size, 'sha256': retention.digest(dst_track)}
            except Exception:
                logging.warning('Could not backfill TTS ID3 tags on %s', dst_track.name, exc_info=True)
        updated_tracks.append(track)
    manifest['tracks'] = updated_tracks
    has_cover = (bundle_dir / 'cover.jpg').is_file()
    if has_cover:
        shutil.copy2(bundle_dir / 'cover.jpg', stage / 'cover.jpg')
    (stage / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    prev_abs = None
    if (bundle_dir / 'metadata.json').is_file():
        try:
            prev_abs = json.loads((bundle_dir / 'metadata.json').read_text(encoding='utf-8'))
        except Exception:
            prev_abs = None
    if prev_abs is not None:
        prev_abs['title'] = ensure_tts_title(prev_abs.get('title') or manifest.get('title'))
        prev_abs['authors'] = abs_metadata._split_authors(clean_author)
        tags_list = [str(t).strip() for t in (prev_abs.get('tags') or []) if str(t).strip()]
        seen_t = {t.lower() for t in tags_list}
        for req in ('Bookdozer', 'TTS'):
            if req.lower() not in seen_t:
                tags_list.insert(0, req)
                seen_t.add(req.lower())
        prev_abs['tags'] = tags_list[:20]
        genres_list = [str(g).strip() for g in (prev_abs.get('genres') or []) if str(g).strip()]
        if not any(g.lower() == 'tts' for g in genres_list):
            genres_list.insert(0, 'TTS')
        prev_abs['genres'] = genres_list[:8]
        if not prev_abs.get('narrators'):
            prev_abs['narrators'] = [abs_metadata.narrator_display(manifest, short=False)]
        (stage / 'metadata.json').write_text(json.dumps(prev_abs, ensure_ascii=False, indent=2), encoding='utf-8')
    else:
        abs_metadata.write_abs_metadata(stage / 'metadata.json', manifest)
    extras = ['metadata.json']
    has_mp3_tracks = any(str(tr.get('file', '')).lower().endswith('.mp3') for tr in manifest['tracks'])
    # Never publish a redundant .m4b alongside chapter .mp3 tracks by default — doing so
    # doubles the book inside Plex/Audiobookshelf and can split un-retagged M4Bs into a
    # second non-[TTS] album.
    should_copy_m4b = (
        bool(manifest.get('m4b_file'))
        and (bundle_dir / manifest['m4b_file']).is_file()
        and (publish_m4b or not has_mp3_tracks)
    )
    if should_copy_m4b:
        dst_m4b = stage / manifest['m4b_file']
        shutil.copy2(bundle_dir / manifest['m4b_file'], dst_m4b)
        try:
            from mutagen.mp4 import MP4
            mp4 = MP4(str(dst_m4b))
            mp4['\xa9nam'] = [clean_album]
            mp4['\xa9alb'] = [clean_album]
            mp4['\xa9ART'] = [clean_author]
            mp4['aART'] = [clean_author]
            mp4['\xa9wrt'] = [narrator_short]
            mp4['\xa9gen'] = ['Audiobook; TTS']
            mp4['\xa9grp'] = ['TTS Generated']
            mp4.save()
            manifest['m4b_sha256'] = retention.digest(dst_m4b)
            (stage / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception:
            logging.warning('Could not backfill TTS MP4 tags on %s', dst_m4b.name, exc_info=True)
        extras.append(manifest['m4b_file'])
    elif manifest.get('m4b_file'):
        manifest.pop('m4b_file', None)
        manifest.pop('m4b_sha256', None)
        (stage / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')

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
