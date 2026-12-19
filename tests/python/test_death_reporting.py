from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools.death_log import DEATH_FIELDS, _digest, death_fields, read_events
from tools.generate_overview import death_causes


def test_exact_primary_reason_takes_precedence_and_legacy_unknown_is_visible():
    n = 8
    events = {"event": ["death"] * n, "age": [0, 100, 100, 5000, 10, 99, 200, 5000],
              "energy": [-1, 10, 10, 10, 10, 10, 10, 10],
              "water": [1, 1, 1, 1, 1, -1, 1, 1], "nutrients": [1] * n,
              "death_cause": ["PrimaryFire", "PrimaryPlacement", "PrimaryThorn", "PrimaryMissing",
                              "Unknown", "UpkeepShortfall", None, None]}
    counts = death_causes(events, 5000)
    assert counts["primary fire"] == [1, 0]
    for label in ("primary placement", "primary Thorn", "primary missing", "old age"):
        assert counts[label] == [0, 1]
    assert counts["ran out of water"] == [1, 0]
    assert counts["unknown"] == [1, 1]
    assert not sum(counts["ran out of energy"])


def test_verified_sidecar_preserves_original_death_rows(tmp_path):
    path = tmp_path / "plant_events.parquet"
    pq.write_table(pa.table({"event": ["birth", "death"]}), path)
    original = path.read_bytes()
    assert death_fields() == dict.fromkeys(DEATH_FIELDS)
    overlay = pa.table({"death_cause":[None,"PrimaryFire"], "death_source_id":[None,0],
                        "death_resource_mask":[None,0]})
    pq.write_table(overlay.replace_schema_metadata(
        {b"baseline_events_sha256": _digest(path).encode()}), tmp_path / "death_details.parquet")
    assert read_events(tmp_path)["death_cause"].to_pylist() == [None,"PrimaryFire"]
    assert path.read_bytes() == original
    pq.write_table(pa.table({"event": ["death", "birth"]}), path)
    with pytest.raises(ValueError, match="no longer match"):
        read_events(tmp_path)
