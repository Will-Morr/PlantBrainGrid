"""Check incremental animation renders, checkpoint identity, and output validation."""

from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3

import numpy as np
from PIL import Image
import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("scipy")
from tools import species_animation as animation


@pytest.fixture
def fake_animation(monkeypatch):
    loaded = []
    hashed = []
    real_hash = animation.sha256_file

    def load(args):
        path = Path(args[0])
        tick, shade = map(int, path.read_text().split())
        loaded.append(tick)
        xy = np.array([0, 1])
        ids = np.array([3, 5])
        genomes = np.full((2, 8), shade, dtype=np.uint8)
        return tick, xy, xy, ids, genomes, 2, 2, np.array([[0, -1], [-1, 1]])

    def digest(path):
        hashed.append(path)
        return real_hash(path)

    monkeypatch.setattr(animation, "_load_frame", load)
    monkeypatch.setattr(animation, "sha256_file", digest)
    return loaded, hashed


def checkpoint(run, tick, *, shade=0):
    path = run / "sim_backup" / f"{tick:016d}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{tick} {shade}")
    lineage(run, tick)
    return path


def lineage(run, tick, *, labels=(0, 1), bodies="[]"):
    directory = run / "lineage"
    directory.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(directory / f"{tick}.npz", labels=labels, ids=[3, 5],
                        genomes=np.array([[0] * 8, [255] * 8], dtype=np.uint8), bodies=bodies)


def generate(run, *, until, output=None, **options):
    return animation.generate_animation(
        run, output or run / "animation", lineage_dir=run / "lineage", until=until,
        require_until=True, scale=1, mp4_only=False, **options,
    )


def test_incremental_movie_reuses_frames_and_handles_archive_moves(tmp_path, fake_animation):
    run = tmp_path / "run"
    first = checkpoint(run, 0)
    checkpoint(run, 25_000)
    loaded, hashed = fake_animation
    assert generate(run, until=25_000) == "generated"
    assert loaded == [0, 25_000]
    assert len(hashed) == 2
    gif = run / "animation.gif"
    stat = gif.stat()
    assert generate(run, until=25_000) == "reused"
    assert gif.stat().st_ino == stat.st_ino
    assert len(hashed) == 2

    earlier = run / "sim_backup_earlier"
    earlier.mkdir()
    shutil.copyfile(first, earlier / first.name)
    first.unlink()
    checkpoint(run, 50_000)
    with pytest.raises(ValueError, match="exact|at tick"):
        generate(run, until=51_000)
    assert generate(run, until=50_000) == "generated"
    assert loaded == [0, 25_000, 50_000]
    assert hashed[-2:] == [earlier / first.name, run / "sim_backup" / f"{50_000:016d}"]
    with Image.open(gif) as frames:
        assert frames.n_frames == 3
        for number in range(frames.n_frames):
            frames.seek(number)
            frames.load()

    lineage(run, 25_000, bodies='["body-only change"]')
    assert generate(run, until=50_000) == "reused"
    lineage(run, 50_000, labels=(1, 0))
    assert generate(run, until=50_000) == "generated"
    assert loaded == [0, 25_000, 50_000, 50_000]
    gif.write_bytes(b"wrong")
    assert generate(run, until=50_000) == "generated"
    assert loaded == [0, 25_000, 50_000, 50_000]
    checkpoint(run, 50_000, shade=1)
    assert generate(run, until=50_000) == "generated"
    assert loaded[-2:] == [50_000, 50_000]


def test_verified_handoff_reuses_ancestor_and_boundary_frames(tmp_path, fake_animation):
    parent, child = tmp_path / "parent", tmp_path / "child"
    checkpoint(parent, 0)
    checkpoint(parent, 25_000)
    checkpoint(parent, 50_000)
    assert generate(parent, until=50_000) == "generated"
    child_boundary = checkpoint(child, 25_000)
    checkpoint(child, 75_000)
    lineage(child, 0, bodies='["inherited body"]')
    record = child / "archive" / "handover.log"
    record.parent.mkdir()
    digest = sha256(child_boundary.read_bytes()).hexdigest()
    record.write_text(
        f"Verifying requested durable checkpoint /old/{parent.name}/sim_backup/{child_boundary.name} at now\n"
        f"Final durable checkpoint {child_boundary.name}: {digest}\n"
    )
    assert generate(child, until=75_000) == "generated"
    loaded, hashed = fake_animation
    assert loaded == [0, 25_000, 50_000, 75_000]
    hashed.clear()
    assert generate(child, until=75_000) == "reused"
    assert hashed == []
    child_boundary.write_text("25000 1")
    with pytest.raises(ValueError, match="does not match"):
        generate(child, until=75_000)


def test_cached_lineage_uses_shared_palette_without_reloading_old_genomes(tmp_path, monkeypatch):
    run = tmp_path / "run"
    checkpoint(run, 0)
    checkpoint(run, 25_000)
    checkpoint(run, 50_000)
    directory = run / "lineage"
    expected = animation.animation_colors(run, directory, 50_000, all_checkpoints=True)
    with sqlite3.connect(":memory:") as index:
        cache = animation.AnimationCache(tmp_path, index)
        assert animation.animation_colors(
            run, directory, 50_000, all_checkpoints=True, cache=cache,
        ) == expected

        def unexpected_load(*args, **kwargs):
            pytest.fail("warm color rows should not reload old lineage arrays")

        monkeypatch.setattr(animation.np, "load", unexpected_load)
        assert animation.animation_colors(
            run, directory, 50_000, all_checkpoints=True, cache=cache,
        ) == expected
