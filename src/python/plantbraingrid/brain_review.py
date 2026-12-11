"""Brain review of one checkpoint: trace several plants of every species
from birth, all in one simulation run.

A brain analysis of a tick covers every species (the overview's S1, S2, ...)
through BRAINS_PER_SPECIES of its plants, each traced from the tick it was
born: a plant picked up in mid-life hides how its body was built, which
clocks it started, and what its first passes did.

Two passes over the same checkpoint (the simulation is deterministic, so both
see the same plants born at the same ticks):

1. Survey. Run --ticks ticks untraced, recording every birth (tick and
   genome) and death. Plants born in the window that lived at least
   --min-life ticks (or the longest-lived, if too few did) are candidates.
   Each candidate joins the checkpoint species whose genomes it is closest to
   on average, if within the species cut (the rule species_labels uses).
   Per species, picks stay typical: candidates are ranked by bytes differing
   from the species' consensus genome (bytewise mode of its checkpoint
   plants), the most typical is taken first, then farthest-point sampling
   on genome bytes within the more typical half. (Taking the longest-lived
   or the most different picks rare mutants, e.g. ones whose LAUNCH_SEED is
   broken and that live long because they never pay for seeds.)
2. Trace. Reload the checkpoint and run the same ticks again. The moment a
   picked plant is born its brain is traced (brain_probe.ProbeRecorder;
   tracing never changes results), and all picked plants are traced side by
   side until they die or the window ends.

Output under <run>/analysis/<tick>/brains/ (with `checkpoint`, a copy of the
save, so the review can be replayed after sim_backup/ has thinned it):

  S<k>/<plant>_probe.txt   brain_probe's full report of the plant's traced
                           life (live code, branches, memory, actions)
  S<k>/<plant>_probe.json  the same as JSON
  S<k>/<plant>_body.png    its largest body while traced
  S<k>/<plant>_growth.png  its body after each change
  index.md                 per-species tables with a digest of each brain
  analysis.md              the template the analyst fills in (created once,
                           never overwritten)

Usage:
  tools/brain_review.py <run dir> [--snapshot-tick N] [--per-species 5]
"""

import argparse
import json
import os
import sys
import time
from collections import Counter
from typing import Dict, List, Optional

import numpy as np

BRAINS_PER_SPECIES = 5


def _checkpoint(run: str, tick: Optional[int]) -> str:
    backup = os.path.join(run, "sim_backup")
    names = sorted(n for n in os.listdir(backup) if n.isdigit())
    if not names:
        sys.exit(f"brain_review: no checkpoints in {backup}")
    if tick is None:
        return os.path.join(backup, names[-1])
    name = f"{tick:016d}"
    if name not in names:
        near = min(names, key=lambda n: abs(int(n) - tick))
        sys.exit(f"brain_review: no checkpoint {name} (nearest: {near})")
    return os.path.join(backup, name)


def species_reference(sim, seed: int = 0, sample: int = 80):
    """The checkpoint's species: ({rank: genome sample}, {rank: size}, cut)."""
    from plantbraingrid.species import species_labels
    plants = [p for p in sim.plants() if p.is_alive()]
    mem = np.stack([np.frombuffer(p.brain().memory(), dtype=np.uint8) for p in plants])
    labels, info = species_labels(mem, seed=seed)
    rng = np.random.default_rng(seed)
    ref, sizes = {}, {}
    for k in range(int(labels.max()) + 1 if (labels >= 0).any() else 0):
        idx = np.flatnonzero(labels == k)
        sizes[k + 1] = int(len(idx))
        if len(idx) > sample:
            idx = rng.choice(idx, sample, replace=False)
        ref[k + 1] = mem[idx]
    return ref, sizes, float(info["cut"])


