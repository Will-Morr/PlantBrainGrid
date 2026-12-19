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
