import gzip
import json
from pathlib import Path
import subprocess
import sys

from tools.run_analysis_skill import slice_constant


TOOL = Path(__file__).resolve().parents[2] / "tools/extract_brain_impact_counts.py"


def write_records(path, rows):
    with gzip.open(path, "wt") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def fixture(tmp_path):
    metadata = {
        "slice_revision": slice_constant("SLICE_REVISION"), "resident_count": 1,
        "opening_tick": 10, "closing_tick": 11, "species_method": "fine",
        "checkpoint_sha256": "fixture", "retained_steps": 2, "mate_radius_limits": [32, 64],
    }
    (tmp_path / "capture.json").write_text(json.dumps(metadata))
    write_records(tmp_path / "profiles.ndjson.gz", [{
        "id": 25, "group": 1, "steps": 2, "retained": 2, "brain_size": 64,
        "profile": {"action-committed|0x60|PlaceCell|cell:3": 1,
                    "instruction-penalty|0x60": 1, "instruction-penalty|0x00": 1},
    }])


def run_tool(source, *options):
    output = source / "opcodes.json"
    subprocess.run([sys.executable, str(TOOL), str(source), str(output), *options], check=True)
    return json.loads(output.read_text())


def test_profile_prevalence_needs_no_raw_archive(tmp_path):
    fixture(tmp_path)
    result = run_tool(tmp_path, "--prevalence-only")
    assert result["resliced_residents"] == 0
    assert result["groups"]["S1"]["opcodes"] == [
        {"opcode": "0x00", "carriers": 1, "carriers_excluding_penalty_only": 0},
        {"opcode": "0x60", "carriers": 1, "carriers_excluding_penalty_only": 1},
    ]


def test_unique_steps_deduplicate_multiple_roles(tmp_path):
    fixture(tmp_path)
    traces = tmp_path / "raw-traces"
    traces.mkdir()
    write_records(traces / "25.ndjson.gz", [{
        "tick": 10, "hit_instruction_limit": True,
        "steps": [
            {"ip": 8, "opcode": 0x60, "next_ip": 12, "args": [3, 1, 0], "action": 0},
            {"ip": 12, "opcode": 0x00, "next_ip": 13, "args": [], "action": None},
        ],
        "action_list": [{"type": "PlaceCell", "cell_type": 3}],
        "action_outcomes": ["committed"],
    }])
    result = run_tool(tmp_path)
    assert result["resliced_residents"] == 1
    group = result["groups"]["S1"]
    by_opcode = {row["opcode"]: row for row in group["opcodes"]}
    assert by_opcode["0x60"]["retained_steps"] == 1
    assert by_opcode["0x60"]["penalty_only_steps"] == 0
    assert by_opcode["0x00"]["penalty_only_steps"] == 1
    assert sum(x["retained_steps"] for x in group["addresses"]) == 2
