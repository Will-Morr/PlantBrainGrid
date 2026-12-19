import itertools
import math

import pytest

pytest.importorskip("scipy")

from tools.tree_layout import checkpoint_routes, checkpoint_x, planar_snapshot_links, single_checkpoint_offshoots


def _crosses(x, first, second):
    a, b = first
    c, d = second
    return (x[a] - x[c]) * (x[b] - x[d]) < 0


def test_pruning_preserves_latest_and_multicheckpoint_extinction():
    layers = [
        ["root", "unsplit_root"],
        ["main", "offshoot", "long", "unlinked", "unsplit_final"],
        ["main_2", "long_final"],
        ["latest_a", "latest_b"],
    ]
    parents = {
        "main": "root", "offshoot": "root", "long": "root",
        "unsplit_final": "unsplit_root", "main_2": "main", "long_final": "long",
        "latest_a": "main_2", "latest_b": "main_2",
    }
    sizes = {node: 20 for layer in layers for node in layer}
    assert single_checkpoint_offshoots(layers, parents, sizes) == {"offshoot"}
    assert "offshoot" in layers[1] and parents["offshoot"] == "root"


def test_pruning_uses_secondary_edges_before_planar_filtering():
    layers = [["root"], ["primary", "secondary", "dead"], ["latest"]]
    parents = {"primary": "root", "secondary": "root", "dead": "root", "latest": "primary"}
    sizes = {node: 20 for layer in layers for node in layer}
    assert single_checkpoint_offshoots(layers, parents, sizes) == {"secondary", "dead"}
    assert single_checkpoint_offshoots(
        layers, parents, sizes, secondary_edges=[("secondary", "latest")],
    ) == {"dead"}


def test_pruning_keeps_continuation_when_all_siblings_end_at_once():
    layers = [["root"], ["tiny", "continuation"], ["other_lineage"]]
    parents = {"tiny": "root", "continuation": "root"}
    sizes = {"root": 30, "tiny": 3, "continuation": 12, "other_lineage": 50}
    assert single_checkpoint_offshoots(layers, parents, sizes) == {"tiny"}
    sizes["tiny"] = sizes["continuation"]
    assert single_checkpoint_offshoots(layers, dict(reversed(list(parents.items()))), sizes) == {"continuation"}


def test_checkpoint_layout_compacts_dead_ends_and_keeps_branches_planar():
    layers = [[0, 1], [2, 3, 4, 5, 6], [7, 8], [9, 10]]
    parents = {2: 0, 3: 0, 4: 0, 5: 1, 6: 1, 7: 2, 8: 5, 9: 7, 10: 8}
    before = {node: (rank + 0.5) * 5 / len(row)
              for row in layers for rank, node in enumerate(row)}
    after = checkpoint_x(layers, parents, 5)
    assert after == checkpoint_x(layers, parents, 5)

    def length(x):
        return sum(math.hypot(1, x[c] - x[p]) for c, p in parents.items())

    assert length(after) < length(before)
    assert abs(after[2] - after[7]) < abs(before[2] - before[7])
    for row in layers:
        positions = sorted(after[node] for node in row)
        assert all(b - a >= 1 - 1e-12 for a, b in itertools.pairwise(positions))
        edges = [(parents[node], node) for node in row if node in parents]
        assert all(not _crosses(after, a, b) for a, b in itertools.combinations(edges, 2))


def test_snapshot_plot_keeps_only_compatible_secondary_links():
    layers = [[0, 1], [2, 3]]
    rows = {node: row for row, layer in enumerate(layers) for node in layer}
    edges = [(0, 2, 1), (1, 3, 1), (1, 2, 2), (0, 3, 3)]
    links = [dict(from_global_id=a, to_global_id=b, distance=distance)
             for a, b, distance in edges]
    x, drawn = planar_snapshot_links(layers, rows, links, 2, vertical_step=1)
    assert drawn == links[:3]
    assert (x, drawn) == planar_snapshot_links(layers, rows, links[::-1], 2, vertical_step=1)
    drawn_edges = [(link["from_global_id"], link["to_global_id"]) for link in drawn]
    assert all(not _crosses(x, a, b) for a, b in itertools.combinations(drawn_edges, 2))


def _sample_cubic(vertices, t):
    weights = ((1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3)
    return tuple(sum(weight * vertex[dim] for weight, vertex in zip(weights, vertices))
                 for dim in range(2))


def test_curves_stay_between_cards_and_fan_in_order_across_dense_rows():

    # A broad fan, a compatible secondary parent, a long nearly horizontal
    # run, and many closely packed independent routes in the next strip.
    positions = {
        **{("p", i): (float(i), 0) for i in range(6)},
        **{("c", i): (float(i + 9), 1) for i in range(10)},
        **{("g", i): (float(i), 2) for i in range(10)},
    }
    first = [(("p", 0), ("c", i)) for i in range(5)]
    first += [(("p", 1), ("c", 4)), (("p", 1), ("c", 5))]
    first += [(("p", i), ("c", i + 4)) for i in range(2, 6)]
    second = [(("c", i), ("g", i)) for i in range(10)]
    edges = first + second
    card_x, card_y = 0.42, 0.41
    routes = list(checkpoint_routes(positions, reversed(edges), half_width=card_x, half_height=card_y))
    for (parent, child), vertices in zip(edges, reversed(routes)):
        source, target = positions[parent], positions[child]
        assert vertices[0][1] == source[1] + card_y
        assert vertices[-1][1] == target[1] - card_y
        assert abs(vertices[0][0] - source[0]) < card_x
        assert abs(vertices[-1][0] - target[0]) < card_x
        assert vertices[1][0] == vertices[0][0] and vertices[2][0] == vertices[3][0]
        points = [_sample_cubic(vertices, i / 80) for i in range(81)]
        assert all(b[1] > a[1] for a, b in itertools.pairwise(points))
        assert all(source[1] + card_y < y < target[1] - card_y for _, y in points[1:-1])

    by_edge = dict(zip(reversed(edges), routes))
    for strip in (first, second):
        for t in (0, .01, .15, .50, .85, .99, 1):
            samples = [_sample_cubic(by_edge[edge], t) for edge in strip]
            assert all(y == pytest.approx(samples[0][1]) for _, y in samples)
            assert all(a[0] < b[0] for a, b in itertools.pairwise(samples))


def test_single_branch_uses_exact_card_centers_and_requires_a_clear_strip():

    positions = {0: (.25, 0), 1: (1.75, 1), 2: (.25, 2)}
    (route,) = checkpoint_routes(positions, [(0, 1)], half_width=.20, half_height=.30)
    assert route[0] == (.25, .30)
    assert route[-1] == (1.75, .70)
    with pytest.raises(ValueError, match="no corridor"):
        list(checkpoint_routes(positions, [(0, 1)], half_width=.20, half_height=.50))
    with pytest.raises(ValueError, match="adjacent rows"):
        list(checkpoint_routes(positions, [(0, 2)], half_width=.20, half_height=.30))
