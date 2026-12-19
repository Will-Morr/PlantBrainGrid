# PlantBrainGrid

A plant evolution simulation where plants grow on a 2D grid, compete for resources, and evolve through reproduction. Each plant is controlled by a bytecode VM "brain" that encodes its behavior as a genome subject to mutation and recombination.

Fair warning, this is my first real vibe code project (if that isn't obvious from looking at it)

## Overview

- **World**: 2D grid whose soil stores water and nutrients that roots use up and that refill from a fixed per-tile supply (Perlin noise), light varying by season and shaded by other plants' leaves, and fire propagation
- **Plants**: Multicellular organisms that place cells (leaves, roots, bark, thorns, fire starters, storage organs, haustoria)
- **Brain VM**: bytecode interpreter (54 instructions, opcode = byte % 160) — senses the world, queues cell placement/removal, launches seeds
- **Evolution**: Sexual reproduction with configurable recombination and per-byte random mutation

## Cell Types

Each plant is made of cells placed on adjacent grid tiles. The primary cell is created at birth; all others are placed by the brain VM.

| Cell | Description | Key stats |
|------|-------------|-----------|
| **Primary** | The plant's origin cell. Destroying it kills the plant. Draws a little water from its own tile. | water draw up to 0.2/tick, 0.1E + 0.05W/tick upkeep |
| **SmallLeaf** | Generates energy from light. Cheap to build and maintain. Casts shade and loses output to other plants' leaves nearby (down to 30% at 35+ shade points). | energy +1.5/tick × light × shade, costs 10E to build, 0.2W/tick upkeep |
| **BigLeaf** | High energy output but consumes water and nutrients. Casts twice a SmallLeaf's shade and loses output to other plants' leaves nearby like one (down to 30% at 35+ shade points). | energy +3.0/tick × light × shade, costs 20E to build, 0.2W+0.2N/tick upkeep |
| **FiberRoot** | Draws water and nutrients from the soil of its own tile. | water draw up to 1.2/tick, nutrients up to 2.5/tick, 0.5E + 0.05W/tick upkeep |
| **TapRoot** | Deep root that draws more water than FiberRoot but only a trickle of nutrients. | water draw up to 3.5/tick, nutrients up to 0.25/tick (enough for one BigLeaf on rich soil), 0.5E + 0.05W/tick upkeep |
| **Anther** | Makes the plant a possible father: a seed's mate is chosen among plants with an enabled Anther. A mother needs none to launch seeds. | costs 10E to build, 0.2E + 0.05W/tick upkeep |
| **Bark** | Fireproof armor. Protects the tile from fire damage. | costs 5E to build, no upkeep |
| **Thorn** | Destroys enemy cells next to it every tick (an enemy primary kills the plant), and other plants can't place cells next to it. | costs 5E to build, 0.01W + 0.01N/tick upkeep |
| **FireStarter** | Sets its four neighbouring tiles alight when placed (Bark excepted). Fire spreads through occupied tiles and destroys what it burns. | costs 30E to build, 0.05W/tick upkeep |
| **StoreEnergy** | Increases the plant's energy storage cap by 300. | costs 10E to build, 0.01E + 0.01W/tick upkeep |
| **StoreWater** | Increases the plant's water storage cap by 300. | costs 10E to build, 0.01E + 0.01W/tick upkeep |
| **StoreNutrients** | Increases the plant's nutrients storage cap by 300. | costs 10E to build, 0.01E + 0.01W/tick upkeep |
| **Haustorium** | Parasitic cell that steals resources from adjacent enemy plants. | steals 0.5/tick per neighbor, 0.1E + 0.05W/tick upkeep |

Base resource cap is 300 for each resource. Store cells stack additively.
Every water upkeep above is the value for a cell with one open side; it is
scaled by how many sides are open (see "Resources" below). All numbers are
`Config` defaults (`src/core/config.hpp`).

## Resources

Each plant has one pool of energy, water and nutrients; cells do not move
resources between each other. Every tick, in this order, a plant earns
income, is clamped to its storage caps, then pays upkeep. It dies if energy
or water is 0 or less afterwards.

### Soil: supply and stock

Every tile has two numbers per resource:

- **Supply** (fixed): how much flows into the tile per tick, before the
  season. It comes from the Perlin terrain (the old static "water level"
  and "nutrient level") times `water_supply_scale` / `nutrient_supply_scale`
  (0.028 for water, 0.0065625 for nutrients). A typical tile gets about two hundredths of a
  unit of water and under a hundredth of a unit of nutrients per tick.
- **Stock** (changes): how much the tile holds now. A new world's stock
  follows the supply: `soil_initial_level` (100) × the tile's supply ÷ the
  highest supply on the map, for water and nutrients separately. The richest
  tile starts at 100 and a tile with no supply starts empty.

Every `soil_update_interval` (8) ticks, in the world update, every tile is
refilled and then blurred:

1. **Refill**: stock += supply × season multiplier × 8 (the season's
   `water_mult` / `nutrient_mult`, e.g. no water in Winter). The refill
   slows as the tile fills: it is at full speed while the stock is at most
   `soil_refill_falloff_level` (75), falls linearly to nothing at
   `soil_capacity` (100), and never carries the stock past 100 by itself.
   There is no hard cap: deposits from dead plants and the blur can push a
   tile above 100, and then it simply gets no refill until it drops again.
2. **Blur**: each tile moves a quarter of the way to the mean of the
   11 × 11 square of tiles around it (`soil_blur_radius` 5;
   `soil_blur_strength` 0.25; 1 would make it the mean outright), which keeps
   the supply's gradients sharp. It is computed
   from a snapshot so the order of tiles does not matter. The map edge acts
   as a mirror, so nothing leaks over it and the total is unchanged.
   Occupied tiles blur like any other, so a root draws down the land around
   it instead of emptying its own tile.

`soil_update_interval = 0` turns the soil step off (no refill, no blur).

### Roots draw from the stock

Every tick, each **enabled** FiberRoot or TapRoot, and the primary cell (water
only), draws from the stock of its **own tile**:

    draw = rate × min(1, stock / 50)      (never more than the tile holds)

`rate` is the cell's rate in the table above (`fiber_root_water_rate` etc.),
which is now the most a cell takes per tick, reached while its tile holds
at least `soil_draw_falloff_level` (50). Below 50 the draw shrinks in
proportion: a tile at 25 gives half the rate. The draw is removed from the
tile. The season no longer acts on the draw; it acts on the refill.

A root's draw is therefore not a fixed income: a FiberRoot (1.2 water/tick)
on a tile that gets 0.05 water/tick empties it in about 50 ticks of full
draw, then lives on what refills plus what the blur brings in from the land around it.

**No waste at the cap**: a plant never draws more than it can store. If the
total water its cells would draw is more than its free water storage
(cap − current, at least 0), every cell's draw is scaled down by the same
factor so the total fits exactly; the same for nutrients. What a full plant
does not take stays in the ground.

**Dead plants return water and nutrients**: when a plant dies, its remaining
water and nutrients (if above 0) are split evenly over the tiles of the cells
it has when it is removed and added to their stock, with no cap. Energy is
not returned. A plant with no cells left gives everything to its primary
tile; shares that would land off the map are lost.

`SENSE_WATER` / `SENSE_NUTRIENTS` read the stock (× 2.55, so 100 reads 255,
and anything above 100 also reads 255). Fire's `fire_water_threshold` check
reads the stock too.

### Leaves are shaded by other plants' leaves

Every leaf (small or big, switched on or off, of any plant) casts **shade
points** on the tiles around it, by Manhattan distance `d` (steps along rows
and columns, not diagonals):

| | `d` ≤ 5 (its own tile included) | 5 < `d` ≤ 10 | `d` > 10 |
|---|---|---|---|
| SmallLeaf | 2 | 1 | 0 |
| BigLeaf | 4 | 2 | 0 |

(`leaf_shade_near_radius` = 5, `leaf_shade_radius` = 10,
`small_leaf_shade_near` / `_far`, `big_leaf_shade_near` / `_far`). Points
from all leaves add up per tile.

A leaf's **shade** is the points on its tile minus the points cast there by
its own plant's leaves (itself included): a plant never shades itself, only
other plants' leaves count. Its energy is `rate × season light ×
efficiency`, where the efficiency falls in a straight line with the shade,
from 1 at no shade to 0 at 50 points, but never below **0.3**
(`leaf_min_efficiency`):

| shade (points) | 0 | 10 | 20 | 30 | 35 | 50+ |
|---|---|---|---|---|---|---|
| efficiency (SmallLeaf and BigLeaf) | 1.0 | 0.8 | 0.6 | 0.4 | 0.3 | 0.3 |

i.e. `max(leaf_min_efficiency, 1 − (shade − full) / (zero − full))`, clamped
to at most 1, with `full` / `zero` = `small_leaf_shade_full` /
`small_leaf_shade_zero` and `big_leaf_shade_full` / `big_leaf_shade_zero`
(0 / 50 for both). For example, one foreign BigLeaf 3 steps away gives 4
points (efficiency 0.92); a leaf in a dense colony with 30 points keeps 40%.
`leaf_shade_radius = 0` turns shading off.

The points are always current: a leaf that appears or disappears anywhere
changes the shade of every leaf near it from the next upkeep on.

### Water upkeep depends on exposed sides

A cell's `exposed` count is how many of its 4 neighbouring tiles hold no
plant cell (any plant's cell counts as cover; tiles off the map count as
exposed). Its water upkeep is

    maintain_water × (0.75 + 0.25 × exposed)

so 0.75× when surrounded, 1.0× with one open side, up to 1.75× for a lone
primary with all four open (`water_exposure_base`, `water_exposure_step`).
Energy and nutrient upkeep do not depend on it. Cell types that used to need
no water (Primary, FiberRoot, TapRoot, Anther, FireStarter, Haustorium) now
pay 0.05 water per tick each before this scaling.

### How fresh exposure is

Exposed sides are worked out per cell and remembered. Every plant recomputes
them in the same tick, every `env_refresh_interval` (16) ticks (the ticks
whose world tick is a multiple of 16, which are also soil-step ticks), and
also at the start of the next upkeep after its own cells changed (a cell
placed, removed or lost). So a plant's own changes count at once, but a
neighbour that grows a cell next to it, or dies, only shows up in its water
upkeep at the next refresh tick, up to 15 ticks later. A new plant or a new
cell is always computed before it first earns or pays anything. Shade has
no such delay (see above).


## Building

### Requirements

- C++17 compiler (GCC 9+ or Clang 10+)
- CMake 3.16+
- For Python bindings: Python 3.8+ development headers and pip

### C++ core and tests only

```bash
mkdir -p build && cd build
cmake .. -DCMAKE_BUILD_TYPE=Debug -DBUILD_PYTHON_BINDINGS=OFF
make -j$(nproc)
```

### With Python bindings

```bash
mkdir -p build && cd build
cmake .. -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=ON
make -j$(nproc)
# Copy the built module into the Python package
cp _plantbraingrid*.so ../src/python/plantbraingrid/
```

If Python development headers are not installed system-wide, point CMake at them directly:

```bash
cmake .. -DBUILD_PYTHON_BINDINGS=ON \
  -DPython3_INCLUDE_DIR=/path/to/include/python3.x \
  -DPython3_LIBRARY=/path/to/libpython3.x.so \
  -DPython3_EXECUTABLE=/usr/bin/python3
```

### Install as Python package (editable)

```bash
pip install -e .
```

## Running

### Headless simulation (no display required)

```bash
python -m plantbraingrid --headless --width 256 --height 256 --seed 42 --ticks 500
```

#### Headless with auto-spawn

Start from scratch — plants with random brains are automatically injected whenever the living population drops below 10:

```bash
python -m plantbraingrid --headless --auto-spawn --seed 42 --ticks 2000
```

### Visual simulation (requires `pip install raylib`)

```bash
python -m plantbraingrid --width 512 --height 512 --seed 42
```

Visual controls:
- **Click** a plant to select it and view its brain state
- **Arrow keys / WASD** — pan the camera
- **Mouse wheel / +/-** — zoom in/out
- **`.`** (period) — increase simulation speed (double ticks per frame)
- **`,`** (comma) — decrease simulation speed
- **Space / P** — pause/unpause
- **N** — advance exactly one tick (while paused)
- **1** — water overlay: off → stock → supply → off
- **2** — nutrient overlay: off → stock → supply → off
- **5** — light overlay on/off
- **3** — toggle fire, **4** — toggle plants
- **M** — toggle brain memory hex dump (selected plant)
- **F** — toggle fullscreen
- **Escape** — deselect plant

One resource overlay is shown at a time, under the plants, with a fixed colour
scale and a legend (bottom left); values past the top of a scale are drawn in
its top colour:

| Overlay | Shows | Scale |
|---|---|---|
| Water / nutrient **stock** | What a tile holds now (roots draw it down, the soil step refills and spreads it) | 0 – 100 units (`soil_capacity`) |
| Water / nutrient **supply** | The tile's fixed refill rate, before the season multiplier (shown in the legend) | 0 – 0.25 units/tick at the default terrain |
| **Light** | What a new plant's SmallLeaf would get on the tile: `max(0.3, 1 − shade/50)` × the season's light. Leaf tiles count their own leaf's points too | 0 – the brightest season's light (1.2) |

While an overlay is on, a box above the legend reads out the tile under the
cursor: coordinates, owner, water and nutrient stock and supply, and the
tile's shade points with the efficiency a SmallLeaf and a BigLeaf would have
there.
The season box shows the light and the water/nutrient *supply* multipliers.
The selected plant's panel adds its mean leaf light (and how many leaves are
shaded), its leaves' mean and largest shade points from other plants, and its
water-upkeep multiplier from open sides.

#### Visual with auto-spawn

```bash
python -m plantbraingrid --auto-spawn --seed 42
```

### Command-line options

| Flag | Default | Description |
|------|---------|-------------|
| `--width N` | 256 | World width in cells |
| `--height N` | 256 | World height in cells |
| `--seed N` | random | RNG seed (same seed = identical simulation) |
| `--headless` | off | Run without visualization |
| `--ticks N` | 1000 | Ticks to run in headless mode |
| `--threads N` | 0 (all cores) | Simulation threads; results are identical for any count |
| `--auto-spawn` | off | Spawn random-brain plants when population < 10 |

## Running Tests

### C++ unit tests (Catch2)

```bash
cd build
ctest --output-on-failure -j$(nproc)  # Run all tests
./plantbraingrid_tests "[brain]"  # Brain VM tests only
./plantbraingrid_tests "[world]"  # World grid tests only
./plantbraingrid_tests "[plant]"  # Plant tests only
./plantbraingrid_tests "[reproduction]"
./plantbraingrid_tests "[simulation]"
./plantbraingrid_tests "[serialization]"
```

### Python tests (pytest)

Requires Python bindings to be built and copied into the package directory.

```bash
pytest tests/python/ -v
pytest tests/python/test_determinism.py -v   # Determinism tests only
pytest tests/python/test_integration.py -v   # Integration tests only
```

## Tools

### Brain Probe

Characterizes what a plant's brain actually executes and changes, by running it
in the C++ VM with full tracing: a species census of a save, then per-tick
execution, the live code with execution counts, branch outcomes and the values
each instruction read and wrote, memory touched (including self-modifying code
and state carried between ticks), and every queued action with its outcome.

```bash
python tools/brain_probe.py species runs/<run>                   # what lives there
python tools/brain_probe.py probe runs/<run> --species 1 --ticks 50
python tools/brain_probe.py probe runs/<run> --plant 123456 --until-cycle --ticks 2000 --isolate 30
python tools/brain_probe.py probe --genome examples/reproducer.asm --json
python tools/brain_probe.py disasm runs/<run> --plant 123456
```

Use `venv/bin/python tools/run_analysis_skill.py brains` for the matching overview and
a newborn brain review, or add `--resident-impact` for a one-year comparison of
the opening checkpoint population. Start with the returned `impact_index`.
It follows observed register and memory writes into later data reads, opcode and
operand fetches, control flow and settled effects, including across ticks. Its
byte profiles count overwritten and same-value writes separately. Actual
launches and placements are distinct from paid rejects, renewals and unresolved
requests. Potential inheritance is reported separately because the trace does
not record each recombined byte's source. The full ordered trace streams are
compressed on disk and the previous written reviews are preserved.

The helper validates a run-specific VM trace observer against its frozen runtime,
source archive, patch and parity evidence before loading it. Older native
traces without the observer retain resolved reads and writes, and label their
missing event order, address-mode and outcome evidence. The slice follows the
observed execution path and does not predict what deleting a byte would do.

An unchanged invocation reuses the finished review. A causal revision can rebuild its slice
from matching raw traces without executing the VM. On a resident review, a comparison or
renderer change with an unchanged slice reuses the profiles already on disk.

Species are the same as in `generate_overview.py` (both use
`plantbraingrid/species.py`): rank 1 is S1, and so on. Above 6,000 plants a
seeded sample is clustered and the rest join the species they are closest to.

It also renders bodies to PNG (needs matplotlib): `body` draws one plant's
layout, cell counts and this tick's income and upkeep (root draw from the
current soil under each root, with the tiles' stock and supply listed;
shaded leaves dimmed and labelled with their light efficiency, and their
shade points printed; water upkeep by
exposed sides), plus its growth with `--ticks N`;
`species --render` draws each species' representative; `probe --render`
draws how the body changed while it was traced.

```bash
python tools/brain_probe.py body runs/<run> --species 1 --ticks 300 --isolate 30 -o sp1.png
python tools/brain_probe.py body --genome examples/root_farmer.asm -o root_farmer.png
python tools/brain_probe.py species runs/<run> --top 10 --render species.png
```

### Brain Assembler

Converts human-readable assembly into 1024-byte brain bytecodes. Supports labels, `.define`, `.org`, `.db`, and `.fill` directives.

```bash
python tools/brain_assembler.py examples/simple_leaf_grower.asm -o my_genome.bin
python tools/brain_assembler.py examples/fire_starter.asm --hex   # Print hex dump
python tools/brain_probe.py probe --genome examples/fire_starter.asm --ticks 50   # Watch it run
```

Assembly syntax:

```asm
.define ENERGY 0x00F0
.define THRESH 0x00F1

.org 8                    ; execution starts after the 8 registers
main:
    SENSE_SELF_ENERGY [ENERGY]
    LOAD_IMM [THRESH], 128
    JUMP_LT [ENERGY], [THRESH], done   ; energy byte < 128 (~50 energy): wait
    SENSE_OWNED [THRESH], +0, -1
    JUMP_IF_NEQ [THRESH], 0, done      ; already have that cell
    PLACE_CELL SmallLeaf, +0, -1
done:
    HALT                      ; end this tick; the next one resumes below
    JUMP main
```

Labels go on their own line. A brain that never HALTs runs to the
instruction limit every tick and pays a penalty for it, and placing a cell on
a tile the plant already owns costs 30% of its build cost
(`own_cell_replace_cost`) and renews that cell: its age restarts at 0. A
rejected placement (not adjacent, next to an enemy thorn, or off the map)
changes nothing and also costs 30%.

See `examples/` for complete working examples:

| File | Strategy |
|------|----------|
| `simple_leaf_grower.asm` | Grow three leaves and a root, one per tick, when energy allows |
| `root_farmer.asm` | Grow an 11-cell root-heavy body outward from the primary |
| `reproducer.asm` | The default founder, with no decision logic: root first, then two SmallLeaves and an Anther, one every 25 ticks, all in one vertical line (a deliberately poor layout); wait 100 ticks, launch a seed, wait 50, repeat (a 250-tick cycle). Needs no nutrients. Its six commands are spread evenly through the whole brain with NOP padding and the HALTs between them, so every byte is executed and every mutation is live. Generated by `make_reproducers.py` |
| `bigleaf_reproducer.asm` | `reproducer.asm` with one byte changed: its first leaf is a BigLeaf. Lives only where the soil has nutrients |
| `fire_starter.asm` | Shield one side with Bark, burn plants that come close, seed westward |
| `single_reproducer.py` | Python script — auto-spawn random plants and watch them evolve |

### Logged Simulation Runner

Runs a simulation and writes per-tick and per-plant data to Parquet files for analysis. Requires `pyarrow`.

```bash
python tools/run_logged.py --ticks 5000
python tools/run_logged.py --ticks 2000 --genome examples/reproducer.bin --output runs/exp1
python tools/run_logged.py --ticks 1000 --trace --log-every 10 --width 128 --height 128
```

Produces:
- `tick_stats.parquet` — one row per tick (population, wall time)
- `plant_ticks.parquet` — per-plant snapshots every `--log-every` ticks
- `plant_events.parquet` — birth and death records
- `reproduction_events.parquet` — every seed launch (parents, genome hash)
- `genomes.parquet` — full genome bytes captured at birth

### Simulation Overview Report

Generates a Markdown report with charts from logged simulation data. Requires `pyarrow`, `numpy`, `matplotlib`, `scipy`.

```bash
# Standard update for a big_sim.sh run: replays the newest checkpoint for 1000
# ticks with logging (cached) and writes runs/<run>/analysis/<tick>/report/overview.md
python tools/generate_overview.py --run runs/<run>
python tools/generate_overview.py logs/
python tools/generate_overview.py logs/ --snapshot save.bin --sim-log sim.log --output report/
```

A `big_sim.sh` run saves a checkpoint to `sim_backup/` every 250,000 ticks and keeps them all. Every save falls on year tick 0, the last tick of winter, so all of a run's checkpoints, and the overview plots built from them, show the same point of the year. A resumed run restarts from the newest checkpoint, so it can lose up to 250k ticks.

To watch a run from the sim box on another machine, `tools/fetch_sim.sh [run]` pulls the code, copies the newest checkpoint of that run (default: the run whose `sim.log` was written last) from `will@willm-legion` (`PBG_HOST` / `PBG_SRC` to change), and resumes it locally with the viewer (`--no-run` to copy only; `big_sim.sh` flags after `--`). The remote run is only read.

Replays run with the bindings' default config (saves hold none), so use the bindings of the run's commit: the tools import `_plantbraingrid` from `PYTHONPATH` before the repo root, so from a worktree or another commit run them with `PYTHONPATH=<checkout>/build-sim` (`big_sim.sh`'s build for that run).

Includes a summary table (population, species count and diversity, birth/death/seed rates, lifespans, cell mix), whole-run and replay population graphs, whole-run plots of cells by type and of biomass (build cost of all living cells) and a tree of life joining each checkpoint's species to their closest species in the checkpoint before (all three from the run's checkpoints, cached under `analysis/` so they outlive thinned checkpoints), bar charts of the plants holding each cell type and of the causes of death in the replay, a relatedness heatmap, a species-at-a-glance figure (left to right: a tree joining every species by when its lineage split from the others, traced back through the tree of life's checkpoints, with the ancestor's body plan at each join; each species' size, body plan families and map of where its plants are; and the relatedness heatmap on a linear scale with its species blocks in the tree's order, each species joined to its block by a line in its colour), a species map, a gallery of each species' commonest bodies (families drawn only if they hold at least 2% of the species' tracked plants and a plant 100+ ticks old was seen holding the body), a resources section (water and nutrient supply and current soil stock maps with stock histograms, totals of supply, inflow and a rough root draw, and the light section: maps of shade points and of what a new SmallLeaf and BigLeaf would get, and histograms of the real leaves' efficiency and shade per leaf type), and per-species spatial heatmaps, lifespan histograms, body plans and opcode usage. Species are average-linkage clusters on genome byte differences, defined once in `plantbraingrid/species.py` so the overview and `brain_probe species` agree (rank N there is SN here). The cut is chosen per snapshot (`choose_species_cut`): of the cuts just below the dendrogram's top splits that give at most 10 species holding 80%+ of plants (a species being at least 1% of them), it takes the best-separated one, scored by mean silhouette on log shared bytes less a small penalty per species, and calls the population one species if no split separates it. Log shared bytes keep the score meaningful as genomes drift apart over a run, and the penalty stops sub-families that barely improve it from being split off. `--species-threshold` sets a fixed cut in bytes instead. The relatedness heatmap shows every plant, coloured by bytes shared on a log scale from the chance level. With a snapshot, the analysed plants are those alive in it, with their real bodies. Body plans come from the replay: the sim's cell action log (`Simulation.enable_cell_action_log`) records every cell a brain places, removes or toggles, and the outcome, so a plant's plan is every cell it held or attempted at a valid adjacent spot. Plans are grouped into families by Jaccard distance (`--plan-threshold`), which folds plants that are regrowing lost cells, or still extending open-ended spines, into the plan they are building; each family is shown as a consensus body plus a growth timeline of a typical member. Brain usage comes from the replay too: `Brain.enable_coverage` counts which addresses each brain fetches as code, the report plots the share of plants executing each address, and it repeats the relatedness comparison over only the bytes most plants execute (`--exec-threshold`, `--exec-species-cut`), since the unexecuted rest of the genome drifts freely. A cell actions table shows, for placing, removing and toggling cells, how many plants do it and how often it actually changes anything.

## Loading Plants into the Simulation

Plants can be loaded from hand-written assembly, saved genomes, or generated randomly. All three approaches use the same `Simulation.add_plant` entry point.

### From an assembled brain

Assemble a `.asm` file to a binary genome, then load it:

```python
from _plantbraingrid import Simulation, GridCoord
import sys
sys.path.insert(0, 'tools')
from brain_assembler import BrainAssembler

genome = list(BrainAssembler().assemble(open('examples/reproducer.asm').read()))

sim = Simulation(256, 256, 42)
plant = sim.add_plant(GridCoord(128, 128), genome)
plant.resources().energy = 200.0
plant.resources().water = 100.0
plant.resources().nutrients = 50.0
```

Or load a pre-assembled `.bin` file:

```python
genome = list(open('my_genome.bin', 'rb').read())
plant = sim.add_plant(GridCoord(64, 64), genome)
```

### Placing multiple plants at once

```python
import random

rng = random.Random(42)
positions = [(rng.randint(10, 246), rng.randint(10, 246)) for _ in range(20)]

for x, y in positions:
    plant = sim.add_plant(GridCoord(x, y), genome)
    if plant:  # None if position was occupied or out of bounds
        plant.resources().energy = 150.0
        plant.resources().water = 75.0
        plant.resources().nutrients = 40.0
```

### Competing species

Load different genomes to pit strategies against each other:

```python
assembler = BrainAssembler()
genome_a = list(assembler.assemble(open('examples/reproducer.asm').read()))
genome_b = list(assembler.assemble(open('examples/fire_starter.asm').read()))

sim = Simulation(512, 512, 1337)

for i in range(10):
    p = sim.add_plant(GridCoord(50 + i * 5, 256), genome_a)
    if p:
        p.resources().energy = 150.0; p.resources().water = 75.0

for i in range(10):
    p = sim.add_plant(GridCoord(400 + i * 5, 256), genome_b)
    if p:
        p.resources().energy = 150.0; p.resources().water = 75.0
```

### From a saved simulation

Plants are serialised as part of the simulation state and restore automatically:

```python
sim = Simulation(1, 1, 0)       # size and seed come from the file
sim.load_state('checkpoint.bin')
# The full state is restored; the run continues exactly as the original would
sim.run(1000)
```

### Auto-spawn (no manual placement needed)

Enable auto-spawn to let the simulation seed itself with random-brain plants whenever the population falls below a threshold. Plants die when energy or water reaches 0, so auto-spawn ensures the world never stays empty:

```python
sim = Simulation(256, 256, 42)
sim.enable_auto_spawn(True, min_population=10, energy=100.0, water=50.0, nutrients=30.0)
sim.run(5000)
```

### Plant death

Plants die when:
- Their **primary cell** is destroyed (by fire, thorns, or another plant placing over it)
- Their **energy** or **water** reaches 0 after a resource tick
- They reach `max_plant_age` (default 5000 ticks)

A dead plant's remaining water and nutrients go back into the soil of the
tiles it occupied (see "Resources").

Cells die of old age after `max_cell_age` (default 1000) ticks, and any cells cut off from the primary cell die with whatever cut them off. Placing a cell again on a tile where the plant still has one renews it (age back to 0) for 30% of its build cost.

A plant dies when upkeep takes its energy, water or nutrients below 0; exactly 0 is survived, so a plant whose cells have no nutrient upkeep lives without nutrients. Make sure newly placed plants have enough energy and water to survive their first few ticks before their leaves and roots begin producing.

## Simulation Loop

Each tick runs these phases in order; every phase is parallel and results are identical for any thread count (details in `ARCHITECTURE.md`, "Tick pipeline and threading"):

1. World update — season and light, fire spread; every `soil_update_interval` ticks the soil refill and blur
2. Fire damage — cells whose fire burned out are destroyed (Bark is immune)
3. Upkeep — primary check, exposure refresh when due (all plants in the same tick), leaf income from the shade map, root draw from the soil, maintenance, starvation
4. Brains — every brain runs and queues actions
5. Mate selection — for plants that queued a seed launch
6. Seed creation — toggles, seeds, ageing
7. Old age — old cells and plants die
8. Apply actions — placements and removals; conflicting placements on one tile cancel out, and every placement is judged against the state at the start of this phase
9. Thorns — damage adjacent enemy cells
10. Haustoria — steal resources from adjacent enemy plants
11. Seeds — flight, then germination
12. Bookkeeping — remove dead plants (returning their water and nutrients to the soil), auto-spawn, callbacks

## Architecture

```
src/core/           C++17 simulation core
  brain.hpp/.cpp    Bytecode VM (54 instructions, 1024-byte memory)
  world.hpp/.cpp    2D grid, terrain, seasons, fire
  plant.hpp/.cpp    Multicellular plant entity
  plant_cell.hpp    Cell types and costs
  resources.hpp/.cpp  Income, maintenance and storage caps
  reproduction.hpp/.cpp  Seeds, mate search, recombination, mutation
  simulation.hpp/.cpp   Tick pipeline, actions, save/load
  sim_runner.hpp/.cpp   Runs a simulation on its own thread for the viewer
  thread_pool, rng      Parallel loops; keyed random streams

src/bindings/
  module.cpp        pybind11 Python bindings

src/python/plantbraingrid/
  main.py           CLI entry point
  visualization.py  raylib renderer
  brain_viewer.py   Hex dump and disassembler (pure Python)
  brain_probe.py    Traced brain execution reports (tools/brain_probe.py)
  body_render.py    Plant body cards, galleries and growth timelines (PNG)

tools/
  brain_assembler.py      .asm → bytecode
  brain_probe.py          What a plant's brain executes and changes
  tree_of_life.py         Species across snapshots (tree of life); logged replays
  headless_display.sh     Run a command on a virtual X display (viewer tests)
  run_logged.py           Logged simulation runner (→ Parquet)
  generate_overview.py    Markdown report from logs

tests/cpp/          Catch2 unit tests
tests/python/       pytest tests
examples/           Example .asm brain programs and scripts
```

## Configuration

Global simulation parameters can be modified via the `Config` struct before the simulation starts. From Python:

```python
from _plantbraingrid import get_config
cfg = get_config()
cfg.mutation_rate = 0.02          # 2% per-byte mutation chance on reproduction
cfg.fire_destroy_ticks = 5        # Ticks before fire destroys a cell
cfg.season_cycle_length = 1600    # Ticks per year (four seasons)
cfg.max_instructions_per_tick = 500
```

Fields of the soil, shading and exposure rules:

| Field | Default | Meaning |
|---|---|---|
| `water_supply_scale` | 0.028 | Water supply per tick = Perlin water terrain × this |
| `nutrient_supply_scale` | 0.0065625 | Nutrient supply per tick = Perlin nutrient terrain × this |
| `soil_capacity` | 100 | The refill alone never takes a tile above this; it stops there |
| `soil_initial_level` | 100 | Starting stock of the tile with the highest supply; every other tile starts at this × its supply ÷ that highest supply (also used for loaded v1/v2 saves) |
| `soil_refill_falloff_level` | 75 | Refill is at full speed up to this stock, then slows linearly to 0 at `soil_capacity` |
| `soil_update_interval` | 8 | Ticks between soil steps (refill × interval, then one blur); 0 = off |
| `soil_blur_radius` | 5 | Blur window: the (2r+1) × (2r+1) square around a tile; 0 = no blur |
| `soil_blur_strength` | 0.25 | Fraction of the way a tile moves to its window's mean each soil step (0..1) |
| `soil_draw_falloff_level` | 50 | A root draws its full rate from a tile with at least this stock, proportionally less below |
| `leaf_shade_radius` | 10 | A leaf casts shade points on every tile at Manhattan distance `d <= radius` (its own tile included); 0 = no shading; at most 40 |
| `leaf_shade_near_radius` | 5 | Within this distance a leaf casts its `_near` points, beyond it its `_far` points |
| `small_leaf_shade_near` / `_far` | 2 / 1 | Points a SmallLeaf casts near / far |
| `big_leaf_shade_near` / `_far` | 4 / 2 | Points a BigLeaf casts near / far |
| `small_leaf_shade_full` | 0 | A SmallLeaf has full output up to this many shade points (from other plants)... |
| `small_leaf_shade_zero` | 50 | ...falling linearly to nothing at this many |
| `big_leaf_shade_full` | 0 | The same for a BigLeaf |
| `big_leaf_shade_zero` | 50 | |
| `leaf_min_efficiency` | 0.3 | A leaf never drops below this efficiency, however shaded |
| `water_exposure_base` | 0.75 | Water upkeep multiplier of a cell with no open side |
| `water_exposure_step` | 0.25 | Added to the multiplier per open side |
| `env_refresh_interval` | 16 | Ticks between exposure recomputations (every plant in the tick whose world tick is a multiple of this; keep it a multiple of `soil_update_interval`) |

The root and primary rates (`fiber_root_water_rate`, `tap_root_water_rate`,
`primary_water_rate`, `fiber_root_nutrient_rate`, `tap_root_nutrient_rate`)
are now the most a cell draws per tick from a tile at 50 or more.

From C++:

```cpp
auto& cfg = pbg::get_config();
cfg.mutation_rate = 0.02f;
cfg.brain_size = 512;
```

## Brain VM Instructions

The brain is a 1024-byte memory that doubles as code and data; `src/core/brain.cpp` is the reference. Bytes 0-7 are registers and a new plant starts executing at address 8. Each tick the VM runs from where the last tick stopped until `HALT` or `max_instructions_per_tick` (default 3000) instructions. The opcode is `memory[ip] % 160`; undefined opcodes are no-ops. Operands follow the opcode. When the instruction pointer runs off the end of memory (or a relative jump goes past it) it continues at address 8, never in the registers; only an explicit jump or call to 0-7 executes register bytes.

- **Addresses** (`a16`, little-endian): below 0x8000 a memory address, taken modulo the brain's size (1024), so every address reaches a real byte; with bit 15 set and bit 14 clear, register `a % 8`; with bits 15 and 14 set, the last register used.
- **Offsets** (`dx8, dy8`, a 2-byte pair), relative to the primary cell: if the second byte, signed, is within -64..63, the two bytes are the offsets; otherwise (half of all byte values) dx and dy are read from two bytes the pair points to: second byte 0x40-0x7F, memory at the first byte plus the second's two low bits (0..1023) and the next address (wrapping); 0x80-0x9F, register `first % 8` and the next register; 0xA0-0xBF, the last register used and the next register. The first location resolves like any data address, so a register read becomes the last register used. Offsets are clamped to -31..+31 either way. Every dx, dy pair is read this way: SENSE_WATER/NUTRIENTS/CELL/FIRE/OWNED, PLACE_CELL, ROTATE_CELL, TOGGLE_CELL, REMOVE_CELL and LAUNCH_SEED (whose dx, dy only give the direction).
- **Resource values** read and written by the brain are bytes: 100 units = 255 (`resource_sense_scale`), capped at 255.
- Running to the instruction limit costs `instruction_limit_penalty` energy. Brain errors never kill a plant.
- Actions (`PLACE_CELL`, `TOGGLE_CELL`, `REMOVE_CELL`, `LAUNCH_SEED`) are queued and applied after every brain has run.

### Control Flow (0x00-0x0A)

| Opcode | Mnemonic | Args | Description |
|--------|----------|------|-------------|
| 0x00 | NOP | — | No operation |
| 0x01 | HALT | — | End this tick; the next tick continues after it |
| 0x02 | JUMP | dest16 | Jump to dest (mod memory size) |
| 0x03 | JUMP_REL | off8 | Jump by a signed offset from the next instruction |
| 0x04 | JUMP_IF_ZERO | a16, dest16 | Jump if [a] == 0 |
| 0x05 | JUMP_IF_NEQ | a16, value8, dest16 | Jump if [a] != value |
| 0x06 | CALL | dest16 | Push the return address, jump (the stack is cleared each tick) |
| 0x07 | RET | — | Pop and jump; an empty stack returns to 8, the start of the code |
| 0x08 | JUMP_GT | a16, b16, dest16 | Jump if [a] > [b] |
| 0x09 | JUMP_EQ | a16, b16, dest16 | Jump if [a] == [b] |
| 0x0A | JUMP_LT | a16, b16, dest16 | Jump if [a] < [b] |

### Memory Operations (0x20-0x31)

| Opcode | Mnemonic | Args | Description |
|--------|----------|------|-------------|
| 0x20 | LOAD_IMM | dst16, value8 | [dst] = value |
| 0x21 | COPY | dst16, src16 | [dst] = [src] |
| 0x22-0x29 | ADD, SUB, MUL, DIV, MOD, AND, OR, XOR | dst16, a16, b16 | [dst] = [a] op [b], wrapping at 256; DIV and MOD by 0 give 0 |
| 0x2A | NOT | dst16, src16 | [dst] = ~[src] |
| 0x2B | SHL | dst16, src16, n8 | [dst] = [src] << (n & 7) |
| 0x2C | SHR | dst16, src16, n8 | [dst] = [src] >> (n & 7) |
| 0x2D | CMP_LT | dst16, a16, b16 | [dst] = [a] < [b] ? 1 : 0 |
| 0x2E | CMP_EQ | dst16, a16, b16 | [dst] = [a] == [b] ? 1 : 0 |
| 0x2F | LOAD_IND | dst16, ptr16 | [dst] = [p], where p is the 16-bit address at [ptr], [ptr+1] |
| 0x30 | STORE_IND | ptr16, src16 | [p] = [src], p as for LOAD_IND |
| 0x31 | RANDOMIZE | start16, len8 | Fill len bytes from start with random values (start resolves like any address; wraps at the end of memory) |

### World Sensing (0x40-0x4B)

Each writes one byte to `dst16`.

| Opcode | Mnemonic | Args | Value |
|--------|----------|------|-------|
| 0x40 | SENSE_WATER | dst16, dx8, dy8 | Soil water stock at the offset (0 off the map) |
| 0x41 | SENSE_NUTRIENTS | dst16, dx8, dy8 | Soil nutrient stock at the offset |
| 0x42 | SENSE_LIGHT | dst16 | Current light multiplier × 255 |
| 0x43 | SENSE_CELL | dst16, dx8, dy8 | Cell type at the offset (any plant's; 0 = empty) |
| 0x44 | SENSE_FIRE | dst16, dx8, dy8 | 255 if the tile is burning, else 0 |
| 0x45 | SENSE_OWNED | dst16, dx8, dy8 | 1 if this plant has a cell there, else 0 |
| 0x46-0x48 | SENSE_SELF_ENERGY, _WATER, _NUTRIENTS | dst16 | The plant's own stores |
| 0x49 | SENSE_CELL_COUNT | dst16 | Number of cells (max 255) |
| 0x4A | SENSE_AGE | dst16 | Age in ticks / 100 (max 255) |
| 0x4B | SENSE_SEASON | dst16 | Season index (0 Spring .. 3 Winter) |

### Plant Actions (0x60-0x63)

| Opcode | Mnemonic | Args | Description |
|--------|----------|------|-------------|
| 0x60 | PLACE_CELL | type8, dx8, dy8 | Place a cell (type % 14) on a tile adjacent to the plant. Charged in full when placed; 30% if rejected (not adjacent, next to an enemy thorn, off the map) or if the tile is already the plant's, which renews that cell (age back to 0). Another plant's cell on the tile is displaced (its primary: the plant dies) only if the placement is valid |
| 0x61 | ROTATE_CELL | 3 bytes | No-op (cell orientation was removed) |
| 0x62 | TOGGLE_CELL | dx8, dy8, on8 | Enable (on != 0) or disable an own cell |
| 0x63 | REMOVE_CELL | dx8, dy8 | Remove an own cell; cells cut off from the primary go with it |

### Reproduction (0x80-0x89)

Each `MATE_BY_*` adds a weighted criterion to this tick's mate search (cleared every tick) and raises the search radius to its `max_dist`. Candidates are plants with an Anther within the radius (at least `max_mate_distance`, at most `max_mate_search_radius`); each scores the sum of criterion value × magnitude, minus distance, plus a little noise, and the best one fathers the seed. With no candidate the seed is asexual.

| Opcode | Mnemonic | Args | Criterion value |
|--------|----------|------|-----------------|
| 0x80 | MATE_BY_SIZE | max_dist8, magnitude8 | Cell count |
| 0x81 | MATE_BY_AGE | max_dist8, magnitude8 | Age / 100 |
| 0x82-0x84 | MATE_BY_ENERGY, _WATER, _NUTRIENTS | max_dist8, magnitude8 | The candidate's stores (byte scale) |
| 0x85 | MATE_BY_DISTANCE | max_dist8, magnitude8 | Search radius − distance (closer is better) |
| 0x88 | MATE_BY_CELL_COUNT | max_dist8, type8, target8, magnitude8 | Peaks when the candidate has `target` cells of that type |
| 0x89 | LAUNCH_SEED | recomb8, energy8, water8, nutrients8, power8, dx8, dy8, mode8 | Launch a seed (below) |

`LAUNCH_SEED` needs no Anther on the mother (only candidate fathers need an enabled one). The mother pays `power` energy, then gives the seed energy, water and nutrients (byte scale: 255 = 100 units, reduced to what she has). The seed flies up to `power × seed_launch_distance_per_energy` tiles: along the direction (dx, dy) (an offset pair, so it can come from memory or a register) when `mode & 1` is 0, or to a random spot in that radius when it is 1. Seeds too poor to survive their first tick are not made. Recombination is `recomb % 4`: RandomMix (0), Alternating (1), Mother75 (2), Father75 (3).

## Genetics

Each plant carries an active genome (its brain, which it may rewrite while alive) and an inactive copy that is never executed. For each byte, each parent contributes either its active or its inactive copy at random; the recombination method decides which parent's byte becomes the child's active byte and the other's its inactive byte. Mutation then replaces each byte with probability `mutation_rate` (default 0.001), and every seed also gets one block of 1-8 bytes either randomized or copied from elsewhere in the genome.

## Saving and Loading

```python
sim.save_state("checkpoint.bin")
sim.load_state("checkpoint.bin")
```

Save files are binary (magic `PBGS`, version 4) and hold the complete state: tick, world size and seed, burning tiles, every plant (cells with their cached shade points and exposed sides, resources, age, both genomes, brain IP and last register, and whether its exposure and own-shade share need recomputing), every seed, and the water and nutrient stock of every tile. A loaded simulation continues exactly as the original would have. Config is not saved; the supply maps are regenerated from the seed and the shade map from the plants' cells.

Version 3 files (written under the earlier nearest-leaf shading rule) load with their soil and exposure; the old shade distance is ignored and every plant recomputes its caches in the first upkeep. Version 1 and 2 files still load, with the soil at a new world's starting stock and every plant's caches recomputed in the first upkeep, so an old run continues under the new rules from fresh soil, not from where it was.

## Python API for soil and light

```python
world = sim.world()
v = world.view(x, y, w, h)         # dict of NumPy arrays for a rectangle:
v["water"], v["nutrients"]          #   current stock
v["water_supply"], v["nutrient_supply"]  # fixed supply per tick, before the season multiplier
v["shade"]                          #   uint16 shade points (every leaf's, any plant)
v["light"]                          #   0..1: a new plant's SmallLeaf there (multiply by world.current_light_multiplier())
world.water_supply_at(x, y), world.nutrient_supply_at(x, y), world.shade_at(x, y)
world.cell_at(x, y).water_level     # current stock of one tile
cell.shade                          # PlantCell: shade points from other plants' leaves (as of the last upkeep)
cell.light_efficiency, cell.exposed_sides
leaf_shade_efficiency(CellType.BigLeaf, 12)   # efficiency at 12 points with the configured thresholds
ResourceSystem.current_leaf_shade(plant, world)  # per cell, the shade the next upkeep will charge (-1: not a leaf)
sim.leaf_table()                    # every living leaf: plant_id, x, y, cell_type, enabled, shade, efficiency
plant.env_dirty()                   # True if exposure / own shade share will be recomputed before the next upkeep
world.shade_mismatches()            # 0 when the shade map equals a from-scratch rebuild (debugging)
ResourceSystem.soil_draw(level, max_rate)   # what one root draws from a tile holding `level`
```

`shade` and `light` are plain copies of the always-current shade map. On a
leaf tile the points include that leaf's own 10 (a leaf's own shade, from
other plants only, is `cell.shade`). The stock and shade change every tick: while a
`SimRunner` is ticking, read them from its published frames, not
`world.view()`; only the supply arrays are safe to read then.
