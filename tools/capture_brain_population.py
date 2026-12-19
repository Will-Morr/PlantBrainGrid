#!/usr/bin/env python3
"""Observe a fixed opening cohort without storing its entire instruction stream."""
import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "python"))
from plantbraingrid.causal_slice import DEFAULT_MAX_SLICE_STEPS, SLICE_REVISION, analyze_trace, exact_trace_outcomes

CELL_KIND = {"PlaceCell": 0, "RemoveCell": 1, "ToggleCell": 2}
REPLAY_FIELDS = ("tick", "plant_count", "seed_count", "cells_placed", "cells_removed",
                 "placements_cancelled", "seeds_launched", "seeds_discarded",
                 "seeds_germinated", "plants_died")
OBSERVATION_FORMAT = "resident-ordered-vm-v1"


def canonical_feature(site, reason, tick):
    """Compare the operation and causal role, independently of instruction address."""
    feature = f"{reason}|0x{site['opcode']:02X}"
    if reason.startswith("action-"):
        step = tick["steps"][site["ordinal"]]
        index = step.get("action")
        if index is not None:
            action = tick["action_list"][index]
            feature += f"|{action['type']}"
            if "cell_type" in action:
                feature += f"|cell:{action['cell_type']}"
            if "enabled" in action:
                feature += "|enable" if action["enabled"] else "|disable"
    return feature


def outcome_rows(actions, position, records, launches, cause):
    keys = []
    for action in actions:
        kind = CELL_KIND.get(action["type"])
        if kind is None:
            keys.append(None)
        else:
            x, y = action["position"]
            keys.append((kind, x - position[0], y - position[1],
                         action.get("cell_type") if kind == 0 else None,
                         action.get("enabled") if kind == 2 else None))
    counts = Counter(keys)
    out = []
    for key in keys:
        if key is None:
            out.append("committed" if counts[key] == launches == 1 else "unknown")
            continue
        matches = records.get(key, ())
        if counts[key] != 1 or len(matches) != 1:
            out.append("unknown")
            continue
        outcome = matches[0]
        if outcome in (0, 5, 7):
            out.append("committed")
        elif outcome == 2:
            out.append("renewed")
        elif outcome in (6, 8):
            out.append("no-effect")
        elif outcome in (1, 3, 4) and key[0] == 0 and cause not in ("PlacementShortfall", "unavailable"):
            out.append("paid")
        else:
            out.append("unknown")
    return out


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_line(stream, value):
    stream.write(json.dumps(value, separators=(",", ":")) + "\n")


