"""Observed causal provenance uses definitions, not address-set intersections."""

from plantbraingrid.brain_viewer import OPCODES
from plantbraingrid.causal_slice import analyze_trace, exact_trace_outcomes


def step(ip, kind="NOP", *, accesses=(), action=None, args=(), next_ip=None):
    opcode = next((code for code, spec in OPCODES.items() if spec[0] == kind), 0)
    return {"ip": ip, "opcode": opcode, "args": args, "action": action,
            "next_ip": ip + 1 + len(args) if next_ip is None else next_ip,
            "accesses": [("opcode", ip, opcode, opcode), *accesses]}


def access(kind, address, before, after=None):
    return kind, address, before, before if after is None else after


def test_last_value_definition_partial_overwrite_and_cross_tick_code_fetch():
    tick1 = [
        step(8, accesses=[access("write", 50, 0, 11), access("write", 51, 0, 12)]),
        step(9, accesses=[access("write", 50, 11, 19)]),
        step(10, accesses=[access("write", 51, 12, 12)]),
        step(11, accesses=[access("write", 65, 141, 142)]),
        step(12, "HALT"),
    ]
    tick2 = [step(13, action=0, accesses=[access("operand", 50, 19),
                                         access("read", 51, 12)])]
    s = analyze_trace([{"tick": 9, "steps": tick1}, {"tick": 10, "steps": tick2,
                        "action_outcomes": ["committed"]}], 128, include_sites=True)
    by_ip = {x["ip"]: x for x in s["sites"]}
    assert set(by_ip) == {8, 9, 12, 13}
    assert [9, 0, "read", 51] in by_ip[13]["inputs"]
    assert [9, 1, "operand", 50] in by_ip[13]["inputs"]
    assert [10, 13, "read", 51, True, 1] in s["write_access_edges"]
    assert s["addresses"][50]["overwritten_before_read"] == 1
    assert s["addresses"][51]["same_value"] == 1
    assert s["addresses"][51]["overwritten_before_read"] == 1
    assert s["addresses"][65]["last_write_unread"] == 1
    assert not s["steps"][12]["roots"]


def test_last_resolution_and_indirect_dependency_chain_and_dead_terminal_read():
    steps = [
        step(8, accesses=[access("resolve", 0x8003, 0, 3)]),
        step(9, accesses=[access("write", 22, 0, 31)]),
        step(10, accesses=[access("read", 22, 31), access("write", 31, 0, 4)]),
        step(11, accesses=[access("read", 31, 4), access("write", 40, 0, 99)]),
        step(12, accesses=[access("read", 40, 99)]),
        step(13, action=0, accesses=[access("resolve", 0xC000, 3), access("read", 3, 16),
                                     access("read", 31, 4)]),
    ]
    s = analyze_trace([{"tick": 1, "steps": steps, "action_outcomes": ["committed"]}], 64,
                      include_sites=True)
    assert {x["ip"] for x in s["sites"]} == {8, 9, 10, 13}
    s8 = next(x for x in s["sites"] if x["ip"] == 8)
    assert s8["reasons"] == ["last-register"]
    assert s["addresses"][40]["read_after_write"] == 1


def test_legacy_wrapped_fetch_and_gap_breaks_provenance():
    before = {"ip": 20, "opcode": 0, "next_ip": 21, "writes": [(8, 0, 25)]}
    action = {"ip": 63, "opcode": 0, "args": [25], "next_ip": 9,
              "action": 0, "reads": [], "writes": []}
    rows = [{"tick": 1, "steps": [before]},
            {"tick": 2, "steps": [action], "action_outcomes": ["committed"]}]
    s = analyze_trace(rows, 64)
    assert s["addresses"][8]["operand_after_write"] == 1
    assert s["steps"][20]["retained"] == 1
    rows[1]["tick"] = 3
    assert analyze_trace(rows, 64)["steps"][20]["retained"] == 0


def test_action_effects_and_mate_criteria_are_separate_from_overhead():
    steps = [step(8, "MATE_BY_SIZE", args=[60, 2]), step(9, action=0), step(10, action=1),
             step(11, action=2), step(12, "HALT")]
    row = {"tick": 1, "steps": steps,
           "action_outcomes": ["no-effect", "paid", "unknown"], "halted": True}
    result = analyze_trace([row], 64)
    assert result["coverage"]["halted_ticks"] == 1
    assert result["retained"] == 2
    assert result["steps"][10]["roots"] == {"action-paid": 1}
    assert result["steps"][11]["roots"] == {"action-unknown": 1}
    row["seeds_launched"] = 1
    row["selected_mate_id"] = 49
    assert analyze_trace([row], 64)["steps"][8]["roots"] == {"mate-criterion": 1}


