"""
single_reproducer.py — start the simulation with random plants and watch them evolve.

Usage:
    PYTHONPATH=src/python python examples/single_reproducer.py
    PYTHONPATH=src/python python examples/single_reproducer.py --seed 7 --ticks 5000
    PYTHONPATH=src/python python examples/single_reproducer.py --headless
    PYTHONPATH=src/python python examples/single_reproducer.py --backup-every-nth 5000 --ticks-per-frame 100

Controls (visual mode):
    Arrow keys / WASD  — pan
    Mouse wheel / +/-  — zoom
    Space              — pause / unpause
    . / ,              — double / halve simulation speed
    1                  — toggle water overlay
    2                  — toggle nutrient overlay
    M                  — toggle brain memory hex dump (selected plant)
    N                  — advance exactly one tick (works while paused)
    F                  — toggle fullscreen
    Click              — select plant (shows energy/water/nutrients)
    Escape             — deselect
"""

import argparse
import itertools
import os
import random
import sys

# Allow running from project root without pip-installing the package
_root = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, os.path.join(_root, 'src', 'python'))
sys.path.insert(0, _root)  # _plantbraingrid.so lives here

from _plantbraingrid import Simulation, GridCoord, get_config, prune_checkpoints

OVERRIDES_FILE = "config_overrides.txt"


def apply_config_overrides(sets):
    """Apply --set key=value overrides (key may be nested, e.g.
    big_leaf_costs.maintain_water=0.2) to the global config. They are saved to
    ./config_overrides.txt (the run directory) and reapplied when a run resumes
    without --set, so a resumed run keeps its rules."""
    if not sets and os.path.exists(OVERRIDES_FILE):
        sets = [l.strip() for l in open(OVERRIDES_FILE) if l.strip()]
    elif sets:
        with open(OVERRIDES_FILE, "w") as f:
            f.write("\n".join(sets) + "\n")
    cfg = get_config()
    for kv in sets:
        key, value = kv.split("=", 1)
        *path, field = key.split(".")
        obj = cfg
        for p in path:
            obj = getattr(obj, p)
        old = getattr(obj, field)
        setattr(obj, field, type(old)(float(value)))
        if path:  # nested structs come back by value: write the parent back
            setattr(cfg, path[0], obj)
        print(f"Config: {key} = {getattr(obj, field)} (default {old})")


def _find_latest_backup(backup_dir="sim_backup"):
    """Return the path to the most recent backup file, or None if none exist."""
    if not os.path.isdir(backup_dir):
        return None
    entries = sorted(
        (e for e in os.listdir(backup_dir)
         if not e.startswith('.') and os.path.getsize(os.path.join(backup_dir, e)) > 0),
        reverse=True,
    )
    return os.path.join(backup_dir, entries[0]) if entries else None


DEFAULT_GENOME = os.path.join(os.path.dirname(__file__), 'reproducer.bin')