def read_trace(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def read_semantic_trace(path):
    for tick in read_trace(path):
        results = tick.get("action_results")
        if results is not None:
            tick["action_outcomes"] = exact_trace_outcomes(results, tick["action_list"])
            tick["seeds_launched"] = sum(row["status"] == "seed_launched" for row in results)
        yield tick


def native_mate_radius_limits(native):
    config = native.get_config()
    if hasattr(config, "max_mate_distance") and hasattr(config, "max_mate_search_radius"):
        return [config.max_mate_distance, config.max_mate_search_radius]
    return None


def reduce_history(rows, sizes, traces, output, max_examples, *,
                   verify_counts=True, max_slice_steps=None, mate_radius_limits=None):
    """Read complete resident histories, independent of how capture batches were written."""
    with gzip.open(output / "examples.ndjson.gz", "wt", encoding="utf-8") as examples:
        for offset, plant_id in enumerate(sorted(rows), 1):
            if offset % 500 == 0:
                print(f"Sliced {offset - 1:,}/{len(rows):,} resident histories", flush=True)
            trace_path = traces / f"{plant_id}.ndjson.gz"
            row = rows[plant_id]
            if not trace_path.exists():
                if row["ticks"]:
                    raise ValueError(f"Missing trace for observed plant {plant_id}")
                continue
            row.pop("slice_skipped", None)
            row.pop("mate_usage", None)
            row.pop("mate_examples", None)
            row.pop("mate_other_effects", None)
            if max_slice_steps and row["steps"] > max_slice_steps:
                row.update(profile={}, seasons={}, examples=[], retained=0,
                           coverage={"guarded_ticks": row["ticks"]},
                           slice_skipped="step_budget")
                continue
            ticks = read_semantic_trace(trace_path)
            row.update(profile=Counter(), seasons={}, outcomes=Counter(), examples=[])
            result = analyze_trace(ticks, sizes[plant_id], include_sites=True,
                                   mate_radius_limits=mate_radius_limits)
            row["coverage"] = result["coverage"]
            if "mate_usage" in result:
                row["mate_usage"] = result["mate_usage"]
                row["mate_other_effects"] = result["mate_other_effects"]
                # Preserve one address and observed tick per status for raw trace drilldown.
                mate_examples = {}
                for site in result.get("mate_sites", ()):
                    mate_examples.setdefault(site["status"], site)
                row["mate_examples"] = mate_examples
            if verify_counts and result["executed"] != row["steps"]:
                raise ValueError(f"Spooled execution count changed for plant {plant_id}")
            row["steps"] = result["executed"]
            sites_by_tick = defaultdict(list)
            for site in result["sites"]:
                sites_by_tick[site["tick"]].append(site)
            retained_count = 0
            for tick in read_semantic_trace(trace_path):
                sites = sites_by_tick[tick["tick"]]
                features = Counter(canonical_feature(site, reason, tick)
                                   for site in sites for reason in site["reasons"])
                new = features.keys() - row["profile"].keys()
                row["outcomes"].update(tick["action_outcomes"])
                retained_count += len(sites)
                row["profile"].update(features)
                season = row["seasons"].setdefault(str(tick["season"]), {
                    "ticks": 0, "steps": 0, "retained": 0, "profile": Counter(),
                })
                season["ticks"] += 1
                season["steps"] += len(tick["steps"])
                season["retained"] += len(sites)
                season["profile"].update(features)
                if (new or not row["examples"]) and len(row["examples"]) < max_examples:
                    row["examples"].append(tick["tick"])
                    write_line(examples, {"id": plant_id, "tick": tick, "sites": sites,
                                          "features": features})
            row["retained"] = retained_count
            traced_ticks = sum(season["ticks"] for season in row["seasons"].values())
            if verify_counts and traced_ticks != row["ticks"]:
                raise ValueError(f"Spooled observation count changed for plant {plant_id}")
            row["ticks"] = traced_ticks
            row["penalty_ticks"] = result["coverage"]["penalized_ticks"]
    with gzip.open(output / "profiles.ndjson.gz", "wt", encoding="utf-8") as stream:
        for _, row in sorted(rows.items()):
            write_line(stream, row)

def reslice(args):
    source = args.source
    metadata_path = source / "capture.json"
    if not metadata_path.exists():
        metadata_path = source / "observation.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("slice_scope") != "complete observed history per resident":
        raise ValueError("Reslicing requires complete raw observation histories")
    profiles = source / "profiles.ndjson.gz"
    if not profiles.exists():
        profiles = source / "resident_observations.ndjson.gz"
    rows = {row["id"]: row for row in read_trace(profiles)}
    sizes = {pid: row.get("brain_size", args.brain_size) for pid, row in rows.items()}
    if not all(sizes.values()) and args.checkpoint:
        import _plantbraingrid as native
        if sha256(args.checkpoint) != metadata["checkpoint_sha256"]:
            raise ValueError("Checkpoint differs from the observed source")
        sim = native.Simulation(1, 1, 0)
        sim.load_state(str(args.checkpoint))
        archived_sizes = {int(plant.id()): plant.brain().size() for plant in sim.plants()}
        if archived_sizes.keys() != rows.keys():
            raise ValueError("Checkpoint resident IDs differ from the observed source")
        sizes.update(archived_sizes)
        for plant_id, size in sizes.items():
            rows[plant_id]["brain_size"] = size
    if not all(sizes.values()):
        raise ValueError("Set --brain-size for captures that don't record the original width")
    mate_radius_limits = metadata.get("mate_radius_limits")
    if mate_radius_limits is None:
        try:
            import _plantbraingrid as native
        except ImportError:
            native = None
        if native is not None and sha256(Path(native.__file__)) == metadata["native_sha256"]:
            mate_radius_limits = native_mate_radius_limits(native)
    traces = source / "raw-traces"
    if not traces.is_dir():
        archived = metadata.get("raw_trace_archive") or metadata.get("raw_history_source")
        if not archived:
            raise ValueError("No complete raw trace archive exists for this capture")
        traces = Path(archived)
        if (traces / "raw-traces").is_dir():
            traces = traces / "raw-traces"
    if not traces.is_dir():
        raise ValueError(f"Missing raw trace archive {traces}")
    args.output.mkdir(parents=True, exist_ok=False)
    start = time.perf_counter()
    reduce_history(rows, sizes, traces, args.output, args.examples,
                   max_slice_steps=args.max_slice_steps, mate_radius_limits=mate_radius_limits)
    metadata.update({
        "raw_trace_archive": str(traces.resolve()),
        "retained_steps": sum(row["retained"] for row in rows.values()),
        "slicer_sha256": current_slicer_sha(),
        "slice_revision": SLICE_REVISION,
        "examples_per_resident": args.examples,
        "mate_radius_limits": mate_radius_limits,
        "observation_format": OBSERVATION_FORMAT,
        "slice_seconds": time.perf_counter() - start,
        "slice_step_limit": args.max_slice_steps,
        "slices_skipped": sum(bool(row.get("slice_skipped")) for row in rows.values()),
    })
    (args.output / "capture.json").write_text(json.dumps(metadata, indent=2) + "\n",
                                            encoding="utf-8")


def current_slicer_sha():
    return sha256(Path(sys.modules[analyze_trace.__module__].__file__))


def capture(args):
    import _plantbraingrid as native
    start = time.perf_counter()
    slicer_sha = current_slicer_sha()
    sim = native.Simulation(1, 1, 0)
    sim.set_thread_count(args.threads)
    sim.load_state(str(args.checkpoint))
    mate_radius_limits = native_mate_radius_limits(native)
    base = sim.tick()
    assert base == int(args.checkpoint.name), "checkpoint tick mismatch"
    with np.load(args.membership, allow_pickle=False) as cache:
        settings = json.loads(str(cache["settings"]))
        assert not bool(cache["estimated"]) and settings["resolution"] == "fine"
        membership = dict(zip(map(int, cache["member_ids"]), map(int, cache["member_labels"])))
    starts = {int(plant.id()): plant for plant in sim.plants()}
    assert starts.keys() == membership.keys(), "membership must cover exact opening population"
    expected = None
    if args.expected_tick_stats:
        import pyarrow.parquet as parquet
        expected = parquet.read_table(args.expected_tick_stats, columns=list(REPLAY_FIELDS),
                                      filters=[("tick", ">=", base),
                                               ("tick", "<", base + args.ticks)]).to_pylist()
        if len(expected) != args.ticks:
            raise ValueError("Expected tick stats must cover the requested window")
    rows, positions, sizes = {}, {}, {}
    for plant_id, plant in starts.items():
        plant.brain().enable_tracing(True, detailed=True)
        p = plant.primary_position()
        positions[plant_id] = (p.x, p.y)
        sizes[plant_id] = plant.brain().size()
        rank = membership[plant_id]
        rows[plant_id] = {
            "id": plant_id, "group": rank + 1 if rank >= 0 else None,
            "primary": positions[plant_id], "opening_age": plant.age(),
            "brain_size": sizes[plant_id],
            "ticks": 0, "steps": 0, "retained": 0, "penalty_ticks": 0,
            "profile": Counter(), "seasons": {}, "outcomes": Counter(),
            "examples": [], "death": None, "alive_end": True, "coverage": Counter(),
        }
    del starts
    initial_hash = sim.state_hash()
    world = sim.world()
    if not args.exact_outcomes:
        sim.enable_cell_action_log()
    terminal = {}
    launches = Counter()
    outcome_sources = set()

    def died(plant):
        plant_id = int(plant.id())
        if plant_id in rows:
            cause = plant.death_cause().name if hasattr(plant, "death_cause") else "unavailable"
            terminal[plant_id] = (cause, plant.brain().last_trace())

    def launched(seed):
        if int(seed.mother_id) in rows:
            launches[int(seed.mother_id)] += 1

    sim.on_plant_death(died)
    sim.on_seed_launch(launched)
    pending = defaultdict(list)
    window_size = args.batch_ticks
    output = args.output
    output.mkdir(parents=True, exist_ok=False)
    traces = output / "raw-traces"
    traces.mkdir()

    def flush():
        for plant_id, ticks in pending.items():
            with gzip.open(traces / f"{plant_id}.ndjson.gz", "at", encoding="utf-8",
                           compresslevel=1) as trace_file:
                for tick in ticks:
                    for step in tick["steps"]:
                        step["args"] = list(step["args"])
                    write_line(trace_file, tick)
        pending.clear()

    for offset in range(args.ticks):
        terminal.clear()
        launches.clear()
        tick_stats = sim.advance_tick()
        if expected is not None:
            got = {field: getattr(tick_stats, field) for field in REPLAY_FIELDS}
            if got != expected[offset]:
                raise ValueError(f"Archived stats mismatch at replay tick {got['tick']}: {got}")
        settled_tick = sim.tick()
        by_id = defaultdict(lambda: defaultdict(list))
        if not args.exact_outcomes:
            logs = sim.take_cell_action_log()
            for plant_id, kind, x, y, cell, state, outcome in zip(
                *[logs[key] for key in ("plant_id", "kind", "dx", "dy", "cell_type", "state", "outcome")]
            ):
                if int(plant_id) in rows:
                    key = (int(kind), int(x), int(y), int(cell) if kind == 0 else None,
                           bool(state) if kind == 2 else None)
                    by_id[int(plant_id)][key].append(int(outcome))
        seen = {int(plant.id()): plant.brain().last_trace()
                for plant in sim.plants() if int(plant.id()) in rows and plant.is_alive()}
        for plant_id, (cause, trace) in terminal.items():
            rows[plant_id]["death"] = {"tick": settled_tick, "cause": cause}
            rows[plant_id]["alive_end"] = False
            seen[plant_id] = trace
        for plant_id, trace in seen.items():
            if trace is None or trace["world_tick"] != settled_tick:
                continue
            row = rows[plant_id]
            row["ticks"] += 1
            row["steps"] += len(trace["steps"])
            row["penalty_ticks"] += int(trace["hit_instruction_limit"])
            actions = trace.pop("actions")
            results = trace.get("action_results")
            if results is not None:
                outcome_sources.add("native-action-results")
                assert len(results) == len(actions), "native action ordinal mismatch"
                fate = exact_trace_outcomes(results, actions)
            else:
                if args.exact_outcomes:
                    raise ValueError("Selected native observer does not expose exact action ordinals")
                outcome_sources.add("legacy-action-join")
                fate = outcome_rows(actions, positions[plant_id], by_id.get(plant_id, {}),
                                    launches.get(plant_id, 0),
                                    terminal.get(plant_id, (None,))[0])
            row["outcomes"].update(fate)
            pending[plant_id].append(dict(trace, tick=settled_tick,
                                          season=world.current_season_index(),
                                          action_list=actions, action_outcomes=fate,
                                          seeds_launched=launches.get(plant_id, 0)))
        if (settled_tick - base) % window_size == 0:
            flush()
        if (settled_tick - base) % 100 == 0:
            print(f"Observed {settled_tick - base:,} ticks", flush=True)
    flush()
    print("Replay complete. Slicing complete per-resident observation histories.", flush=True)
    metadata = {
        "checkpoint": str(args.checkpoint.resolve()), "checkpoint_sha256": sha256(args.checkpoint),
        "native": str(Path(native.__file__).resolve()), "native_sha256": sha256(Path(native.__file__)),
        "membership_sha256": sha256(args.membership), "species_method": settings["species_method"],
        "opening_tick": base, "closing_tick": sim.tick(), "opening_state_hash": initial_hash,
        "closing_state_hash": sim.state_hash(), "batch_ticks": window_size,
        "slice_scope": "complete observed history per resident",
        "observation_format": OBSERVATION_FORMAT,
        "examples_per_resident": args.examples,
        "mate_radius_limits": mate_radius_limits,
        "outcome_observation": (
            "+".join(sorted(outcome_sources)) if outcome_sources
            else "native-action-results" if args.exact_outcomes else "unobserved"
        ),
        "raw_trace_archive_bytes": sum(path.stat().st_size for path in traces.iterdir()),
        "replay_seconds": time.perf_counter() - start,
        "slice_format": analyze_trace([], 1)["format"],
        "slicer_sha256": slicer_sha,
        "slice_revision": SLICE_REVISION,
        "expected_tick_stats_sha256": (sha256(args.expected_tick_stats)
                                       if args.expected_tick_stats else None),
        "exact_state_check": "per-tick archived counters" if expected is not None else None,
        "resident_count": len(rows), "resident_vm_ticks": sum(row["ticks"] for row in rows.values()),
        "executed_steps": sum(row["steps"] for row in rows.values()),
        "zero_vm_ticks": sum(not row["ticks"] for row in rows.values()),
        "survivors": sum(row["alive_end"] for row in rows.values()),
    }
    with gzip.open(output / "resident_observations.ndjson.gz", "wt", encoding="utf-8") as stream:
        for _, row in sorted(rows.items()):
            write_line(stream, row)
    (output / "observation.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    start = time.perf_counter()
    reduce_history(rows, sizes, traces, output, args.examples,
                   max_slice_steps=args.max_slice_steps, mate_radius_limits=mate_radius_limits)
    metadata["retained_steps"] = sum(row["retained"] for row in rows.values())
    metadata["slice_seconds"] = time.perf_counter() - start
    metadata["slice_step_limit"] = args.max_slice_steps
    metadata["slices_skipped"] = sum(bool(row.get("slice_skipped")) for row in rows.values())
    (output / "capture.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, indent=2))


def main():
    if sys.argv[1:2] == ["reslice"]:
        parser = argparse.ArgumentParser(description=reslice.__name__)
        parser.add_argument("source", type=Path)
        parser.add_argument("output", type=Path)
        parser.add_argument("--brain-size", type=int)
        parser.add_argument("--checkpoint", type=Path,
                            help="Load a matching checkpoint for legacy missing brain sizes")
        parser.add_argument("--examples", type=int, default=4)
        parser.add_argument("--max-slice-steps", type=int, default=DEFAULT_MAX_SLICE_STEPS,
                            help="Keep raw but skip graph construction beyond this limit (0 disables)")
        args = parser.parse_args(sys.argv[2:])
        if min(args.examples, args.max_slice_steps) < 0:
            parser.error("examples and max slice steps cannot be negative")
        reslice(args)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("membership", type=Path, help="Exact lineage NPZ with full member IDs")
    parser.add_argument("output", type=Path, help="New directory")
    parser.add_argument("--ticks", type=int, required=True)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--batch-ticks", type=int, default=16)
    parser.add_argument("--examples", type=int, default=4, help="Raw example ticks per resident")
    parser.add_argument("--expected-tick-stats", type=Path,
                        help="Matching archived replay Parquet for per-tick outcome validation")
    parser.add_argument("--exact-outcomes", action="store_true",
                        help="Require native ordinal outcomes and skip legacy cell action joins")
    parser.add_argument("--max-slice-steps", type=int, default=DEFAULT_MAX_SLICE_STEPS,
                        help="Keep raw but skip graph construction beyond this limit (0 disables)")
    args = parser.parse_args()
    if min(args.ticks, args.threads, args.batch_ticks) < 1 or min(args.examples, args.max_slice_steps) < 0:
        parser.error("positive ticks, threads and batch size required; limits cannot be negative")
    capture(args)


if __name__ == "__main__":
    main()
