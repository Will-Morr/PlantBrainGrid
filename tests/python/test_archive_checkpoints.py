"""Exercise checkpoint retention and failure recovery without touching a live run."""

import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import archive_checkpoints as archiver


@pytest.fixture
def directories(tmp_path, monkeypatch):
    mount = tmp_path / 'hdd'
    mount.mkdir()
    monkeypatch.setattr(Path, 'is_mount', lambda path: path == mount)
    run = tmp_path / 'run'
    local = run / 'sim_backup'
    local.mkdir(parents=True)
    return local, mount / 'run' / 'sim_backup_earlier', mount


def _pass(directories, keep=20):
    local, archive, mount = directories
    return archiver.archive_checkpoints(local.parent, archive, keep=keep, mount_point=mount)


def test_archives_every_older_checkpoint_and_keeps_latest_twenty(directories):
    local, archive, _ = directories
    ticks = [0, 5000, *range(10000, 250000, 10000)]
    names = [f'{tick:016d}' for tick in ticks]
    for name in names:
        (local / name).write_bytes(name.encode())
    hidden = local / '.0000000000250000.tmp'
    hidden.touch()
    (local / '42').mkdir()
    (local / '43').symlink_to(hidden)

    assert _pass(directories) == len(names) - 20
    assert sorted(path.name for path in archive.iterdir()) == names[:-20]
    assert (local.parent / 'sim_backup_earlier').resolve() == archive
    for name in names[:-20]:
        assert (archive / name).read_bytes() == name.encode()
        assert not (local / name).exists()
    for name in names[-20:]:
        assert (local / name).read_bytes() == name.encode()
    assert hidden.exists()
    assert (local / '42').is_dir()
    assert (local / '43').is_symlink()
    assert _pass(directories) == 0


def test_mismatched_archive_is_never_overwritten(directories):
    local, archive, _ = directories
    (local / '2').write_bytes(b'two')
    (local / '10').write_bytes(b'ten')
    archive.mkdir(parents=True)
    (archive / '2').write_bytes(b'different')

    with pytest.raises(RuntimeError, match='differs'):
        _pass(directories, keep=1)
    assert (local / '2').read_bytes() == b'two'
    assert (archive / '2').read_bytes() == b'different'

    (archive / '2').write_bytes(b'two')
    assert _pass(directories, keep=1) == 1
    assert not (local / '2').exists()
    assert (local / '10').exists()


def test_refuses_unmounted_destination(directories, monkeypatch):
    local, archive, _ = directories
    (local / '0').write_bytes(b'initial')
    (local / '5').write_bytes(b'early')
    monkeypatch.setattr(Path, 'is_mount', lambda path: False)
    with pytest.raises(RuntimeError, match='mount is missing'):
        _pass(directories, keep=1)
    assert (local / '0').read_bytes() == b'initial'
    assert not archive.parent.exists()
    assert not (local.parent / 'sim_backup_earlier').is_symlink()


def test_failed_publication_leaves_local_checkpoint(directories, monkeypatch):
    local, archive, _ = directories
    (local / '0').write_bytes(b'initial')
    (local / '5').write_bytes(b'early')

    def fail_link(*args, **kwargs):
        raise OSError('disk full')

    monkeypatch.setattr(os, 'link', fail_link)
    with pytest.raises(OSError, match='disk full'):
        _pass(directories, keep=1)
    assert (local / '0').read_bytes() == b'initial'
    assert list(archive.iterdir()) == []
