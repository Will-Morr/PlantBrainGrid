"""Check replay-free ancestry resolution at archived branch points."""

from hashlib import sha256

import pytest

from tools.run_history import history_checkpoints


def write_checkpoint(run, tick, contents):
    path = run / "sim_backup" / f"{tick:016d}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def record_handoff(parent, child, tick, contents):
    save = f"{tick:016d}"
    archive = child / "archive"
    archive.mkdir(parents=True)
    (archive / "handover.log").write_text(
        f"Verifying requested durable checkpoint /prior/checkout/{parent.name}/sim_backup/{save} at now\n"
        f"Final durable checkpoint {save}: {sha256(contents).hexdigest()}\n"
    )


def test_historical_sources_follow_branch_not_parent_tail(tmp_path):
    root, transient, child = (tmp_path / name for name in ("root", "transient", "child"))
    founder = write_checkpoint(root, 0, b"founder")
    write_checkpoint(root, 500, b"copied")
    write_checkpoint(root, 550, b"abandoned continuation")
    write_checkpoint(transient, 500, b"copied")
    write_checkpoint(transient, 700, b"other branch")
    boundary = write_checkpoint(child, 500, b"copied")
    current = write_checkpoint(child, 800, b"current")
    record_handoff(root, transient, 500, b"copied")
    record_handoff(transient, child, 500, b"copied")
    assert list(history_checkpoints(child).values()) == [founder, boundary, current]
    assert list(history_checkpoints(child, through_tick=750).values()) == [founder, boundary]

    boundary.rename(child / "archive/handover.pbgs")
    assert list(history_checkpoints(child).values()) == [
        founder, child / "archive/handover.pbgs", current,
    ]


def test_mismatched_handoff_is_rejected(tmp_path):
    root, child = (tmp_path / name for name in ("root", "child"))
    write_checkpoint(root, 500, b"actual")
    write_checkpoint(child, 500, b"wrong")
    record_handoff(root, child, 500, b"actual")
    with pytest.raises(ValueError, match="does not match"):
        history_checkpoints(child)


def test_animation_pairs_archived_and_live_checkpoints_with_its_lineage(tmp_path):
    pytest.importorskip("scipy")
    from tools.species_animation import cached_checkpoints

    root, child = (tmp_path / name for name in ("root", "child"))
    founder = write_checkpoint(root, 0, b"founder")
    earlier = root / "sim_backup_earlier"
    earlier.mkdir()
    archived_founder = founder.rename(earlier / founder.name)
    write_checkpoint(root, 500, b"shared")
    write_checkpoint(root, 750, b"abandoned")
    record_handoff(root, child, 500, b"shared")
    boundary = child / "archive" / "handover.pbgs"
    boundary.write_bytes(b"shared")
    live = write_checkpoint(child, 1000, b"live")
    write_checkpoint(child, 1250, b"no matching lineage")
    cache = child / "analysis" / "lineage"
    cache.mkdir(parents=True)
    for tick in (0, 500, 750, 1000):
        (cache / f"{tick}.npz").touch()

    assert cached_checkpoints(child, cache, 0, None) == {
        0: archived_founder, 500: boundary, 1000: live,
    }
    assert cached_checkpoints(child, cache, 1, 999) == {500: boundary}
    archived = child / "sim_backup_earlier"
    archived.mkdir()
    live.rename(archived / live.name)
    assert cached_checkpoints(child, cache, 0, None)[1000] == archived / live.name


def test_overview_uses_saved_bodies_for_unreplayed_history(tmp_path, monkeypatch):
    import os
    import time
    from types import SimpleNamespace

    pytest.importorskip("pyarrow")
    from tools import generate_overview as overview

    root, child = (tmp_path / name for name in ("root", "child"))
    first = write_checkpoint(root, 0, b"founder")
    earlier = root / "sim_backup_earlier"
    earlier.mkdir()
    first = first.rename(earlier / first.name)
    write_checkpoint(root, 500_000, b"shared")
    last = write_checkpoint(child, 500_000, b"shared")
    record_handoff(root, child, 500_000, b"shared")
    for path in (first, last):
        old = time.time() - 30
        os.utime(path, (old, old))

    def load(path):
        reads.append(path)
        plants = [SimpleNamespace(id=lambda i=i: i,
                                  brain=lambda: SimpleNamespace(memory=lambda: bytes(1024)),
                                  primary_position=lambda: (0, 0), cells=lambda: [])
                  for i in range(12)]
        return SimpleNamespace(plants=lambda: plants), {}

    reads = []
    monkeypatch.setattr(overview, "load_snapshot", load)
    monkeypatch.setattr(overview, "_has_replay", lambda _: False)
    rows = overview.checkpoint_lineage(str(child), None, 10, 0, 1000, .5, 300)

    assert reads == [str(first), str(last)]
    assert [row["tick"] for row in rows] == [0, 500_000]
    assert [row["bodies"][0]["note"] for row in rows] == ["saved bodies"] * 2
    assert not (root / "analysis").exists()