def test_explicit_outcome_labels_preserve_contested_and_cost_only_effects():
    def row(status, fraction=0, paid=None):
        return {"status": status, "build_cost_fraction": fraction, "placement_batch_paid": paid}
    assert exact_trace_outcomes([row("conflict"), row("placed", 1, False),
                                 row("duplicate_tile", .2), row("duplicate_tile"),
                                 row("seed_launched"), row("seed_unaffordable"),
                                 row("own_cell", .2, True)]) == [
        "contested", "paid", "paid", "no-effect", "committed", "paid", "renewed"
    ]


def test_unviable_launch_uses_observed_cost_and_supports_archived_traces():
    zero_launch = {"energy": 0, "water": 0, "nutrients": 0, "launch_power": 0}
    archived_row = {"status": "seed_unviable", "build_cost_fraction": 0}
    paid = dict(archived_row, seed_cost_debited=True)
    free = dict(archived_row, seed_cost_debited=False)
    assert exact_trace_outcomes([paid, free, archived_row, archived_row], [
        zero_launch, zero_launch, zero_launch, dict(zero_launch, launch_power=1),
    ]) == ["paid", "no-effect", "no-effect", "paid"]


def test_only_rng_advances_feeding_a_retained_draw_and_payout_are_kept():
    random1 = step(8, "RANDOMIZE", accesses=[access("random_draw", 0, 35),
                                             access("write", 20, 0, 2)])
    random2 = step(9, "RANDOMIZE", accesses=[access("random_draw", 0, 88),
                                             access("write", 21, 0, 5)])
    random3 = step(10, "RANDOMIZE", accesses=[access("random_draw", 0, 63),
                                              access("write", 22, 0, 9)])
    use = step(16, action=0, accesses=[access("read", 21, 5)])
    result = analyze_trace([{"tick": 1, "steps": [random1, random2, random3]},
                            {"tick": 2, "steps": [use], "action_outcomes": ["committed"],
                             "seeds_fathered": 2}], 64)
    assert result["steps"][8]["dependencies"] == {"rng-sequence": 1}
    assert result["steps"][9]["dependencies"] == {"read": 1}
    assert result["steps"][10]["retained"] == 0
    assert result["possible_hereditary"][22] == 2


def test_taken_call_ret_dependency_stacks_reset_per_tick():
    call = step(8, "CALL", args=[43,0], next_ip=43,
                accesses=[access("stack_push", 11, 0, 1)])
    ret = step(43, "RET", next_ip=11, accesses=[access("stack_pop", 11, 1, 0)])
    action = step(11, action=0)
    result = analyze_trace([{"tick": 1, "steps": [call, ret, action],
                             "action_outcomes": ["committed"]}], 64, include_sites=True)
    assert result["sites"][1]["inputs"] == [[1, 0, "control", None], [1, 0, "return-address", 11]]


def test_bounded_slice_preserves_exact_result_at_limit_and_counts_complete_overflow():
    from plantbraingrid.causal_slice import FORMAT, analyze_trace_bounded

    rows = [{"tick": i, "steps": [step(8)] * 3} for i in range(4)]
    assert analyze_trace_bounded(iter(rows), 128, max_steps=12) == analyze_trace(rows, 128)
    assert analyze_trace_bounded(iter(rows), 128, max_steps=4) == {
        "format": FORMAT, "status": "raw-only-step-limit", "executed": 12,
        "retained": None, "max_slice_steps": 4,
    }


def test_bounded_slice_drains_million_step_stream_without_retaining_tick_rows(monkeypatch):
    from plantbraingrid import causal_slice

    def no_graph(ticks, *args, **kwargs):
        assert next(ticks)["tick"] == 0
        next(ticks)

    monkeypatch.setattr(causal_slice, "analyze_trace", no_graph)
    rows = ({"tick": i, "steps": range(3000)} for i in range(334))
    result = causal_slice.analyze_trace_bounded(rows, 128, max_steps=3000)
    assert result["status"] == "raw-only-step-limit"
    assert result["executed"] == 1_002_000
    assert result["retained"] is None


def test_impact_index_links_and_labels_raw_only_plant(tmp_path, monkeypatch):
    import gzip
    import json
    from types import SimpleNamespace

    from plantbraingrid import brain_probe
    from plantbraingrid.causal_slice import write_impact_index

    config = SimpleNamespace(max_mate_distance=32, max_mate_search_radius=64)
    monkeypatch.setattr(brain_probe, "_pbg",
                        lambda: SimpleNamespace(__file__=__file__, get_config=lambda: config))
    monkeypatch.setenv("PBG_MAX_SLICE_STEPS", "1")
    group = tmp_path / "S1"
    group.mkdir()
    trace = group / "7_trace.jsonl.gz"
    with gzip.open(trace, "wt") as stream:
        stream.write(json.dumps({"tick": 1, "steps": [step(8), step(9)]}) + "\n")

    summary = write_impact_index(tmp_path, {1: [7]}, {7: 128})
    assert summary["plants"] == summary["raw_only_plants"] == 1
    assert summary["raw_only_executed"] == 2
    assert summary["totals"]["executed"] == 0
    assert "Raw only / 2" in (tmp_path / "index.md").read_text()
    assert "S1/7_trace.jsonl.gz" in (tmp_path / "index.md").read_text()
    assert json.loads((group / "7_impact.json").read_text())["retained"] is None
    assert trace.exists()


