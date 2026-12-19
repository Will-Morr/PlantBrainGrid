from collections import Counter

from tools.death_locations import death_causes, death_location_data


def test_death_bins_use_victim_location_and_recover_a_resident_from_opening_row():
    events = {
        "event": ["birth", "birth", "death", "death", "death", "death", "death", "death"],
        "plant_id": [1, 2, 1, 3, 4, 5, 6, 7],
        "x": [1, 9, -1, 0, 10, 7, 8.25, 0],
        "y": [2, 9, 2, 9, 0, 0, 2, 0],
        "death_source_id": [None, None, 2, 2, None, None, None, None],
        "death_cause": [None, None, "PrimaryThorn", "PrimaryPlacement", "PrimaryFire",
                        "PlacementShortfall", "Unknown", "UpkeepShortfall"],
        "energy": [100, 100, 100, -1, 100, -2, 100, 10],
        "water": [100, 100, 100, 100, 100, -3, 100, -2],
        "nutrients": [100, 100, 100, 100, 100, -4, 100, -4],
        "age": [250, 0, 251, 1, 2, 3, 4, 5],
    }
    groups, missing = death_location_data(events, 10, 10, age_limit=5000)
    assert groups["primary Thorn"].tolist() == [[1, 2]]
    assert groups["primary placement"].tolist() == [[0, 9]]
    assert groups["ran out of energy"].tolist() == groups["PlacementShortfall"].tolist() == [[7, 0]]
    assert groups["ran out of water"].tolist() == groups["UpkeepShortfall"].tolist() == [[0, 0]]
    assert groups["ran out of nutrients"].shape == (0, 2)
    assert missing["primary fire"] == missing["unknown"] == 1
    assert sum(len(groups[key]) + missing[key] for key in death_causes(events, 5000)) == 6


def test_missing_legacy_coordinates_remain_counted_and_unattributed_remains_unknown():
    events = {
        "event": ["death"] * 4,
        "energy": [-1, 1, 1, 0],
        "water": [1, -1, 1, 0],
        "nutrients": [1, 1, 1, 0],
        "age": [10, 30, 5000, 999],
    }
    groups, missing = death_location_data(events, 10, 10, age_limit=5000)
    assert all(len(group) == 0 for group in groups.values())
    assert Counter({key: value for key, value in missing.items() if value}) == {
        "ran out of energy": 1, "ran out of water": 1, "old age": 1, "unknown": 1,
    }


def test_png_atlas_counts_partial_edge_bins_without_transposing(monkeypatch, tmp_path):
    import numpy as np
    from matplotlib.axes import Axes
    from matplotlib.figure import Figure
    from tools.generate_overview import plot_death_location_maps

    captures = []
    mesh = Axes.pcolormesh

    def capture(ax, x_edges, y_edges, counts, **options):
        captures.append((x_edges.tolist(), y_edges.tolist(), counts.filled(0).tolist()))
        return mesh(ax, x_edges, y_edges, counts, **options)

    monkeypatch.setattr(Axes, "pcolormesh", capture)
    monkeypatch.setattr(Figure, "savefig", lambda *args, **kwargs: None)
    events = {"event": ["death"] * 4,
              "death_cause": ["PrimaryThorn", "PrimaryThorn", "PrimaryPlacement", "UpkeepShortfall"],
              "x": [0, 10, 20, 0], "y": [0, 10, 14, 14], "energy": [100, 100, 100, -1]}
    cause, operation = plot_death_location_maps(events, 21, 15, tmp_path, 1000)
    assert cause == "images/death_location_maps.png"
    assert operation == "images/death_operation_maps.png"
    x_edges, y_edges, all_deaths = captures[0]
    np.testing.assert_array_equal(x_edges, [-.5, 9.5, 19.5, 20.5])
    np.testing.assert_array_equal(y_edges, [-.5, 9.5, 14.5])
    np.testing.assert_array_equal(all_deaths, [[1, 0, 0], [1, 1, 1]])
    np.testing.assert_array_equal(captures[4][2], [[1, 0, 0], [0, 1, 0]])
    np.testing.assert_array_equal(captures[5][2], [[0, 0, 0], [0, 0, 1]])
    np.testing.assert_array_equal(captures[8][2], [[0, 0, 0], [1, 0, 0]])
