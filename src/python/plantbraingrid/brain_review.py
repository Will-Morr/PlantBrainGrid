"""Brain review of one checkpoint: trace several mature plants of every species.

A brain analysis of a tick covers every species (the overview's S1, S2, ...)
through BRAINS_PER_SPECIES of its plants, not one representative: plants of a
species differ in what their brains run, and a single plant hides that.

For each species this picks mature plants (age >= --min-age) that differ from
each other as much as possible (the member closest to the species' consensus
genome first, then farthest-point sampling on genome byte differences), and
for each one loads the checkpoint afresh, isolates the plant (drops plants
more than --isolate tiles away, so ticks are cheap), traces it for --ticks
ticks with brain_probe.probe, and saves under <run>/analysis/<tick>/brains/:

  S<k>/<plant>_probe.txt   brain_probe's full report (live code, branches,
                           memory, actions with outcomes)
  S<k>/<plant>_probe.json  the same as JSON
  S<k>/<plant>_body.png    body card at the start (layout, counts, economics)
  S<k>/<plant>_growth.png  the body after each change while traced, if any
  index.md                 per-species tables of the traced plants with a
                           digest of each brain (pace, sensors, mate criteria,
                           placements, seeds, self-modifying code)
  analysis.md              the template the analyst fills in (created once,
                           never overwritten)

Usage:
  tools/brain_review.py <run dir> [--snapshot-tick N] [--per-species 5]
"""

import argparse
import json
import os
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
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


def pick_plants(sim, per_species: int, min_age: int, seed: int = 0) -> Dict[int, List[dict]]:
    """{species rank: [{"plant", "age", "cells", "distance"}]} for every
    species (rank 1 = largest, as in the overview). Mature members only when
    there are enough, else the oldest fill up."""
    from plantbraingrid.species import species_labels
    plants = [p for p in sim.plants() if p.is_alive()]
    mem = np.stack([np.frombuffer(p.brain().memory(), dtype=np.uint8) for p in plants])
    labels, _ = species_labels(mem, seed=seed)
    ages = np.array([p.age() for p in plants])
    out = {}
    for k in range(int(labels.max()) + 1 if (labels >= 0).any() else 0):
        members = np.flatnonzero(labels == k)
        sub = mem[members]
        consensus = np.stack([(sub == v).sum(axis=0) for v in range(256)]).argmax(axis=0)
        dist = (sub != consensus).sum(axis=1)
        mature = [i for i in range(len(members)) if ages[members[i]] >= min_age]
        pool = mature if len(mature) >= per_species else \
            sorted(range(len(members)), key=lambda i: -ages[members[i]])[:max(per_species, len(mature))]
        chosen = [min(pool, key=lambda i: dist[i])]
        while len(chosen) < min(per_species, len(pool)):
            # The pool member farthest (fewest shared bytes) from those chosen
            far = max((i for i in pool if i not in chosen),
                      key=lambda i: min(int((sub[i] != sub[j]).sum()) for j in chosen))
            chosen.append(far)
        out[k + 1] = [{"plant": int(plants[members[i]].id()), "age": int(ages[members[i]]),
                       "cells": int(plants[members[i]].cell_count()),
                       "distance": int(dist[i]), "size": int(len(members))} for i in chosen]
    return out


def _trace_one(job: dict) -> dict:
    """Worker: load the checkpoint, isolate and trace one plant, save files."""
    from plantbraingrid.body_render import body_key, economics, layout_of, render_card, \
        render_timeline, sample_frames
    from plantbraingrid.brain_probe import format_report, isolate, load_save, probe
    sim, _ = load_save(job["save"])
    pid, out = job["plant"], job["out"]
    removed = isolate(sim, pid, job["isolate"])
    p = sim.find_plant(pid)
    layout = layout_of(p)
    pos = p.primary_position()
    header = f"S{job['rank']} plant {pid} at ({pos.x},{pos.y}), age {p.age()}"
    render_card(layout, f"{out}_body.png", title=f"{header}: {body_key(layout)}",
                header=header, econ=economics(layout, sim, p))
    r = probe(sim, pid, ticks=job["ticks"])
    r["isolated"] = {"radius": job["isolate"], "removed": removed}
    with open(f"{out}_probe.json", "w") as f:
        json.dump(r, f)
    with open(f"{out}_probe.txt", "w") as f:
        f.write(f"{header}; isolated (removed {removed} plants farther than "
                f"{job['isolate']})\n\n")
        f.write(format_report(r, full=True))
    if len(r["body_history"]) > 1:
        frames = [(f"+{t - r['start_tick']} ticks", lay)
                  for t, lay in sample_frames([tuple(h) for h in r["body_history"]], 8)]
        render_timeline(frames, f"{out}_growth.png",
                        title=f"{header}: body after each change while traced")
    return digest(r, job)