def survey(save: str, ticks: int) -> dict:
    """Pass 1: run untraced; {plant: {"born", "died", "genome"}} for every
    plant born in the window."""
    from plantbraingrid.brain_probe import load_save
    sim, _ = load_save(save)
    start = sim.world().tick()
    born: Dict[int, dict] = {}

    def on_birth(p):
        born[p.id()] = {"born": sim.world().tick(), "died": None,
                        "genome": np.frombuffer(bytes(p.brain().memory()), dtype=np.uint8)}

    def on_death(p):
        if p.id() in born:
            born[p.id()]["died"] = sim.world().tick()

    sim.on_plant_birth(on_birth)
    sim.on_plant_death(on_death)
    sim.run(ticks)
    sim.on_plant_birth(lambda p: None)
    sim.on_plant_death(lambda p: None)
    end = sim.world().tick()
    for b in born.values():
        b["lived"] = (b["died"] if b["died"] is not None else end) - b["born"]
        b["alive_at_end"] = b["died"] is None
    return {"start": start, "end": end, "born": born}


def pick_newborns(born: dict, ref: dict, cut: float, per_species: int, min_life: int,
                  pool: int = 30) -> Dict[int, List[int]]:
    """{species rank: [plant ids]} from the survey's newborns."""
    ids = list(born)
    if not ids:
        return {}
    genomes = np.stack([born[i]["genome"] for i in ids])
    ranks = sorted(ref)
    mean_d = np.stack([(genomes[:, None, :] != ref[r][None, :, :]).sum(axis=2).mean(axis=1)
                       for r in ranks], axis=1)
    best = mean_d.argmin(axis=1)
    out = {}
    for j, r in enumerate(ranks):
        members = [ids[i] for i in np.flatnonzero((best == j) & (mean_d[:, j] <= cut))]
        if not members:
            out[r] = []
            continue
        long = [i for i in members if born[i]["lived"] >= min_life]
        if len(long) < per_species:
            long = sorted(members, key=lambda i: -born[i]["lived"])[:max(per_species, 1)]
        # Typical first: distance to the species' consensus genome
        ref_r = ref[r]
        consensus = np.array([np.bincount(ref_r[:, b], minlength=256).argmax()
                              for b in range(ref_r.shape[1])], dtype=ref_r.dtype)
        long.sort(key=lambda i: int((born[i]["genome"] != consensus).sum()))
        cands = long[:max(per_species, (len(long) + 1) // 2)][:pool]
        chosen = [cands[0]]
        while len(chosen) < min(per_species, len(cands)):
            far = max((i for i in cands if i not in chosen),
                      key=lambda i: min(int((born[i]["genome"] != born[j]["genome"]).sum())
                                        for j in chosen))
            chosen.append(far)
        out[r] = chosen
    return out


def trace_newborns(save: str, ticks: int, targets: Dict[int, int], expected_birth: dict) -> dict:
    """Pass 2: rerun the window, tracing every target plant from its birth.
    targets: {plant: species rank}. Returns {plant: probe report}."""
    from plantbraingrid.brain_probe import ProbeRecorder, load_save
    sim, _ = load_save(save)
    pending, active, reports = [], {}, {}
    seeds = Counter()
    sim.on_plant_birth(lambda p: pending.append((p.id(), sim.world().tick()))
                       if p.id() in targets else None)
    sim.on_seed_launch(lambda s: seeds.update([s.mother_id]) if s.mother_id in active else None)
    deaths = {}
    age_limit = _pbg().get_config().max_plant_age

    def on_death(p):
        if p.id() in targets:
            r = p.resources()
            deaths[p.id()] = {"tick": sim.world().tick(), "age": p.age(),
                              "cause": death_cause(r.energy, r.water, r.nutrients, p.age(),
                                                   age_limit),
                              "resources": [round(r.energy, 2), round(r.water, 2),
                                            round(r.nutrients, 2)],
                              "cells": p.cell_count()}
    sim.on_plant_death(on_death)
    try:
        for _ in range(ticks):
            for pid, rec in list(active.items()):
                if not rec.before_tick(sim):
                    reports[pid] = rec.report_now(sim)
                    del active[pid]
            seeds.clear()
            sim.advance_tick()
            for pid, rec in list(active.items()):
                if not rec.after_tick(sim, seeds[pid]):
                    reports[pid] = rec.report_now(sim)
                    del active[pid]
            for pid, born_tick in pending:
                rec = ProbeRecorder(sim, pid)
                rec.report["born_tick"] = born_tick
                if expected_birth.get(pid) != rec.report["born_tick"]:
                    rec.report["warning"] = (f"born in tick {rec.report['born_tick']}, "
                                             f"survey said {expected_birth.get(pid)}")
                active[pid] = rec
            pending.clear()
            if len(reports) == len(targets) and not active:
                break
    finally:
        sim.on_plant_birth(lambda p: None)
        sim.on_seed_launch(lambda s: None)
        sim.on_plant_death(lambda p: None)
    for pid, rec in active.items():
        reports[pid] = rec.report_now(sim)
    for pid, d in deaths.items():
        if pid in reports:
            reports[pid]["death"] = d
    return reports


def _pbg():
    from plantbraingrid.brain_probe import _pbg as pbg
    return pbg()


def death_cause(energy, water, nutrients, age, age_limit) -> str:
    """The rule the overview's cause-of-death chart uses: upkeep took a
    resource below 0 (first of energy, water, nutrients), the age limit, or
    else the primary cell was lost (fire, thorns, haustoria, displacement)."""
    if energy < 0:
        return "ran out of energy"
    if water < 0:
        return "ran out of water"
    if nutrients < 0:
        return "ran out of nutrients"
    if age_limit and age >= age_limit:
        return "old age"
    return "primary cell destroyed"


def _largest_body(r: dict):
    hist = r.get("body_history") or [[r["start_tick"], []]]
    return max(hist, key=lambda h: len(h[1]))


def save_plant(r: dict, rank: int, out: str, survey_row: dict) -> None:
    """Probe text/JSON, body card of the largest body, growth timeline."""
    from plantbraingrid.body_render import body_key, render_card, render_timeline, sample_frames
    from plantbraingrid.brain_probe import format_report
    pid = r["plant_id"]
    born = r.get("born_tick", r["start_tick"])
    end = r.get("died_during_tick") or r.get("died_before_tick")
    cause = (r.get("death") or {}).get("cause")
    fate = f"died in tick {end} (age {end - born}{', ' + cause if cause else ''})" if end else \
        f"alive at the end (tick {r['end_tick']}, age {r['end_tick'] - born})"
    header = f"S{rank} plant {pid}, born tick {born} at {tuple(r['primary'])}, {fate}"
    with open(f"{out}_probe.json", "w") as f:
        json.dump(r, f)
    with open(f"{out}_probe.txt", "w") as f:
        f.write(header + ("; " + r["warning"] if r.get("warning") else "") + "\n\n")
        f.write(format_report(r, full=True))
    t, layout = _largest_body(r)
    render_card([tuple(c) for c in layout], f"{out}_body.png",
                title=f"{header}\nlargest body (tick {t}, age {t - born}): "
                      f"{body_key([tuple(c) for c in layout])}",
                header=f"S{rank} plant {pid}, age {t - born}")
    if len(r["body_history"]) > 1:
        frames = [(f"age {tk - born}", [tuple(c) for c in lay])
                  for tk, lay in sample_frames([tuple(h) for h in r["body_history"]], 10)]
        render_timeline(frames, f"{out}_growth.png", title=f"{header}: body after each change")


def digest(r: dict, rank: int) -> dict:
    """A one-row summary of a probe report."""
    ops = Counter()
    for e in r.get("live_code", []):
        ops[e["instruction"].split()[0]] += e["execs"]
    acts = Counter()
    for a in r.get("actions", []):
        kind = a["action"].split()[0]
        for outcome, n in a["outcomes"].items():
            acts[(kind, outcome)] += n
    branches = [e for e in r.get("live_code", []) if "taken" in e]
    pace = r.get("pace", {})
    traced = [t for t in r["ticks"] if not t.get("removed")]
    born = r.get("born_tick", r["start_tick"])
    died = r.get("died_during_tick") or r.get("died_before_tick")
    return {
        "rank": rank, "plant": r["plant_id"], "born": born, "died": died,
        "lived": (died if died else r["end_tick"]) - born,
        "max_cells": len(_largest_body(r)[1]) + 1,
        "ticks": len(traced),
        "instr_per_tick": pace.get("mean_instructions_per_tick"),
        "halts": f"{pace.get('ticks_ending_in_halt', 0)}/{len(traced)}",
        "live_bytes": r.get("live_code_bytes"),
        "sensors": sorted(o for o in ops if o.startswith("SENSE_")),
        "mate_criteria": sorted(o for o in ops if o.startswith("MATE_")),
        "branches_both_ways": sum(1 for e in branches if e["taken"] and e["fell_through"]),
        "branches": len(branches),
        "self_modified": sum(1 for e in r.get("live_code", []) if "self_modified" in e),
        "carried": sum(1 for m in r.get("memory", []) if m.get("carried_ticks")),
        "seeds": sum(t.get("seeds_launched", 0) for t in traced),
        "first_seed_age": next((t["tick"] - born for t in traced if t.get("seeds_launched")), None),
        "death_cause": (r.get("death") or {}).get("cause"),
        "actions": {f"{k} {o}": n for (k, o), n in acts.most_common()},
        "top_ops": [o for o, _ in ops.most_common(8)],
    }


def write_index(path: str, save: str, tick: int, sizes: dict, picks: dict, rows: List[dict],
                args, n_born: int) -> None:
    by = {d["plant"]: d for d in rows}
    L = [f"# Brain review, tick {tick:,}", "",
         f"Checkpoint `{save}`. The checkpoint was run {args.ticks:,} ticks untraced "
         f"({n_born:,} plants born), then run again with every picked plant's brain traced "
         f"from its birth until it died or the window ended, all in one run. Per species, "
         f"{args.per_species} newborns that lived ≥ {args.min_life} ticks (else the "
         f"longest-lived): the one closest to the species' consensus genome, then others "
         f"spread out among the more typical half. Species ranks match the "
         f"overview's S1, S2, ... Files per plant are in `S<k>/`; the written analysis is "
         f"in `analysis.md`.", ""]
    for rank, plist in picks.items():
        L += [f"## S{rank} ({sizes[rank]:,} plants at the checkpoint)", ""]
        if not plist:
            L += ["_No newborn of this species in the window._", ""]
            continue
        L += ["| Plant | Born | Lived | Max cells | Instr/tick | HALT ends | Live bytes | "
              "Branches (both ways) | Self-mod. | Carried | Seeds (first at age) | Sensors | "
              "Mate criteria |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for pid in plist:
            d = by.get(pid)
            if d is None:
                L.append(f"| {pid} | trace failed |" + " |" * 11)
                continue
            lived = f"{d['lived']}" + (f" ({d['death_cause']})" if d["died"] and d.get("death_cause")
                                       else "" if d["died"] else " (alive)")
            seeds = f"{d['seeds']}" + (f" ({d['first_seed_age']})" if d["seeds"] else "")
            L.append(f"| [{pid}](S{rank}/{pid}_probe.txt) | {d['born']} | {lived} | "
                     f"{d['max_cells']} | {d['instr_per_tick']} | {d['halts']} | "
                     f"{d['live_bytes']} | {d['branches']} ({d['branches_both_ways']}) | "
                     f"{d['self_modified']} | {d['carried']} | {seeds} | "
                     f"{', '.join(s[6:] for s in d['sensors']) or '-'} | "
                     f"{', '.join(m[8:] for m in d['mate_criteria']) or '-'} |")
        L.append("")
        for pid in plist:
            d = by.get(pid)
            if d is None:
                continue
            acts = "; ".join(f"{k} ×{n}" for k, n in list(d["actions"].items())[:6])
            L.append(f"- **{pid}**: top ops {', '.join(d['top_ops'])}. Actions: "
                     f"{acts or 'none'}. ![body](S{rank}/{pid}_body.png)")
        L.append("")
    with open(path, "w") as f:
        f.write("\n".join(L))


def write_template(path: str, tick: int, picks: dict, by: dict) -> None:
    if os.path.exists(path):
        return
    L = [f"# Brain analysis, tick {tick:,}", "",
         "Written from the probe reports and body cards in this folder (see index.md). "
         "Every species needs every one of its traced plants covered, from birth.", ""]
    for rank, plist in picks.items():
        L += [f"## S{rank}", "", "### Strategy", "", "TODO", ""]
        for pid in plist:
            d = by.get(pid, {})
            L += [f"### Plant {pid} (lived {d.get('lived', '?')} ticks)", "",
                  "- Body program (from birth): TODO", "- Sensing and decisions: TODO",
                  "- Reproduction and mate choice: TODO",
                  "- Memory and self-modification: TODO", ""]
        L += ["### How the plants differ", "", "TODO", ""]
    L += ["## Across species", "", "TODO", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run", help="Run directory (runs/<name>)")
    ap.add_argument("--snapshot-tick", type=int, help="Checkpoint tick (default: newest)")
    ap.add_argument("--per-species", type=int, default=BRAINS_PER_SPECIES)
    ap.add_argument("--ticks", type=int, default=3000,
                    help="Ticks to run after the checkpoint (both passes)")
    ap.add_argument("--min-life", type=int, default=800,
                    help="Prefer newborns that lived at least this long")
    ap.add_argument("--out", help="Output dir (default <run>/analysis/<tick>/brains)")
    args = ap.parse_args(argv)

    from concurrent.futures import ProcessPoolExecutor
    from plantbraingrid.brain_probe import load_save
    save = _checkpoint(args.run, args.snapshot_tick)
    sim, _ = load_save(save)
    tick = sim.world().tick()
    ref, sizes, cut = species_reference(sim)
    del sim
    out_dir = args.out or os.path.join(args.run, "analysis", f"{tick:016d}", "brains")
    # Keep the checkpoint with the review: sim_backup/ thins it away later, and
    # replays (deaths, neighbours, a longer trace) need it
    import shutil
    os.makedirs(out_dir, exist_ok=True)
    kept = os.path.join(out_dir, "checkpoint")
    if not os.path.exists(kept):
        shutil.copy2(save, kept)
    save = kept

    t0 = time.time()
    print(f"tick {tick:,}: {len(ref)} species; survey run of {args.ticks:,} ticks...")
    sv = survey(save, args.ticks)
    born = sv["born"]
    print(f"  {len(born):,} plants born ({time.time() - t0:.0f} s)")
    picks = pick_newborns(born, ref, cut, args.per_species, args.min_life)
    targets = {pid: r for r, plist in picks.items() for pid in plist}
    print(f"tracing {len(targets)} newborns from birth in one run...")
    t1 = time.time()
    reports = trace_newborns(save, args.ticks, targets,
                             {pid: born[pid]["born"] for pid in targets})
    print(f"  traced ({time.time() - t1:.0f} s)")

    rows = []
    jobs = []
    for pid, r in reports.items():
        rank = targets[pid]
        os.makedirs(os.path.join(out_dir, f"S{rank}"), exist_ok=True)
        rows.append(digest(r, rank))
        jobs.append((r, rank, os.path.join(out_dir, f"S{rank}", str(pid)), born[pid]))
    with ProcessPoolExecutor(max_workers=6) as ex:  # rendering and writing in parallel
        for f in [ex.submit(save_plant, *j) for j in jobs]:
            f.result()
    with open(os.path.join(out_dir, "digest.json"), "w") as f:
        json.dump({"tick": tick, "save": save, "ticks": args.ticks, "picks": picks,
                   "rows": rows}, f, indent=1)
    write_index(os.path.join(out_dir, "index.md"), save, tick, sizes, picks, rows, args, len(born))
    write_template(os.path.join(out_dir, "analysis.md"), tick, picks,
                   {d["plant"]: d for d in rows})
    warn = [pid for pid, r in reports.items() if r.get("warning")]
    if warn:
        print(f"WARNING: {len(warn)} plants were not born when the survey said "
              f"(the reruns diverged): {warn[:5]}")
    print(f"wrote {out_dir}/index.md; fill in {out_dir}/analysis.md")


if __name__ == "__main__":
    main()
