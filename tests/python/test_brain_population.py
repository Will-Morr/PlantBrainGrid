from tools.compare_brain_population import distance, summarize


def resident(id, group, profile, ticks=10):
    return {"id": id, "group": group, "profile": profile, "ticks": ticks}


def test_distances_and_annotations_preserve_unusual_and_unobserved_residents():
    rows = [resident(i, 1, {"halt": 4}) for i in range(12)]
    rows += [resident(12, 1, {"place": 9}), resident(13, 1, {}, 0)]
    rows += [resident(14, None, {"launch": 5}), resident(15, 2, {"launch": 5})]
    result = summarize(rows)
    assert len(result["residents"]) == 16
    assert rows[12]["assessment"] == "unusual_profile"
    assert rows[12]["rare_features"] == ["place"]
    assert rows[13]["assessment"] == "insufficient_observation"
    assert rows[14]["assessment"] == "unnamed_group"
    assert rows[15]["assessment"] == "insufficient_peers"
    assert result["groups"][1]["feature_carriers"]["place"] == 1
    assert result["cross_group"][0]["distance"] == 1


def test_relative_frequency_normalization_and_zero_denominator():
    assert distance({"a": 100, "b": 200}, {"a": 1, "b": 2}) == 0
    assert distance({"a": 1}, {"b": 3}) == 1
    assert distance({}, {"a": 3}) is None


def test_rare_committed_action_stays_separate_from_profile_flag():
    rows = [resident(i, 1, {"control": 99}) for i in range(12)]
    rows[11]["profile"]["action-committed|0x33|PlaceCell|cell:8"] = 1
    summarize(rows)
    assert rows[11]["assessment"] == "usual_range"
    assert len(rows[11]["rare_confirmed_actions"]) == 1


def test_season_matching_does_not_flag_short_lived_resident():
    rows = [resident(i, 1, {"routine": 250}, 250) for i in range(9)]
    rows.append(resident(9, 1, {"rare": 250}, 250))
    rows.append(resident(10, 1, {"rare": 249}, 249))
    for row in rows:
        row["seasons"] = {"0": {"profile": row["profile"], "ticks": row["ticks"]}}

    result = summarize(rows, complete_season_ticks=250)

    assert rows[9]["assessment"] == "unusual_profile"
    assert rows[10]["assessment"] == "insufficient_observation"
    assert result["groups"][1]["seasons"]["0"]["complete_profiles"] == 10
    assert len(result["residents"]) == 11


def test_legacy_ambiguous_actions_preserve_unknown():
    from tools.capture_brain_population import outcome_rows

    action = {"type": "PlaceCell", "position": (1, 2), "cell_type": 6}
    records = {(0, 0, 1, 6, None): [0]}
    assert outcome_rows([action], (1, 1), records, 0, None) == ["committed"]
    assert outcome_rows([action, action], (1, 1), records, 0, None) == ["unknown", "unknown"]
    records[(0, 0, 1, 6, None)] = [3]
    assert outcome_rows([action], (1, 1), records, 0, "unavailable") == ["unknown"]


def test_spooled_gzip_members_preserve_cross_batch_dependency(tmp_path):
    import gzip

    from plantbraingrid.causal_slice import analyze_trace
    from tools.capture_brain_population import read_trace, write_line

    path = tmp_path / "plant.ndjson.gz"
    write = {"ip": 8, "opcode": 0, "next_ip": 9, "args": [],
             "accesses": [["write", 80, 0, 55]]}
    use = {"ip": 9, "opcode": 0, "next_ip": 10, "args": [],
           "accesses": [["read", 80, 55, 55]], "action": 0}
    for tick in ({"tick": 19, "steps": [write]},
                 {"tick": 20, "steps": [use], "action_outcomes": ["committed"]}):
        with gzip.open(path, "at") as out:
            write_line(out, tick)

    sites = analyze_trace(read_trace(path), 1024, include_sites=True)["sites"]
    assert [site["tick"] for site in sites] == [19, 20]
    assert sites[1]["inputs"] == [[19, 0, "read", 80]]


