#!/usr/bin/env python3
"""Export representative species listings from existing corrected brain traces."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if __package__:
    from .capture_brain_population import SLICE_REVISION, analyze_trace, read_trace
else:
    from capture_brain_population import SLICE_REVISION, analyze_trace, read_trace

from plantbraingrid.brain_probe import _name
from plantbraingrid.brain_viewer import format_instruction

FORMAT = "species-execution-v2"
ROOTS = {"action-committed", "action-renewed", "action-paid", "action-contested",
         "mate-criterion", "mate-radius"}


def read_json(path):
    return json.loads(path.read_text())


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def behavior_sites(sites):
    """Keep the reverse dependency closure of observed behavior roots."""
    dependency_roles = defaultdict(set)
    retained = []
    for site in reversed(sites):
        key = site["tick"], site["ordinal"]
        roots = ROOTS.intersection(site["reasons"])
        if key in dependency_roles or roots:
            retained.append(dict(site, reasons=sorted(roots | dependency_roles.get(key, set()))))
            for tick, ordinal, kind, _ in site["inputs"]:
                dependency_roles[tick, ordinal].add(kind)
    retained.reverse()
    return retained


def signature(profile):
    return frozenset(motif for motif, n in profile.items()
                     if n and motif.partition("|")[0] in ROOTS)


def similarity(a, b):
    return len(a & b) / len(a | b)


def reproductive_signature(motifs):
    return frozenset(m for m in motifs
                     if m.startswith(("mate-criterion|", "mate-radius|")) or "|LaunchSeed" in m)


def select_variants(members, max_variants, similarity_floor=0.67):
    by_signature = defaultdict(list)
    for member in members:
        if member["signature"]:
            by_signature[member["signature"]].append(member)
    remaining = set(by_signature)
    reproduction = {key: reproductive_signature(key) for key in remaining}
    nearby = {key: {other for other in remaining if reproduction[other] == reproduction[key]
                    and similarity(key, other) >= similarity_floor} for key in remaining}
    variants = []
    while remaining and len(variants) < max_variants:
        anchor = min(remaining, key=lambda key: (
            -sum(len(by_signature[other]) for other in remaining & nearby[key]),
            -len(by_signature[key]), tuple(sorted(key)),
        ))
        family = remaining & nearby[anchor]
        remaining.difference_update(family)
        represented = [member for key in family for member in by_signature[key]]
        if len(represented) < 2:
            break
        representative = min(by_signature[anchor], key=lambda r: (-r["ticks"], r["steps"], r["id"]))
        variants.append((representative, sorted(represented, key=lambda r: r["id"]), len(by_signature[anchor])))
    return variants


def load_population(source):
    meta_path = source / "capture.json"
    metadata = read_json(meta_path)
    require_revision(metadata)
    profiles = source / "profiles.ndjson.gz"
    raw = Path(metadata.get("raw_trace_archive") or source / "raw-traces")
    groups = defaultdict(list)
    seen = set()
    for row in read_trace(profiles):
        plant = row["id"]
        if plant in seen:
            raise ValueError(f"Repeated resident {plant}")
        seen.add(plant)
        group = "unassigned" if row["group"] is None else f"S{row['group']}"
        groups[group].append({
            "id": plant, "ticks": row["ticks"], "steps": row["steps"], "retained": row["retained"],
            "brain_size": row["brain_size"], "raw": raw / f"{plant}.ndjson.gz",
            "signature": signature(row["profile"]), "raw_only": bool(row.get("slice_skipped")),
        })
    if len(seen) != metadata["resident_count"]:
        raise ValueError("Population profiles differ from the opening cohort size")
    return groups, {
        "source": str(source.resolve()), "source_sha256": sha256(profiles),
        "checkpoint_sha256": metadata.get("checkpoint_sha256"),
        "native_sha256": metadata.get("native_sha256"), "species_method": metadata.get("species_method"),
        "opening_tick": metadata["opening_tick"], "closing_tick": metadata["closing_tick"],
        "mate_radius_limits": metadata.get("mate_radius_limits"),
    }


def require_revision(metadata):
    if metadata.get("slice_revision") != SLICE_REVISION:
        raise ValueError(f"Execution listing requires {SLICE_REVISION}")


def verified_mate_limits(summary):
    if summary.get("mate_radius_limits") is not None:
        return summary["mate_radius_limits"]
    native = Path(summary["native_binding"]).resolve()
    if sha256(native) != summary["native_sha256"]:
        raise ValueError("Brain review native binding checksum differs")
    cmd = [
        sys.executable, "-I", "-c",
        "import json, sys; from pathlib import Path; "
        "path = Path(sys.argv[1]); sys.path.insert(0, str(path.parent)); "
        "import _plantbraingrid as p; "
        "assert Path(p.__file__).resolve() == path; c = p.get_config(); "
        "print(json.dumps([c.max_mate_distance, c.max_mate_search_radius]))",
        str(native),
    ]
    return json.loads(subprocess.check_output(cmd, cwd=native.parent, text=True))


def load_newborns(brain_dir, impact_dir):
    digest_path = brain_dir / "digest.json"
    digest = read_json(digest_path)
    summary_path = impact_dir / "summary.json"
    summary = read_json(summary_path)
    require_revision(summary)
    if digest["picks"] != summary["picks"]:
        raise ValueError("Standard active-impact review and newborn sample differ")
    groups = defaultdict(list)
    for row in digest["rows"]:
        plant, group = row["plant"], f"S{row['rank']}"
        probe = read_json(brain_dir / group / f"{plant}_probe.json")
        impact = read_json(impact_dir / group / f"{plant}_impact.json")
        profile = {f"{role}|{ip}": n for ip, entry in impact.get("steps", {}).items()
                   for role, n in entry["roots"].items()}
        groups[group].append({
            "id": plant, "ticks": row["ticks"], "steps": impact["executed"], "retained": impact["retained"],
            "brain_size": probe["brain_size"], "raw": impact_dir / group / f"{plant}_trace.jsonl.gz",
            "signature": signature(profile), "raw_only": impact["retained"] is None,
        })
    return groups, {
        "source": str(impact_dir.resolve()), "source_sha256": sha256(summary_path),
        "digest_sha256": sha256(digest_path), "native_sha256": summary.get("native_sha256"),
        "opening_tick": digest["tick"], "closing_tick": digest["tick"] + digest["ticks"],
        "mate_radius_limits": verified_mate_limits(summary),
    }


def transition(step):
    name = _name(step["opcode"])
    if name == "CALL":
        return "call"
    if name == "RET":
        return "return"
    if name == "HALT":
        return "halt"
    if name in ("JUMP", "JUMP_REL") or (name.startswith("JUMP_") and step.get("branch_taken") is True):
        return "taken-jump"
    return "fallthrough"


def instruction_key(step):
    return step["ip"], step["opcode"], step.get("raw_opcode", step["opcode"]), tuple(step["args"])


def key_text(key):
    ip, opcode, raw_opcode, args = key
    return f"{ip:04X}:{opcode:02X}:{raw_opcode:02X}:{bytes(args).hex()}"


def formatted_operands(name, args):
    try:
        return format_instruction(name, list(args)).partition(" ")[2].strip()
    except (IndexError, ValueError):
        return " ".join(f"{byte:02X}" for byte in args)


def listing(member, limits):
    def trace():
        # Use the same outcome normalization as the resident population slicer.
        if __package__:
            from .capture_brain_population import read_semantic_trace
        else:
            from capture_brain_population import read_semantic_trace
        yield from read_semantic_trace(member["raw"])

    result = analyze_trace(trace(), member["brain_size"], include_sites=True, mate_radius_limits=limits)
    if result["executed"] != member["steps"] or result["retained"] != member["retained"]:
        raise ValueError(f"Retained or executed count differs for specimen {member['id']}")
    per_tick = defaultdict(list)
    for site in behavior_sites(result["sites"]):
        per_tick[site["tick"]].append(site)
    mate_status = {(s["tick"], s["ordinal"]): s["status"] for s in result["mate_sites"]}
    del result
    rows = {}
    flows = defaultdict(Counter)
    accesses = defaultdict(Counter)
    observed_keys = {}
    first_ticks = {}
    for tick in trace():
        steps = tick.get("steps", ())
        previous = None
        for site in per_tick.get(tick["tick"], ()):
            ordinal = site["ordinal"]
            step = steps[ordinal]
            key = instruction_key(step)
            row = rows.setdefault(key, Counter())
            row["retained"] += 1
            if any(before != after for _, before, after in step.get("writes", ())):
                row["changed"] += 1
            row.update(f"role:{role}" for role in site["reasons"] if role != "instruction-penalty")
            status = mate_status.get((site["tick"], ordinal))
            if status:
                row[f"mate:{status}"] += 1
            first_ticks.setdefault(key, (tick["tick"], ordinal))
            observed_keys[tick["tick"], ordinal] = key
            accesses[key].update(tuple(access) for access in step.get("accesses", ())
                                 if access[0] in {"read", "write", "resolve"})
            if previous is not None:
                prior_ordinal, prior_key = previous
                interval = steps[prior_ordinal:ordinal]
                if any(left["next_ip"] != right["ip"]
                       for left, right in zip(interval, steps[prior_ordinal+1:ordinal+1])):
                    raise ValueError(f"Nonconsecutive raw execution at {tick['tick']} for {member['id']}")
                skipped = ordinal - prior_ordinal - 1
                if skipped:
                    transfers = tuple((s["ip"], s["next_ip"], kind) for s in interval
                                      if (kind := transition(s)) != "fallthrough")
                    flow = (key, "through-skipped", skipped, transfers)
                else:
                    flow = (key, transition(interval[0]), 0, ())
                flows[prior_key][flow] += 1
            previous = ordinal, key

    versions = Counter(key[0] for key in rows)
    inputs = defaultdict(Counter)
    for sites in per_tick.values():
        for site in sites:
            target = observed_keys[site["tick"], site["ordinal"]]
            for tick, ordinal, kind, address in site["inputs"]:
                source = observed_keys[tick, ordinal]
                inputs[target][source, kind, address] += 1
    output = []
    for key, counts in sorted(rows.items()):
        ip, opcode, raw_opcode, args = key
        name = _name(opcode)
        output.append({
            "key": key_text(key), "ip": ip, "opcode": opcode, "raw_opcode": raw_opcode,
            "mnemonic": name, "operands": formatted_operands(name, args), "args": list(args),
            "retained": counts["retained"], "changed": counts["changed"],
            "multiple_versions": versions[ip] > 1,
            "roles": {k[5:]: n for k, n in sorted(counts.items()) if k.startswith("role:")},
            "mate_statuses": {k[5:]: n for k, n in sorted(counts.items()) if k.startswith("mate:")},
            "example": {"tick": first_ticks[key][0], "ordinal": first_ticks[key][1]},
            "access_variants": len(accesses[key]),
            "access_examples": [{"kind": kind, "address": address, "before": before,
                                 "after": after, "count": n}
                                for (kind, address, before, after), n in accesses[key].most_common(8)],
            "inputs": [{"source": candidate[0], "source_key": key_text(candidate), "kind": kind,
                        "address": address, "count": n}
                       for (candidate, kind, address), n in inputs[key].most_common()],
            "flows": [{"target": target[0], "target_key": key_text(target), "kind": kind, "count": n,
                       "skipped": skipped, "transfers": [list(t) for t in transfers]}
                      for (target, kind, skipped, transfers), n in flows[key].most_common()],
        })
    return output


def shared_listing(members, limits):
    forms = {}
    edges = defaultdict(Counter)
    edge_carriers = defaultdict(Counter)
    inputs = defaultdict(Counter)
    input_carriers = defaultdict(Counter)
    for member in members:
        for row in listing(member, limits):
            key = row["key"]
            if key not in forms:
                forms[key] = dict(row, carriers=0, retained=0, changed=0, roles=Counter(),
                                  mate_statuses=Counter(), example_plant=member["id"])
            aggregate = forms[key]
            aggregate["carriers"] += 1
            aggregate["retained"] += row["retained"]
            aggregate["changed"] += row["changed"]
            aggregate["roles"].update(row["roles"])
            aggregate["mate_statuses"].update(row["mate_statuses"])
            for flow in row["flows"]:
                ident = (flow["target"], flow["target_key"], flow["kind"], flow["skipped"],
                         tuple(tuple(transfer) for transfer in flow["transfers"]))
                edges[key][ident] += flow["count"]
                edge_carriers[key][ident] += 1
            for dependency in row["inputs"]:
                ident = dependency["source"], dependency["source_key"], dependency["kind"], dependency["address"]
                inputs[key][ident] += dependency["count"]
                input_carriers[key][ident] += 1

    shared = {key for key, row in forms.items() if row["carriers"] >= 2}
    versions = Counter(forms[key]["ip"] for key in shared)
    rows = []
    for key in sorted(shared):
        row = forms[key]
        row["multiple_versions"] = versions[row["ip"]] > 1
        row["flows"] = [
            {"target": target, "target_key": target_key, "kind": kind, "skipped": skipped,
             "transfers": [list(transfer) for transfer in transfers], "count": n,
             "carriers": edge_carriers[key][ident]}
            for ident, n in edges[key].most_common()
            for target, target_key, kind, skipped, transfers in (ident,)
            if target_key in shared and edge_carriers[key][ident] >= 2
        ]
        row["inputs"] = [
            {"source": source, "source_key": source_key, "kind": kind, "address": address,
             "count": n, "carriers": input_carriers[key][ident]}
            for ident, n in inputs[key].most_common()
            for source, source_key, kind, address in (ident,)
            if source_key in shared and input_carriers[key][ident] >= 2
        ]
        rows.append(row)
    return rows


def export(groups, metadata, mode, max_variants):
    output = {}
    for group, members in sorted(groups.items(), key=lambda item: (item[0] == "unassigned", int(item[0][1:])
                                                                     if item[0].startswith("S") else 0)):
        variants = []
        for representative, family, exact_support in select_variants(members, max_variants):
            rows = shared_listing(family, metadata["mate_radius_limits"])
            if not rows:
                continue
            rank = len(variants) + 1
            variants.append({
                "id": f"{group}-V{rank}", "label": f"Variant {rank} · #{representative['id']}",
                "carriers": len(family), "member_ids": [r["id"] for r in family],
                "exact_signature_carriers": exact_support,
                "anchor_motifs": sorted(representative["signature"]),
                "observed": sum(r["ticks"] for r in family), "representative_ids": [representative["id"]],
                "retained": sum(row["retained"] for row in rows), "rows": rows,
                "raw_trace": str(representative["raw"].resolve()),
                "raw_trace_sha256": sha256(representative["raw"]),
            })
        output[group] = {"residents": len(members), "variants": variants,
                         "raw_only": sum(r["raw_only"] for r in members),
                         "no_behavior": sum(not r["signature"] and not r["raw_only"] for r in members),
                         "unlisted": sum(bool(r["signature"]) for r in members) - sum(v["carriers"] for v in variants)}
        print(f"{group}: {len(variants)} variants, "
              f"{sum(v['carriers'] for v in variants)}/{len(members)} family members", flush=True)
    return {"format": FORMAT, "slice_revision": SLICE_REVISION, "mode": mode,
            "groups": output, "max_variants": max_variants,
            "support_definition": (
                "Profile family has identical recorded reproduction motifs and Jaccard similarity "
                "at least 0.67 to the anchor over all recorded root motifs. Each displayed "
                "exact instruction form and flow was retained in at least two distinct family members."
            ),
            "exporter_sha256": sha256(Path(__file__)), **metadata}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--population", type=Path)
    inputs.add_argument("--brain-review", type=Path)
    parser.add_argument("--impact", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-variants", type=int, default=3)
    args = parser.parse_args()
    if args.max_variants < 1:
        parser.error("--max-variants must be positive")
    if args.out.exists():
        parser.error(f"output already exists: {args.out}")
    if bool(args.brain_review) != bool(args.impact):
        parser.error("--brain-review and --impact must be supplied together")
    if args.population:
        groups, metadata = load_population(args.population)
        mode = "opening-residents"
    else:
        groups, metadata = load_newborns(args.brain_review, args.impact)
        mode = "selected-newborns"
    payload = export(groups, metadata, mode, args.max_variants)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=args.out.parent) as stream:
        json.dump(payload, stream, separators=(",", ":"))
        stream.write("\n")
        stream.flush()
        os.link(stream.name, args.out)


if __name__ == "__main__":
    main()