def _founder_positions(width, height, seed, spread, n=20):
    """Where the n founders start: a row at the centre, or (spread) random
    distinct tiles over the whole map, fixed by the seed."""
    if not spread:
        cx, cy = width // 2, height // 2
        return [(cx + i * 3, cy) for i in range(-n // 2, n - n // 2)]
    rng = random.Random(seed)
    pos = set()
    while len(pos) < n:
        pos.add((rng.randrange(10, width - 10), rng.randrange(10, height - 10)))
    return sorted(pos)


def _genome_paths(genome_path):
    """One path, or several separated by commas (mixed founders)."""
    return [g for g in genome_path.split(',') if g]


def _build_sim(width, height, seed, is_random=False, genome_path=DEFAULT_GENOME, spread=False):
    """Create the simulation and seed it with 20 plants of each given genome
    (genome_path may list several, comma-separated; their founders alternate),
    in a row at the centre or (spread) scattered over the map.

    If a backup exists in sim_backup/, the most recent one is loaded instead of
    starting fresh. Returns (sim, n_plants, resumed_from) where resumed_from is
    the backup path (str) or None.
    """
    backup = _find_latest_backup()
    if backup is not None:
        sim = Simulation(width, height, seed)
        sim.load_state(backup)
        print(f"Resumed from backup: {backup}")
        return sim, 0, backup

    rng = random.Random(seed)
    sim = Simulation(width, height, seed)

    n_placed = 0
    if not is_random:
        genomes = [list(open(g, 'rb').read()) for g in _genome_paths(genome_path)]

        positions = _founder_positions(width, height, seed, spread, n=20 * len(genomes))
        for i, (x, y) in enumerate(positions):
            plant = sim.add_plant(GridCoord(x, y), genomes[i % len(genomes)])
            plant.resources().energy    = 20000.0
            plant.resources().water     = 1000.0
            plant.resources().nutrients = 1000.0
            n_placed += 1
    else:
        sim.enable_auto_spawn(True, min_population=50, energy=200.0, water=100.0, nutrients=30.0)

    return sim, n_placed, None


def run_headless(width, height, seed, ticks, backup_every_nth=10000, is_random=False,
                 genome_path=DEFAULT_GENOME, spread=False):
    sim, n_plants, resumed_from = _build_sim(width, height, seed, is_random, genome_path, spread)
    cx, cy = width // 2, height // 2

    print(f"World:  {width}x{height}  seed={seed}")
    if resumed_from:
        print(f"Resumed from: {resumed_from}  tick={sim.tick()}")
    else:
        where = "spread over the map" if spread else "at centre"
        print(f"Start:  {n_plants} plants {where} ({', '.join(os.path.basename(g) for g in _genome_paths(genome_path))})")
    print()

    report_every = max(1, ticks // 20) if ticks else 1000
    tick_offset = sim.tick()

    for tick in (range(ticks) if ticks else itertools.count()):  # 0 = until stopped
        stats = sim.advance_tick()

        if tick % report_every == 0 or tick == ticks - 1:
            print(
                f"  tick {stats.tick:>6}  "
                f"plants={stats.plant_count:>4}  "
                f"seeds={stats.seed_count:>3}  "
                f"placed={stats.cells_placed:>3}  "
                f"died={stats.plants_died:>2}"
            )

        abs_tick = tick_offset + tick + 1
        if backup_every_nth > 0 and abs_tick % backup_every_nth == 0:
            os.makedirs("sim_backup", exist_ok=True)
            if sim.save_state(f"sim_backup/{abs_tick:016d}"):
                prune_checkpoints("sim_backup")

    final = sim.plant_count()
    print(f"Done — {final} plant{'s' if final != 1 else ''} alive after {ticks} ticks.")


def run_visual(width, height, seed, fullscreen=False, backup_every_nth=10000, ticks_per_frame=50, is_random=False,
               genome_path=DEFAULT_GENOME, spread=False):
    try:
        import pyray as rl
        from plantbraingrid.visualization import run_viewer
    except ImportError:
        print("raylib not available (pip install raylib). Falling back to headless.")
        run_headless(width, height, seed, ticks=5000,
                     backup_every_nth=backup_every_nth, genome_path=genome_path, spread=spread)
        return

    sim, n_plants, resumed_from = _build_sim(width, height, seed, is_random, genome_path, spread)
    cx, cy = width // 2, height // 2

    print(f"World:  {width}x{height}  seed={seed}")
    if resumed_from:
        print(f"Resumed from: {resumed_from}  tick={sim.tick()}")
    else:
        where = "spread over the map" if spread else "at centre"
        print(f"Start:  {n_plants} plants {where} ({', '.join(os.path.basename(g) for g in _genome_paths(genome_path))})")
    print("Controls: WASD/arrows=pan  scroll=zoom  space=pause  N=step  ,/.=speed  1=water  2=nutrients  click=select")
    print()

    # The simulation runs on its own C++ thread; the window only draws the
    # frames it publishes, so viewing never slows the simulation down.
    report = {"next": (sim.tick() // ticks_per_frame + 1) * ticks_per_frame}

    def on_frame(frame):
        if frame.tick >= report["next"]:
            st = frame.last_stats
            print(
                f"  tick {frame.tick:>6}  "
                f"plants={frame.plant_count:>4}  "
                f"seeds={frame.seed_count:>3}  "
                f"placed={st.cells_placed:>3}  "
                f"died={st.plants_died:>2}  "
                f"{frame.ticks_per_second:6.0f} ticks/s"
            )
            report["next"] = (frame.tick // ticks_per_frame + 1) * ticks_per_frame

    last = run_viewer(sim, title="PlantBrainGrid — evolution sandbox",
                      fullscreen=fullscreen, paused=True,
                      autosave_every=backup_every_nth, autosave_dir="sim_backup",
                      center=(cx, cy), on_frame=on_frame)
    tick = last.tick if last is not None else sim.tick()
    plants = last.plant_count if last is not None else sim.plant_count()
    print(f"Closed — {plants} plants alive at tick {tick}.")


def main():
    parser = argparse.ArgumentParser(description="Evolution sandbox: random plants competing to survive")
    parser.add_argument('--width',    type=int, default=64)
    parser.add_argument('--height',   type=int, default=64)
    parser.add_argument('--seed',     type=int, default=42)
    parser.add_argument('--ticks',    type=int, default=0,
                        help='Ticks to run in headless mode (0 = until stopped, default)')
    parser.add_argument('--headless', action='store_true',
                        help='Run without visualization even if raylib is available')
    parser.add_argument('--fullscreen', action='store_true',
                        help='Start in fullscreen mode')
    parser.add_argument('--backup-every-nth', type=int, default=10000,
                        dest='backup_every_nth',
                        help='Save a backup every N ticks (0 = disabled, default: 10000)')
    parser.add_argument('--ticks-per-frame', type=int, default=50,
                        dest='ticks_per_frame',
                        help='Print progress every N ticks (default: 50)')
    parser.add_argument('--genome', default=DEFAULT_GENOME,
                        help='Assembled genome (.bin) for the starting plants, or several comma-separated '
                             '(20 founders of each, alternating) (default: reproducer.bin)')
    parser.add_argument('--spread', action='store_true',
                        help='Scatter the founders over the map instead of a row at the centre')
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                        help='Override a config value, e.g. --set big_leaf_costs.maintain_water=0.2 '
                             '(repeatable; saved in the run directory and reapplied on resume)')
    parser.add_argument('--random-plants',     type=bool, default=False, dest='random_plants')    
    args = parser.parse_args()
    apply_config_overrides(args.set)

    if args.headless:
        run_headless(args.width, args.height, args.seed, args.ticks,
                     backup_every_nth=args.backup_every_nth,
                     is_random=args.random_plants, genome_path=args.genome,
                     spread=args.spread)
    else:
        run_visual(args.width, args.height, args.seed,
                   fullscreen=args.fullscreen,
                   backup_every_nth=args.backup_every_nth,
                   ticks_per_frame=args.ticks_per_frame,
                   is_random=args.random_plants, genome_path=args.genome,
                     spread=args.spread)


if __name__ == '__main__':
    main()