def test_step_limit_keeps_raw_and_marks_unsliced_resident(tmp_path):
    from tools.capture_brain_population import reduce_history

    source = tmp_path / "raw"
    source.mkdir()
    path = source / "11.ndjson.gz"
    path.write_bytes(b"raw must stay unmodified")
    output = tmp_path / "out"
    output.mkdir()
    rows = {11: {"id": 11, "group": 1, "steps": 21, "ticks": 12}}
    reduce_history(rows, {11: 1024}, source, output, 2, max_slice_steps=20)

    assert path.read_bytes() == b"raw must stay unmodified"
    assert rows[11]["slice_skipped"] == "step_budget"
    result = summarize(list(rows.values()), complete_season_ticks=250)
    assert result["assessment"] == {"slice_budget_exceeded": 1}
    assert result["residents"][0]["coverage"] == {"guarded_ticks": 12}


def test_severe_filter_requires_repeated_complete_seasons_or_vm_pathology():
    from tools.compare_brain_population import severe_reasons

    strong = {"distance": 0.8, "threshold": 0.4}
    ordinary = {"distance": 0.6, "threshold": 0.7}
    assert severe_reasons({"ticks": 500, "season_scores": {"0": strong, "1": ordinary}}) == []
    assert severe_reasons({"ticks": 500, "season_scores": {"0": strong, "1": strong}}) == [
        "strong_deviation_in_multiple_complete_seasons"
    ]
    assert severe_reasons({"ticks": 100, "penalty_ticks": 55}) == [
        "instruction_limit_on_half_or_more_ticks"
    ]


def test_mate_expiry_diagnostics_do_not_change_impact_distances():
    rows = [resident(i, 1, {"work": 3}) for i in range(10)]
    baseline = summarize(rows)
    rows[0]["mate_usage"] = {"expired-no-launch": 23}
    rows[1]["mate_usage"] = {"expired-no-launch": 4, "selected-scoring": 3}
    rows[2]["mate_usage"] = {}
    result = summarize(rows)
    diagnostic = result["groups"][1]["mate_diagnostics"]
    assert diagnostic["residents_with_diagnostics"] == 3
    assert diagnostic["instruction_counts"] == {"expired-no-launch": 27, "selected-scoring": 3}
    assert diagnostic["resident_counts"] == {"expired-no-launch": 2, "selected-scoring": 1}
    assert result["groups"][1]["assessment"] == baseline["groups"][1]["assessment"]
    assert result["groups"][1]["mean_profile"] == baseline["groups"][1]["mean_profile"]


def test_population_retains_expired_preference_only_in_diagnostics(tmp_path):
    import gzip

    from tools.capture_brain_population import reduce_history, write_line

    raw = tmp_path / "raw"
    raw.mkdir()
    target = tmp_path / "profiles"
    target.mkdir()
    tick = {
        "tick": 15, "season": 0, "selected_mate_id": 0,
        "action_list": [{"type": "PlaceCell", "cell_type": 5}],
        "action_outcomes": ["committed"],
        "steps": [
            {"ip": 8, "opcode": 0x81, "args": [32, 1], "next_ip": 11,
             "criterion": 0, "accesses": [("opcode", 8, 0x81, 0x81)]},
            {"ip": 11, "opcode": 0x60, "next_ip": 12, "action": 0,
             "accesses": [("opcode", 11, 0x60, 0x60)]},
        ],
    }
    with gzip.open(raw / "1.ndjson.gz", "wt") as stream:
        write_line(stream, tick)
    rows = {1: {"id": 1, "steps": 2, "ticks": 1}}
    reduce_history(rows, {1: 1024}, raw, target, 1, mate_radius_limits=(32, 64))

    assert rows[1]["profile"] == {"action-committed|0x60|PlaceCell|cell:5": 1}
    assert rows[1]["mate_usage"] == {"expired-no-launch": 1}
    assert rows[1]["mate_examples"]["expired-no-launch"]["ip"] == 8
    assert rows[1]["mate_examples"]["expired-no-launch"]["criterion_zero_impact"] is True
