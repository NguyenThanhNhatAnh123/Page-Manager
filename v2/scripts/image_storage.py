"""Offline migration of private Page images, preserving content IDs and retention dates."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from uuid import UUID, uuid4

from dotenv import dotenv_values
import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / 'meta-page-manager/backend'))
from worker.page_images import MIMES, MAX_IMAGE_BYTES
from worker.video_library import assert_directory

IMAGE = re.compile(r'([a-f0-9]{64})(?:\.pinned)?\.(?:png|jpg)')
OWNER = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
MARKER = '.pagemanager-image-root'


def checked_image(path, *, original_name=None):
    info = path.lstat()
    name = original_name or path.name
    match = IMAGE.fullmatch(name)
    if (not match or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
            or not 0 < info.st_size <= MAX_IMAGE_BYTES):
        raise ValueError('Unexpected or unsafe image file')
    digest = hashlib.sha256(MIMES[Path(name).suffix].encode() + b'\0')
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != match[1]:
        raise ValueError('Image content does not match its original ID')
    return info


def inventory(root, *, target=False):
    result = {}
    for owner in assert_directory(root).iterdir():
        if not OWNER.fullmatch(owner.name):
            if target and owner.name != MARKER:
                raise ValueError('Unexpected entry in image destination')
            continue
        folder = assert_directory(owner) / 'page-image-cache'
        if not folder.exists() and not folder.is_symlink() and not folder.is_junction():
            continue
        for image in assert_directory(folder).iterdir():
            info = checked_image(image)
            key = image.relative_to(root).as_posix()
            result[key] = [info.st_size, info.st_mtime_ns]
    return result


def transfer(source, target):
    source, target = assert_directory(source), assert_directory(target)
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError('Image source and destination overlap')
    expected = inventory(source)
    copied = inventory(target, target=True)
    if copied.keys() - expected.keys():
        raise ValueError('Destination contains additional images')
    for name, metadata in expected.items():
        original, dest = source / name, target / name
        if name in copied:
            if copied[name] != metadata:
                raise ValueError('Existing image differs from the source')
            continue
        dest.parent.parent.mkdir(exist_ok=True)
        assert_directory(dest.parent.parent)
        dest.parent.mkdir(exist_ok=True)
        assert_directory(dest.parent)
        temporary = dest.with_name('.' + uuid4().hex + '.copy')
        with temporary.open('xb') as output:
            try:
                with original.open('rb') as incoming:
                    shutil.copyfileobj(incoming, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            except BaseException:
                output.close()
                temporary.unlink()
                raise
        try:
            checked_image(temporary, original_name=dest.name)
            os.utime(temporary, ns=(metadata[1], metadata[1]))
            if dest.exists() or dest.is_symlink():
                raise ValueError('Destination changed during migration')
            temporary.rename(dest)
        finally:
            temporary.unlink(missing_ok=True)
    if inventory(target, target=True) != expected:
        raise ValueError('Migrated image IDs, lengths or timestamps differ')
    return expected


def verify_or_cleanup(source, target, expected, cleanup=False):
    if source.resolve().is_relative_to(target.resolve()) or target.resolve().is_relative_to(source.resolve()):
        raise ValueError('Image source and destination overlap')
    if inventory(target, target=True) != expected:
        raise ValueError('Image destination differs from migration manifest')
    originals = inventory(source)
    if (not cleanup and originals != expected) or any(expected.get(k) != v for k, v in originals.items()):
        raise ValueError('Source changed since copy')
    if cleanup:
        # Both trees were verified with the runtime under maintenance. Only
        # verified individual images in an exact UUID/Page-cache folder qualify.
        for name in originals:
            path = source / name
            assert_directory(path.parent)
            path.unlink()


def wait_idle(dsn, video_root):
    quiet = 0
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        with psycopg.connect(dsn, connect_timeout=5, options='-c default_transaction_read_only=on -c statement_timeout=10000') as db:
            users = db.execute('SELECT id FROM public.pm_users').fetchall()
            active = 0
            for (owner,) in users:
                jobs = sql.Identifier('w_' + UUID(str(owner)).hex, 'reel_jobs')
                active += db.execute(sql.SQL("SELECT count(*) FROM {} WHERE status IN ('starting','uploading','processing','publishing','verifying')").format(jobs)).fetchone()[0]
        uploading = any(Path(video_root).glob('*/reel-assets/.*.upload'))
        quiet = quiet + 1 if not active and not uploading else 0
        if quiet >= 2:
            return
        time.sleep(5)
    raise TimeoutError('Image storage migration postponed while jobs or uploads are active')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['drain', 'switch', 'verify', 'cleanup', 'wait-idle'])
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--destination', type=Path)
    p.add_argument('--journal', type=Path)
    args = p.parse_args()
    cfg = dotenv_values(args.config)
    if not cfg.get('PM_VIDEO_MAINTENANCE_FILE') or not Path(cfg['PM_VIDEO_MAINTENANCE_FILE']).is_file():
        raise ValueError('Runtime maintenance required')
    source = assert_directory(cfg['PM_DATA_DIR'])
    if args.action == 'wait-idle':
        wait_idle(cfg['DATABASE_URL'], cfg.get('PM_VIDEO_DIR') or source)
        return
    if not args.destination or not args.journal:
        p.error('Image migration requires --destination and --journal')
    dest = assert_directory(args.destination)
    marker = dest / MARKER
    if marker.is_symlink() or not marker.is_file() or marker.read_text(encoding='utf-8-sig') != 'PageManager private image storage':
        raise ValueError('Private image destination required')
    if args.action == 'drain':
        wait_idle(cfg['DATABASE_URL'], cfg.get('PM_VIDEO_DIR') or source)
        return
    if args.action == 'switch':
        if 'PM_IMAGE_DIR' in cfg:
            raise ValueError('Existing image root requires a separately planned migration')
        items = transfer(source, dest)
        with args.journal.open('x', encoding='utf-8') as out:
            json.dump(items, out)
        with args.config.open('ab') as out:
            out.write(('\r\nPM_IMAGE_DIR=' + dest.as_posix() + '\r\n').encode('utf-8'))
            out.flush()
            os.fsync(out.fileno())
    else:
        if Path(cfg.get('PM_IMAGE_DIR', '')) != dest:
            raise ValueError('Runtime configuration does not use the verified destination')
        items = json.loads(args.journal.read_text(encoding='utf-8'))
        verify_or_cleanup(source, dest, items, cleanup=args.action == 'cleanup')
    print(json.dumps(dict(action=args.action, images=len(items), bytes=sum(x[0] for x in items.values()))))


if __name__ == '__main__':
    main()
