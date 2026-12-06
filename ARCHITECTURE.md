# PlantBrainGrid Architecture

## Overview

PlantBrainGrid is a plant evolution simulation where plants grow, compete for resources, reproduce with genetic variation, and evolve over time. Each plant has a bytecode-based "brain" that controls its behavior.

**Technology Stack:**
- **Core Simulation**: C++17 (performance-critical logic)
- **Python Bindings**: pybind11
- **Visualization**: Python + raylib
- **Build System**: CMake + pip

---

## Core Components

### 1. World Grid (`src/core/world.hpp`)

A flat `width * height` array of 24-byte `WorldCell`s (`index = y * width + x`):

```
WorldCell
├── plant_id: uint64_t      // owning plant, 0 = empty
├── water_level: float      // Perlin noise terrain, fixed by the world seed
├── nutrient_level: float   // separate Perlin noise
├── fire_ticks: uint16_t    // ticks of fire left, 0 = not burning
└── cell_type: CellType     // type of the occupying cell (valid when plant_id != 0)
```

The world also holds the tick, the seed and the list of burning tiles. Light
is global, not per tile: it comes from the current season.

**Seasons** are discrete: a cycle of `season_cycle_length` ticks (default 800)
split into Spring, Summer, Fall and Winter, each with its own light, water and
nutrient multipliers (`Config::seasons`).

**Fire**: a FireStarter sets its four neighbours alight when placed. A burning
tile spreads fire to its occupied 4-neighbours once it has burned
`fire_spread_ticks`, and its cell is destroyed after `fire_destroy_ticks`;
empty tiles go out at once. Bark never catches fire. A primary cell that burns
kills its plant.

### 2. Plant (`src/core/plant.hpp`)

```
Plant
├── id: uint64_t                 // ascending, never reused
├── primary_pos: GridCoord       // fixed; the plant dies if this cell is lost
├── cells: vector<PlantCell>     // type, position, enabled, plant_id, age_ticks
├── resources: energy, water, nutrients
├── brain: Brain
├── alive: bool
└── age: uint64_t
```

Cell types and their costs are in `README.md` ("Cell Types") and
`Config` (`*_costs`). A placement must be on an empty tile (or one taken from
another plant by displacing its cell), 4-adjacent to the plant, and not next
to another plant's Thorn.

**Resources** (`src/core/resources.cpp`) are one pool per plant, with no flow
between cells: each tick enabled leaves add energy (× light), roots add water
and nutrients from their own tiles (× season multipliers), the primary adds a
little water, every cell pays maintenance (disabled ones too), and each store
is capped at `base_resource_cap` plus `store_capacity_bonus` per matching
Store cell. A plant whose energy or water reaches 0 dies.

### 3. Brain VM (`src/core/brain.hpp`)

```
Brain
├── memory: vector<uint8_t>           // 1024 bytes; bytes 0-7 are registers
├── inactive_memory: vector<uint8_t>  // carried for reproduction, never executed
├── ip: uint16_t                      // persists across ticks; starts at 8, and wrapping
│                                     // (end of memory, empty-stack RET) resumes at 8
├── last_register: uint8_t            // for "last register" addressing
├── call_stack, mate_search           // cleared every tick
└── last_trace: optional<ExecutionTrace>  // while tracing: each step's args, reads, writes, next ip, action
```

The instruction set, operand encoding and addressing modes are in `README.md`
("Brain VM Instructions"); `brain.cpp` is the reference. Each tick the brain
runs from its IP until HALT or `max_instructions_per_tick`.

**Actions are queued, not applied.** Brains run in parallel and only build
action lists. After all brains complete:
1. Collect all placement/update queues
2. Detect conflicts (multiple plants placing at same tile)
3. **Conflicting placements cancel out** - none go through
4. Judge every other placement against the state at the start of the action phase (adjacency, occupancy, thorn blocking), so a plant cannot build onto a cell it placed in the same tick
5. Apply the accepted actions together
6. A plant that lost cells this phase (REMOVE_CELL, or displaced by an enemy) then drops every cell no longer connected to its primary cell, including cells placed this tick next to a cell removed this tick

**A plant's body stays in one piece:** every cell must reach the primary cell through the plant's own cells (4-neighbour). Whenever cells are lost (fire, cell age, displacement, REMOVE_CELL, thorns), the cells cut off from the primary die with them (`Plant::prune_detached_cells`). Since every remaining cell is connected, "adjacent to one of the plant's cells" in the placement rule means adjacent to the connected body. `load_state` applies the same pruning to older saves.

