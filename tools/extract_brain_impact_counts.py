#!/usr/bin/env python3
"""Count unique retained instruction instances from a complete resident observation archive."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from capture_brain_population import (
    SLICE_REVISION, analyze_trace, canonical_feature, read_semantic_trace, read_trace,
)

DIRECT_ROLES = {
    "action-committed", "action-contested", "action-paid", "action-renewed",
    "instruction-penalty", "mate-criterion", "mate-radius",
}


def opcode_from_feature(feature):
    return feature.split("|", 2)[1]


def count_instance(row, reasons):
    row["retained_steps"] += 1
    if reasons == ["instruction-penalty"]:
        row["penalty_only_steps"] += 1
    if DIRECT_ROLES.intersection(reasons):
        row["direct_steps"] += 1
    elif "action-unknown" in reasons:
        row["uncertain_root_steps"] += 1
    else:
        row["dependency_only_steps"] += 1


def entries(counts, names):
    return [
        {**dict(zip(names, key)), "retained_steps": 0, "direct_steps": 0,
         "uncertain_root_steps": 0, "dependency_only_steps": 0, "penalty_only_steps": 0,
         "carriers_excluding_penalty_only": 0, **data}
        for key, data in sorted(counts.items())
    ]


def collect(source, *, prevalence_only=False):
    metadata = json.loads((source / "capture.json").read_text())
    if metadata["slice_revision"] != SLICE_REVISION:
        raise ValueError(f"Expected slice revision {SLICE_REVISION}")
    profiles = source / "profiles.ndjson.gz"
    residents = list(read_trace(profiles))
    if len({r["id"] for r in residents}) != metadata["resident_count"] or len(residents) != metadata["resident_count"]:
        raise ValueError("Resident cohort differs from capture metadata")
    raw = Path(metadata.get("raw_trace_archive") or source / "raw-traces")
    if not prevalence_only and not raw.is_dir():
        raise ValueError(f"Raw resident traces are unavailable: {raw}")
    groups = defaultdict(lambda: {"residents": 0, "raw_only_residents": 0,
                                  "opcodes": defaultdict(Counter), "addresses": defaultdict(Counter)})
    validated = 0
    for index, resident in enumerate(residents, 1):
        group = groups[resident["group"]]
        group["residents"] += 1
        if resident.get("slice_skipped"):
            group["raw_only_residents"] += 1
            continue

        expected = Counter(resident["profile"])
        carrier_opcodes = {opcode_from_feature(feature) for feature in expected}
        nonpenalty_opcodes = {opcode_from_feature(feature) for feature in expected
                              if not feature.startswith("instruction-penalty|")}
        for opcode in carrier_opcodes:
            group["opcodes"][(opcode,)]["carriers"] += 1
        for opcode in nonpenalty_opcodes:
            group["opcodes"][(opcode,)]["carriers_excluding_penalty_only"] += 1
        if prevalence_only or resident["retained"] == 0:
            continue

        # Keep only queued actions and their source ordinals during the one raw pass.
        actions = {}

        def trace():
            for tick in read_semantic_trace(raw / f"{resident['id']}.ndjson.gz"):
                if tick["action_list"]:
                    actions[tick["tick"]] = {
                        "steps": {ordinal: {"action": step["action"]}
                                  for ordinal, step in enumerate(tick["steps"])
                                  if step.get("action") is not None},
                        "action_list": tick["action_list"],
                    }
                yield tick

        result = analyze_trace(trace(), resident["brain_size"], include_sites=True,
                               mate_radius_limits=metadata["mate_radius_limits"])
        observed = Counter()
        address_carriers = set()
        nonpenalty_addresses = set()
        nonpenalty_observed = set()
        for site in result["sites"]:
            opcode = f"0x{site['opcode']:02X}"
            address_key = (site["ip"], opcode)
            address_carriers.add(address_key)
            reasons = site["reasons"]
            if reasons != ["instruction-penalty"]:
                nonpenalty_addresses.add(address_key)
                nonpenalty_observed.add(opcode)
            for reason in reasons:
                observed[canonical_feature(site, reason, actions.get(site["tick"], {}))] += 1
            count_instance(group["opcodes"][(opcode,)], reasons)
            count_instance(group["addresses"][address_key], reasons)
        if result["executed"] != resident["steps"] or result["retained"] != resident["retained"] or observed != expected:
            raise ValueError(f"Exact counts disagree with corrected resident profile {resident['id']}")
        for key in address_carriers:
            group["addresses"][key]["carriers"] += 1
        for key in nonpenalty_addresses:
            group["addresses"][key]["carriers_excluding_penalty_only"] += 1
        if nonpenalty_observed != nonpenalty_opcodes:
            raise ValueError(f"Nonpenalty carriers disagree for resident {resident['id']}")
        validated += 1
        if index % 100 == 0:
            print(f"Scanned {index:,}/{len(residents):,} residents", flush=True)

    output = {}
    for group, data in groups.items():
        output["unassigned" if group is None else f"S{group}"] = {
            "residents": data["residents"],
            "raw_only_residents": data["raw_only_residents"],
            "opcodes": entries(data["opcodes"], ("opcode",)) if not prevalence_only else [
                {"opcode": key[0], "carriers": counts["carriers"],
                 "carriers_excluding_penalty_only": counts["carriers_excluding_penalty_only"]}
                for key, counts in sorted(data["opcodes"].items())
            ],
            "addresses": entries(data["addresses"], ("ip", "opcode")),
        }
    captured_retained = sum(r["retained"] for r in residents if not r.get("slice_skipped"))
    if not prevalence_only:
        totals = [
            sum(row["retained_steps"] for group in output.values() for row in group[field])
            for field in ("opcodes", "addresses")
        ]
        if totals != [captured_retained, captured_retained] or captured_retained != metadata["retained_steps"]:
            raise ValueError("Aggregate instruction totals disagree with capture")
    with profiles.open("rb") as stream:
        profile_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "format": "unique-retained-instructions-v1",
        "mode": "carrier-prevalence" if prevalence_only else "unique-instructions",
        "opening_tick": metadata["opening_tick"], "closing_tick": metadata["closing_tick"],
        "species_method": metadata["species_method"], "slice_revision": metadata["slice_revision"],
        "profiles_sha256": profile_sha, "checkpoint_sha256": metadata["checkpoint_sha256"],
        "residents": len(residents), "resliced_residents": validated,
        "captured_retained_steps": captured_retained, "groups": output,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--prevalence-only", action="store_true")
    args = parser.parse_args()
    data = collect(args.source, prevalence_only=args.prevalence_only)
    with args.output.open("x") as stream:
        json.dump(data, stream, separators=(",", ":"))
        stream.write("\n")


if __name__ == "__main__":
    main()
