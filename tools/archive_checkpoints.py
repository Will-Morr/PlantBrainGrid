#!/usr/bin/env python3
"""Keep recent simulation checkpoints locally and archive older saves to a mounted disk."""

import argparse
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile


MOUNT_POINT = Path('/~/hdd')
CHECKPOINT_NAME = re.compile(r'[0-9]+')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY


def _signature(status):
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def _verify_mount(mount, status):
    if not mount.is_mount() or _signature(mount.stat())[:2] != _signature(status)[:2]:
        raise RuntimeError(f'Archive mount is missing or has changed: {mount}')


def _open_checkpoint(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    checkpoint = os.fdopen(fd, 'rb')
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode) or not status.st_size:
            raise RuntimeError(f'Expected a nonempty regular checkpoint: {path}')
    except BaseException:
        checkpoint.close()
        raise
    return checkpoint


def _digest(checkpoint):
    checkpoint.seek(0)
    digest = sha256()
    for block in iter(lambda: checkpoint.read(1024 * 1024), b''):
        digest.update(block)
    return digest.digest()


def _archive_one(source, destination, archive_fd, verify_mount):
    temporary = None
    try:
        with _open_checkpoint(source) as original:
            original_signature = _signature(os.fstat(original.fileno()))
            expected = _digest(original)
            if not os.path.lexists(destination):
                with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.checkpoint-',
                                                 delete=False) as output:
                    temporary = Path(output.name)
                    original.seek(0)
                    shutil.copyfileobj(original, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                with _open_checkpoint(temporary) as copied:
                    if _digest(copied) != expected:
                        raise RuntimeError(f'Checkpoint copy failed verification: {source}')
                verify_mount()
                # Same-directory hard links publish atomically and reject collisions.
                os.link(temporary, destination)
                temporary.unlink()
                temporary = None

            with _open_checkpoint(destination) as archived:
                archived_signature = _signature(os.fstat(archived.fileno()))
                if _digest(archived) != expected:
                    raise RuntimeError(f'Archive checkpoint differs from local checkpoint: {destination}')
                # Also make an existing matching file durable after an interrupted pass.
                os.fsync(archived.fileno())
            os.fsync(archive_fd)
            verify_mount()
            if _signature(destination.lstat()) != archived_signature:
                raise RuntimeError(f'Archive checkpoint changed during verification: {destination}')
            if _signature(source.lstat()) != original_signature:
                raise RuntimeError(f'Local checkpoint changed during verification: {source}')
            source.unlink()
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _mkdir_durable(directory, mount):
    if directory == mount:
        return
    _mkdir_durable(directory.parent, mount)
    directory.mkdir(exist_ok=True)
    parent_fd = os.open(directory.parent, DIRECTORY_FLAGS)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def archive_checkpoints(run_dir, archive_dir, *, keep=20, mount_point=MOUNT_POINT):
    if keep < 1:
        raise ValueError('Keep at least one local checkpoint for resume')
    run_dir = run_dir.resolve(strict=True)
    mount = mount_point.resolve(strict=True)
    archive_dir = archive_dir.resolve()
    if not archive_dir.is_relative_to(mount) or archive_dir == mount:
        raise ValueError(f'Archive directory must be below the mount point: {mount}')
    if run_dir == archive_dir or run_dir.is_relative_to(archive_dir) or archive_dir.is_relative_to(run_dir):
        raise ValueError('Run and archive directories must be separate')

    mount_fd = os.open(mount, DIRECTORY_FLAGS)
    try:
        mount_status = os.fstat(mount_fd)

        def verify_mount():
            _verify_mount(mount, mount_status)

        verify_mount()
        local_dir = run_dir / 'sim_backup'
        local_fd = os.open(local_dir, DIRECTORY_FLAGS | os.O_NOFOLLOW)
        try:
            fcntl.flock(local_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            link = run_dir / 'sim_backup_earlier'
            if os.path.lexists(link) and (
                not link.is_symlink() or link.resolve() != archive_dir
            ):
                raise RuntimeError(f'Existing checkpoint archive points elsewhere: {link}')
            _mkdir_durable(archive_dir, mount)
            archive_fd = os.open(archive_dir, DIRECTORY_FLAGS | os.O_NOFOLLOW)
            try:
                if os.fstat(archive_fd).st_dev != mount_status.st_dev:
                    raise RuntimeError(f'Archive directory is on another filesystem: {archive_dir}')
                if not link.is_symlink():
                    link.symlink_to(archive_dir, target_is_directory=True)
                    run_fd = os.open(run_dir, DIRECTORY_FLAGS)
                    try:
                        os.fsync(run_fd)
                    finally:
                        os.close(run_fd)
                # The simulator writes to hidden temporary paths then renames on completion.
                checkpoints = sorted(
                    (path for path in local_dir.iterdir()
                     if CHECKPOINT_NAME.fullmatch(path.name) and stat.S_ISREG(path.lstat().st_mode)),
                    key=lambda path: (int(path.name), path.name),
                )
                for source in checkpoints[:-keep]:
                    _archive_one(source, archive_dir / source.name, archive_fd, verify_mount)
                    os.fsync(local_fd)
                    print(f'Archived {source.name}', flush=True)
                return max(0, len(checkpoints) - keep)
            finally:
                os.close(archive_fd)
        finally:
            os.close(local_fd)
    finally:
        os.close(mount_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, required=True)
    parser.add_argument('--archive-dir', type=Path, required=True)
    parser.add_argument('--keep', type=int, default=20)
    parser.add_argument('--mount-point', type=Path, default=MOUNT_POINT)
    arguments = parser.parse_args()
    try:
        archive_checkpoints(arguments.run_dir, arguments.archive_dir, keep=arguments.keep,
                            mount_point=arguments.mount_point)
    except (OSError, RuntimeError, ValueError) as error:
        print(f'Checkpoint archiving failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
