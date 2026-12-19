"""Observed VM data provenance and a backward slice of consequential operations.

This is an observed-execution analysis. It does not predict the alternate
world that deleting a byte, a branch or a failed-but-contested action creates.
"""

from collections import Counter, defaultdict
import gzip
import hashlib
import json
import os
from pathlib import Path

FORMAT = "observed-impact-v1"
SLICE_REVISION = "observed-effects-v2"  # Bump when retained effects or their interpretation changes.
SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
DEFAULT_MAX_SLICE_STEPS = 500_000
_FLOW = {"HALT", "JUMP", "JUMP_REL", "CALL", "RET", "JUMP_IF_ZERO",
         "JUMP_IF_NEQ", "JUMP_GT", "JUMP_EQ", "JUMP_LT"}


def exact_trace_outcomes(rows, actions=()):
    """Translate engine phase observations without treating all failures as no-ops."""
    labels = []
    for ordinal, row in enumerate(rows):
        status = row["status"]
        action = actions[ordinal] if ordinal < len(actions) else None
        if status == "conflict":
            label = "contested"
        elif status in ("placed", "removed", "own_cell") and row["placement_batch_paid"] is False:
            label = "paid" if row["build_cost_fraction"] else "no-effect"
        elif status == "own_cell":
            label = "renewed"
        elif status in ("placed", "removed", "switched", "seed_launched"):
            label = "committed"
        elif status == "seed_unviable" and action is not None and not any(
                action.get(key) for key in ("energy", "water", "nutrients", "launch_power")):
            label = "no-effect"
        elif status in ("seed_unviable", "seed_unaffordable") or row["build_cost_fraction"]:
            label = "paid"
        elif status in ("not_processed", "duplicate_tile", "rejected", "out_of_bounds",
                        "no_cell", "already_set"):
            label = "no-effect"
        else:
            label = "unknown"
        labels.append(label)
    return labels


def read_ticks(path):
    with gzip.open(path, "rt") as raw:
        for line in raw:
            yield json.loads(line)


