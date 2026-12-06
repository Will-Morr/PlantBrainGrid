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
import threading
import time
from contextlib import contextmanager

# Allow running from project root without pip-installing the package
_root = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, os.path.join(_root, 'src', 'python'))
sys.path.insert(0, _root)  # _plantbraingrid.so lives here

from _plantbraingrid import Simulation, GridCoord


def _find_latest_backup(backup_dir="sim_backup"):
    """Return the path to the most recent backup file, or None if none exist."""
    if not os.path.isdir(backup_dir):
        return None
    entries = sorted(
        (e for e in os.listdir(backup_dir) if not e.startswith('.')),
        reverse=True,
    )
    return os.path.join(backup_dir, entries[0]) if entries else None


def _build_sim(width, height, seed, is_random=False):
    """Create the simulation and seed it with 20 random-genome plants at the centre.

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
        genome_path = os.path.join(os.path.dirname(__file__), 'reproducer.bin')
        genome = list(open(genome_path, 'rb').read())

        cx, cy = width // 2, height // 2
        for i in range(-10, 10):
            plant = sim.add_plant(GridCoord(cx + i * 3, cy), genome)
            plant.resources().energy    = 20000.0
            plant.resources().water     = 1000.0
            plant.resources().nutrients = 1000.0
            n_placed += 1
    else:
        sim.enable_auto_spawn(True, min_population=50, energy=200.0, water=100.0, nutrients=30.0)

    return sim, n_placed, None


def run_headless(width, height, seed, ticks, backup_every_nth=10000, is_random=False):
    sim, n_plants, resumed_from = _build_sim(width, height, seed, is_random)
    cx, cy = width // 2, height // 2

    print(f"World:  {width}x{height}  seed={seed}")
    if resumed_from:
        print(f"Resumed from: {resumed_from}  tick={sim.tick()}")
    else:
        print(f"Start:  {n_plants} random plants at centre")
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
            sim.save_state(f"sim_backup/{abs_tick:016d}")

    final = sim.plant_count()
    print(f"Done — {final} plant{'s' if final != 1 else ''} alive after {ticks} ticks.")


def run_visual(width, height, seed, fullscreen=False, backup_every_nth=10000, ticks_per_frame=50, is_random=False):
    try:
        import pyray as rl
        from plantbraingrid.visualization import Visualizer
    except ImportError:
        print("raylib not available (pip install raylib). Falling back to headless.")
        run_headless(width, height, seed, ticks=5000,
                     backup_every_nth=backup_every_nth)
        return

    sim, n_plants, resumed_from = _build_sim(width, height, seed, is_random)
    cx, cy = width // 2, height // 2

    print(f"World:  {width}x{height}  seed={seed}")
    if resumed_from:
        print(f"Resumed from: {resumed_from}  tick={sim.tick()}")
    else:
        print(f"Start:  {n_plants} random plants at centre")
    print("Controls: WASD/arrows=pan  scroll=zoom  space=pause  N=step  1=water  2=nutrients  click=select")
    print()

    vis = Visualizer(1280, 720, "PlantBrainGrid — evolution sandbox")
    vis.initialize(fullscreen=fullscreen)

    # Centre view on the starting plants.
    # screen = (world - camera) * zoom * cell_size  →  camera = world - screen/(zoom*cell_size)
    vis.camera.zoom = 1.0
    scale = vis.camera.zoom * vis.camera.cell_size
    vis.camera.x = cx - vis.width  / (2 * scale)
    vis.camera.y = cy - vis.height / (2 * scale)

    vis.paused = True

    # The sim ticks nonstop on its own thread (advance_tick releases the GIL).
    # The viewer takes `lock` only for brief reads; `want` makes the sim yield
    # to it after the current tick instead of re-grabbing the lock first.
    lock = threading.Lock()
    state = {"want": False, "step": False, "stop": False}

    @contextmanager
    def hold():
        state["want"] = True
        with lock:
            state["want"] = False
            yield

    def sim_loop():
        while not state["stop"]:
            if state["want"] or (vis.paused and not state["step"]):
                time.sleep(0.001)
                continue
            state["step"] = False
            with lock:
                stats = sim.advance_tick()
            tick = stats.tick
            if tick % ticks_per_frame == 0:
                print(
                    f"  tick {tick:>6}  "
                    f"plants={stats.plant_count:>4}  "
                    f"seeds={stats.seed_count:>3}  "
                    f"placed={stats.cells_placed:>3}  "
                    f"died={stats.plants_died:>2}  "
                )
            if backup_every_nth > 0 and tick > 0 and tick % backup_every_nth == 0:
                os.makedirs("sim_backup", exist_ok=True)
                sim.save_state(f"sim_backup/{tick:016d}")

    # The viewer's long Python loops would otherwise keep the GIL for up to
    # 5 ms, stalling the sim thread before and after every tick.
    sys.setswitchinterval(0.0002)
    sim_thread = threading.Thread(target=sim_loop, daemon=True)
    sim_thread.start()

    while not vis.should_close():
        vis.handle_input()

        if rl.is_mouse_button_pressed(rl.MOUSE_BUTTON_LEFT):
            mx, my = rl.get_mouse_x(), rl.get_mouse_y()
            if my > 25:  # below status bar
                with hold():
                    vis.select_plant_at(mx, my, sim)

        if vis.step_one:
            state["step"] = True

        vis.render_world(sim.world(), sim, lock=hold)

    state["stop"] = True
    sim_thread.join()
    vis.close()
    print(f"Closed — {sim.plant_count()} plants alive at tick {sim.tick()}.")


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
                        help='Simulation ticks advanced per rendered frame (default: 50)')
    parser.add_argument('--random-plants',     type=bool, default=False, dest='random_plants')    
    args = parser.parse_args()

    if args.headless:
        run_headless(args.width, args.height, args.seed, args.ticks,
                     backup_every_nth=args.backup_every_nth,
                     is_random=args.random_plants)
    else:
        run_visual(args.width, args.height, args.seed,
                   fullscreen=args.fullscreen,
                   backup_every_nth=args.backup_every_nth,
                   ticks_per_frame=args.ticks_per_frame,
                   is_random=args.random_plants)


if __name__ == '__main__':
    main()
