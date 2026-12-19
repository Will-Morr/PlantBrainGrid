import json

from tools import run_analysis_skill as skill


OBSERVATION = {"checkpoint_sha256": "save", "membership_sha256": "members",
               "native_sha256": "engine", "observation_format": "ordered",
               "opening_tick": 30, "closing_tick": 1030}
DERIVED = {"slice_format": "slice", "slice_revision": "version", "slice_step_limit": 500000, "examples_per_resident": 4,
           "complete_season_ticks": 250, "comparison_source_sha256": "comparison"}


def capture(tmp_path, *, metadata_name="capture.json", profiles="profiles.ndjson.gz"):
    directory = tmp_path / "population-impact"
    directory.mkdir()
    raw = directory / "raw-traces"
    raw.mkdir()
    (raw / "4.ndjson.gz").write_bytes(b"trace")
    data = OBSERVATION | DERIVED | {"zero_vm_ticks": 1, "raw_trace_archive_bytes": 5}
    (directory / metadata_name).write_text(json.dumps(data))
    (directory / profiles).write_bytes(b"profiles")
    return directory


def test_finished_comparison_is_cheap_and_comparison_tuning_only_rerenders(tmp_path):
    folder = capture(tmp_path)
    for name in ("examples.ndjson.gz", "comparison.json", "population-impact.html"):
        (folder / name).write_text("finished")
    (folder / "derived.json").write_text(json.dumps(DERIVED))

    assert skill.resident_action(tmp_path, OBSERVATION, DERIVED, {4, 5}) == ("reused", folder)
    new = DERIVED | {"complete_season_ticks": 200}
    assert skill.resident_action(tmp_path, OBSERVATION, new, {4, 5}) == ("presentation-only", folder)
    guarded = DERIVED | {"slice_step_limit": 300000}
    assert skill.resident_action(tmp_path, OBSERVATION, guarded, {4, 5}) == ("raw-reslice", folder)


def test_slice_revision_and_interrupted_observation_reuse_raw(tmp_path):
    folder = capture(tmp_path, metadata_name="observation.json",
                     profiles="resident_observations.ndjson.gz")
    new = DERIVED | {"slice_revision": "version-new"}
    assert skill.resident_action(tmp_path, OBSERVATION, new, {4, 5}) == ("raw-reslice", folder)
    for key in ("checkpoint_sha256", "membership_sha256", "native_sha256", "observation_format", "closing_tick"):
        assert skill.resident_action(tmp_path, OBSERVATION | {key: "other"}, new, {4, 5}) == ("observed", None)


def test_incomplete_raw_or_wrong_member_never_reuses_report(tmp_path):
    folder = capture(tmp_path)
    (folder / "examples.ndjson.gz").write_bytes(b"examples")
    assert skill.resident_action(tmp_path, OBSERVATION, DERIVED, {10, 11}) == ("observed", None)
    (folder / "raw-traces" / "4.ndjson.gz").write_bytes(b"")
    assert skill.resident_action(tmp_path, OBSERVATION, DERIVED, {4, 5}) == ("observed", None)


def test_child_derived_reslice_points_to_original_raw(tmp_path):
    folder = capture(tmp_path)
    child = tmp_path / "population-impact-refined"
    child.mkdir()
    data = json.loads((folder / "capture.json").read_text())
    data["raw_trace_archive"] = str(folder / "raw-traces")
    data["slice_revision"] = "refined"
    (child / "capture.json").write_text(json.dumps(data))
    (child / "profiles.ndjson.gz").write_bytes(b"new profiles")
    (child / "examples.ndjson.gz").write_bytes(b"new examples")
    assert skill.resident_action(tmp_path, OBSERVATION, DERIVED | {"slice_revision": "refined"}, {4, 5}) == (
        "presentation-only", child)
