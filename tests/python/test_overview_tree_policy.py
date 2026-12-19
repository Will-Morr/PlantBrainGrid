import pytest

from tools import run_analysis_skill as skill


@pytest.mark.parametrize("previous_policy", [None, "show-all-checkpoints-v1"])
def test_overview_cache_rebuilds_without_replacing_historical_report(tmp_path, previous_policy):
    tick, method = 250_000, "local-stability-v3"

    def make_report(directory, policy):
        directory.mkdir()
        images = directory / "images"
        images.mkdir()
        lines = [
            f"| Snapshot tick | {tick:,} |",
            "| Species resolution | Fine genome groups |",
            f"| Species method | {method} |",
            "| Checkpoint history | verified-handoffs-v1 |",
            f"| Death report | {skill.DEATH_FORMAT} |",
            f"| Death attribution | {skill.EXACT} |",
        ]
        if policy:
            lines.append(f"| Tree policy | {policy} |")
            lines.append("| Tree rows | compact |")
        for name in ("world_map", "population", "species_map", *skill.OVERVIEW_MAPS):
            (images / f"{name}.png").write_bytes(name.encode())
            lines.append(f"![{name}](images/{name}.png)")
        report = directory / "overview.md"
        report.write_text("\n".join(lines))
        return report

    old = make_report(tmp_path / "report", previous_policy)
    original = old.read_bytes()
    (old.parent / "analysis.md").write_text("Preserve this interpretation.")

    def build(directory):
        make_report(directory, skill.OVERVIEW_TREE_POLICY)

    fresh, status = skill.publish_report("overview", tmp_path, tick, method, build)
    assert status == "generated"
    assert fresh.name.startswith("report-regenerated-")
    assert old.read_bytes() == original
    assert (old.parent / "analysis.md").read_text() == "Preserve this interpretation."
    assert skill.valid_overview(fresh, tick, method)

    def unexpected_rebuild(_):
        pytest.fail("Matching report should be reused")

    assert skill.publish_report("overview", tmp_path, tick, method, unexpected_rebuild) == (fresh, "reused")


def test_overview_svg_prunes_only_historical_offshoot_card_and_edge(tmp_path):
    from types import SimpleNamespace
    import xml.etree.ElementTree as ET

    numpy = pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    pytest.importorskip("matplotlib")
    from tools.generate_overview import TREE_PRUNING_POLICY, plot_tree_of_life

    assert TREE_PRUNING_POLICY == skill.OVERVIEW_TREE_POLICY

    size_rows = [[50], [18, 21, 16], [30, 35]]
    lineage = [
        {"tick": 250_000 * row, "sizes": sizes, "bodies": [],
         "genomes": [numpy.zeros((1, 16), dtype=numpy.uint8) for _ in sizes]}
        for row, sizes in enumerate(size_rows)
    ]
    parents = {(1, 0): (0, 0), (1, 1): (0, 0), (1, 2): (0, 0), (2, 0): (1, 0), (2, 1): (1, 2)}
    similarities = {node: 12.0 for node in parents}
    colors = {(row, rank): SimpleNamespace(matplotlib="#11AA33")
              for row, sizes in enumerate(size_rows) for rank in range(len(sizes))}

    def draw(show_dead_ends=False):
        _, shared = plot_tree_of_life(
            lineage, str(tmp_path), color_assignment=(parents, similarities, colors),
            show_dead_ends=show_dead_ends,
        )
        ids = {element.get("id") for element in ET.parse(tmp_path / "tree_of_life.svg").iter()}
        return ids, shared

    pruned, shared = draw()
    full, shared_full = draw(show_dead_ends=True)
    assert "node-1-2" in full and "node-1-2" not in pruned
    assert "branch-0-1-1-2" in full and "branch-0-1-1-2" not in pruned
    assert {"node-1-3", "node-2-1", "node-2-2", "branch-1-3-2-2"} <= pruned
    assert len(shared_full) == len(shared) + 1


def test_full_history_keeps_observed_empty_rows_separate_from_animation(tmp_path):
    numpy = pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    pytest.importorskip("matplotlib")
    from tools.generate_overview import checkpoint_colors, read_lineage_rows

    for tick, sizes in [(0, [1]), (1_000_000, []), (2_000_000, [1])]:
        numpy.savez_compressed(
            tmp_path / f"{tick}.npz", sizes=numpy.array(sizes),
            labels=numpy.array([0] if sizes else [-1]), genomes=numpy.zeros((1, 16), dtype=numpy.uint8),
        )
    history = read_lineage_rows(tmp_path, tmp_path, full_history=True)
    assert [row["tick"] for row in history] == [0, 1_000_000, 2_000_000]
    assert checkpoint_colors(history)[0] == {}
    animation = read_lineage_rows(tmp_path, tmp_path)
    assert [row["tick"] for row in animation] == [0, 2_000_000]


def test_compact_tree_protects_branches_seen_in_unshown_saves(tmp_path):
    from types import SimpleNamespace
    import xml.etree.ElementTree as ET

    numpy = pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    pytest.importorskip("matplotlib")
    from tools.generate_overview import lineage_display_rows, plot_tree_of_life

    size_rows = [[50], [40], [10, 20, 30], [20, 40], [50]]
    lineage = [
        {"tick": 250_000 * i, "sizes": sizes, "bodies": [],
         "genomes": [numpy.zeros((1, 16), dtype=numpy.uint8) for _ in sizes]}
        for i, sizes in enumerate(size_rows)
    ]
    parents = {(1, 0): (0, 0), (2, 0): (1, 0), (2, 1): (1, 0), (2, 2): (1, 0),
               (3, 0): (2, 1), (3, 1): (2, 2), (4, 0): (3, 1)}
    similarities = dict.fromkeys(parents, 16)
    colors = {(row, rank): SimpleNamespace(matplotlib="#11AA33")
              for row, sizes in enumerate(size_rows) for rank in range(len(sizes))}

    assert lineage_display_rows(lineage) == [0, 2, 4]
    plot_tree_of_life(lineage, str(tmp_path), color_assignment=(parents, similarities, colors),
                      compact=True)
    ids = {element.get("id") for element in ET.parse(tmp_path / "tree_of_life.svg").iter()}
    assert {"node-0-1", "node-2-2", "node-2-3", "node-4-1", "branch-2-3-4-1"} <= ids
    assert {"node-1-1", "node-2-1", "node-3-1", "branch-2-2-4-1"}.isdisjoint(ids)
