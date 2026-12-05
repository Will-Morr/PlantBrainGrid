# Proposal: Fully Parallel Simulation for Very Large Maps

Status: implemented on branch `t3/multithreaded-rework-proposal`. Measured
results are in `PERFORMANCE.md`; the as-built design is in `ARCHITECTURE.md`
("Tick pipeline and threading"). See [Implementation notes](#implementation-notes)
for where the implementation differs from this proposal.

## Summary

The tick loop today is sequential except for brain execution, and brain execution is about 1% of tick time. The time goes to three things that parallelising the brains further would not touch: an O(N²) mate search, sequential seed creation, and full-grid scans of the world every tick.

The proposal is to restructure every tick phase into the same shape — **read a frozen snapshot in parallel, emit events, then commit the events in parallel over disjoint owners** — and to fix the data structures that make large maps expensive regardless of thread count.

Three things need your sign-off before implementation, because they change simulation behaviour:

1. **Existing seeds will produce different trajectories.** The RNG has to change from one shared sequential stream to per-entity counter-based streams.
2. **Cell placement becomes order-independent.** Validity is checked against the state at the start of the action phase. Today the outcome depends on `std::unordered_map` iteration order (see [Semantic changes](#semantic-changes)).
3. **The target scale.** I have assumed 16k × 16k cells and about 1M plants at 10 or more ticks per second on a 12–32 core machine. The design changes if you want much more than that (see [Open questions](#open-questions)).

## Where the time goes today

Measured on this machine (12 hardware threads, `-O2`) with a scratch benchmark: auto-spawn holding the population at N random-genome plants, 20 warm-up ticks, then 20 timed ticks.

| World | Plants | Seeds in flight | ms/tick | Dominant cost |
|---|---|---|---|---|
| 256² | 1,000 | 12k | 36 | seed creation 29 ms |
| 256² | 4,000 | 49k | 232 | `collect_all_actions` 95% |
| 1024² | 8,000 | 98k | 799 | mate selection 410 ms, seed creation 347 ms |
| 4096² | 1,000 | 14k | 124 | `World::advance_tick` 86 ms |

Split of `collect_all_actions` at 8,000 plants:

| Step | ms/tick | Threads |
|---|---|---|
| Brain execution | 5 | 12 |
| Mate selection | 410 | 1 |
| Seed creation and action bucketing | 347 | 1 |

Caveat: this workload is random genomes with one cell per plant, and about 30% of plants launch a seed each tick. Evolved populations will have more cells per plant and probably fewer launches, so thorn, haustorium, resource and placement costs are under-represented here. Phase 0 of the plan adds a benchmark with a saved evolved population to correct for that.

### What the numbers point at

- **Mate selection is O(N²).** `ReproductionSystem::select_mate` scans every plant for every living plant, every tick, whether or not the plant launches a seed ([simulation.cpp:168](src/core/simulation.cpp:168)).
- **Seed creation is sequential and RNG-heavy.** Each seed draws roughly 6,000 values from the shared `mt19937_64` (recombination plus two mutation passes over 1,024 bytes), about 85–140 µs per seed. It also calls `any_plant_has_anther` and `find_plant`, both linear scans.
- **`find_plant` is a linear scan** ([simulation.cpp:42](src/core/simulation.cpp:42)) and is called per action, per thorn hit, per haustorium event and per displaced cell.
- **The world step touches every cell.** `update_season` writes a global constant into each cell's `light_level`, and `update_fire` scans the whole grid for burning cells ([world.cpp:135](src/core/world.cpp:135), [world.cpp:157](src/core/world.cpp:157)). This is 86 ms at 4096² with nothing on fire.
- **`WorldCell` is 32 bytes.** A 16k × 16k map is 8.6 GB before any plant exists.
- **Threads are created and joined every tick** ([simulation.cpp:156](src/core/simulation.cpp:156)).
- **Per-plant structures are linear or hash-based.** `Plant::find_cell` is a linear scan (used by `SENSE_OWNED`), and each plant carries an `unordered_set<GridCoord>` for adjacency.

## Goals and non-goals

Goals:

- Every tick phase scales with cores; no phase is O(world area) or O(N²).
- **Determinism is preserved and strengthened:** the same seed gives a bit-identical simulation for any thread count, including one.
- Game rules stay the same except for the listed semantic changes.
- The Python API keeps working, with additions for large maps.

Non-goals for this refactor:

- GPU execution and multi-machine distribution.
- Rewriting the brain VM instruction set.
- Keeping old seeds reproducible across the refactor.

## Design

### The core rule: plan, then commit

Each phase is one of two kinds:

- **Plan:** parallel over plants (or seeds). Reads the world and other plants as an immutable snapshot. Writes only to the plant's own state and to a thread-local event buffer.
- **Commit:** events are bucketed by owner and applied in parallel, one task per owner. The owner is either a world tile (for writes to grid cells) or a plant (for writes to plant state). Within an owner, events are sorted by a fixed key before being applied.

No phase takes a lock. Results cannot depend on scheduling because every write has exactly one owner and every owner applies its events in sorted order. Floating-point sums are bit-stable for the same reason.

This works because every interaction in the sim is local or can be made local:

| Interaction | Reach |
|---|---|
| Sensing, placing, removing, toggling | ±31 cells from the primary (`read_offset_arg` clamp) |
| Thorn damage, haustorium, fire spread, FireStarter ignition | 1 cell |
| Mate search | up to 255 cells |
| Seed flight | up to 510 cells, but a seed interacts only with its landing cell |

A consequence worth using: every cell of a plant lies within a 63 × 63 box around its primary, and the primary never moves.

### Tick pipeline

| # | Phase | Kind | Parallel over | Notes |
|---|---|---|---|---|
| 1 | Fire step | commit | tiles with active fire | Burn-down and spread from an active-fire list. Emits `CellBurned` events. |
| 2 | Plant upkeep | plan | plants | Apply burn losses, primary-cell check, resources, starvation, age. Fuses today's steps 2–5 and 6.5 into one pass. |
| 3 | Brains | plan | plants | As today. Emits place, remove, toggle and launch intents. |
| 4 | Mate selection | plan | plants that queued a launch | Spatial index of anther-bearing plants. |
| 5 | Seed creation | plan | mothers | Writes only the mother's resources; reads the father's genome. |
| 6 | Action validate | plan | tiles | Resolve conflicts per target cell against the snapshot. Emits accepted writes and per-plant effects. |
| 7 | Action commit | commit | tiles, then plants | Grid writes per tile; cost, cell-list and death effects per plant. Ignitions queued for the next fire step. |
| 8 | Thorns and haustoria | plan + commit | plants | Scan own cells' neighbours; victims apply losses, then thieves apply gains. |
| 9 | Seed flight and germination | plan + commit | seeds, then tiles | One winner per landing cell. |
| 10 | Bookkeeping | sequential, O(births + deaths) | — | Assign plant IDs and slots, free dead slots, fire callbacks, auto-spawn. |

Step 10 is the only sequential part and its cost is proportional to the number of births and deaths, not to the population or the map.

### Deterministic randomness

Replace the shared `mt19937_64` with a counter-based generator: each draw is a pure function of `(world_seed, tick, entity_id, stream, counter)`. A small hash-based generator (SplitMix64 or Philox) is enough.

- Brain `RANDOMIZE` uses stream `(tick, plant_id, BRAIN)`.
- Mate noise uses `(tick, mother_id, candidate_id, MATE)`.
- Seed genetics use `(tick, mother_id, launch_index, SEED)`.
- Auto-spawn uses `(tick, spawn_index, SPAWN)`.

This removes the sequential "draw N seeds up front" step, makes results independent of plant storage order, and reduces the RNG's saved state to the seed and the tick. That last point fixes the placeholder in `World::rng_state` ([world.cpp:207](src/core/world.cpp:207)).

### World storage

- Split `WorldCell` into parallel arrays: `water`, `nutrients`, `owner` (32-bit plant slot), `cell_type`, `fire_ticks`. About 16 bytes per cell instead of 32, so a 16k × 16k map is about 4.3 GB. Per-cell `enabled` and `birth_tick` stay in the owning plant's cell list.
- Remove `light_level`. It is a per-tick global; nothing reads it per cell except the bindings, which can return the global value.
- Partition the grid into fixed tiles of 64 × 64 cells. Tiles are the unit of ownership for grid writes and the unit of work for the scheduler. With tiles at least as large as a plant's extent, a plant touches at most its home tile and the eight around it.
- Each tile keeps a list of its burning cells. The fire step visits only tiles whose list is non-empty.
- Cell age becomes `tick - birth_tick`, which removes the per-tick `advance_cell_ages` pass.

### Plant storage

- Plants live in a slot map: stable 32-bit slot index, generation counter, free list. The grid stores the slot, so "which plant owns this cell" is one array read. `find_plant` and the O(plants) loop in `process_fire_damage` disappear.
- Slots are allocated and freed only in the sequential bookkeeping step, in a fixed order, so slot assignment is deterministic.
- Drop `cell_positions_`. Adjacency and `SENSE_OWNED` become grid lookups (`owner[neighbour] == self`).
- Each plant keeps a compact cell list (offsets from the primary fit in one byte each) and per-type counts. The counts make leaf energy, maintenance, storage caps and "has an enabled anther" O(1) or O(roots) instead of several passes over all cells.
- Genomes move from two `std::vector`s per plant to fixed-size blocks in a pooled arena.

### Mate selection

- Run it only for plants that queued a `LAUNCH_SEED` this tick. Today it runs for every plant, and the result is only read by seed creation.
- Maintain a coarse bucket grid (32-cell buckets) of plants with an enabled anther, updated in the commit phases. A search visits only buckets within the search radius.
- Ties break on lower plant ID, so the result does not depend on storage order.

At very high densities the 255-cell radius can still mean thousands of candidates per search. If that shows up in the evolved benchmark, the fallback is capping candidates per search to the nearest K. That would be a rule change and is not part of this proposal.

### Threading runtime

A small persistent thread pool owned by `Simulation`, with one primitive: `parallel_for(count, grain, fn)` over chunked index ranges, plus per-thread scratch buffers that are reused across ticks. About 150 lines, no new dependency.

I recommend this over OpenMP or TBB: the sim needs only one primitive, and an in-house pool avoids runtime-library conflicts inside a Python extension module. Thread count is a constructor option, defaulting to hardware concurrency.

### Python bindings and visualisation

- Release the GIL in `advance_tick` and `run`.
- Fire birth, death and seed callbacks from the sequential bookkeeping step, in ID order, with the GIL held.
- Add viewport queries that return NumPy arrays for a rectangle of the grid, and a "plants in rectangle" query. The viewer currently calls `world.cell_at(x, y)` per visible cell and copies the full plant list every frame ([main.py:116](src/python/plantbraingrid/main.py:116)), which will not survive a million plants.
- `sim.plants()` stays, as an iterator over live slots.

## Semantic changes

These are the places where the new rules differ from current behaviour. Each needs a yes or no.

| # | Change | Why |
|---|---|---|
| 1 | All trajectories change for a given seed, once. | New RNG scheme. |
| 2 | Placement checks (adjacency, occupancy, thorn blocking) use the state at the start of the action phase. A plant cannot chain a cell onto another cell it placed in the same tick. | Today `apply_actions` iterates an `unordered_map`, so whether a chain succeeds depends on hash order. It is deterministic on one standard library but arbitrary, and it cannot be parallelised as is. |
| 3 | Mate selection runs only for plants launching a seed. | Removes most of the cost. Not observable except through RNG draws, which change anyway. |
| 4 | When several haustoria drain one victim that is nearly empty, thieves are served in plant-ID order. | Today the order is plant storage order. |
| 5 | When several seeds land on one cell in the same tick, the winner is the lowest `(mother_id, launch_tick, launch_index)`. New plant IDs are assigned in cell order. | Today the order is seed vector order. |
| 6 | Mate ties break on lower plant ID. | Today the first in storage order wins. |

Rules that stay exactly as they are: conflicting placements by different plants cancel and each plant is charged; failed placements are still charged; displacing another plant's cell removes it, or kills the plant if it was the primary; death conditions; all costs and rates.

## Risks

- **Rule drift.** A refactor this wide can change evolutionary dynamics by accident. Mitigation: the semantic changes land first, in the sequential code, each with tests; the parallel work after that must be bit-identical to the sequential build.
- **Data races.** Mitigation: a ThreadSanitizer build in the test matrix, and the thread-count invariance test below.
- **Memory bandwidth.** At 1M plants the brains touch about 1 GB of genome per tick, so speed-up may flatten before core count does. Mitigation: measure in phase 3 before investing in layout work.
- **Brains become the bottleneck.** Once the O(N²) parts are gone, 1M plants at up to 1,000 instructions each is about 10⁹ instructions per tick. That is fully parallel, but it sets the floor. Interpreter tuning is a follow-up.

## Verification

- A state hash over the grid, plants and seeds, exposed to C++ and Python.
- **Thread-count invariance:** the same seed run with 1, 2 and N threads gives identical hashes every tick for a few thousand ticks. This is the main correctness gate from phase 3 on.
- **Sequential equivalence:** from phase 2 on, each phase's parallel implementation is compared against the sequential one on the same input.
- Existing Catch2 and pytest suites stay green; tests that hard-code trajectories are regenerated once, in phase 1.
- A benchmark target in the repo, with a random-genome scenario and a saved evolved scenario, reporting per-phase time.

## Implementation plan

Each phase is one reviewable PR and leaves the tests passing.

| Phase | Work | Behaviour change |
|---|---|---|
| 0 | Benchmark target, per-phase timers, state hash, thread-count test scaffold. Record baselines. | None |
| 1 | Counter-based RNG. | Change 1 |
| 2 | Order-independent rules in the existing sequential code: snapshot placement checks, defined orderings, mate selection for launchers only. | Changes 2–6 |
| 3 | Algorithmic fixes, still sequential: slot map, grid-based ownership lookups, anther bucket index, per-type counts, active-fire lists, drop `light_level`. | None |
| 4 | Thread pool; parallelise the plan phases (upkeep, brains, mates, seed creation, seed flight). | None |
| 5 | Tiles and event buffers; parallelise the commit phases (actions, thorns, haustoria, fire, germination). | None |
| 6 | Grid as parallel arrays, genome arena, memory reduction. | None |
| 7 | Bindings: GIL release, deferred callbacks, viewport queries; update the viewer. Update `ARCHITECTURE.md` and `CLAUDE.md`. | API additions |

Phases 1–3 need no threads and should remove most of the measured cost on their own: the two largest items at 8,000 plants (mate selection and the linear lookups inside seed creation) and the whole-grid scan at 4096² are all algorithmic. I have not measured this; it is an inference from the profile.

## Alternatives considered

- **Tile colouring** (process non-adjacent tiles concurrently with direct writes). Simpler to bolt on, but results depend on tile traversal order, long-range interactions (mates, seeds) still need a separate mechanism, and it parallelises at most a quarter of the tiles at once.
- **Locks or atomics on grid cells.** Outcomes would depend on thread timing, which breaks determinism.
- **Parallelise only the per-plant loops and leave the rest.** Cheapest, but leaves action application, germination and fire sequential, and those grow with map size.

## Open questions

1. Is the target scale right (16k × 16k, about 1M plants, 10+ ticks/s)? At 32k × 32k the dense grid alone is about 17 GB; beyond that, tiles would need lazy allocation.
2. Is the one-time trajectory break acceptable, or are there saved runs or seeds that must stay reproducible?
3. Asexual fallback currently triggers only when no other plant **anywhere on the map** has an anther ([simulation.cpp:198](src/core/simulation.cpp:198)). On a very large map that is effectively never. Keep it global (cheap as a counter), or make it "no anther within mate range"?
4. Does anything outside this repo depend on the `save_state` file format? It is already incomplete (cells are not saved), and phase 6 is the natural point to replace it.

## Implementation notes

What was built, and where it departs from the plan above.

| Proposal item | As built |
|---|---|
| Counter-based RNG | SplitMix64 streams keyed by (seed, tick, purpose, entity...) in `rng.hpp`. Mate noise is keyed per (mother, candidate). |
| Plan/commit phases | Every phase of the pipeline runs on a persistent `ThreadPool`. Results are bit-identical for any thread count (checked every tick by `test_determinism.cpp`, and with ThreadSanitizer). |
| 64x64 tiles as ownership units | Not needed. Actions are grouped by exact target tile (each tile is decided once, from the snapshot), and plant effects by plant, using stable counting sorts. Tiles would only add locality. |
| Slot map for plants | Not needed. Plants stay in a vector in id order (ids are never reused), so `find_plant` is a binary search and storage order equals id order. Compaction after deaths is a single pass. |
| Grid-based adjacency, drop `cell_positions_` | Done. |
| Per-type cell counts | Only anthers (enabled-anther count per plant). The other per-cell loops are not hot. |
| Anther bucket index for mates | `MateIndex`, 32-cell buckets, carrying the fields cheap criteria need so most searches never touch a `Plant`. |
| Cap on mate search cost | Mate radius capped at 64 (`max_mate_search_radius`), floor lowered from 100 to 32. This was the "nearest K" fallback discussed above, done as a radius cap. |
| Active fire lists | `World` keeps a list of burning tiles; seasons no longer touch tiles. |
| Grid as parallel arrays | Partly: `WorldCell` went from 32 to 24 bytes by dropping per-tile light. Plant ids stay 64-bit. |
| Genome arena | Not done. Genomes are two 1 KB vectors per plant; at about 775k plants peak memory is about 3.3 GB. |
| Bindings | GIL released in `advance_tick`/`run`; `World.view` NumPy rectangles; `plants_in_rect`; the viewer draws only the visible rectangle. |
| Save format | Version 2 saves the complete state; a loaded simulation continues exactly. |

Answers to the open questions, as implemented:

1. Scale: tested up to 4096 x 4096 with about 775k plants (see `PERFORMANCE.md`).
2. The one-time trajectory break was taken.
3. The asexual fallback is now local: a launching plant reproduces asexually
   exactly when no anther-bearing plant is within its mate search radius.
4. The save format is now complete (version 2); version 1 files still load.

