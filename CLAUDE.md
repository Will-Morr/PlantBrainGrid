# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

PlantBrainGrid is a plant evolution simulation where plants grow on a 2D grid, compete for resources, and evolve through reproduction. Each plant has a bytecode-based "brain" VM that controls its behavior.

**Stack**: C++17 core (simulation) + pybind11 bindings + Python/raylib visualization

## Build and Run Commands

```bash
# Build C++ core (without Python bindings)
mkdir -p build && cd build
cmake .. -DCMAKE_BUILD_TYPE=Debug -DBUILD_PYTHON_BINDINGS=OFF
make -j$(nproc)

# Run all C++ tests (in parallel; a few seconds)
ctest --output-on-failure -j$(nproc)

# Slow, exhaustive variants hidden from the default run ([.][slow]); run them
# after changing the brain VM or loop skipping
./plantbraingrid_tests "[slow]"

# Determinism and thread-count invariance
./plantbraingrid_tests "[determinism],[threads],[rules]"

# Run specific test category
./plantbraingrid_tests "[brain]"
./plantbraingrid_tests "[world]"
./plantbraingrid_tests "[plant]"
./plantbraingrid_tests "[perlin]"

# Build with Python bindings (requires python3-dev), in its own directory so
# it never reconfigures build/. ./setup.sh --test does both builds and suites.
cmake -S .. -B ../build-python -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=ON -DBUILD_TESTS=OFF
make -C ../build-python -j$(nproc) _plantbraingrid
pip install -e ..

# Run Python tests (when bindings available)
pytest tests/python/ -v

# Viewer end-to-end test, on a virtual display (no window on the desktop)
tools/headless_display.sh pytest tests/python/test_viewer_window.py
```

## Large simulations from Python

To watch a simulation, use `plantbraingrid.visualization.run_viewer(sim, ...)`.
It ticks the sim on a `SimRunner` (its own C++ thread, no GIL) and the window
draws only the frames the runner publishes, so neither waits for the other.
While a runner is started, read the sim only through `runner.latest_frame()`
and `world.supply_view()` (the static supply maps); anything else, including
the soil stock and light, races with the ticking thread. Ask the runner for
those with `runner.set_layers(water=, nutrients=, light=)` (then
`frame.water` / `.nutrients` / `.light`) or `runner.set_probe(x, y)` (one
tile, `frame.probe`).

