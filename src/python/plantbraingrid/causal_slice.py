"""Observed VM data provenance and a backward slice of consequential operations.

This is an observed-execution analysis. It does not predict the alternate
world that deleting a byte, a branch or a failed-but-contested action creates.
"""

from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path

FORMAT = "observed-impact-v1"
SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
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
    read_writes = set()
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
            edges.add((parent, edge_type, address))

    def observe_read(address, kind, edges, current):
        addresses[address][kind] += 1
        writer = last_write.get(address)
        if writer is not None:
            read_writes.add(writer)
            addresses[address][f"{kind}_after_write"] += 1
            source_index = writer[0]
            # Earlier accesses within one instruction can write then read the same location.
            if source_index != current:
                source_tick, _, source_ip, _, _ = nodes[source_index]
                memory_links[source_ip, ip, kind, address, source_tick != tick] += 1
        address_writer = last_change.get(address)
        link(edges, address_writer, kind, address, current)

    for row in ticks:
        tick = row["tick"]
        if (previous_tick is not None and tick != previous_tick + 1) or "steps" not in row:
            last_write.clear()
            last_change.clear()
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
            edges = set()
            why = []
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
                    old_writer = last_write.get(address)
                    if old_writer is not None and old_writer not in read_writes:
                        count["overwritten_before_read"] += 1
                    last_write[address] = (current, address, count["writes"])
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
                    why.append(f"action-{outcome}")
            if needs_mate and (st.get("criterion") is not None or name.startswith("MATE_BY_")):
                why.append("mate-criterion")
            if row.get("hit_instruction_limit"):
                why.append("instruction-penalty")
            if name in _FLOW or st["next_ip"] != code_addr(ip + 1 + len(st.get("args", ())), brain_size):
                last_flow = current
            if why:
                roots[current] = set(why)
            nodes.append((tick, ordinal, ip, op, edges))
        offspring = emitted + row.get("seeds_fathered", 0)
        if offspring:
            possible_hereditary.update({address: offspring for address in last_change})
    for address, writer in last_write.items():
        if writer not in read_writes:
            addresses[address]["last_write_unread"] += 1

    keep = {index: set(reasons) for index, reasons in roots.items()}
    for i in range(len(nodes) - 1, -1, -1):
        if i not in keep:
            continue
        for parent, kind, _ in nodes[i][4]:
            keep.setdefault(parent, set()).add(kind)
    site_stats = defaultdict(lambda: {"roots": Counter(), "dependencies": Counter()})
    sites = []
    for i, reasons in keep.items():
        tick, ordinal, ip, op, edges = nodes[i]
        summary = site_stats[ip]
        summary["roots"].update(roots.get(i, ()))
        summary["dependencies"].update(reasons - roots.get(i, set()))
        if include_sites:
            links = [[nodes[parent][0], nodes[parent][1], kind, address]
                     for parent, kind, address in sorted(edges, key=lambda e: (e[0], e[1], str(e[2])))]
            sites.append({"tick": tick, "ordinal": ordinal, "ip": ip, "opcode": op,
                          "reasons": sorted(reasons), "inputs": links})
    retained = Counter(nodes[i][2] for i in keep)
    sets = {label: {a for a, n in addresses.items() if any(n[k] for k in kinds)}
            for label, kinds in (("fetched", ("opcode", "operand")),
                                 ("read", ("read",)), ("written", ("writes",)))}
    overlap = Counter("|".join(label for label, members in sets.items() if a in members)
                      for a in addresses)
    result = {"format": FORMAT, "overlap": dict(overlap), "coverage": profile, "executed": len(nodes),
              "write_access_edges": [[*key, n] for key, n in sorted(memory_links.items())],
              "possible_hereditary": dict(possible_hereditary),
              "retained": len(keep), "addresses": dict(addresses),
              "steps": {ip: {"executed": n, "retained": retained[ip], **site_stats[ip]}
                        for ip, n in sorted(executed.items())}}
    if include_sites:
        result["sites"] = sorted(sites, key=lambda s: (s["tick"], s["ordinal"]))
    return result


def write_impact_index(directory, picks, brain_sizes, *, context="../index.md", historical_fathers=None):
    """Analyze raw streams one plant at a time and publish the compact review."""
    from pathlib import Path

    from plantbraingrid.brain_probe import _pbg

    root = Path(directory)
    native_path = Path(_pbg().__file__).resolve()
    with native_path.open("rb") as stream:
        native_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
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
            result = analyze_trace(plant_ticks, brain_sizes[plant])
            (root / f"{stem}_impact.json").write_text(json.dumps(result, separators=(",", ":")) + "\n")
            rows.append((rank, plant, stem, result))
    totals = Counter()
    root_counts = Counter()
    for _, _, _, result in rows:
        totals.update(result["coverage"])
        totals.update(executed=result["executed"], retained=result["retained"])
        for site in result["steps"].values():
            root_counts.update(site["roots"])
    out = [
        "# Observed brain impact", "",
        f"**{len(rows)} plants.** The retained slice includes {totals['retained']:,} of "
        f"{totals['executed']:,} observed instructions across these lives.",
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
               "slicer_sha256": SOURCE_SHA256,
               "roots": dict(root_counts), "picks": picks}
    (root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary
