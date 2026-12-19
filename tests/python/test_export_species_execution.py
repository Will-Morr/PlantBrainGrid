from tools import export_species_execution as exporter


def test_behavior_site_drops_penalty_only_paths():
    sites = [
        {"tick": 1, "ordinal": 0, "reasons": ["read", "control"], "inputs": []},
        {"tick": 1, "ordinal": 1, "reasons": ["instruction-penalty"],
         "inputs": [[1, 0, "control", None]]},
        {"tick": 1, "ordinal": 2, "reasons": ["action-committed"],
         "inputs": [[1, 0, "read", 4]]},
    ]
    assert [(site["ordinal"], site["reasons"]) for site in exporter.behavior_sites(sites)] == [
        (0, ["read"]), (2, ["action-committed"]),
    ]


def test_shared_listing_counts_distinct_plants_for_exact_rows_and_arrows(monkeypatch):
    def form(key, ip, flows=(), inputs=()):
        return {
            "key": key, "ip": ip, "retained": 7, "changed": 0, "roles": {},
            "mate_statuses": {}, "flows": list(flows), "inputs": list(inputs),
        }

    def flow(target, target_key, skipped):
        return {"target": target, "target_key": target_key, "kind": "through-skipped",
                "skipped": skipped, "transfers": [], "count": 7}

    same_edge = flow(12, "B", 1)
    different_gap = flow(12, "B", 2)
    singleton_edge = flow(13, "C", 1)
    rows = {
        1: [form("A", 8, [same_edge, singleton_edge]), form("B", 12), form("C", 13)],
        2: [form("A", 8, [same_edge]), form("B", 12)],
        3: [form("A", 8, [different_gap]), form("B", 12), form("X", 8)],
    }
    monkeypatch.setattr(exporter, "listing", lambda member, limits: rows[member["id"]])
    result = exporter.shared_listing([{"id": i} for i in (1, 2, 3)], [32, 64])
    assert [(row["key"], row["carriers"], row["retained"]) for row in result] == [
        ("A", 3, 21), ("B", 3, 21),
    ]
    assert result[0]["flows"] == [{**same_edge, "carriers": 2, "count": 14}]
    assert result[1]["flows"] == []


def test_family_does_not_merge_opposing_mate_strategies():
    shared = {"action-committed|0x89|LaunchSeed", "action-renewed|0x60|PlaceCell|cell:2",
              "action-paid|0x60|PlaceCell|cell:1", "action-renewed|0x60|PlaceCell|cell:1"}
    members = [
        {"id": i, "signature": frozenset(shared | {mate}), "ticks": 100, "steps": 200}
        for i, mate in ((1, "mate-criterion|0x80"), (2, "mate-criterion|0x80"), (3, "mate-criterion|0x84"))
    ]
    variants = exporter.select_variants(members, 3)
    assert len(variants) == 1
    assert [m["id"] for m in variants[0][1]] == [1, 2]
