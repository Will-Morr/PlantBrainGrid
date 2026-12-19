from copy import deepcopy

import pytest

from tools.render_impact_heatmap import attach_details, collect, render


def fixture():
    return {
        "groups": {"1": {"residents": 3}},
        "residents": [
            {"group": 1, "profile": {"action-paid|0x60": 2, "control|0x60": 1,
                                     "instruction-penalty|0x81": 35}},
            {"group": 1, "profile": {"action-unknown|0x60": 1, "mate-radius|0x80": 1},
             "representative_exclusions": ["limit"]},
            {"group": 1, "profile": {}, "mate_usage": {"expired-no-launch": 4}},
            {"group": None, "profile": {"action-paid|0x60": 1}},
        ],
    }


def test_resident_prevalence_deduplicates_roles_and_ignores_expiry():
    data = collect(fixture())
    row = data["groups"]["1"]["all"]
    assert row["n"] == 3
    assert row["carriers"]["behavior"] == {0x60: 2, 0x80: 1}
    assert row["carriers"]["direct"] == {0x60: 1, 0x80: 1}
    assert row["carriers"]["uncertain"] == {0x60: 1}
    assert row["carriers"]["dependency"] == {0x60: 1}
    assert row["carriers"]["penalty"] == {0x81: 1}
    assert row["roles"]["behavior"][0x60] == 4
    assert data["groups"]["1"]["representative"]["n"] == 2
    assert "Resident prevalence" in render(data)
    assert data["highlights"] == [0x80, 0x60]


def test_exact_attachment_keeps_steps_distinct_from_roles_and_rejects_mismatch():
    data = collect(fixture())
    details = {"groups": {"S1": {
        "residents": 3,
        "opcodes": [
            {"opcode": "0x60", "carriers": 2, "retained_steps": 3, "penalty_only_steps": 0},
            {"opcode": "0x80", "carriers": 1, "retained_steps": 1, "penalty_only_steps": 0},
            {"opcode": "0x81", "carriers": 1, "retained_steps": 35, "penalty_only_steps": 35},
        ],
        "addresses": [
            {"ip": 92, "opcode": "0x60", "carriers": 2, "retained_steps": 3,
             "penalty_only_steps": 0},
        ],
    }, "unassigned": {"residents": 1}}}
    result = attach_details(deepcopy(data), details)
    assert result["exact_scopes"] == ["behavior", "all"]
    assert result["groups"]["1"]["all"]["steps"]["behavior"][0x60] == 3
    assert result["groups"]["1"]["all"]["roles"]["behavior"][0x60] == 4
    assert result["groups"]["1"]["all"]["addresses"][0x60][0]["ip"] == 92
    details["groups"]["S1"]["opcodes"][0]["carriers"] = 1
    with pytest.raises(ValueError, match="carrier count mismatch"):
        attach_details(deepcopy(data), details)
