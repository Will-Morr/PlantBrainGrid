# Performance

How fast the simulation runs, how to measure it, and the history of changes
that moved the numbers. The design behind the large-map work is in
`PARALLEL_SIM_PROPOSAL.md`.

## Measuring

```bash
cmake -S . -B build-release -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=OFF -DBUILD_TESTS=OFF
make -C build-release -j plantbraingrid_bench
bench/run_suite.sh build-release/plantbraingrid_bench          # reference suite
build-release/plantbraingrid_bench --scenario reproducer --world 512 --plants 4000 --warmup 300
```

`plantbraingrid_bench` prints ms/tick in total and per tick phase. `--hash`
also prints a hash of the full state after every timed tick, combined into
one value: two builds simulate identically exactly when the hashes match.
`--threads N` sets the worker count (results must not depend on it).

`bench/verify_hashes.sh` prints hashes for a fixed set of runs, with and
without fire. Run it before and after a change that must not alter results.
`bench/run_tsan.sh` builds the tests with ThreadSanitizer and runs the
multi-threaded ones.

Scenarios:

| Name | What it is |
|---|---|
| `random` | Random genomes, population held at `--plants` by auto-spawn. Mostly single-cell plants launching many asexual seeds. Stresses seed creation. |
| `reproducer` | `--plants` founders running `examples/reproducer.asm` on a lattice. They grow leaves, roots and anthers and reproduce sexually, so the population grows and fills the map. Stresses mate selection and cell placement. Closer to an evolved population. |

Reference suite (`bench/run_suite.sh`):

| Run | Arguments |
|---|---|
| random-1k-8k | `--scenario random --world 1024 --plants 8000` |
| random-4k-1k | `--scenario random --world 4096 --plants 1000` |
| reproducer-512-4k | `--scenario reproducer --world 512 --plants 4000 --warmup 300` |
| reproducer-2k-64k | `--scenario reproducer --world 2048 --plants 64000 --warmup 100 --ticks 10` |
| reproducer-4k-250k (`--large`) | `--scenario reproducer --world 4096 --plants 250000 --warmup 300 --ticks 10` (about 775k plants) |

## Results

Machine: Intel i7-9750H, 6 cores / 12 threads, Release build, 12 threads.
Times are ms per tick (lower is better). Population is the mean live plant
count during the timed ticks.

| Commit | Change | random-1k-8k | random-4k-1k | reproducer-512-4k | reproducer-2k-64k | reproducer-4k-250k |
|---|---|---|---|---|---|---|
| `7ae945c` | Starting point | 784 | 125 | — | — | — |
| `b7af6b7` | Mate selection only for plants launching a seed | 393 | 124 | — | — | — |
| `4d37304` | No full-grid scans in `World::advance_tick` | 388 | 24 | 265 (13.5k plants) | 15,943 (86k plants) | — |
| `a4861a1` | O(1) plant lookup, anther counters, spatial mate index, persistent thread pool | 192 | 21 | 136 | 882 | — |
| `b606f7f` | Keyed random streams; order-independent tick; every phase on the pool | 34 | 5.3 | 31 | 109 | 1,995 (774k plants) |
| `f5539a9` | Mate index carries candidate data; mate radius capped at 64 | 34 | 5.0 | 18 | 70 | 702 |
| `4191338` | Recombination 8 bytes at a time; parallel germination; no per-plant hash set; fixed per-tick reallocation | 22* | — | — | 44 | 453 |
| `ce9fc34` | Action phase: parallel gather, counting sorts instead of comparison sorts | — | — | — | — | 445* (apply actions 96 -> 54) |
| `3686b5d` | Smaller grid cells, full save format (quiet machine, reference run) | **17** | **2.8** | **8.2** | **42** | **409** |

Overall, from the start of this work to `3686b5d`: random-1k-8k 784 -> 17
ms (46x), random-4k-1k 125 -> 2.8 ms (45x), reproducer-2k-64k 15.9 s ->
42 ms (375x). reproducer-4k-250k (774k plants, 233k seeds in flight) runs
at about 2.4 ticks per second.

### Behaviour change: dynamic soil, leaf shading, water upkeep by exposure

The resource rework (rules in `README.md`, "Resources") changes results, so
hashes from before it do not compare. Where its cost goes:

