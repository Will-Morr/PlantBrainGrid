# PlantBrainGrid

A plant evolution simulation where plants grow on a 2D grid, compete for resources, and evolve through reproduction. Each plant is controlled by a bytecode VM "brain" that encodes its behavior as a genome subject to mutation and recombination.

Fair warning, this is my first real vibe code project (if that isn't obvious from looking at it)

## Overview

- **World**: 2D grid with water/nutrients (Perlin noise), light levels varying by season, and fire propagation
- **Plants**: Multicellular organisms that place cells (leaves, roots, bark, thorns, fire starters, storage organs, haustoria)
- **Brain VM**: bytecode interpreter (54 instructions, opcode = byte % 160) — senses the world, queues cell placement/removal, launches seeds
- **Evolution**: Sexual reproduction with configurable recombination and per-byte random mutation

## Cell Types

Each plant is made of cells placed on adjacent grid tiles. The primary cell is created at birth; all others are placed by the brain VM.

| Cell | Description | Key stats |
|------|-------------|-----------|
| **Primary** | The plant's origin cell. Destroying it kills the plant. Draws a small amount of water passively. | water +0.2/tick |
| **SmallLeaf** | Generates energy from light. Cheap to build and maintain. | energy +0.75/tick, costs 10E to build, 0.2W/tick upkeep |
| **BigLeaf** | High energy output but consumes water and nutrients. | energy +5.0/tick, costs 25E+10N to build, 0.2W+0.3N/tick upkeep |
| **FiberRoot** | Extracts water and nutrients from the soil. | water +1.2/tick, nutrients +1.0/tick |
| **TapRoot** | Deep root that draws more water than FiberRoot but only a trickle of nutrients (enough for about one Thorn on richer soil). | water +3.5/tick, nutrients +0.12/tick |
| **Anther** | Required for reproduction. Must be present to launch seeds. | costs 10E to build |
| **Bark** | Fireproof armor. Protects the tile from fire damage. | costs 1W+1N to build |
| **Thorn** | Destroys enemy cells next to it every tick (an enemy primary kills the plant), and other plants can't place cells next to it. | costs 5E to build, 0.05N/tick upkeep |
| **FireStarter** | Sets its four neighbouring tiles alight when placed (Bark excepted). Fire spreads through occupied tiles and destroys what it burns. | costs 30E to build |
| **StoreEnergy** | Increases the plant's energy storage cap by 300. | costs 10E to build |
| **StoreWater** | Increases the plant's water storage cap by 300. | costs 10E to build |
| **StoreNutrients** | Increases the plant's nutrients storage cap by 300. | costs 10E to build |
| **Haustorium** | Parasitic cell that steals resources from adjacent enemy plants. | steals 0.5/tick per neighbor |

Base resource cap is 300 for each resource. Store cells stack additively.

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
- **1** — toggle water overlay
- **2** — toggle nutrient overlay
- **M** — toggle brain memory hex dump (selected plant)
- **F** — toggle fullscreen
- **Escape** — deselect plant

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

Species are the same as in `generate_overview.py` (both use
`plantbraingrid/species.py`): rank 1 is S1, and so on. Above 6,000 plants a
seeded sample is clustered and the rest join the species they are closest to.

It also renders bodies to PNG (needs matplotlib): `body` draws one plant's
layout, cell counts and income and upkeep, plus its growth with `--ticks N`;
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
a tile the plant already owns costs 10% of its build cost.

See `examples/` for complete working examples:

| File | Strategy |
|------|----------|
| `simple_leaf_grower.asm` | Grow three leaves and a root, one per tick, when energy allows |
| `root_farmer.asm` | Grow an 11-cell root-heavy body outward from the primary |
| `reproducer.asm` | Build a small body, then launch a seed once per ~1000-tick pass through memory |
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

Includes a summary table (population, species count and diversity, birth/death/seed rates, lifespans, cell mix), whole-run and replay population graphs, a relatedness heatmap, a species map, a gallery of each species' commonest bodies, water/nutrient maps, and per-species spatial heatmaps, lifespan histograms, body plans and opcode usage. Species are average-linkage clusters on genome byte differences, defined once in `plantbraingrid/species.py` so the overview and `brain_probe species` agree (rank N there is SN here). The cut is chosen per snapshot (`choose_species_cut`): of the cuts just below the dendrogram's top splits that give at most 10 species holding 80%+ of plants (a species being at least 1% of them), it takes the best-separated one, scored by mean silhouette on log shared bytes less a small penalty per species, and calls the population one species if no split separates it. Log shared bytes keep the score meaningful as genomes drift apart over a run, and the penalty stops sub-families that barely improve it from being split off. `--species-threshold` sets a fixed cut in bytes instead. The relatedness heatmap shows every plant, coloured by bytes shared on a log scale from the chance level. With a snapshot, the analysed plants are those alive in it, with their real bodies. Body plans come from the replay: the sim's cell action log (`Simulation.enable_cell_action_log`) records every cell a brain places, removes or toggles, and the outcome, so a plant's plan is every cell it held or attempted at a valid adjacent spot. Plans are grouped into families by Jaccard distance (`--plan-threshold`), which folds plants that are regrowing lost cells, or still extending open-ended spines, into the plan they are building; each family is shown as a consensus body plus a growth timeline of a typical member. Brain usage comes from the replay too: `Brain.enable_coverage` counts which addresses each brain fetches as code, the report plots the share of plants executing each address, and it repeats the relatedness comparison over only the bytes most plants execute (`--exec-threshold`, `--exec-species-cut`), since the unexecuted rest of the genome drifts freely. A cell actions table shows, for placing, removing and toggling cells, how many plants do it and how often it actually changes anything.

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
- They reach `max_plant_age` (default 2500 ticks)

Cells die of old age after `max_cell_age` (default 1000) ticks, and any cells cut off from the primary cell die with whatever cut them off.

Nutrients reaching 0 does not cause death. Make sure newly placed plants have enough energy and water to survive their first few ticks before their leaves and roots begin producing.

## Simulation Loop

Each tick runs these phases in order; every phase is parallel and results are identical for any thread count (details in `ARCHITECTURE.md`, "Tick pipeline and threading"):

1. World update — season and light, fire spread
2. Fire damage — cells whose fire burned out are destroyed (Bark is immune)
3. Upkeep — primary check, resource income and maintenance, starvation
4. Brains — every brain runs and queues actions
5. Mate selection — for plants that queued a seed launch
6. Seed creation — toggles, seeds, ageing
7. Old age — old cells and plants die
8. Apply actions — placements and removals; conflicting placements on one tile cancel out, and every placement is judged against the state at the start of this phase
9. Thorns — damage adjacent enemy cells
10. Haustoria — steal resources from adjacent enemy plants
11. Seeds — flight, then germination
12. Bookkeeping — remove dead plants, auto-spawn, callbacks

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

From C++:

```cpp
auto& cfg = pbg::get_config();
cfg.mutation_rate = 0.02f;
cfg.brain_size = 512;
```

## Brain VM Instructions

The brain is a 1024-byte memory that doubles as code and data; `src/core/brain.cpp` is the reference. Bytes 0-7 are registers and a new plant starts executing at address 8. Each tick the VM runs from where the last tick stopped until `HALT` or `max_instructions_per_tick` (default 1000) instructions. The opcode is `memory[ip] % 160`; undefined opcodes are no-ops. Operands follow the opcode. When the instruction pointer runs off the end of memory (or a relative jump goes past it) it continues at address 8, never in the registers; only an explicit jump or call to 0-7 executes register bytes.

- **Addresses** (`a16`, little-endian): below 0x8000 a memory address; with bit 15 set and bit 14 clear, register `a % 8`; with bits 15 and 14 set, the last register used. Reads beyond memory return 0 and writes are dropped, each costing `oob_memory_penalty` energy.
- **Offsets** (`dx8`, `dy8`): signed bytes clamped to -31..+31, relative to the primary cell.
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
| 0x31 | RANDOMIZE | start16, len8 | Fill len bytes from start with random values |

### World Sensing (0x40-0x4B)

Each writes one byte to `dst16`.

| Opcode | Mnemonic | Args | Value |
|--------|----------|------|-------|
| 0x40 | SENSE_WATER | dst16, dx8, dy8 | Ground water at the offset (0 off the map) |
| 0x41 | SENSE_NUTRIENTS | dst16, dx8, dy8 | Ground nutrients at the offset |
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
| 0x60 | PLACE_CELL | type8, dx8, dy8 | Place a cell (type % 14) on a tile adjacent to the plant. Charged in full even if it fails; 10% if the tile is already the plant's |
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
| 0x87 | MATE_BY_DIFFERENCE | max_dist8, magnitude8 | Share of genome bytes that differ × 255 |
| 0x88 | MATE_BY_CELL_COUNT | max_dist8, type8, target8, magnitude8 | Peaks when the candidate has `target` cells of that type |
| 0x89 | LAUNCH_SEED | recomb8, energy8, water8, nutrients8, power8, dx8, dy8, mode8 | Launch a seed (below) |

`LAUNCH_SEED` needs an enabled Anther. The mother pays `power` energy, then gives the seed energy, water and nutrients (byte scale: 255 = 100 units, reduced to what she has). The seed flies up to `power × seed_launch_distance_per_energy` tiles: along (dx, dy) when `mode & 1` is 0, or to a random spot in that radius when it is 1. Seeds too poor to survive their first tick are not made. Recombination is `recomb % 4`: RandomMix (0), Alternating (1), Mother75 (2), Father75 (3).

## Genetics

Each plant carries an active genome (its brain, which it may rewrite while alive) and an inactive copy that is never executed. For each byte, each parent contributes either its active or its inactive copy at random; the recombination method decides which parent's byte becomes the child's active byte and the other's its inactive byte. Mutation then replaces each byte with probability `mutation_rate` (default 0.001), and every seed also gets one block of 1-8 bytes either randomized or copied from elsewhere in the genome.

## Saving and Loading

```python
sim.save_state("checkpoint.bin")
sim.load_state("checkpoint.bin")
```

Save files are binary (magic `PBGS`, version 2) and hold the complete state: tick, world size and seed, burning tiles, every plant (cells, resources, age, both genomes, brain IP and last register) and every seed. A loaded simulation continues exactly as the original would have. Config is not saved.