def digest(r: dict, job: dict) -> dict:
    """A one-row summary of a probe report."""
    ops = Counter()
    for e in r.get("live_code", []):
        ops[e["instruction"].split()[0]] += e["execs"]
    sensors = sorted(o for o in ops if o.startswith("SENSE_"))
    mates = sorted(o for o in ops if o.startswith("MATE_"))
    acts = Counter()
    for a in r.get("actions", []):
        kind = a["action"].split()[0]
        for outcome, n in a["outcomes"].items():
            acts[(kind, outcome)] += n
    branches = [e for e in r.get("live_code", []) if "taken" in e]
    pace = r.get("pace", {})
    traced = [t for t in r["ticks"] if not t.get("removed")]
    return {
        "rank": job["rank"], "plant": job["plant"], "age": r["age"],
        "cells": f"{r['cells_start']}→{r.get('cells_end', '†')}",
        "ticks": len(traced),
        "died": r.get("died_during_tick") or r.get("died_before_tick"),
        "instr_per_tick": pace.get("mean_instructions_per_tick"),
        "halts": f"{pace.get('ticks_ending_in_halt', 0)}/{len(traced)}",
        "live_bytes": r.get("live_code_bytes"),
        "sensors": sensors, "mate_criteria": mates,
        "branches_both_ways": sum(1 for e in branches if e["taken"] and e["fell_through"]),
        "branches": len(branches),
        "self_modified": sum(1 for e in r.get("live_code", []) if "self_modified" in e),
        "carried": sum(1 for m in r.get("memory", []) if m.get("carried_ticks")),
        "seeds": sum(t.get("seeds_launched", 0) for t in traced),
        "actions": {f"{k} {o}": n for (k, o), n in acts.most_common()},
        "top_ops": [o for o, _ in ops.most_common(8)],
    }


