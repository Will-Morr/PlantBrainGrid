"""Keep historical lineage labels tied to the requested grouping method."""

import json
from pathlib import Path

import numpy as np
import pytest


def test_thinned_snapshots_recluster_in_separate_lineage_caches(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    pytest.importorskip("matplotlib")
    pytest.importorskip("scipy")
    from tools import generate_overview as overview

    archive = tmp_path / "analysis" / "lineage"
    archive.mkdir(parents=True)
    old_labels = np.zeros(28, dtype=int)
    genomes = np.repeat([[0] * 64, [8] * 64], 14, axis=0).astype(np.uint8)
    for tick in (1_000_000, 2_000_000):
        np.savez_compressed(
            archive / f"{tick}.npz", ids=np.arange(28), genomes=genomes,
            total=56, labels=old_labels, version=2,
        )
    legacy_path = archive / "1000000.npz"
    legacy_bytes = legacy_path.read_bytes()

    monkeypatch.setattr(overview, "founder_node", lambda _: None)
    monkeypatch.setattr(overview, "_has_replay", lambda _: False)

    def run(resolution, threshold):
        return overview.checkpoint_lineage(
            str(tmp_path), threshold, 10, 0, 1000, 0.5, 300,
            resolution=resolution, through_tick=1_000_000,
        )

    fine = run("fine", 1)
    coarse = run("coarse", 64)
    assert len(fine) == len(coarse) == 1
    assert fine[0]["tick"] == coarse[0]["tick"] == 1_000_000
    assert fine[0]["estimated"] and coarse[0]["estimated"]
    assert fine[0]["sizes"] == [28, 28]
    assert coarse[0]["sizes"] == [56]
    assert legacy_path.read_bytes() == legacy_bytes

    for resolution, threshold in (("fine", 1), ("coarse", 64)):
        directory = Path(overview.lineage_cache_directory(
            str(tmp_path), threshold, resolution=resolution
        ))
        assert {file.name for file in directory.iterdir()} == {"1000000.npz"}
        with np.load(directory / "1000000.npz", allow_pickle=False) as cached:
            settings = json.loads(str(cached["settings"]))
            assert settings["resolution"] == resolution
            assert settings["threshold"] == threshold


def test_lineage_replaces_estimate_when_snapshot_returns(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    pytest.importorskip("matplotlib")
    pytest.importorskip("scipy")
    from types import SimpleNamespace
    import os
    import time

    from tools import generate_overview as overview

    archive = tmp_path / "analysis" / "lineage"
    archive.mkdir(parents=True)
    tick = 1_000_000
    genomes = np.repeat([[0] * 64, [8] * 64], 14, axis=0).astype(np.uint8)
    np.savez_compressed(archive / f"{tick}.npz", ids=np.arange(28),
                        genomes=genomes, total=56)
    monkeypatch.setattr(overview, "founder_node", lambda _: None)
    monkeypatch.setattr(overview, "_has_replay", lambda _: False)

    def run():
        return overview.checkpoint_lineage(
            str(tmp_path), 1, 4, 0, 1000, .5, 300, max_plants=24,
        )

    assert run()[0]["estimated"]
    directory = Path(overview.lineage_cache_directory(
        str(tmp_path), 1, 4, max_plants=24,
    ))
    assert directory != Path(overview.lineage_cache_directory(str(tmp_path), 1, 4))
    with np.load(directory / f"{tick}.npz", allow_pickle=False) as cached:
        assert json.loads(str(cached["settings"]))["max_plants"] == 24
    snapshot = tmp_path / "sim_backup" / f"{tick:016d}"
    snapshot.parent.mkdir()
    snapshot.touch()
    old_time = time.time() - 20
    os.utime(snapshot, (old_time, old_time))
    plants = [
        SimpleNamespace(id=lambda i=i: i, brain=lambda g=g: SimpleNamespace(memory=lambda: g))
        for i, g in enumerate(np.repeat(genomes, 2, axis=0))
    ]
    monkeypatch.setattr(overview, "load_snapshot", lambda _: (
        SimpleNamespace(plants=lambda: plants), None,
    ))
    monkeypatch.setattr(overview, "_has_replay", lambda _: True)
    monkeypatch.setattr(overview, "_species_bodies", lambda *args: [None, None])
    result = run()
    assert not result[0]["estimated"]
    assert result[0]["sizes"] == [28, 28]
    with np.load(directory / f"{tick}.npz", allow_pickle=False) as cached:
        assert len(cached["member_ids"]) == 56
