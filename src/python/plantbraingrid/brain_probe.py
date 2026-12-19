"""Characterize what a plant's brain actually executes and changes.

Runs a real plant (from a save, or a genome in a small sandbox world) for a
few ticks with full tracing in the C++ VM, then reports from ground truth
(no Python re-emulation of the VM):

  * per tick: instructions, start/end IP, halts, limit hits, actions,
    and how many trailing instructions changed nothing (idle spin)
  * live code: only the instructions that ran, with execution counts,
    branch outcomes and the values each one read and wrote
  * control flow: every non-sequential transfer (jumps, calls, back-edges)
  * memory: every address written (register / data / CODE = self-modifying),
    state carried between ticks, constants read, and the net memory diff
  * actions: each queued placement/removal/toggle/seed and whether it took

Command line (from the repo root; also `python -m plantbraingrid.brain_probe`):

  tools/brain_probe.py species runs/<run>                 # what lives there
  tools/brain_probe.py probe runs/<run>                   # most common species
  tools/brain_probe.py probe runs/<run> --species 3 --ticks 50
  tools/brain_probe.py probe runs/<run> --plant 123456 --json > p.json
  tools/brain_probe.py probe --genome examples/reproducer.asm --ticks 30
  tools/brain_probe.py disasm runs/<run> --plant 123456 --from 0x40 --count 40

A save may be a save file, a sim_backup/ directory or a run directory (the
newest save is used). Library use: `probe(sim, plant_id, ticks)` returns the
same dict that --json prints; `format_report(report)` renders the text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from plantbraingrid.brain_viewer import (
    code_addr,
    CELL_TYPE_NAMES, NUM_REGISTERS, OPCODES, RECOMB_NAMES,
    disassemble, format_instruction,
)

from plantbraingrid.causal_slice import exact_trace_outcomes

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

CONDITIONAL_JUMPS = {"JUMP_IF_ZERO", "JUMP_IF_NEQ", "JUMP_GT", "JUMP_EQ", "JUMP_LT"}
SENSES = {name for name, _ in OPCODES.values() if name.startswith("SENSE_")}


def _pbg():
    """Import the C++ bindings, finding them in the repo root if needed."""
    try:
        import _plantbraingrid
    except ImportError:
        sys.path.insert(0, _REPO_ROOT)
        try:
            import _plantbraingrid
        except ImportError:
            sys.exit("brain_probe: _plantbraingrid not found; build it with ./setup.sh")
    return _plantbraingrid


# ─── Loading ────────────────────────────────────────────────────────────────

def resolve_save(path: str) -> str:
    """A save file, or the newest save in a sim_backup/ or run directory.

    Saves are written in place, so in a directory a save modified in the last
    10 seconds (possibly still being written by a running sim) is passed over
    for the one before it."""
    if os.path.isdir(path):
        backup = os.path.join(path, "sim_backup")
        if os.path.isdir(backup):
            path = backup
        entries = sorted(os.path.join(path, e) for e in os.listdir(path)
                         if not e.startswith(".") and os.path.isfile(os.path.join(path, e)))
        if not entries:
            sys.exit(f"brain_probe: no save files in {path}")
        if len(entries) > 1 and time.time() - os.path.getmtime(entries[-1]) < 10:
            entries.pop()
        path = entries[-1]
    if not os.path.isfile(path):
        sys.exit(f"brain_probe: no such save: {path}")
    return path


def load_save(path: str):
    """Load a saved simulation. Returns (sim, save_path)."""
    pbg = _pbg()
    path = resolve_save(path)
    sim = pbg.Simulation(1, 1, 0)  # load_state takes size and seed from the file
    sim.load_state(path)
    if sim.world().width() <= 1:
        sys.exit(f"brain_probe: could not load save {path}")
    return sim, path


def load_genome(spec: str) -> bytes:
    """A genome from a .asm file, a binary file, 'hex:0102...' or 'random:SEED'."""
    if spec.startswith("random:"):
        import random
        return random.Random(int(spec[7:])).randbytes(1024)
    if spec.startswith("hex:"):
        return bytes.fromhex(spec[4:])
    if spec.endswith(".asm"):
        sys.path.insert(0, os.path.join(_REPO_ROOT, "tools"))
        from brain_assembler import AssemblerError, BrainAssembler
        with open(spec) as f:
            try:
                return bytes(BrainAssembler().assemble(f.read()))
            except AssemblerError as e:
                sys.exit(f"brain_probe: {spec}: {e}")
    with open(spec, "rb") as f:
        return f.read()


def sandbox(genome: bytes, size: int = 64, seed: int = 1,
            energy: float = 1000.0, water: float = 500.0, nutrients: float = 500.0):
    """A size x size world holding one plant with this genome at its centre.
    Returns (sim, plant_id)."""
    pbg = _pbg()
    sim = pbg.Simulation(size, size, seed)
    plant = sim.add_plant(pbg.GridCoord(size // 2, size // 2), list(genome))
    res = plant.resources()
    res.energy, res.water, res.nutrients = energy, water, nutrients
    return sim, plant.id()


def plant_at(sim, x: int, y: int) -> Optional[int]:
    """Id of the plant owning tile (x, y), or None."""
    pid = int(sim.world().view(x, y, 1, 1)["plant_id"][0, 0])
    return pid or None


# ─── Species census ─────────────────────────────────────────────────────────

def species_census(sim, top: int = 50, seed: int = 0, *, resolution="fine",
                   threshold=None, min_size=10, max_plants=6000) -> List[dict]:
    """Group living plants into species with plantbraingrid.species, the
    definition tools/generate_overview.py uses too (same labels: S1 there is
    rank 1 here). Species come back largest first; the `top` largest get full
    details and a representative (the member closest to the species'
    per-byte consensus genome), the rest only a size. The first entry also
    carries the minor-plant count and how the cut was chosen."""
    import numpy as np
    from plantbraingrid.species import species_labels

    plants = [p for p in sim.plants() if p.is_alive()]
    if not plants:
        return []
    ids = np.array([p.id() for p in plants], dtype=np.uint64)
    mem = np.stack([np.frombuffer(p.brain().memory(), dtype=np.uint8) for p in plants])
    label, info = species_labels(mem, seed=seed, resolution=resolution, threshold=threshold,
                                 min_size=min_size, max_plants=max_plants)

    out = []
    for k in range(int(label.max()) + 1):
        members = np.nonzero(label == k)[0]
        rank = k + 1
        entry = {"rank": rank, "size": int(members.size)}
        if rank <= top:
            sub = mem[members]
            counts = np.stack([(sub == v).sum(axis=0) for v in range(256)])
            consensus = counts.argmax(axis=0).astype(np.uint8)
            dist = (sub != consensus).sum(axis=1)
            rep = plants[members[dist.argmin()]]
            composition = Counter()
            for i in members:
                composition.update(int(c.type) for c in plants[i].cells())
            px = np.array([plants[i].primary_position().x for i in members])
            py = np.array([plants[i].primary_position().y for i in members])
            entry.update({
                "representative": rep.id(),
                "representative_pos": [rep.primary_position().x, rep.primary_position().y],
                "centroid": [round(float(px.mean()), 1), round(float(py.mean()), 1)],
                "mean_cells": round(float(np.mean([plants[i].cell_count() for i in members])), 1),
                "mean_age": round(float(np.mean([plants[i].age() for i in members])), 1),
                "mean_distance_to_consensus": round(float(dist.mean()), 1),
                "cells_per_plant": {CELL_TYPE_NAMES.get(t, str(t)): round(n / members.size, 2)
                                    for t, n in composition.most_common()},
                "consensus_sha1": hashlib.sha1(consensus.tobytes()).hexdigest()[:12],
                "plant_ids_sample": [int(i) for i in ids[members[:8]]],
            })
        out.append(entry)
    if out:
        out[0]["_minor_plants"] = int((label == -1).sum())
        out[0]["_cut"] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in info.items()}
    return out


def format_census(census: List[dict], total: int, top: int = 20) -> str:
    lines = [f"{total} living plants; {len(census)} species"]
    if census:
        c = census[0].get("_cut", {})
        lines[0] += f", {census[0].get('_minor_plants', 0)} plants in none (minor)"
        if c.get("resolution") == "fine":
            lines.append(f"{c['method']} ({c['reason']}). "
                         f"Coarse comparison: {c['coarse_species']} groups, "
                         f"{c['coarse_cut']:.0f} differing bytes.")
        elif c:
            lines.append(f"cut at {c.get('cut', 0):.0f} differing bytes ({c.get('reason')}; "
                         f"silhouette {c.get('silhouette')}); same species as generate_overview")
    lines.append(f"{'rank':>4} {'plants':>7} {'rep id':>10} {'rep pos':>11} "
                 f"{'cells':>6} {'age':>7} {'spread':>6}  body (mean cells per plant)")
    for s in census[:top]:
        if "representative" not in s:
            break
        body = ", ".join(f"{n} {k}" for k, n in list(s["cells_per_plant"].items())[:5])
        rx, ry = s["representative_pos"]
        lines.append(f"{s['rank']:>4} {s['size']:>7} {s['representative']:>10} "
                     f"{f'({rx},{ry})':>11} {s['mean_cells']:>6} {s['mean_age']:>7} "
                     f"{s['mean_distance_to_consensus']:>6}  {body}")
    if len(census) > top:
        lines.append(f"  ... {len(census) - top} smaller species (--top N to show)")
    lines.append("rank N = S<N> in generate_overview. spread = mean bytes differing from the "
                 "species consensus genome. Probe one with: probe <save> --species RANK")
    return "\n".join(lines)


# ─── Probing ────────────────────────────────────────────────────────────────

def _cells(plant) -> Dict[Tuple[int, int], Tuple[int, bool]]:
    return {(c.position.x, c.position.y): (int(c.type), bool(c.enabled)) for c in plant.cells()}


def _resources(plant) -> List[float]:
    r = plant.resources()
    return [round(r.energy, 2), round(r.water, 2), round(r.nutrients, 2)]


def _instr_len(opcode: int) -> int:
    info = OPCODES.get(opcode)
    return 1 + (info[1] if info else 0)


def _name(opcode: int) -> str:
    info = OPCODES.get(opcode)
    return info[0] if info else f"nop(0x{opcode:02X})"  # undefined opcodes do nothing


def _is_nop(text: str) -> bool:
    return text == "NOP" or text.startswith("nop(")


def _addr_name(addr: int) -> str:
    return f"r{addr}" if addr < NUM_REGISTERS else f"0x{addr:04X}"


def _values(values: Iterable[int], limit: int = 4) -> str:
    """Compact summary of observed byte values: '3,7*12' (7 seen 12 times)
    or 'min..max (N distinct)'."""
    c = Counter(values)
    if not c:
        return "-"
    if len(c) <= limit:
        return ",".join(str(v) if n == 1 else f"{v}*{n}" for v, n in sorted(c.items()))
    return f"{min(c)}..{max(c)} ({len(c)} distinct)"


def _action_text(a: dict, primary: Tuple[int, int]) -> str:
    t = a["type"]
    if t == "LaunchSeed":
        return (f"LaunchSeed {RECOMB_NAMES.get(a['recomb_method'], a['recomb_method'])} "
                f"E{a['energy']} W{a['water']} N{a['nutrients']} power {a['launch_power']} "
                f"({a['dx']:+d},{a['dy']:+d}) {'random' if a['placement_mode'] else 'exact'}")
    dx, dy = a["position"][0] - primary[0], a["position"][1] - primary[1]
    if t == "PlaceCell":
        return f"PlaceCell {CELL_TYPE_NAMES.get(a['cell_type'], a['cell_type'])} ({dx:+d},{dy:+d})"
    if t == "ToggleCell":
        return f"ToggleCell ({dx:+d},{dy:+d}) {'ON' if a['enabled'] else 'OFF'}"
    return f"RemoveCell ({dx:+d},{dy:+d})"


def _action_outcome(a: dict, before: dict, after: dict) -> str:
    t = a["type"]
    if t == "LaunchSeed":
        return "queued"  # probe() judges launches from on_seed_launch
    pos = tuple(a["position"])
    if t == "PlaceCell":
        if pos in before and before[pos][0] == a["cell_type"]:
            return "already there"
        if pos in after and after[pos][0] == a["cell_type"]:
            return "placed"
        return "failed"
    if t == "RemoveCell":
        if pos not in before:
            return "nothing there"
        return "removed" if pos not in after else "failed"
    if pos not in before:
        return "nothing there"
    if before[pos][1] == a["enabled"]:
        return "already so"
    return "toggled" if pos in after and after[pos][1] == a["enabled"] else "failed"


def isolate(sim, plant_id: int, radius: int) -> int:
    """Kill every plant whose primary is more than `radius` tiles (Chebyshev)
    from this plant's. Long probes run much faster; the plant's surroundings
    within the radius are unchanged. Returns the number of plants removed."""
    me = sim.find_plant(plant_id)
    cx, cy = me.primary_position().x, me.primary_position().y
    removed = 0
    for p in sim.plants():
        q = p.primary_position()
        if max(abs(q.x - cx), abs(q.y - cy)) > radius and p.is_alive():
            p.kill()
            removed += 1
    sim.remove_dead_plants()
    return removed


class ProbeRecorder:
    """Builds a probe report for one plant, a tick at a time, so one
    simulation run can trace many plants at once (brain_review).

    Call before_tick() before each sim.advance_tick() and after_tick() after
    it, then report(). The plant's brain is traced from construction until
    report(). Tracing does not change results (it only turns off loop
    skipping, which never changes results)."""

    def __init__(self, sim, plant_id: int, keep_steps: bool = False, *, trace_sink=None):
        plant = sim.find_plant(plant_id)
        if plant is None or not plant.is_alive():
            raise ValueError(f"no living plant with id {plant_id}")
        from plantbraingrid.body_render import layout_of
        self._layout_of = layout_of
        self.plant_id = plant_id
        self.keep_steps = keep_steps
        self.trace_sink = trace_sink
        brain = plant.brain()
        self.size = brain.size()
        self.mem_start = bytes(brain.memory())
        primary = (plant.primary_position().x, plant.primary_position().y)
        native = _pbg()
        self.report = {
            "plant_id": plant_id,
            "self_energy_sense": (
                "capacity_fraction" if getattr(native, "SELF_ENERGY_SENSE_IS_FRACTION", False)
                else "absolute_scaled"
            ),
            "self_energy_sense_headroom": getattr(native, "SELF_ENERGY_SENSE_HEADROOM", 0),
            "start_tick": sim.world().tick(),
            "primary": list(primary),
            "age": plant.age(),
            "cells_start": plant.cell_count(),
            "resources_start": _resources(plant),
            "brain_size": self.size,
            "genome_sha1": hashlib.sha1(self.mem_start).hexdigest()[:12],
            "inactive_differs_bytes": sum(a != b for a, b in
                                          zip(self.mem_start, bytes(brain.inactive_memory()))),
            "ticks": [],
            # (tick, layout) at the start and after every tick that changed the body
            "body_history": [[sim.world().tick(), layout_of(plant)]],
        }
        self.done = False
        # Aggregates keyed by instruction address
        self.execs = Counter()
        self.ticks_hit = defaultdict(set)
        self.variants = defaultdict(Counter)          # ip -> Counter(text)
        self.branch = defaultdict(lambda: [0, 0])     # ip -> [taken, fell through]
        self.reads_at = defaultdict(lambda: defaultdict(list))   # ip -> addr -> values
        self.writes_at = defaultdict(lambda: defaultdict(list))  # ip -> addr -> new values
        self.edges = Counter()                        # (from ip, to ip) non-sequential
        self.code_bytes = set()                       # bytes executed as opcode or operand
        # Aggregates keyed by data address
        self.w_count = Counter()
        self.w_changed = Counter()
        self.w_values = defaultdict(list)
        self.w_by = defaultdict(set)
        self.r_by = defaultdict(set)
        self.r_values = defaultdict(list)
        self.carried = Counter()                      # read before written within a tick
        self.actions = {}                             # (text, source ip) -> outcome Counter
        if trace_sink is None:
            brain.enable_tracing(True)
        else:
            try:
                brain.enable_tracing(True, detailed=True)
            except TypeError:
                brain.enable_tracing(True)  # Archived bindings have basic observations.

    def before_tick(self, sim) -> bool:
        """Snapshot the plant before a tick; False once it is gone."""
        if self.done:
            return False
        plant = sim.find_plant(self.plant_id)
        if plant is None or not plant.is_alive():
            self.report["died_before_tick"] = sim.world().tick()
            self.done = True
            return False
        self._tick = sim.world().tick()
        self._primary = (plant.primary_position().x, plant.primary_position().y)
        self._cells_before = _cells(plant)
        self._res_before = _resources(plant)
        return True

    def start_ip(self, sim) -> Optional[int]:
        p = sim.find_plant(self.plant_id)
        return None if p is None else p.brain().ip()

    def after_tick(self, sim, seeds_launched: int, *, outcomes=None, seed_fathers=(), seeds_fathered=0, terminal_trace=None, terminal_no_vm=False) -> bool:
        """Record the tick just run; False once the plant is gone."""
        if self.done:
            return False
        tick, primary, size = self._tick, self._primary, self.size
        plant = sim.find_plant(self.plant_id)
        if plant is None:
            self.report["ticks"].append({"tick": tick, "removed": True})
            if self.trace_sink is not None:
                if terminal_trace is None:
                    self.trace_sink({"tick": tick, "removed": True,
                                     "confirmed_no_vm": terminal_no_vm})
                else:
                    raw = dict(terminal_trace, tick=tick, removed=True,
                               seeds_launched=seeds_launched, seeds_fathered=seeds_fathered)
                    raw["steps"] = [dict(st, args=list(st["args"])) for st in raw["steps"]]
                    raw["action_list"] = raw.pop("actions")
                    raw["action_outcomes"] = (exact_trace_outcomes(raw["action_results"], raw["action_list"])
                                              if "action_results" in raw else
                                              outcomes(raw["action_list"], primary, seeds_launched))
                    raw["seed_fathers"] = list(seed_fathers)
                    self.trace_sink(raw)
            self.report["died_during_tick"] = tick
            self.done = True
            return False
        trace = plant.brain().last_trace()
        cells_after = _cells(plant)
        first_access = {}
        changed_writes = 0
        last_effect = -1
        steps = trace["steps"]
        for i, st in enumerate(steps):
            ip, op, args = st["ip"], st["opcode"], st["args"]
            name = _name(op)
            self.execs[ip] += 1
            self.ticks_hit[ip].add(tick)
            self.variants[ip][name if name.startswith("nop(") else
                              format_instruction(name, list(args))] += 1
            n = _instr_len(op)
            for k in range(n):
                self.code_bytes.add(code_addr(ip + k, size))
            fall = code_addr(ip + n, size)
            if name in CONDITIONAL_JUMPS:
                self.branch[ip][0 if st["next_ip"] != fall else 1] += 1
            if st["next_ip"] != fall:
                self.edges[(ip, st["next_ip"])] += 1
            for addr, val in st["reads"]:
                self.reads_at[ip][addr].append(val)
                self.r_by[addr].add(ip)
                self.r_values[addr].append(val)
                first_access.setdefault(addr, "r")
            for addr, old, new in st["writes"]:
                self.writes_at[ip][addr].append(new)
                self.w_count[addr] += 1
                self.w_by[addr].add(ip)
                self.w_values[addr].append(new)
                first_access.setdefault(addr, "w")
                if old != new:
                    self.w_changed[addr] += 1
                    changed_writes += 1
                    last_effect = i
            if st["action"] is not None:
                last_effect = i
        for addr, kind in first_access.items():
            if kind == "r":
                self.carried[addr] += 1

        launches = 0
        for idx, a in enumerate(trace["actions"]):
            src = next((st["ip"] for st in steps if st["action"] == idx), None)
            key = (_action_text(a, primary), src)
            outcome = _action_outcome(a, self._cells_before, cells_after)
            if a["type"] == "LaunchSeed":
                # Launches that made a seed, in queue order (approximate if some fail)
                launches += 1
                outcome = "seed launched" if launches <= seeds_launched else "no seed"
            self.actions.setdefault(key, Counter())[outcome] += 1
        kinds = Counter(a["type"] for a in trace["actions"])

        entry = {
            "tick": tick,
            "start_ip": trace["start_ip"],
            "end_ip": trace["end_ip"],
            "instructions": len(steps),
            "halted": trace["halted"],
            "hit_instruction_limit": trace["hit_instruction_limit"],
            "writes": sum(len(st["writes"]) for st in steps),
            "changed_writes": changed_writes,
            "idle_tail": len(steps) - 1 - last_effect,
            "actions": dict(kinds),
            "seeds_launched": seeds_launched,
            "resources_before": self._res_before,
            "resources_after": _resources(plant),
            "cells_after": plant.cell_count(),
            "alive_after": plant.is_alive(),
        }
        if self.keep_steps:
            entry["steps"] = [dict(st, args=list(st["args"])) for st in steps]
            entry["action_list"] = trace["actions"]
        if self.trace_sink is not None:
            raw = dict(entry, steps=[dict(st, args=list(st["args"])) for st in steps],
                       action_list=trace["actions"],
                       action_outcomes=outcomes(trace["actions"], primary, seeds_launched)
                       if outcomes else None, seed_fathers=list(seed_fathers),
                       seeds_fathered=seeds_fathered)
            for key in ("world_tick", "mate_criteria", "selected_mate_id", "action_results"):
                if key in trace:
                    raw[key] = trace[key]
            if "action_results" in raw:
                raw["action_outcomes"] = exact_trace_outcomes(raw["action_results"], raw["action_list"])
            self.trace_sink(raw)
        self.report["ticks"].append(entry)
        body = self._layout_of(plant)
        if sorted(body) != sorted(self.report["body_history"][-1][1]):
            self.report["body_history"].append([sim.world().tick(), body])
        if not plant.is_alive():
            self.report["died_during_tick"] = tick
            self.done = True
            return False
        return True

    def report_now(self, sim) -> dict:
        """Finish: stop tracing and build the aggregate report."""
        report, size = self.report, self.size
        p = sim.find_plant(self.plant_id)
        if p is not None:
            p.brain().enable_tracing(False)
        mem_end = bytes(p.brain().memory()) if p is not None else self.mem_start
        report["end_tick"] = sim.world().tick()

        traced = [t for t in report["ticks"] if not t.get("removed")]
        if traced:
            n = len(traced)
            instr = sum(t["instructions"] for t in traced)
            pace = {
                "ticks": n,
                "mean_instructions_per_tick": round(instr / n, 1),
                "ticks_ending_in_halt": sum(t["halted"] for t in traced),
                "ticks_hitting_limit": sum(t["hit_instruction_limit"] for t in traced),
                "distinct_start_ips": len({t["start_ip"] for t in traced}),
            }
            # Forward IP travel between tick starts (a crawling brain's speed)
            travel = sum((b["start_ip"] - a["start_ip"]) % size
                         for a, b in zip(traced, traced[1:] + [{"start_ip": traced[-1]["end_ip"]}]))
            pace["ip_bytes_advanced"] = travel
            # Only meaningful for a brain that crawls forward a little each tick
            if (pace["ticks_ending_in_halt"] == n and 0 < travel <= n * size // 16
                    and pace["distinct_start_ips"] > n // 2):
                pace["est_ticks_per_memory_pass"] = round(size * n / travel)
            report["pace"] = pace

        # Live code listing
        live = []
        for ip in sorted(self.execs):
            texts = self.variants[ip].most_common()
            entry = {
                "ip": ip,
                "execs": self.execs[ip],
                "ticks": len(self.ticks_hit[ip]),
                "instruction": texts[0][0],
            }
            if len(texts) > 1:
                entry["variants"] = {t: n for t, n in texts}
            if ip in self.branch:
                entry["taken"], entry["fell_through"] = self.branch[ip]
            if self.reads_at[ip]:
                entry["reads"] = {_addr_name(a): _values(v) for a, v in self.reads_at[ip].items()}
            if self.writes_at[ip]:
                entry["writes"] = {_addr_name(a): _values(v) for a, v in self.writes_at[ip].items()}
            live.append(entry)
        # Mark instructions whose bytes were rewritten (self-modifying code)
        rewritten = {a for a in self.w_changed if a < size}
        for e in live:
            e_bytes = {code_addr(e["ip"] + k, size) for k in range(_live_len(e))}
            if e_bytes & rewritten:
                e["self_modified"] = sorted(_addr_name(a) for a in e_bytes & rewritten)
        report["live_code"] = live
        report["live_code_bytes"] = len(self.code_bytes)

        report["control_flow"] = [
            {"from": a, "to": b, "count": n, "kind": _edge_kind(a, b, self.variants)}
            for (a, b), n in sorted(self.edges.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        mem_rows = []
        for addr in sorted(set(self.w_count) | set(self.r_by)):
            kind = ("register" if addr < NUM_REGISTERS
                    else "CODE" if addr in self.code_bytes else "data")
            row = {"addr": addr, "name": _addr_name(addr), "kind": kind}
            if addr in self.w_count:
                row.update(writes=self.w_count[addr], changed=self.w_changed[addr],
                           values=_values(self.w_values[addr]), written_by=sorted(self.w_by[addr]))
            if addr in self.r_by:
                row.update(reads=len(self.r_values[addr]), read_values=_values(self.r_values[addr]),
                           read_by=sorted(self.r_by[addr]))
            if self.carried[addr]:
                row["carried_ticks"] = self.carried[addr]
            mem_rows.append(row)
        report["memory"] = mem_rows

        report["memory_diff"] = [
            {"addr": i, "name": _addr_name(i), "old": a, "new": b,
             "kind": "CODE" if i in self.code_bytes else "register" if i < NUM_REGISTERS else "data"}
            for i, (a, b) in enumerate(zip(self.mem_start, mem_end)) if a != b
        ]
        report["actions"] = [
            {"action": text, "source_ip": src, "count": sum(c.values()), "outcomes": dict(c)}
            for (text, src), c in sorted(self.actions.items(), key=lambda kv: -sum(kv[1].values()))
        ]
        if p is not None:
            report["resources_end"] = _resources(p)
            report["cells_end"] = p.cell_count()
            report["alive_end"] = p.is_alive()
        return report


def probe(sim, plant_id: int, ticks: int = 20, keep_steps: bool = False,
          until_cycle: bool = False) -> dict:
    """Run up to `ticks` ticks of the whole simulation with this plant's brain
    traced.

    Returns a JSON-serializable report. Tracing does not change results (it
    only turns off loop skipping, which never changes results). With
    until_cycle, stops once a tick starts at the same IP as the first one
    (one pass of a brain that crawls through memory a few instructions per
    tick). With keep_steps every executed step is included under
    report["ticks"][i]["steps"].
    """
    rec = ProbeRecorder(sim, plant_id, keep_steps)
    seeds = []
    sim.on_seed_launch(lambda s: seeds.append(1) if s.mother_id == plant_id else None)
    try:
        for _ in range(ticks):
            if not rec.before_tick(sim):
                break
            ticks_so_far = rec.report["ticks"]
            if (until_cycle and len(ticks_so_far) >= 2
                    and rec.start_ip(sim) == ticks_so_far[0]["start_ip"]):
                rec.report["cycle_ticks"] = len(ticks_so_far)
                break
            seeds.clear()
            sim.advance_tick()
            if not rec.after_tick(sim, len(seeds)):
                break
    finally:
        sim.on_seed_launch(lambda s: None)
    return rec.report_now(sim)


def _live_len(entry: dict) -> int:
    name = entry["instruction"].split()[0]
    for op, (n, nargs) in OPCODES.items():
        if n == name:
            return 1 + nargs
    return 1


def _edge_kind(a: int, b: int, variants) -> str:
    name = variants[a].most_common(1)[0][0].split()[0] if variants[a] else ""
    if name == "CALL":
        return "call"
    if name == "RET":
        return "return"
    if name in CONDITIONAL_JUMPS:
        return "branch" + (" (back)" if b <= a else "")
    if name.startswith("JUMP"):
        return "jump" + (" (back)" if b <= a else "")
    return "wrap"


# ─── Text report ────────────────────────────────────────────────────────────

def format_report(r: dict, full: bool = False) -> str:
    cap = None if full else 40
    out = []
    e0, w0, n0 = r["resources_start"]
    out.append(f"Plant {r['plant_id']} at ({r['primary'][0]},{r['primary'][1]})  age {r['age']}  "
               f"cells {r['cells_start']}  energy/water/nutrients {e0}/{w0}/{n0}  "
               f"genome {r['genome_sha1']}"
               f" (inactive copy differs in {r['inactive_differs_bytes']} bytes)")
    ticks = [t for t in r["ticks"] if not t.get("removed")]
    out.append(f"Probed ticks {r['start_tick']}..{r['end_tick'] - 1} ({len(ticks)} traced)"
               + (f"; died in tick {r['died_during_tick']}" if "died_during_tick" in r else ""))
    energy_sense = r.get("self_energy_sense")
    if energy_sense:
        headroom = r.get("self_energy_sense_headroom", 0)
        if headroom > 0:
            out.append(f"SENSE_SELF_ENERGY rounds down and saturates at capacity minus {headroom:g} energy.")
        else:
            meaning = "fraction of capacity" if energy_sense == "capacity_fraction" else "scaled absolute amount"
            out.append(f"SENSE_SELF_ENERGY reads a {meaning}.")
    pace = r.get("pace")
    if pace:
        line = (f"Pace: {pace['mean_instructions_per_tick']} instructions/tick; "
                f"{pace['ticks_ending_in_halt']} of {pace['ticks']} ticks end in HALT, "
                f"{pace['ticks_hitting_limit']} hit the instruction limit")
        if "est_ticks_per_memory_pass" in pace:
            line += (f"; IP crawls {pace['ip_bytes_advanced']} bytes in {pace['ticks']} ticks, "
                     f"so one pass over memory takes ~{pace['est_ticks_per_memory_pass']} ticks")
            if "cycle_ticks" not in r and pace["est_ticks_per_memory_pass"] > pace["ticks"]:
                line += " (probe longer: --until-cycle --ticks N --isolate 40)"
        out.append(line)
    if "cycle_ticks" in r:
        out.append(f"Cycle: tick-start IP repeated after {r['cycle_ticks']} ticks")
    if r.get("isolated"):
        out.append(f"Isolated: removed {r['isolated']['removed']} plants farther than "
                   f"{r['isolated']['radius']} tiles first (an approximation)")
    if "resources_end" in r:
        e1, w1, n1 = r["resources_end"]
        out.append(f"End: cells {r['cells_end']}  energy/water/nutrients {e1}/{w1}/{n1}"
                   + ("" if r.get("alive_end", True) else "  (dead)"))

    out.append("\n== Per tick ==  (idle = trailing instructions that changed nothing)")
    out.append(f"{'tick':>8} {'ip start→end':>15} {'instr':>5} {'end':>5} "
               f"{'chg/wr':>8} {'idle':>5}  {'energy':>8} {'water':>7} {'cells':>5}  actions")
    for t in _cap(ticks, cap, out):
        end = "HALT" if t["halted"] else "LIMIT" if t["hit_instruction_limit"] else "-"
        acts = ", ".join(f"{k} {v}" for k, v in t["actions"].items())
        if t["seeds_launched"]:
            acts += f" (seeds launched {t['seeds_launched']})"
        out.append(f"{t['tick']:>8} {t['start_ip']:>#6x}→{t['end_ip']:<#7x} {t['instructions']:>6} "
                   f"{end:>5} {t['changed_writes']:>4}/{t['writes']:<4} "
                   f"{t['idle_tail']:>5}  {t['resources_after'][0]:>8.1f} "
                   f"{t['resources_after'][1]:>7.1f} {t['cells_after']:>5}  {acts}")

    live = r["live_code"]
    out.append(f"\n== Live code ==  {len(live)} distinct instructions, "
               f"{r['live_code_bytes']} of {r['brain_size']} bytes executed")
    out.append(f"{'addr':>6} {'execs':>6} {'ticks':>5}  instruction  |  observed")
    prev_end = None
    i = 0
    while i < len(live):
        e = live[i]
        if prev_end is not None and e["ip"] > prev_end:
            out.append(f"{'':>6}   ... {e['ip'] - prev_end} bytes not executed ...")
        prev_end = max(prev_end or 0, e["ip"] + _live_len(e))
        # Collapse runs of identical one-byte instructions (NOP/HALT sleds)
        j = i
        def same(a, b):
            if _is_nop(a["instruction"]) and _is_nop(b["instruction"]):
                pass
            elif a["instruction"] != b["instruction"]:
                return False
            return (a["execs"] == b["execs"] and a["ticks"] == b["ticks"]
                    and not b.get("self_modified") and not b.get("variants"))
        while (j + 1 < len(live) and _live_len(e) == 1 and live[j + 1]["ip"] == live[j]["ip"] + 1
               and same(e, live[j + 1])):
            j += 1
        if j - i >= 1:
            what = "no-op" if _is_nop(e["instruction"]) else e["instruction"]
            out.append(f"{e['ip']:#06x} {e['execs']:>6} {e['ticks']:>5}  "
                       f"{what} x{j - i + 1} (through {live[j]['ip']:#06x}, each)")
            prev_end = live[j]["ip"] + 1
            i = j + 1
            continue
        i += 1
        notes = []
        if "taken" in e:
            notes.append(f"taken {e['taken']}/fell {e['fell_through']}")
        if e.get("reads"):
            notes.append("r " + " ".join(f"{a}={v}" for a, v in list(e["reads"].items())[:4]))
        if e.get("writes"):
            notes.append("w " + " ".join(f"{a}={v}" for a, v in list(e["writes"].items())[:4]))
        if e.get("self_modified"):
            notes.append("SELF-MODIFIED " + ",".join(e["self_modified"]))
        if e.get("variants"):
            notes.append(f"{len(e['variants'])} variants (code changed)")
        out.append(f"{e['ip']:#06x} {e['execs']:>6} {e['ticks']:>5}  {e['instruction']:<44}"
                   + ("  | " + "; ".join(notes) if notes else ""))

    out.append("\n== Control flow ==  non-sequential transfers")
    for f in _cap(r["control_flow"], cap, out):
        out.append(f"  {f['from']:#06x} → {f['to']:#06x}  x{f['count']:<6} {f['kind']}")

    out.append("\n== Memory touched ==  kind CODE = data access to executed bytes; "
               "carried = read before written in N ticks (state kept between ticks)")
    out.append(f"{'addr':>6} {'kind':>8} {'writes':>6} {'chg':>5} {'reads':>6} {'carried':>7}  "
               f"values written | values read | writers | readers")
    mem = sorted(r["memory"], key=lambda m: (m["kind"] != "CODE", -m.get("changed", 0),
                                              -m.get("reads", 0), m["addr"]))
    for m in _cap(mem, cap, out):
        out.append(f"{m['name']:>6} {m['kind']:>8} {m.get('writes', 0):>6} {m.get('changed', 0):>5} "
                   f"{m.get('reads', 0):>6} {m.get('carried_ticks', 0):>7}  "
                   f"{m.get('values', '-')} | {m.get('read_values', '-')} | "
                   f"{_ips(m.get('written_by'))} | {_ips(m.get('read_by'))}")

    diff = r["memory_diff"]
    out.append(f"\n== Net memory change over the probe ==  {len(diff)} bytes "
               f"({sum(d['kind'] == 'CODE' for d in diff)} in executed code)")
    for d in _cap(diff, cap, out):
        out.append(f"  {d['name']:>6} {d['kind']:>8}  {d['old']:>3} → {d['new']}")

    out.append("\n== Actions queued ==  outcome judged from the plant's cells after the tick")
    for a in _cap(r["actions"], cap, out):
        src = f"{a['source_ip']:#06x}" if a["source_ip"] is not None else "?"
        oc = ", ".join(f"{k} {v}" for k, v in a["outcomes"].items())
        out.append(f"  x{a['count']:<5} from {src}  {a['action']:<44} {oc}")
    if not r["actions"]:
        out.append("  (none)")
    return "\n".join(out)


def _cap(rows: Sequence, cap: Optional[int], out: List[str]) -> Sequence:
    if cap is not None and len(rows) > cap:
        out.append(f"  (showing {cap} of {len(rows)}; --full for all, --json for structured)")
        return rows[:cap]
    return rows


def _ips(ips: Optional[List[int]]) -> str:
    if not ips:
        return "-"
    s = ",".join(f"{i:#x}" for i in ips[:4])
    return s + (f",+{len(ips) - 4}" if len(ips) > 4 else "")


# ─── CLI ────────────────────────────────────────────────────────────────────

def _add_source_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("save", nargs="?", help="Save file, sim_backup/ dir or run dir (newest save)")
    g = p.add_argument_group("which plant (with a save; default: --species 1)")
    g.add_argument("--plant", type=int, help="Plant id")
    g.add_argument("--species", type=int, metavar="RANK",
                   help="Representative of the RANK-th most common species (see `species`)")
    g.add_argument("--at", metavar="X,Y", help="Plant owning this tile")
    s = p.add_argument_group("sandbox (instead of a save)")
    s.add_argument("--genome", help="Genome: .asm, binary file, hex:0102... or random:SEED")
    s.add_argument("--world-size", type=int, default=64)
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--energy", type=float, default=1000.0)
    s.add_argument("--water", type=float, default=500.0)
    s.add_argument("--nutrients", type=float, default=500.0)


def _select(args) -> Tuple[object, int, dict]:
    """Returns (sim, plant_id, context dict)."""
    if args.genome:
        genome = load_genome(args.genome)
        sim, pid = sandbox(genome, args.world_size, args.seed,
                           args.energy, args.water, args.nutrients)
        return sim, pid, {"source": f"sandbox {args.world_size}x{args.world_size} "
                                    f"seed {args.seed}, genome {args.genome}"}
    if not args.save:
        sys.exit("brain_probe: give a save (file, sim_backup/ or run dir) or --genome")
    sim, path = load_save(args.save)
    ctx = {"source": f"save {path} (tick {sim.world().tick()}, {sim.plant_count()} plants)"}
    if args.plant is not None:
        return sim, args.plant, ctx
    if args.at:
        x, y = (int(v) for v in args.at.split(","))
        pid = plant_at(sim, x, y)
        if pid is None:
            sys.exit(f"brain_probe: no plant at ({x},{y})")
        return sim, pid, ctx
    rank = args.species or 1
    census = species_census(sim, top=rank, seed=args.species_seed,
                            resolution=args.species_resolution, threshold=args.species_threshold,
                            min_size=args.min_species_size, max_plants=args.max_plants)
    if not 1 <= rank <= len(census):
        sys.exit(f"brain_probe: species rank {rank} out of range (1..{len(census)})")
    sp = census[rank - 1]
    ctx["species"] = {k: v for k, v in sp.items() if not k.startswith("_")}
    ctx["source"] += (f"; species #{rank}: {sp['size']} plants, "
                      f"spread {sp['mean_distance_to_consensus']} bytes")
    return sim, sp["representative"], ctx


def render_body_command(sim, pid: int, ctx: dict, args) -> None:
    """`body`: optionally run ticks (recording the body after each), then
    render the plant's card and, if it changed, its growth timeline."""
    from plantbraingrid.body_render import (body_key, economics, layout_of, render_card,
                                            render_timeline, sample_frames)
    ticks = args.ticks if args.ticks is not None else (300 if args.genome else 0)
    if args.isolate is not None and not args.genome:
        removed = isolate(sim, pid, args.isolate)
        ctx["source"] += f"; isolated (removed {removed} plants farther than {args.isolate})"
    start = sim.world().tick()
    history = [(start, layout_of(sim.find_plant(pid)))]
    died = None
    for _ in range(ticks):
        sim.advance_tick()
        p = sim.find_plant(pid)
        if p is None or not p.is_alive():
            died = sim.world().tick() - 1
            break
        body = layout_of(p)
        if sorted(body) != sorted(history[-1][1]):
            history.append((sim.world().tick(), body))
    out = args.output or f"body_{pid}.png"
    stem = os.path.splitext(out)[0]
    print(ctx["source"])
    if died is not None:
        print(f"plant {pid} died in tick {died}")
    p = sim.find_plant(pid)
    if p is not None and p.is_alive():
        layout = layout_of(p)
        pos = p.primary_position()
        header = f"plant {pid} at ({pos.x},{pos.y}), age {p.age()}"
        econ = economics(layout, sim, p)
        render_card(layout, out, title=f"{header}, tick {sim.world().tick()}: {body_key(layout)}",
                    header=header, econ=econ)
        print(f"{header}: {len(layout) + 1} cells: {body_key(layout)}")
        if econ:
            names = ("energy", "water", "nutrients")
            print("income/upkeep/net this tick (root draw from the current soil): " + "; ".join(
                f"{n} {econ['income'][i]:.2f}/{econ['upkeep'][i]:.2f}/{econ['net'][i]:+.2f}"
                for i, n in enumerate(names)))
            if econ.get("leaf_efficiency"):
                effs = sorted(econ["leaf_efficiency"].values())
                print(f"shaded leaves: {len(effs)}, light efficiency "
                      + ", ".join(f"{e:.2f}" for e in effs))
            if econ.get("leaf_shade"):
                pts = sorted(econ["leaf_shade"].values())
                print("leaf shade points (other plants' leaves): " + ", ".join(str(v) for v in pts))
        print(f"rendered {out}")
    if len(history) > 1:
        frames = [(f"+{t - start} ticks", lay) for t, lay in sample_frames(history, args.frames)]
        growth = render_timeline(frames, f"{stem}_growth.png",
                                 title=f"Plant {pid} from tick {start}: body after each change")
        print(f"body changed {len(history) - 1} times in {ticks} ticks; rendered {growth}")