- **Soil phase** (`soil` in the bench's phase list, `TickPhase::Soil`): runs
  only every `soil_update_interval` (8) ticks and touches every tile once:
  refill plus the blur (an 11 × 11 box since the blur was widened; the timings below are for the earlier 5-point blur), over row chunks on the pool. The stock is
  stored apart from `WorldCell` (two float arrays), so the step reads and
  writes 8 bytes per tile. Its cost grows with map area, not population.
- **Shade map** (rules in `README.md`, "Leaves are shaded by other plants'
  leaves"): one `uint16` of shade points per tile, kept exact by adding or
  subtracting a leaf's footprint (61 tiles at radius 6, 181 at 10; relaxed atomic adds)
  whenever a leaf appears on or leaves the grid (`World::set_occupant`). The
  cost is per leaf placed or lost, inside `apply_actions`, `old_age`,
  `thorns`, `fire_damage` and the dead-plant clearing in `seeds` /
  `bookkeeping` (now parallel over dead plants); there is no periodic or
  whole-map shade work in a tick. Each plant caches its own leaves' share per
  cell, recomputed only when its cell list changed (pairwise up to 32
  leaves, else stamped on a scratch box); per tick a leaf costs one map read
  and a subtraction in `upkeep`. A load rebuilds the map in parallel from the
  grid (about 25 ms for 4096 x 4096 with 262k plants on 12 threads; the
  whole `load_state` of that state takes 1.2 s on 6 threads).
- **Exposure cache** (in `upkeep`): each cell's exposed sides, recomputed by
  every plant in the same tick (world tick a multiple of
  `env_refresh_interval` = 16, which is also a soil-step tick) or after the
  plant's own cells changed. Tick times are therefore uneven by design: the
  periodic work (soil step, exposure refresh) lands in the same tick. Root
  draw and the no-waste scaling add a little work per root in upkeep.
- The saved state and `state_hash()` now include the soil (chunked on the
  pool), so saving and hashing big maps costs more.

Measured with `bench/run_suite.sh --threads 6` (Release, 12-core machine
shared with another simulation, so +-5% is noise), ms per tick, mean (max):

| scenario | phase | nearest-leaf shade (before) | shade map (after) |
|---|---|---|---|
| random-1k-8k | total | 18.6 (21.8) | 19.0 (21.2) |
| | soil | 0.21 (1.43) | 0.21 (1.53) |
| | upkeep | 0.49 (0.53) | 0.48 (0.64) |
| | apply_actions | 0.66 (0.77) | 0.65 (0.77) |
| random-4k-1k | total | 5.45 (21.8) | 6.09 (23.8) |
| | soil | 2.80 (19.5) | 3.08 (20.7) |
| | upkeep | 0.09 (0.13) | 0.11 (0.18) |
| reproducer-512-4k | total | 1.13 (1.46) | 0.83 (1.29) |
| | upkeep | 0.36 (0.40) | 0.24 (0.36) |
| reproducer-2k-64k (32 ticks) | total | 12.7 (18.3) | 12.9 (20.5) |
| | soil | 0.72 (6.16) | 0.72 (6.0) |
| | upkeep | 2.98 (3.25) | 2.93 (5.26) |
| | apply_actions | 0.28 (0.54) | 0.33 (0.48) |
| | seeds + bookkeeping | 0.49 (0.67) | 0.89 (1.23) |

The rule change also changes the populations (reproducer-512-4k ends with
4.3k plants instead of 7.0k), so the reproducer rows compare similar, not
identical, work. On reproducer-2k-64k a normal tick costs about 12 ms; the
tick that runs the soil step and every plant's exposure refresh costs about
20 ms (soil 6 ms, upkeep 5.3 ms instead of 2.9). Visiting plants by row on
that tick did not help measurably, so they are visited in id order. The
seeds and bookkeeping phases pay for subtracting dead plants' leaf
footprints (about +0.2 ms each at 64k plants). The soil step dominates on
big sparse maps (random-4k-1k: 3 ms mean, 20 ms on a soil tick for 16.8M
tiles).

Against the commit before the rework (`f409124`, static soil, no shade, flat
water upkeep), same machine and load, `bench/run_suite.sh --threads 6`, each
build run twice in turn, ms per tick (mean of the two):

| scenario | `f409124` | rework | where the difference is |
|---|---|---|---|
| random-1k-8k | 19.9 | 21.3 | soil +0.2; brains 12.9 -> 13.9 (the rules changed what the plants do) |
| random-4k-1k | 2.9 | 6.0 | soil +2.8 (20 ms on each soil tick, nothing on the other 7) |
| reproducer-512-4k | 0.93 (5.1k plants) | 1.09 (4.4k plants) | soil +0.07, seeds +0.05, new founder genome |
| reproducer-2k-64k (10 ticks) | 12.8 | 12.8 | upkeep 4.2 -> 2.7 (16-byte grid cells), soil +0.6, seeds and bookkeeping +0.3 |

So the cost is the soil step, which scales with tiles and not with plants:
about 1.2 ns per tile per soil step on 6 threads, 0.15 ns per tile per tick
averaged. It is the largest phase only on big, nearly empty maps. The
10-tick reproducer-2k-64k window holds one soil step and no exposure
refresh tick; the table above (32 ticks) covers both.

The starting stock now follows the supply (`World::reset_soil`); that
changes results but not cost, and the tables above were measured before it.

The blur was later widened from the 4 neighbours to the 11 x 11 square
around each tile (`soil_blur_radius` 5): two passes per resource, 11
additions per tile each, plus 4 bytes per tile of scratch. Soil step, same
machine and load, 6 threads: random-4k-1k 20 -> 55 ms per step (2.9 -> 8.2 ms
per tick averaged; total 6.0 -> 11.2), reproducer-2k-64k 6 -> 14 ms per step
(0.7 -> 1.6 ms per tick averaged; total 12.8 -> 14.1). A sliding-window sum
would bring it back near the old cost, at the price of results that depend
on fixed chunk boundaries and a clamp at 0; not done.

### Behaviour change after `b9e26d0`: local asexual fallback

A plant launching a seed reproduces asexually exactly when no anther-bearing
plant is within its mate search radius. Before, it did so only when no other
plant anywhere on the map had an anther, and otherwise produced no seed;
on a large map that meant asexual reproduction almost never happened. Mate
selection also no longer gives up when there is nothing to rank candidates
by (no criteria, zero distance bias): any mate in range is taken, ties to
the lower id. Timings are unchanged.

### Skipping brain loops that change nothing (results unchanged)

About half of random-genome brains run into the 1,000-instruction limit
every tick, and three quarters of those spend the end of it in a loop that
changes nothing. The interpreter now notices when it returns to an
instruction with no change since its last visit there (memory, register
choice, call stack, out-of-bounds count, mate criteria, queued actions,
random draws): the state is then identical, so it skips whole repetitions up
to the limit and runs only the remainder, ending in exactly the same state
with the same penalty. Tracing turns this off. verify_hashes.sh is
unchanged and a fuzz test compares 3,000 random genomes with and without
it. random-1k-8k: brains 7.0 -> 5.2 ms, tick 11.9 -> 9.2 ms. Brains that
halt (as the reproducer does) are unaffected.

### Behaviour change: seeds that cannot survive a tick are not made

A new plant pays its primary cell's energy maintenance (0.1 by default) in
its first upkeep, before its brain runs, so a seed with less energy than that
always produces a plant that dies on its next tick. Such launches no longer
make a seed: the mother pays exactly as before, but there is no
recombination, mutation, flight or germination, and the launch is counted in
`TickStats.seeds_discarded`. Plants whose launches this tick cannot make a
viable seed also skip mate selection. On random-1k-8k, 97% of launches are
like this: seeds in flight drop from 83k to 1.3k and the tick from 14.4 to
10.6 ms. reproducer-2k-64k is unaffected (its seeds always carry energy).

### Thread scaling at `3686b5d`

ms per tick (6 physical cores, 12 hardware threads):

| Threads | reproducer-2k-64k (86k plants) | reproducer-4k-250k (774k plants) |
|---|---|---|
| 1 | 139 | 1,804 |
| 2 | 87 | — |
| 4 | 54 | — |
| 6 | 45 | 456 |
| 8 | 44 | — |
| 12 | 43 | 445 |

Speed-up is about 4x on 6 cores and stops there: hyperthreads add nothing,
which points at memory bandwidth (each tick reads every plant's 1 KB genome
in the brain and seed phases). Every thread count gives the same state
hashes.

Phase split at 774k plants, 12 threads: mate selection 154 ms, seed
creation 57, apply actions 49, seeds 44, brains 37, upkeep 37, others
under 10 each.

\* Measured while other processes were using most of the CPU; the
reference suite will be re-run on a quiet machine.

The first two rows were measured with a scratch harness equivalent to the
`random` scenario, before `plantbraingrid_bench` existed. Phase 1a changes no
results: `bench/verify_hashes.sh` gives the same hashes before and after.

Phase 2 changes results (see below), so its populations differ slightly
from earlier rows: reproducer-512-4k averages 13.8k plants and
reproducer-2k-64k 85.8k.

### Behaviour changes in phase 2

Everything else about the rules is unchanged.

1. Random numbers come from streams keyed by (seed, tick, purpose,
   entity) instead of one shared generator, so a given seed now produces a
   different (but still reproducible) run than before.
2. Placements are judged against the state at the start of the action
   phase: a plant cannot build onto a cell it placed in the same tick.
   Before, whether such a chain worked depended on hash-map iteration order.
3. Mate-score noise is drawn per (mother, candidate), and equal scores go to
   the lower plant id.
4. When several haustoria drain one victim that runs short, they are paid
   in thief-id order from what the victim had at the start of the phase.
5. A toggle and the asexual-fallback check in the same tick: the check
   sees anther state from before the tick's toggles.
6. Fire starters ignite their neighbours after all of the tick's placements
   are in, not partway through.

### Behaviour change in phase 3a

The mate search radius is now the brain's `MATE_BY_*` radius clamped to
[`max_mate_distance`, `max_mate_search_radius`] = [32, 64] cells by default.
It used to be at least 100 with no cap (up to 255). A search costs time in
proportion to the plants within the radius, so on dense maps the cap bounds
mate selection; on reproducer-4k-250k it cut mate selection from 529 to 166
ms per tick (from 1,442 ms before the index carried candidate data). Both
limits are in `Config`.

### Where the time goes after phase 3b

reproducer-4k-250k (453 ms, 774k plants, 233k seeds in flight): mate
selection 149 ms, apply actions 96 ms, seed creation 57 ms, seeds 44 ms,
brains 38 ms, upkeep 37 ms. The founders launch in step, so one tick in ten
has about 255k launchers and the rest about 27k.

Phase 3b fixes, none of which change results:
- `germinate_seeds` reserved exactly the new size of `plants_` each tick,
  so the vector of 774k plants was reallocated and moved on some ticks
  (155 ms).
- Each plant kept an `unordered_set` of its cell positions for adjacency
  checks. Adjacency now reads the grid. Compacting `plants_` after deaths
  went from about 80 ms to 13 ms, and memory per plant dropped.
- Recombination selects 8 genome bytes at a time with byte masks built
  from the same random bits (162 -> 57 ms of seed creation).
- New plants are built in parallel; the seed list is compacted in place.

### Where the time went after phase 3a

reproducer-4k-250k (702 ms): mate selection 166 ms, seeds (germination)
164 ms, seed creation 162 ms, apply actions 101 ms.

### Where the time went after phase 2

- reproducer-2k-64k (109 ms): mate selection 49 ms, seed creation 21 ms,
  seeds 16 ms, apply actions 11 ms. Mate searches still score every
  anther-bearing plant within at least 100 cells.
- random-1k-8k (34 ms): seeds 10 ms (germination is sequential), seed
  creation 9 ms, brains 9 ms.

### Where the time went after phase 1a

- random-1k-8k: seed creation 162 ms, nearly all of it recombination and
  mutation drawing from the one shared generator, one seed after another.
- reproducer-512-4k: mate selection 91 ms. Every search covers at least
  the configured 100-cell radius (about 2,000 candidates here), and every
  candidate draws score noise from the shared generator.
- reproducer-2k-64k: seed creation 424 ms and mate selection 345 ms, for
  the same two reasons. Both need per-entity random streams before they can
  run in parallel.

### Where the time went at `4d37304`

- random-1k-8k: seed creation 350 ms. About 2,500 seeds launch per tick and
  nearly all take the asexual path, whose `any_plant_has_anther` check scans
  every cell of every plant (about 165 ms). Recombination and mutation draw
  about 6,000 values from one shared generator per seed (about 170 ms).
- reproducer-512-4k: mate selection 157 ms. Each launching plant scans every
  plant, and checks each candidate's cells for an anther.
- reproducer-2k-64k: mate selection dominates; it is O(launchers x plants).