def analyze_trace(ticks, brain_size, *, include_sites=False):
    """Return byte overlap, executed and retained IP counts, and optional step links.

    Detailed traces supply exact ordered accesses. Basic archived traces supply
    observed resolved reads/writes and fetched operand values, with fetch offsets
    inferred from the archived VM's code wrap. Unknown outcomes remain roots.
    """
    from plantbraingrid.brain_probe import _name, code_addr

    if brain_size <= 0:
        raise ValueError("brain_size must be positive")

    addresses = defaultdict(Counter)
    last_write = {}
    last_change = {}
    unread_addresses = set()
    executed = Counter()
    memory_links = Counter()
    possible_hereditary = Counter()
    nodes = []
    roots = {}
    profile = {"detailed_ticks": 0, "basic_ticks": 0, "missing_ticks": 0, "halted_ticks": 0, "penalized_ticks": 0}
    last_flow = None
    last_register = None
    previous_tick = None

    def link(edges, parent, edge_type, address, current):
        if parent is not None and parent != current:
            edge = (parent, edge_type, address)
            if edge not in edges:
                edges.append(edge)

    def observe_read(address, kind, edges, current):
        addresses[address][kind] += 1
        writer = last_write.get(address)
        if writer is not None:
            unread_addresses.discard(address)
            addresses[address][f"{kind}_after_write"] += 1
            # Earlier accesses within one instruction can write then read the same location.
            if writer != current:
                source_tick, _, source_ip, _, _ = nodes[writer]
                memory_links[source_ip, ip, kind, address, source_tick != tick] += 1
        address_writer = last_change.get(address)
        link(edges, address_writer, kind, address, current)

    for row in ticks:
        tick = row["tick"]
        if (previous_tick is not None and tick != previous_tick + 1) or "steps" not in row:
            last_write.clear()
            last_change.clear()
            unread_addresses.clear()
            last_flow = last_register = None
        previous_tick = tick
        if "steps" not in row:
            profile["missing_ticks"] += 1
            continue
        steps = row["steps"]
        profile["halted_ticks"] += bool(row.get("halted"))
        profile["penalized_ticks"] += bool(row.get("hit_instruction_limit"))
        detailed = bool(steps) and all("accesses" in st for st in steps)
        profile["detailed_ticks" if detailed else "basic_ticks"] += 1
        outcomes = row.get("action_outcomes") or []
        emitted = row.get("seeds_launched")
        if emitted is None:
            emitted = sum(a.get("status") == "seed_launched" for a in row.get("action_results", ()))
        needs_mate = bool(emitted or row.get("selected_mate_id"))
        stack = []
        last_draw = None
        for ordinal, st in enumerate(steps):
            ip, op = st["ip"], st["opcode"]
            name = _name(op)
            current = len(nodes)
            executed[ip] += 1
            edges = []
            # Most instruction-limit steps share this one immutable root.
            why = ("instruction-penalty",) if row.get("hit_instruction_limit") else ()
            link(edges, last_flow, "control", None, current)
            if detailed:
                accesses = st["accesses"]
            else:
                accesses = [(kind, code_addr(ip + offset, brain_size), value, value)
                            for offset, (kind, value) in enumerate(
                                [("opcode", st.get("raw_opcode", op)),
                                 *(("operand", arg) for arg in st.get("args", ()))])]
                accesses.extend(("read", a, v, v) for a, v in st.get("reads", ()))
                accesses.extend(("write", a, before, after) for a, before, after in st.get("writes", ()))
            for kind, address, before, after in accesses:
                if kind in ("opcode", "operand", "read"):
                    observe_read(address, kind, edges, current)
                elif kind == "write":
                    count = addresses[address]
                    count["writes"] += 1
                    if address in unread_addresses:
                        count["overwritten_before_read"] += 1
                    last_write[address] = current
                    unread_addresses.add(address)
                    if before != after:
                        count["changed"] += 1
                        last_change[address] = current
                    else:
                        count["same_value"] += 1
                elif kind == "resolve":
                    if address & 0xC000 == 0xC000:
                        link(edges, last_register, "last-register", before, current)
                    if address & 0xC000 == 0x8000 and before != after:
                        last_register = current
                elif kind == "stack_push":
                    stack.append(current)
                elif kind == "stack_pop":
                    if stack:
                        link(edges, stack.pop(), "return-address", address, current)
                elif kind == "random_draw":
                    link(edges, last_draw, "rng-sequence", None, current)
                    last_draw = current
            if not detailed:
                if name == "CALL":
                    stack.append(current)
                elif name == "RET" and stack:
                    link(edges, stack.pop(), "return-address", None, current)
                if name == "RANDOMIZE":
                    link(edges, last_draw, "rng-sequence-unresolved", None, current)
                    last_draw = current
            action_index = st.get("action")
            if action_index is not None and action_index >= 0:
                outcome = outcomes[action_index] if action_index < len(outcomes) else "unknown"
                if outcome != "no-effect":
                    why += (f"action-{outcome}",)
            if needs_mate and (st.get("criterion") is not None or name.startswith("MATE_BY_")):
                why += ("mate-criterion",)
            if name in _FLOW or st["next_ip"] != code_addr(ip + 1 + len(st.get("args", ())), brain_size):
                last_flow = current
            if why:
                roots[current] = why
            nodes.append((tick, ordinal, ip, op, edges))
        offspring = emitted + row.get("seeds_fathered", 0)
        if offspring:
            possible_hereditary.update({address: offspring for address in last_change})
    for address in unread_addresses:
        addresses[address]["last_write_unread"] += 1

    dependencies = {}
    for i in range(len(nodes) - 1, -1, -1):
        if i not in roots and i not in dependencies:
            continue
        for parent, kind, _ in nodes[i][4]:
            if kind not in roots.get(parent, ()):
                paths = dependencies.get(parent)
                if paths is None:
                    dependencies[parent] = {kind}
                else:
                    paths.add(kind)
    site_stats = defaultdict(lambda: {"roots": Counter(), "dependencies": Counter()})
    sites = []
    retained = Counter()
    for i, (tick, ordinal, ip, op, edges) in enumerate(nodes):
        reasons = roots.get(i, ())
        paths = dependencies.get(i, ())
        if not reasons and not paths:
            continue
        retained[ip] += 1
        summary = site_stats[ip]
        summary["roots"].update(reasons)
        summary["dependencies"].update(paths)
        if include_sites:
            links = [[nodes[parent][0], nodes[parent][1], kind, address]
                     for parent, kind, address in sorted(edges, key=lambda e: (e[0], e[1], str(e[2])))]
            sites.append({"tick": tick, "ordinal": ordinal, "ip": ip, "opcode": op,
                          "reasons": sorted((*reasons, *paths)), "inputs": links})
    sets = {label: {a for a, n in addresses.items() if any(n[k] for k in kinds)}
            for label, kinds in (("fetched", ("opcode", "operand")),
                                 ("read", ("read",)), ("written", ("writes",)))}
    overlap = Counter("|".join(label for label, members in sets.items() if a in members)
                      for a in addresses)
    result = {"format": FORMAT, "overlap": dict(overlap), "coverage": profile, "executed": len(nodes),
              "write_access_edges": [[*key, n] for key, n in sorted(memory_links.items())],
              "possible_hereditary": dict(possible_hereditary),
              "retained": retained.total(), "addresses": dict(addresses),
              "steps": {ip: {"executed": n, "retained": retained[ip], **site_stats[ip]}
                        for ip, n in sorted(executed.items())}}
    if include_sites:
        result["sites"] = sorted(sites, key=lambda s: (s["tick"], s["ordinal"]))
    return result