def _add_grouping_args(parser):
    parser.add_argument("--species-resolution", choices=("fine", "coarse"), default="fine")
    parser.add_argument("--species-threshold", type=float,
                        help="Override adaptive grouping with a fixed distance in bytes")
    parser.add_argument("--min-species-size", type=int, default=10)
    parser.add_argument("--max-plants", type=int, default=6000)
    # Probe/body already use --seed for the sandbox world.
    parser.add_argument("--species-seed", type=int, default=0,
                        help="Genome subsampling seed (overview and brain review: --seed)")


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(
        prog="brain_probe",
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("species", help="Census of a save: species, sizes, representatives")
    _add_grouping_args(sp)
    sp.add_argument("save")
    sp.add_argument("--top", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--render", metavar="PNG",
                    help="Also render each top species' representative body to this PNG")

    pp = sub.add_parser("probe", help="Trace a plant for N ticks and report what ran and changed")
    _add_grouping_args(pp)
    _add_source_args(pp)
    pp.add_argument("--ticks", type=int, default=20, help="Ticks to trace (max with --until-cycle)")
    pp.add_argument("--until-cycle", action="store_true",
                    help="Stop when a tick starts at the first tick's IP again")
    pp.add_argument("--isolate", type=int, metavar="R",
                    help="First remove plants more than R tiles away (fast long probes)")
    pp.add_argument("--json", action="store_true", help="Print the full report as JSON")
    pp.add_argument("--steps", action="store_true",
                    help="With --json: include every executed step (large)")
    pp.add_argument("--full", action="store_true", help="Text: don't cap long tables")
    pp.add_argument("--threads", type=int, default=0, help="Sim threads (0 = default)")
    pp.add_argument("--render", metavar="PNG",
                    help="Also render the body's changes over the probe to this PNG")

    bp = sub.add_parser("body", help="Render a plant's body (and its growth) to PNG")
    _add_grouping_args(bp)
    _add_source_args(bp)
    bp.add_argument("-o", "--output", default=None,
                    help="PNG path (default body_<plant id>.png); growth goes to <stem>_growth.png")
    bp.add_argument("--ticks", type=int, default=None,
                    help="Run this many ticks first and render the growth "
                         "(default: 300 for --genome, 0 for a save)")
    bp.add_argument("--frames", type=int, default=8, help="Max panels in the growth timeline")
    bp.add_argument("--isolate", type=int, metavar="R",
                    help="First remove plants more than R tiles away (fast long runs)")

    dp = sub.add_parser("disasm", help="Static disassembly of a plant's (or genome's) memory")
    _add_source_args(dp)
    dp.add_argument("--from", dest="start", type=lambda s: int(s, 0), default=NUM_REGISTERS)
    dp.add_argument("--count", type=int, default=10_000)
    dp.add_argument("--inactive", action="store_true", help="The inactive (reproductive) copy")
    _add_grouping_args(dp)

    args = ap.parse_args(argv)

    if args.cmd == "species":
        sim, path = load_save(args.save)
        census = species_census(sim, top=args.top, seed=args.species_seed,
                                resolution=args.species_resolution, threshold=args.species_threshold,
                                min_size=args.min_species_size, max_plants=args.max_plants)
        if args.json:
            print(json.dumps({"save": path, "tick": sim.world().tick(),
                              "plants": sim.plant_count(), "species": census}, indent=1))
        else:
            print(f"save {path} (tick {sim.world().tick()})")
            print(format_census(census, sim.plant_count(), args.top))
        if args.render:
            from plantbraingrid.body_render import layout_of, render_gallery
            items = []
            for s in census[:args.top]:
                if "representative" not in s:
                    break
                p = sim.find_plant(s["representative"])
                items.append((f"#{s['rank']}: {s['size']} plants\nplant {p.id()}", layout_of(p)))
            out = render_gallery(items, args.render,
                                 title=f"Representative body of each species, tick {sim.world().tick()}")
            print(f"rendered {out}", file=sys.stderr if args.json else sys.stdout)
        return

    if args.cmd == "disasm" and args.genome and not args.inactive:
        print(disassemble(load_genome(args.genome), start=args.start,
                          max_instructions=args.count))
        return

    sim, pid, ctx = _select(args)
    plant = sim.find_plant(pid)
    if plant is None:
        sys.exit(f"brain_probe: no plant with id {pid}")

    if args.cmd == "body":
        render_body_command(sim, pid, ctx, args)
        return

    if args.cmd == "disasm":
        b = plant.brain()
        mem = bytes(b.inactive_memory() if args.inactive else b.memory())
        print(f"; plant {pid}, {ctx['source']}; current ip {b.ip():#06x}")
        print(disassemble(mem, start=args.start, max_instructions=args.count))
        return

    if args.threads:
        sim.set_thread_count(args.threads)
    if args.isolate is not None:
        ctx["isolated"] = {"radius": args.isolate, "removed": isolate(sim, pid, args.isolate)}
    report = probe(sim, pid, args.ticks, keep_steps=args.steps, until_cycle=args.until_cycle)
    report.update(ctx)
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(ctx["source"])
        print(format_report(report, full=args.full))
    if args.render:
        from plantbraingrid.body_render import render_timeline, sample_frames
        frames = [(f"tick {t}", lay) for t, lay in sample_frames(report["body_history"], 10)]
        out = render_timeline(frames, args.render,
                              title=f"Plant {pid}: body at the start and after each change")
        print(f"rendered {out}", file=sys.stderr if args.json else sys.stdout)


if __name__ == "__main__":
    main()