def write_index(path: str, save: str, tick: int, picks: dict, rows: List[dict], args) -> None:
    by = {(d["rank"], d["plant"]): d for d in rows}
    L = [f"# Brain review, tick {tick:,}", "",
         f"Checkpoint `{save}`. {args.per_species} mature plants (age ≥ {args.min_age}, "
         f"else the oldest) of every species, as genetically different as possible, each "
         f"isolated (radius {args.isolate}) and traced for {args.ticks} ticks with "
         f"`brain_probe.probe`. Species ranks match the overview's S1, S2, ... "
         f"Files per plant are in `S<k>/`; the written analysis is in `analysis.md`.", ""]
    for rank, plist in picks.items():
        L += [f"## S{rank} ({plist[0]['size']:,} plants)", "",
              "| Plant | Age | Cells | Traced | Instr/tick | HALT ends | Live bytes | "
              "Branches (both ways) | Self-mod. | Carried | Seeds | Sensors | Mate criteria |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for pk in plist:
            d = by.get((rank, pk["plant"]))
            if d is None:
                L.append(f"| {pk['plant']} | {pk['age']} | trace failed |" + " |" * 10)
                continue
            traced = f"{d['ticks']}" + (f" (died {d['died']})" if d["died"] else "")
            L.append(f"| [{d['plant']}](S{rank}/{d['plant']}_probe.txt) | {d['age']} | "
                     f"{d['cells']} | {traced} | {d['instr_per_tick']} | {d['halts']} | "
                     f"{d['live_bytes']} | {d['branches']} ({d['branches_both_ways']}) | "
                     f"{d['self_modified']} | {d['carried']} | {d['seeds']} | "
                     f"{', '.join(s[6:] for s in d['sensors']) or '-'} | "
                     f"{', '.join(m[8:] for m in d['mate_criteria']) or '-'} |")
        L.append("")
        for pk in plist:
            d = by.get((rank, pk["plant"]))
            if d is None:
                continue
            acts = "; ".join(f"{k} ×{n}" for k, n in list(d["actions"].items())[:6])
            L.append(f"- **{d['plant']}**: top ops {', '.join(d['top_ops'])}. Actions: "
                     f"{acts or 'none'}. ![body](S{rank}/{d['plant']}_body.png)")
        L.append("")
    with open(path, "w") as f:
        f.write("\n".join(L))


def write_template(path: str, tick: int, picks: dict) -> None:
    if os.path.exists(path):
        return
    L = [f"# Brain analysis, tick {tick:,}", "",
         "Written from the probe reports and body cards in this folder (see index.md). "
         "Every species needs every one of its traced plants covered.", ""]
    for rank, plist in picks.items():
        L += [f"## S{rank}", "", "### Strategy", "", "TODO", ""]
        for pk in plist:
            L += [f"### Plant {pk['plant']} (age {pk['age']})", "",
                  "- Body program: TODO", "- Sensing and decisions: TODO",
                  "- Reproduction and mate choice: TODO", "- Memory and self-modification: TODO",
                  ""]
        L += ["### How the plants differ", "", "TODO", ""]
    L += ["## Across species", "", "TODO", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run", help="Run directory (runs/<name>)")
    ap.add_argument("--snapshot-tick", type=int, help="Checkpoint tick (default: newest)")
    ap.add_argument("--per-species", type=int, default=BRAINS_PER_SPECIES)
    ap.add_argument("--min-age", type=int, default=300, help="Mature plants only (ticks)")
    ap.add_argument("--ticks", type=int, default=600, help="Ticks to trace each plant")
    ap.add_argument("--isolate", type=int, default=30, help="Drop plants farther than R tiles")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", help="Output dir (default <run>/analysis/<tick>/brains)")
    args = ap.parse_args(argv)

    from plantbraingrid.brain_probe import load_save
    save = _checkpoint(args.run, args.snapshot_tick)
    sim, _ = load_save(save)
    tick = sim.world().tick()
    out_dir = args.out or os.path.join(args.run, "analysis", f"{tick:016d}", "brains")
    picks = pick_plants(sim, args.per_species, args.min_age)
    del sim
    jobs = []
    for rank, plist in picks.items():
        os.makedirs(os.path.join(out_dir, f"S{rank}"), exist_ok=True)
        for pk in plist:
            jobs.append({"save": save, "rank": rank, "plant": pk["plant"], "ticks": args.ticks,
                         "isolate": args.isolate,
                         "out": os.path.join(out_dir, f"S{rank}", str(pk["plant"]))})
    print(f"tick {tick:,}: tracing {len(jobs)} plants of {len(picks)} species "
          f"({args.workers} at a time)...")
    rows = []
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        for job, fut in zip(jobs, [ex.submit(_trace_one, j) for j in jobs]):
            try:
                rows.append(fut.result())
                print(f"  S{job['rank']} plant {job['plant']} done")
            except Exception as e:  # noqa: BLE001 — report and go on
                print(f"  S{job['rank']} plant {job['plant']} failed: {e}")
    with open(os.path.join(out_dir, "digest.json"), "w") as f:
        json.dump({"tick": tick, "save": save, "picks": picks, "rows": rows}, f, indent=1)
    write_index(os.path.join(out_dir, "index.md"), save, tick, picks, rows, args)
    write_template(os.path.join(out_dir, "analysis.md"), tick, picks)
    print(f"wrote {out_dir}/index.md; fill in {out_dir}/analysis.md")


if __name__ == "__main__":
    main()