def analyze_trace_bounded(ticks, brain_size, *, include_sites=False, max_steps=None):
    """Return a full slice or an explicit raw-only record with an exact step count."""
    if max_steps is None:
        max_steps = int(os.environ.get("PBG_MAX_SLICE_STEPS", DEFAULT_MAX_SLICE_STEPS))
    if max_steps <= 0:
        raise ValueError("PBG_MAX_SLICE_STEPS must be positive")

    class SliceLimitReached(Exception):
        pass

    remaining = iter(ticks)
    executed = 0

    def bounded():
        nonlocal executed
        for row in remaining:
            executed += len(row.get("steps", ()))
            if executed > max_steps:
                raise SliceLimitReached
            yield row

    try:
        return analyze_trace(bounded(), brain_size, include_sites=include_sites)
    except SliceLimitReached:
        pass
    # The analyzer's graph is released before scanning the remaining tick records.
    executed += sum(len(row.get("steps", ())) for row in remaining)
    return {
        "format": FORMAT, "status": "raw-only-step-limit", "executed": executed,
        "retained": None, "max_slice_steps": max_steps,
    }


def write_impact_index(directory, picks, brain_sizes, *, context="../index.md", historical_fathers=None):
    """Analyze raw streams one plant at a time and publish the compact review."""
    from pathlib import Path

    from plantbraingrid.brain_probe import _pbg

    root = Path(directory)
    native_path = Path(_pbg().__file__).resolve()
    with native_path.open("rb") as stream:
        native_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    step_limit = int(os.environ.get("PBG_MAX_SLICE_STEPS", DEFAULT_MAX_SLICE_STEPS))
    rows = []
    for rank, plants in picks.items():
        for plant in plants:
            stem = f"S{rank}/{plant}"
            trace = root / f"{stem}_trace.jsonl.gz"
            if not trace.is_file():
                raise ValueError(f"Impact trace missing for S{rank} plant {plant}")
            plant_ticks = read_ticks(trace)
            if historical_fathers is not None:
                father_counts = historical_fathers.get(plant, {})
                plant_ticks = (dict(row, seeds_fathered=row.get("seeds_fathered", father_counts.get(row["tick"], 0)))
                               for row in plant_ticks)
            result = analyze_trace_bounded(plant_ticks, brain_sizes[plant], max_steps=step_limit)
            (root / f"{stem}_impact.json").write_text(json.dumps(result, separators=(",", ":")) + "\n")
            rows.append((rank, plant, stem, result))
    totals = Counter()
    root_counts = Counter()
    raw_only = []
    for _, _, _, result in rows:
        if result["retained"] is None:
            raw_only.append(result["executed"])
            continue
        totals.update(result["coverage"])
        totals.update(executed=result["executed"], retained=result["retained"])
        for site in result["steps"].values():
            root_counts.update(site["roots"])
    out = [
        "# Observed brain impact", "",
        f"**{len(rows)} plants.** The retained slice includes {totals['retained']:,} of "
        f"{totals['executed']:,} observed instructions across {len(rows) - len(raw_only)} sliced lives.",
        *([f"{len(raw_only)} plants exceeded the instruction budget and have complete raw traces "
           f"covering {sum(raw_only):,} additional instructions. These are excluded from slice totals. "
           "Set `PBG_MAX_SLICE_STEPS` to a higher positive limit when reslicing if memory permits."]
          if raw_only else []),
        "", "The compact lists emphasize committed behavior. Charged rejects, renewals, contests, "
        "unknown queue outcomes and instruction-limit penalties have separate counts. "
        "HALT and the tick-local RNG sequence are retained only when they feed consequential steps. "
        "The byte profiles count both "
        "the latest observed writes and overwritten-before-read definitions. Same-value writes do "
        "not introduce a new value dependency.",
        "", "Each byte profile records write-to-access edges as [producer IP, consumer IP, "
        "access kind, byte address, cross-tick, count]. Opcode fetch, operand fetch and data read "
        "are kept separate. The raw stream contains each access in order.",
        "", "Potential inheritance is in the separate `possible_hereditary` byte field. "
        "It counts seed events with a currently modified active byte. These are possible, "
        "not confirmed, parental contributions and do not affect the primary slice. "
        "The recombination source and mutation for each offspring byte are not recorded.",
        *(["", "For this review, archived paternal callbacks supplement the first 1,000 ticks only."]
          if historical_fathers is not None else []),
        "", "This is an observed-path slice. Branch and control dependencies are conservative. "
        "It does not establish what would happen if a genome byte or instruction were removed. "
        "A missing terminal tick may be a removal before brain execution or an unavailable trace.",
        "", f"Trace coverage is {totals['detailed_ticks']:,} detailed plant-ticks, "
        f"{totals['basic_ticks']:,} basic plant-ticks, and {totals['missing_ticks']:,} missing plant-ticks. "
        "Basic traces reconstruct operand addresses and lack exact LAST routing and access order.",
        "", f"[Full sample, body cards and raw probe summaries]({context})", "",
        "| Recorded root kind | Instructions |", "|---|---:|",
    ]
    out.extend(f"| {label} | {n:,} |" for label, n in root_counts.most_common())
    out.extend(["", "| Plant | Retained / observed | Main recorded effect sites | Drilldown |",
                "|---|---:|---|---|"])
    for rank, plant, stem, result in rows:
        if result["retained"] is None:
            out.append(f"| S{rank} {plant} | Raw only / {result['executed']:,} | "
                       f"Exceeded {result['max_slice_steps']:,} step budget | "
                       f"[Status]({stem}_impact.json) · [raw ordered trace]({stem}_trace.jsonl.gz) |")
            continue
        main = ("action-committed", "mate-criterion")
        effect_sites = sorted(((sum(row["roots"].get(kind, 0) for kind in main), ip)
                               for ip, row in result["steps"].items()), reverse=True)
        top = ", ".join(f"`0x{ip:04X}` ×{n:,}" for n, ip in effect_sites[:5] if n) or "—"
        out.append(f"| S{rank} {plant} | {result['retained']:,} / {result['executed']:,} | "
                   f"{top} | [Byte and impact profile]({stem}_impact.json) · "
                   f"[raw ordered trace]({stem}_trace.jsonl.gz) |")
    (root / "index.md").write_text("\n".join(out) + "\n")
    summary = {"format": FORMAT, "plants": len(rows), "totals": dict(totals),
               "native_binding": str(native_path), "native_sha256": native_sha256,
               "slicer_sha256": SOURCE_SHA256, "slice_revision": SLICE_REVISION,
               "slice_step_limit": step_limit,
               "roots": dict(root_counts), "picks": picks}
    if raw_only:
        summary.update(raw_only_plants=len(raw_only), raw_only_executed=sum(raw_only))
        summary["totals"].setdefault("executed", 0)
        summary["totals"].setdefault("retained", 0)
    (root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary
