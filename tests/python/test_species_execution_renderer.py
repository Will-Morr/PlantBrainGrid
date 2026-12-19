from tools.render_species_execution import normalize, render


def test_aligns_multiple_forms_and_compresses_zero_impact_addresses():
    payload = {
        "groups": {"S1": {"residents": 10, "variants": [{
            "id": "core", "label": "Common variant", "carriers": 8, "observed": 500,
            "representative_ids": [42],
            "rows": [
                {"ip": 10, "carriers": 8, "retained": 0, "mnemonic": "SENSE_WATER"},
                {"ip": 42, "carriers": 3, "retained": 3, "mnemonic": "JUMP_LT", "operands": "r3, r4, 0x0038",
                 "flows": [{"target": "0x0038", "kind": "taken-jump", "carriers": 2, "count": 2, "skipped": 1}]},
                {"ip": 42, "carriers": 2, "retained": 2, "mnemonic": "JUMP_GT", "operands": "r3, r4, 0x0038"},
                {"ip": "0x0038", "carriers": 2, "retained": 2, "opcode": "0x01"},
            ],
        }]}},
    }
    group = normalize(payload)["groups"][0]
    assert group["id"] == "S1"
    variant = group["variants"][0]
    assert variant["denominator"] == 10
    assert len(variant["rows"]) == 2
    row = variant["rows"][0]
    assert row["ip"] == 42 and row["changed"]
    assert row["retained"] == 5
    assert row["forms"][0]["text"] == "JUMP_LT r3, r4, 0x0038"
    assert row["flows"][0] == {"kind": "taken-jump", "target": 56, "carriers": 2, "count": 2, "skipped": 1,
                                "source": "JUMP_LT r3, r4, 0x0038"}
    assert "SENSE_WATER" not in render(payload)
    assert "const preview=true" in render(payload, preview=True)


def test_packs_json_as_text_in_self_contained_html():
    source = {"description": "</script>", "groups": {}}
    output = render(source)
    assert '\\u003c/script>' in output
    assert "Aligned execution listing" in output


def test_singleton_forms_variants_edges_and_accesses_stay_hidden():
    payload = {"groups": {"S1": {"residents": 3, "variants": [
        {"label": "Shared", "carriers": 2, "rows": [
            {"key": "live", "ip": 12, "carriers": 2, "retained": 3, "mnemonic": "JUMP",
             "access_examples": [{"kind": "write", "carriers": 1, "address": 998}],
             "flows": [
                 {"target_key": "singleton", "target": 655, "kind": "taken-jump", "carriers": 2},
                 {"target_key": "live", "target": 12, "kind": "return", "carriers": 1},
                 {"target_key": "live", "target": 12, "kind": "taken-jump", "carriers": 2},
             ]},
            {"key": "singleton", "ip": 655, "carriers": 1, "retained": 7, "mnemonic": "RANDOMIZE"},
        ]},
        {"label": "Hidden singleton", "carriers": 1, "rows": []},
    ]}}}
    variants = normalize(payload)["groups"][0]["variants"]
    assert len(variants) == 1
    assert len(variants[0]["rows"]) == 1
    row = variants[0]["rows"][0]
    assert row["ip"] == 12
    assert row["forms"][0]["access"] == []
    assert [flow["kind"] for flow in row["flows"]] == ["taken-jump"]
    html = render(payload)
    assert "Hidden singleton" not in html
    assert "RANDOMIZE" not in html