Without a runner, `Simulation.advance_tick()` and `run()` release the GIL
(callbacks re-take it). Avoid `sim.plants()` on big populations: it builds a
Python list of every plant. Use `sim.plant_count()`,
`sim.plants_in_rect(x0, y0, x1, y1)`, `sim.find_plant(id)` and
`world.view(x, y, w, h)` (NumPy arrays of a grid rectangle: `water` and
`nutrients` are the current soil stock, `water_supply` / `nutrient_supply`
the fixed per-tick supply before the season, `light` the 0..1 leaf
efficiency before the season's light) instead.

## Analysing a big_sim.sh run

Replays (`generate_overview.py --run`, `tree_of_life.py`) and `brain_probe.py`
rerun saves in the C++ sim with its compiled-in default `Config` (saves hold no
config), so they must use the bindings of the commit the run is on, or births,
deaths and bodies come out wrong. The tools import `_plantbraingrid` from
`PYTHONPATH`, else from the repo root, where `big_sim.sh` copies its
`build-sim/` module. From a worktree (no module in its root), or when the
checkout is at another commit than the run, point them at the run's build;
a resumed run's commit is in the `=== resumed ... (<sha>) ===` lines of
its `sim.log`, and its build dir in `build.log`:

```bash
source ~/PlantBrainGrid/venv/bin/activate
export PYTHONPATH=~/PlantBrainGrid/build-sim   # the run's own sim build
python tools/generate_overview.py --run ~/PlantBrainGrid/runs/<run>
tools/brain_probe.py species ~/PlantBrainGrid/runs/<run>
```

`tools/species_animation.py runs/<run>` (after an overview) strings the
checkpoints' species maps into `analysis/species_animation.{gif,mp4}` (5 fps):
colours follow lineages, forks start at the parent's hue and settle to even
spacing on an OKLCH wheel over 15 unchanged frames.

Report text describing the rules (e.g. the soil step) comes from the tools'
commit, not the run's. Representatives from `brain_probe species` are the
plants closest to the consensus genome, often seedlings or plants about to die;
to study a strategy, probe a few mature members (`--plant ID`, ages 400-1200)
and trace the genome from birth with `probe --genome` (sandbox) to see how
the body is built.

## Reverse engineering brains

Use `tools/brain_probe.py` (also `python -m plantbraingrid.brain_probe`)
rather than writing tracing scripts. It runs real plants in the C++ VM with
full tracing, so its output is ground truth:

```bash
source venv/bin/activate
tools/brain_probe.py species runs/<run>              # species of the newest save (= overview's S1, S2...)
tools/brain_probe.py probe runs/<run>                # trace the most common species, 20 ticks
tools/brain_probe.py probe runs/<run> --species 3 --until-cycle --ticks 2000 --isolate 30
tools/brain_probe.py probe runs/<run> --plant ID --json      # structured; --steps for every step
tools/brain_probe.py probe --genome examples/reproducer.asm  # or a .bin, hex:..., random:SEED
tools/brain_probe.py disasm runs/<run> --plant ID --from 0x40
```

A probe reports per-tick execution (instructions, start/end IP, HALT or
limit, OOB, idle tail), the live code only (execution counts, branch
outcomes, values read and written), control flow edges, every memory address
touched (register / data / CODE = self-modifying, state carried between
ticks), the net memory diff, and every queued action with its outcome.
Evolved brains often HALT after a few instructions and crawl through memory
over many ticks; the report estimates the ticks per pass, and
`--until-cycle` with `--isolate R` (drop plants more than R tiles away, so
ticks are cheap) covers a whole pass. In Python, `Brain.enable_tracing(True)`
then `last_trace()` gives the same per-step data (args, reads, writes,
next_ip, action) for one tick.

## Brain analysis of a tick

A brain analysis of a checkpoint must cover **5 brains of every species**
(the overview's S1, S2, ...), not one representative per species: plants of a
species differ in what their brains run. Each brain is traced **from the
plant's birth**: a plant picked up in mid-life hides how it built its body
and which clocks it started. Do it in three steps:

```bash
source ~/PlantBrainGrid/venv/bin/activate
export PYTHONPATH=~/PlantBrainGrid/build-sim   # the run's own sim build
tools/brain_review.py ~/PlantBrainGrid/runs/<run> --snapshot-tick <tick>
```

1. `brain_review.py` runs the checkpoint twice over the same `--ticks`
   window (default 3000). The simulation is deterministic, so both runs see
   the same births.
   - **Survey run (untraced).** It records every birth and death. Newborns
     that lived at least `--min-life` ticks (default 800) are candidates.
   - **Picking.** Each candidate joins the checkpoint species whose genomes
     it is closest to. Per species it takes the candidate closest to the
     species' consensus genome first, then spreads the rest out among the
     more typical half. Don't pick by longest life or by most different:
     both pick rare mutants, such as plants whose LAUNCH_SEED is broken and
     that live to old age because they never pay for seeds.
   - **Trace run.** The picked plants are traced all together in one run,
     from the tick each is born until it dies or the window ends, with
     `brain_probe.ProbeRecorder`. Tracing never changes results; the tool
     warns if a picked plant isn't born when the survey said.
   - At 17.69M this took about 2 minutes for 50 plants.
   - Output goes to `runs/<run>/analysis/<tick>/brains/`:
     - `S<k>/<plant>_probe.txt` and `.json`: the full probe report of the
       plant's traced life;
     - `_body.png`: its largest body;
     - `_growth.png`: its body after each change, by age;
     - `index.md`: per-species tables with a digest of each brain (lifespan,
       pace, sensors, mate criteria, branches, self-modifying code, seeds and
       the age of the first seed, actions);
     - `analysis.md`: a template;
     - `checkpoint`: a copy of the save. `sim_backup/` thins checkpoints
       away, and this copy keeps the review replayable.

     Each traced plant's cause of death is recorded in the trace run with the
     overview's rule (energy, water or nutrients below 0, old age, else
     primary cell lost) and shown in `index.md`.
2. Read every plant's probe report and body card. For each plant, write in
   `analysis.md`:
   - its body program from birth: which instructions place which cells, in
     what order and at what age, and the clocks or sensors that drive them;
   - its sensing and the branches that actually go both ways;
   - its reproduction: LAUNCH_SEED gating, and the mate criteria run in the
     launch tick (criteria are cleared every tick);
   - its state carried in memory, and any self-modifying code.

   Then, per species, write its shared strategy and how its 5 plants differ.
   Finish with a cross-species comparison. Skip the per-tick table at the top
   of each report and read the live code, control flow, memory and actions
   sections. Do this reading yourself. Don't fan out subagents (one per
   species or otherwise) unless the user asks for it.