See [Tick pipeline and threading](#tick-pipeline-and-threading) for how every phase runs in parallel.

**Loop skipping:** if execution returns to an instruction with nothing changed since its last visit there (memory, register choice, call stack, out-of-bounds count, mate criteria, queued actions, random draws), the brain is in a loop that can only repeat until the instruction limit. Whole repetitions are skipped and the remainder runs normally, so the end state and penalty are exactly those of running to the limit. Disabled while tracing.

**Tracing** (`Brain::enable_tracing`) records every step: operand bytes, data reads and writes (after register resolution, with old and new values), the next IP and any queued action. The interpreter is compiled twice (`template <bool Trace>`), so tracing costs nothing when off and never changes results. `tools/brain_probe.py` builds reports on it. Separately, `Brain::enable_coverage` counts code fetches per address.

**Error Handling (Non-Fatal):**
- **Out-of-bounds memory access**: costs `oob_memory_penalty` energy; reads return 0, writes are dropped
- **Instruction limit reached**: costs `instruction_limit_penalty` energy
- Brain errors never kill a plant

### 4. Reproduction (`src/core/reproduction.hpp`)

`MATE_BY_*` instructions add weighted criteria; `LAUNCH_SEED` (which needs an
enabled Anther) queues a launch. In the mate selection phase the
anther-bearing plant within the search radius with the best score fathers the
seed; with none, the seed is asexual. The child's genomes come from
recombination (RandomMix, Alternating, Mother75, Father75 over each parent's
active or inactive byte, see `README.md` "Genetics"), then per-byte mutation
and one block mutation per seed.

```
Seed
├── genome, inactive_genome: vector<uint8_t>
├── energy, water, nutrients: float
├── position: GridCoord, velocity: Vec2
├── in_flight: bool, flight_ticks_remaining: uint16_t
└── mother_id, father_id: uint64_t
```

Seeds fly for a few ticks and germinate where they land if the tile is free
and not burning (the first seed launched wins a tile); the rest are lost.

### 5. Thorns and haustoria

Every tick each Thorn destroys enemy cells on its 4-neighbours (killing the
plant if that is its primary), and each Haustorium takes up to
`haustorium_steal_rate` of each resource from every adjacent enemy plant.

---

## Directory Structure

```
PlantBrainGrid/
├── CMakeLists.txt, setup.py, pyproject.toml, setup.sh   # build
├── big_sim.sh                  # large run in runs/<timestamp>/, resumable
├── README.md, ARCHITECTURE.md, PERFORMANCE.md, CLAUDE.md
│
├── src/core/                   # C++ simulation core
│   ├── types.hpp/cpp           # GridCoord, CellType, enums
│   ├── config.hpp              # Config: every tunable parameter
│   ├── rng.hpp                 # keyed random streams
│   ├── perlin.hpp/cpp          # terrain noise
│   ├── world.hpp/cpp           # grid, seasons, fire
│   ├── plant.hpp/cpp           # plant body and placement rules
│   ├── plant_cell.hpp/cpp      # cells and their costs
│   ├── brain.hpp/cpp, brain_ops.hpp  # VM and opcodes
│   ├── resources.hpp/cpp       # income, maintenance, caps
│   ├── reproduction.hpp/cpp    # mate search, recombination, seeds
│   ├── simulation.hpp/cpp      # tick pipeline, actions, save/load
│   ├── sim_runner.hpp/cpp      # simulation on its own thread for viewers
│   ├── thread_pool.hpp/cpp     # parallel loops
│   └── profiling.hpp           # per-phase timers
├── src/bindings/module.cpp     # pybind11 module _plantbraingrid
├── src/python/plantbraingrid/
│   ├── main.py, __main__.py    # python -m plantbraingrid
│   ├── visualization.py        # raylib viewer (run_viewer)
│   ├── brain_viewer.py         # disassembler, hex dump
│   ├── brain_probe.py          # traced reports of what a brain runs and changes
│   └── body_render.py          # body cards, galleries, growth timelines (PNG)
├── bench/                      # plantbraingrid_bench, verify_hashes.sh, run_tsan.sh
├── tests/cpp/                  # Catch2
├── tests/python/               # pytest
├── tools/                      # assembler, brain_probe, logged runs, reports
└── examples/                   # .asm brains and single_reproducer.py
```

---

## State Serialization

`Simulation::save_state` / `load_state` (format version 2, documented in
`simulation.cpp`) write the complete state: tick, next plant id, world size and
seed, burning tiles, every plant (cells with age and enabled flag, resources,
age, both genomes, brain instruction pointer and last register) and every seed.
Terrain is regenerated from the seed and grid occupancy from the plants' cells.
There is no generator state to save: all randomness is keyed by (seed, tick,
...), so a loaded simulation continues bit-identically
(`tests/cpp/test_determinism.cpp`, "Save and load resume a simulation
exactly"). Version 1 files (primary cells only) still load. The 40-byte header
layout is unchanged, so `tools/` can read width, height, seed and tick directly.

Config and auto-spawn settings are not saved.

---

## Performance Considerations

1. **Grid Access**: Use flat array with `index = y * width + x`
2. **Plant Cell Lookup**: Each plant maintains cell list; world grid has back-pointers
3. **Brain Execution**: Limit instructions per tick (configurable, default 1000)
4. **Parallel tick**: every phase runs on a persistent thread pool; see below.
5. **Memory**: Avoid allocations in hot loop; pre-allocate pools
6. **Visualization**: Only render visible tiles; use spatial culling

### Tick pipeline and threading

`Simulation::advance_tick` (`src/core/simulation.cpp`) runs these phases in order. Each one either touches only one plant's own state, or reads a snapshot and then commits changes grouped by the tile or plant they belong to, in a fixed order. Results are bit-identical for any thread count (`Simulation::set_thread_count`), which `tests/cpp/test_determinism.cpp` checks every tick.

| Phase | Parallel over | Notes |
|---|---|---|
| World update | — | Seasons rewrite light only when it changes; fire visits only burning cells |
| Fire damage | — | Cells whose fire burned out this tick |
| Upkeep | plants | Primary check, resource income and maintenance, starvation |
| Brains | plants | Queue actions; `RANDOMIZE` uses the plant's own stream |
| Mate selection | launching plants | `MateIndex` buckets anther-bearing plants by position (32-cell buckets) with the fields scoring needs; the radius is clamped to [`max_mate_distance`, `max_mate_search_radius`] (default 32–64) |
| Seed creation | plants | Toggles, seeds, ageing; a mother only reads her mate's genome. With no anther-bearing plant in mate range, the seed is asexual. A seed with less energy than its primary cell's first maintenance is not made (`seeds_discarded`) |
| Old age | plants | A plant only removes its own cells |
| Apply actions | target tiles, then plants | Decide each tile from the snapshot; commit grid writes, then plant effects sorted by (plant, tile) |
| Thorns | attackers, then victims | Hits found from current state, applied per victim |
| Haustoria | thieves, victims, thieves | Victims pay thieves in thief-id order from what they had; thieves then collect |
| Seeds | seeds | Flight in parallel; germination in launch order (first seed on a free tile wins) |
| Bookkeeping | — | Remove dead plants, auto-spawn, callbacks |

**Randomness** (`src/core/rng.hpp`): there is no shared generator. Every draw comes from a SplitMix64 stream keyed by `(world seed, tick, purpose, entity...)`: brains by plant id, mate-score noise by (mother, candidate), seed genetics by (mother, launch index), auto-spawn by attempt. Nothing depends on the order entities are visited in.

**Plants** are stored in ascending id order (ids are never reused), so `find_plant` is a binary search and "storage order" and "id order" are the same thing. Ties are broken by lower id.

`ThreadPool` (`src/core/thread_pool.hpp`) hands out fixed-size chunks of an index range. A loop that emits variable-length output writes one buffer per chunk, and buffers are concatenated in chunk order, so the merged result does not depend on which thread ran which chunk.

### Viewing a running simulation

`SimRunner` (`src/core/sim_runner.hpp`) ticks a `Simulation` on its own thread
and is then the only thread that touches it. Viewers send it settings (pause,
step, speed cap, viewport and sampling stride, selected plant, autosave) and
read immutable `Frame`s: the viewport's tiles, summary stats and a snapshot of
the selected plant (cells, resources, memory, recent trace). A frame is
published only after the previous one was fetched and at most every 1/120 s,
by one parallel copy of the viewport; with no viewer, nothing is published.
When a tile is smaller than a pixel the viewer asks for every Nth tile, so a
frame holds about as many tiles as the screen has pixels. Running on a
runner gives the same results as calling `advance_tick` directly.

On a 2048 x 2048 world with about 50k plants (6 cores), the sim keeps about
91% of its speed with the viewer drawing at 55 fps, at any zoom.

---

## Configuration

Every tunable parameter is a field of `Config` in `src/core/config.hpp`, with
its default and a comment. Change it through `get_config()` (also exposed to
Python) before creating a simulation; it is not saved with the state.