def test_only_same_tick_mating_counts_even_when_preference_follows_launch():
    preference = step(12, "MATE_BY_SIZE", args=[70, 153])
    reset = {"tick": 9, "steps": [preference, step(15, "HALT")], "action_list": []}
    search = {"tick": 10, "steps": [step(8, action=0), preference],
              "action_list": [{"type": "LaunchSeed"}], "selected_mate_id": 44,
              "action_results": [{"status": "seed_launched"}], "action_outcomes": ["committed"]}
    s = analyze_trace([reset, search], 64, include_mate_sites=True)
    assert s["steps"][12]["roots"] == {"mate-criterion": 1}
    assert [(m["tick"], m["status"], m["criterion_zero_impact"]) for m in s["mate_sites"]] == [
        (9, "expired-no-launch", True), (10, "selected-scoring", False)
    ]


def test_insufficient_unknown_and_unmatched_searches_do_not_create_mate_roots():
    pref = step(14, "MATE_BY_AGE", args=[64, 5])
    launch = {"type": "LaunchSeed"}
    base = {"steps": [pref], "selected_mate_id": 0, "action_list": [launch]}
    rows = [
        dict(base, tick=1, action_results=[{"status": "seed_unviable"}]),
        dict(base, tick=2, action_list=[launch, launch, launch], action_results=[
            {"status": "seed_unviable"}, {"status": "seed_unaffordable"}, {"status": "not_processed"}]),
        dict(base, tick=3, action_results=[{"status": "not_processed"}]),
        dict(base, tick=4, action_results=[{"status": "seed_launched"}]),
        {"tick": 5, "steps": [pref], "seeds_launched": 1},
        dict(base, tick=6, selected_mate_id=12),
        {"tick": 7, "removed": True},
        {"tick": 8, "steps": [pref], "action_list": None, "action_results": None},
    ]
    s = analyze_trace(rows, 64, include_mate_sites=True)
    assert s["retained"] == 0
    assert [row["status"] for row in s["mate_sites"]] == [
        "expired-no-viable-launch", "expired-no-viable-launch", "unknown",
        "search-no-match", "unknown", "search-selected-no-emission", "unknown",
    ]
    assert s["coverage"]["missing_ticks"] == 1


def test_zero_weight_range_only_matters_for_an_expanded_search():
    preferences = [step(20, "MATE_BY_SIZE", args=[90, 0]),
                   step(23, "MATE_BY_AGE", args=[20, 12]),
                   step(26, "MATE_BY_SIZE", args=[62, 0]),
                   step(29, "MATE_BY_CELL_COUNT", args=[20, 2, 4, 0])]
    row = {"tick": 4, "steps": preferences, "selected_mate_id": 17, "seeds_launched": 1}
    s = analyze_trace([row], 64, include_sites=True, mate_radius_limits=(32, 64))
    assert s["steps"][20]["roots"] == {"mate-radius": 1}
    assert s["steps"][23]["roots"] == {"mate-criterion": 1}
    assert s["steps"][26]["retained"] == s["steps"][29]["retained"] == 0
    assert [m["status"] for m in s["mate_sites"]] == [
        "selected-radius-only", "selected-scoring", "selected-zero-weight", "selected-zero-weight"]
    s = analyze_trace([row], 64, include_sites=True)
    assert s["mate_sites"][0]["status"] == "unknown-radius"
    row["steps"][2] = step(26, "MATE_BY_SIZE", args=[64, 0])
    s = analyze_trace([row], 64, include_sites=True, mate_radius_limits=(32, 64))
    assert s["mate_usage"]["selected-radius-shared"] == 2
    row["steps"][1] = step(23, "MATE_BY_AGE", args=[120, 12])
    s = analyze_trace([row], 64, include_sites=True, mate_radius_limits=(32, 64))
    assert s["mate_usage"] == {"selected-zero-weight": 3, "selected-scoring": 1}


def test_expired_preference_can_still_be_retained_for_an_independent_effect():
    row = {"tick": 16, "steps": [step(8, "MATE_BY_SIZE", args=[42, 255])],
           "action_list": [], "hit_instruction_limit": True}
    s = analyze_trace([row], 128, include_sites=True)
    assert s["sites"][0]["reasons"] == ["instruction-penalty"]
    assert s["mate_sites"][0]["criterion_zero_impact"]
    assert s["mate_sites"][0]["retained_for_other_effect"]
    assert s["mate_other_effects"] == {"expired-no-launch": 1}