3. Show the user the result with body cards and the overview's species
   figure, and link the overview and `analysis.md` by their full paths. Commit
   nothing from `runs/` (run output stays out of git).

## Rendering plant bodies

Whenever you describe plants, species or a brain's behaviour, render the
bodies and look at the PNG (Read it) instead of describing cells from
numbers alone; show the user the image too. All take the same plant
selection as `probe` (`--plant`, `--species`, `--at`, `--genome`) and need
matplotlib (`pip install matplotlib` in the venv):

```bash
tools/brain_probe.py body runs/<run> --species 1 -o sp1.png   # body card: layout, counts, income/upkeep
tools/brain_probe.py body runs/<run> --plant ID --ticks 300 --isolate 30 -o p.png  # + p_growth.png
tools/brain_probe.py body --genome examples/root_farmer.asm -o rf.png   # grows 300 ticks in a sandbox
tools/brain_probe.py species runs/<run> --top 10 --render species.png   # gallery, one per species
tools/brain_probe.py probe runs/<run> --plant ID --ticks 200 --render body.png  # body changes while traced
```

When changing cell colours (`plantbraingrid.visualization.CELL_COLORS`, the one
table every renderer uses; `tools/tree_of_life.py` keeps a copy), show every
cell type: `tools/cell_palette.py out.png` draws all of them as swatches and
side by side in one body.

In Python, `plantbraingrid.body_render` has `layout_of(plant)`,
`economics(layout, sim, plant)` (costs, this tick's leaf income with shade,
root draw from the current soil, water upkeep by exposed sides, from the live
config),
`render_card`, `render_gallery`, `render_timeline` and `draw_body` (one
matplotlib axes). `tools/generate_overview.py` draws its body plans with the
same code, so fix or restyle bodies there.

## Testing the viewer

Never open viewer windows on the user's desktop. Run them on a virtual display
with `tools/headless_display.sh <command...>` (starts Xvfb, unpacking it to
`~/.cache` without sudo if needed, and stops it afterwards). Check visuals with
`pyray.take_screenshot("out.png")` after a few `render_world` calls, then view
the PNG. Rendering there is software OpenGL, so fps is lower than on the real GPU.

## Performance

See `PERFORMANCE.md`. `plantbraingrid_bench` times each tick phase;
`bench/verify_hashes.sh` checks a change leaves results identical;
`bench/run_tsan.sh` runs the threaded tests under ThreadSanitizer.

## Architecture

See `ARCHITECTURE.md` for full details. Key components:

- **World Grid** (`src/core/world.*`): 2D grid; soil water/nutrient stock in per-tile arrays that roots drain and that refill from a static Perlin supply every `soil_update_interval` ticks (then diffuse), discrete seasons (global light), fire
- **Plant** (`src/core/plant.*`): Entity with a connected body of cells, resources, brain
- **Plant Cells** (`src/core/plant_cell.*`): SmallLeaf, BigLeaf, FiberRoot, TapRoot, Anther, Bark, Thorn, FireStarter, Store{Energy,Water,Nutrients}, Haustorium
- **Brain VM** (`src/core/brain.*`): Bytecode interpreter, 1024-byte memory, 54 instructions (reference: README "Brain VM Instructions")
- **Resources** (`src/core/resources.*`): One pool per plant: leaf income × season light × shade efficiency, root draw from the tile's stock, maintenance (water × exposed-side factor), storage caps; per-cell exposure cache and per-plant own-shade share (rules: README "Resources")
- **Shade map** (`World::shade_points`): uint16 shade points per tile; every leaf adds its `ShadeKernel` points (SmallLeaf 2 within Manhattan distance 5 and 1 out to 10, BigLeaf 4 and 2; `leaf_shade_near_radius`, `leaf_shade_radius`, `*_leaf_shade_near` / `_far`); kept exact by `World::set_occupant` / `clear_occupant`, which every write of a tile's `plant_id` / `cell_type` must go through (`World::shade_mismatches` checks it)
- **Reproduction** (`src/core/reproduction.*`): Seeds, mate selection, recombination, mutation

## Brain VM Instruction Categories

- `0x00-0x1F`: Control flow (JUMP, CALL, RET, conditionals)
- `0x20-0x3F`: Memory operations (arithmetic, bitwise, indirect access)
- `0x40-0x5F`: World sensing (water, nutrients, light, cells, self-stats)
- `0x60-0x7F`: Plant actions (place/toggle/remove cells)
- `0x80-0x9F`: Reproduction (mate search, recombination, seed launch)

Brain execution: `opcode = memory[ip] % NUM_OPCODES`, then execute with args from subsequent bytes.

## Key Design Decisions

1. **Determinism**: All randomness comes from streams keyed by (seed, tick, purpose, entity) (`rng.hpp`); same seed = identical simulation, for any thread count
2. **Resources**: One pool per plant; cells don't move resources between each other. Roots draw `rate × min(1, stock / 50)` from their own tile's soil stock (never more than the plant can store); the soil refills from a static supply (slowing from 75 to 0 at 100) and every 8 ticks each tile moves a quarter of the way to the mean of the 11 × 11 tiles around it. Leaves lose output to other plants' leaves' shade points (summed shade map minus the plant's own leaves' points; efficiency 1 → 0 over 0–50 points for both leaf types, never below `leaf_min_efficiency` 0.3); water upkeep grows with exposed sides, cached per cell and refreshed by every plant in the tick whose world tick is a multiple of `env_refresh_interval` (also a soil-step tick) or after the plant's own cells change
3. **Plant death**: When primary cell is destroyed, at `max_plant_age`, or when upkeep takes energy, water or nutrients below 0 in a resource tick (exactly 0 is survived, so a plant with no nutrient upkeep lives without nutrients). A dead plant's water and nutrients are spread over its tiles' soil. Brain errors never cause death. Cells cut off from the primary cell (by fire, age, displacement, REMOVE_CELL or thorns) die.
4. **Mate selection**: Brain iteratively adds weighted criteria (variable length), then selects best match
5. **Parallel tick**: Every phase runs on a thread pool. Brains build action queues; placements are judged against the state at the start of the action phase (no chaining within a tick); conflicting placements cancel out. See "Tick pipeline and threading" in `ARCHITECTURE.md`.
6. **Non-fatal errors**: Out-of-bounds memory and instruction limits incur resource penalties, not death
7. **No cell direction**: cells have no orientation; ROTATE_CELL is a no-op
8. **Reproduction**: Fixed-order arguments in LAUNCH_SEED (8 bytes), only mate weighting is variable length

## Testing Approach

Each component should have unit tests before integration. Use Catch2 for C++, pytest for Python. Test determinism by running same seed twice and comparing state.
