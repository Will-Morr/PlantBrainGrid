"""Bindings for running and viewing large simulations.

Viewport arrays, plants in a rectangle, thread count, state hash, phase
timings, and the GIL being released while the simulation runs.
"""

import threading
import time

import pytest

try:
    import _plantbraingrid as pbg
    import numpy as np
    BINDINGS_AVAILABLE = True
except ImportError:
    BINDINGS_AVAILABLE = False

pytestmark = pytest.mark.skipif(not BINDINGS_AVAILABLE, reason="C++ bindings not built")


def populated_sim(seed=5, size=96, plants=150, ticks=30, threads=None):
    sim = pbg.Simulation(size, size, seed)
    if threads is not None:
        sim.set_thread_count(threads)
    sim.enable_auto_spawn(True, plants)
    sim.run(ticks)
    return sim


def test_world_view_matches_cell_at():
    sim = populated_sim()
    world = sim.world()
    v = world.view(10, 20, 30, 15)
    assert (v["x"], v["y"]) == (10, 20)
    for key in ("plant_id", "cell_type", "water", "nutrients", "fire_ticks"):
        assert v[key].shape == (15, 30), key
    assert v["plant_id"].dtype == np.uint64
    assert v["cell_type"].dtype == np.uint8
    for r in range(15):
        for c in range(30):
            cell = world.cell_at(10 + c, 20 + r)
            assert v["plant_id"][r, c] == cell.plant_id
            expected_type = int(cell.cell_type) if cell.is_occupied() else 0
            assert v["cell_type"][r, c] == expected_type
            assert v["water"][r, c] == pytest.approx(cell.water_level)
            assert v["nutrients"][r, c] == pytest.approx(cell.nutrient_level)
            assert v["fire_ticks"][r, c] == cell.fire_ticks
    assert (v["plant_id"] != 0).any()


def test_world_view_clips_to_bounds():
    world = pbg.World(50, 40, 1)
    v = world.view(-10, 30, 100, 100)
    assert (v["x"], v["y"]) == (0, 30)
    assert v["water"].shape == (10, 50)
    empty = world.view(60, 60, 5, 5)
    assert empty["water"].shape == (0, 0)


def test_plants_in_rect_and_counts():
    sim = populated_sim()
    plants = sim.plants()
    assert sim.plant_count() == len(plants)
    assert sim.seed_count() == len(sim.seeds())
    inside = sim.plants_in_rect(0, 0, 48, 96)
    expected = {p.id() for p in plants if p.primary_position().x < 48}
    assert {p.id() for p in inside} == expected
    assert 0 < len(inside) < len(plants)
    assert pbg.MAX_CELL_OFFSET == 31


def test_state_hash_independent_of_thread_count():
    hashes = {populated_sim(threads=t).state_hash() for t in (1, 2, 7)}
    assert len(hashes) == 1
    assert populated_sim(seed=6).state_hash() not in hashes


def test_phase_timings():
    sim = populated_sim(ticks=5)
    t = sim.phase_timings()
    assert t["ticks"] == 5
    assert {"brains", "mate_selection", "apply_actions", "seeds"} <= set(t)
    assert all(v >= 0 for k, v in t.items())
    sim.reset_phase_timings()
    assert sim.phase_timings()["ticks"] == 0


def test_run_releases_the_gil():
    """Another Python thread keeps running while the simulation runs."""
    sim = pbg.Simulation(256, 256, 3)
    sim.set_thread_count(1)
    sim.enable_auto_spawn(True, 1500)
    counter = 0
    done = threading.Event()

    def spin():
        nonlocal counter
        while not done.is_set():
            counter += 1

    spinner = threading.Thread(target=spin)
    spinner.start()
    start = time.perf_counter()
    sim.run(40)
    elapsed = time.perf_counter() - start
    seen = counter
    done.set()
    spinner.join()
    # With the GIL held for the whole run the spinner would barely move.
    assert elapsed > 0.05
    assert seen > 10000


def test_callbacks_work_without_the_gil_held():
    sim = pbg.Simulation(64, 64, 4)
    births, deaths = [], []
    sim.on_plant_birth(lambda p: births.append(p.id()))
    sim.on_plant_death(lambda p: deaths.append(p.id()))
    sim.enable_auto_spawn(True, 40)
    sim.run(30)
    assert len(births) >= 40
    assert len(deaths) > 0
    assert births == sorted(births)  # ids are handed out in order


def test_callback_exception_propagates():
    sim = pbg.Simulation(32, 32, 4)

    def boom(_plant):
        raise ValueError("from callback")

    sim.on_plant_birth(boom)
    sim.enable_auto_spawn(True, 5)
    with pytest.raises(ValueError, match="from callback"):
        sim.advance_tick()


# ─────────────────────────────────────────────────────────
# Viewer tile compositing (pure NumPy; no window needed)
# ─────────────────────────────────────────────────────────

def _viewer():
    pytest.importorskip("numpy")
    from plantbraingrid import visualization
    return visualization


def test_compose_tile_image_layers():
    vis = _viewer()
    view = {
        "x": 0, "y": 0,
        "plant_id": np.array([[0, 7], [0, 0]], dtype=np.uint64),
        "cell_type": np.array([[0, int(pbg.CellType.SmallLeaf)], [0, 0]], dtype=np.uint8),
        "water": np.array([[0.0, 0.0], [3.0, 0.0]], dtype=np.float32),
        "nutrients": np.zeros((2, 2), dtype=np.float32),
        "fire_ticks": np.array([[0, 0], [0, 5]], dtype=np.uint16),
    }
    img = vis.compose_tile_image(view, show_water=True, show_plants=True, show_fire=True)
    assert img.shape == (2, 2, 4) and img.dtype == np.uint8
    assert img.flags["C_CONTIGUOUS"]
    assert tuple(img[0, 0, :3]) == vis.BACKGROUND_COLOR
    assert tuple(img[0, 1, :3]) == vis.CELL_COLORS[int(pbg.CellType.SmallLeaf)]
    # Water at 3.0 saturates the overlay alpha
    assert tuple(img[1, 0, :3]) == (0, 100, 200)
    # Fire blends over the background
    assert img[1, 1, 0] > 200 and img[1, 1, 2] < 60
    assert (img[..., 3] == 255).all()

    off = vis.compose_tile_image(view, show_water=False, show_plants=False, show_fire=False)
    assert (off[..., :3] == np.array(vis.BACKGROUND_COLOR, dtype=np.uint8)).all()


def test_compose_tile_image_from_a_real_view():
    vis = _viewer()
    sim = populated_sim()
    view = sim.world().view(0, 0, 96, 96)
    img = vis.compose_tile_image(view)
    occupied = view["plant_id"] != 0
    assert occupied.any()
    primary = view["cell_type"] == int(pbg.CellType.Primary)
    assert (img[primary][:, :3] == np.array(vis.CELL_COLORS[1], dtype=np.uint8)).all()
    assert (img[~occupied & (view["fire_ticks"] == 0)][:, :3]
            == np.array(vis.BACKGROUND_COLOR, dtype=np.uint8)).all()


def test_compose_with_cached_terrain_matches_full_compose():
    vis = _viewer()
    sim = populated_sim()
    view = sim.world().view(5, 5, 60, 40)
    full = vis.compose_tile_image(view, show_water=True, show_nutrients=True)
    terrain = vis.compose_tile_image(view, show_water=True, show_nutrients=True,
                                     show_plants=False, show_fire=False)[..., :3]
    cached = vis.compose_tile_image(view, terrain=terrain)
    assert (full == cached).all()


# ─────────────────────────────────────────────────────────
# SimRunner: the simulation on its own thread, read through frames
# ─────────────────────────────────────────────────────────

def _frame_where(runner, pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        f = runner.latest_frame()
        if f is not None and pred(f):
            return f
        time.sleep(0.002)
    raise AssertionError("no matching frame")


def test_runner_frames_match_the_simulation():
    sim = populated_sim(ticks=10)
    selected = sim.plants()[0].id()
    runner = pbg.SimRunner(sim)
    runner.set_paused(True)
    runner.set_viewport(0, 0, 96, 96)
    runner.set_selected(selected)
    runner.start()
    f = _frame_where(runner, lambda f: f.selected is not None)
    runner.stop()

    v = sim.world().view(0, 0, 96, 96)
    assert f.tick == 10 and f.paused
    assert f.plant_count == sim.plant_count()
    assert (f.plant_id == v["plant_id"]).all()
    assert (f.cell_type == v["cell_type"]).all()
    assert (f.fire_ticks == v["fire_ticks"]).all()
    assert not f.plant_id.flags.writeable
    s = f.selected
    assert s["id"] == selected and s["alive"]
    assert s["memory"] == bytes(sim.find_plant(selected).brain().memory())
    assert len(s["cells"]) == sim.find_plant(selected).cell_count()


def test_runner_matches_a_direct_run_and_keeps_python_free():
    direct = populated_sim(seed=8, ticks=0)
    direct.run(40)

    sim = populated_sim(seed=8, ticks=0)
    runner = pbg.SimRunner(sim)
    runner.set_viewport(0, 0, 96, 96)
    runner.set_paused(True)
    runner.start()
    runner.step(40)
    # The Python thread stays free while the runner ticks
    spins = 0
    while not runner.wait_for_tick(40, 0.001):
        spins += 1
    runner.stop()
    assert sim.tick() == 40
    assert sim.state_hash() == direct.state_hash()


def test_frame_arrays_outlive_the_runner():
    sim = populated_sim(ticks=3)
    runner = pbg.SimRunner(sim)
    runner.set_paused(True)
    runner.set_viewport(10, 10, 20, 30)
    runner.start()
    f = _frame_where(runner, lambda f: f.width == 20)
    arr = f.plant_id
    runner.stop()
    del runner, f
    assert arr.shape == (30, 20)
    assert int(arr.sum()) >= 0


# ─────────────────────────────────────────────────────────
# Viewer helpers that work from frames (no window needed)
# ─────────────────────────────────────────────────────────

def _visualizer():
    vis_mod = _viewer()
    if not vis_mod.RAYLIB_AVAILABLE:
        pytest.skip("raylib not installed")
    return vis_mod, vis_mod.Visualizer(1280, 720)


def test_visible_rect_samples_when_tiles_are_smaller_than_pixels():
    _, vis = _visualizer()
    world = pbg.World(4096, 4096, 1)
    vis.camera.zoom = 1.0          # 8 px per tile
    assert vis.visible_rect(world)[4] == 1
    vis.camera.zoom = 0.1          # 0.8 px per tile
    x, y, w, h, stride = vis.visible_rect(world)
    assert stride == 2
    assert w >= 1280 / 0.8 and h >= 720 / 0.8   # whole screen plus margin
    vis.camera.zoom = 0.05         # 0.4 px per tile
    assert vis.visible_rect(world)[4] == 3


def test_select_plant_at_reads_the_frame():
    _, vis = _visualizer()
    sim = populated_sim(ticks=5)
    runner = pbg.SimRunner(sim)
    runner.set_paused(True)
    runner.set_viewport(0, 0, 96, 96, 2)
    runner.start()
    f = _frame_where(runner, lambda f: f.stride == 2)
    runner.stop()
    plant = sim.plants()[0]
    px, py = plant.primary_position().x, plant.primary_position().y
    px, py = px - px % 2, py - py % 2   # a sampled tile
    owner = sim.world().cell_at(px, py).plant_id
    vis.camera.zoom = 1.0
    vis.camera.x = vis.camera.y = 0.0
    sx, sy = vis.camera.world_to_screen(px + 0.5, py + 0.5)
    assert vis.select_plant_at(int(sx), int(sy), f) == (owner or None)
    # Outside the frame selects nothing
    assert vis.select_plant_at(int(sx), int(sy), None) is None


def test_compose_detailed_image_draws_cells_with_gaps_between_plants():
    vis = _viewer()
    leaf = int(pbg.CellType.SmallLeaf)
    view = {
        "plant_id": np.array([[1, 1, 2]], dtype=np.uint64),
        "cell_type": np.array([[leaf, leaf, leaf]], dtype=np.uint8),
        "fire_ticks": np.array([[0, 0, 3]], dtype=np.uint16),
        "water": np.zeros((1, 3), dtype=np.float32),
    }
    base = vis.compose_tile_image(view, show_plants=False, show_fire=False)
    img = vis.compose_detailed_image(view, base, 6)
    assert img.shape == (6, 18, 4)
    green = np.array(vis.CELL_COLORS[leaf], dtype=np.uint8)
    bg = np.array(vis.BACKGROUND_COLOR, dtype=np.uint8)
    mid = 3
    # Plant 1 spans tiles 0-1 with no gap between them
    assert (img[mid, 5, :3] == green).all() and (img[mid, 6, :3] == green).all()
    # Gap at plant 1's outer edges and between plants 1 and 2
    assert (img[mid, 0, :3] == bg).all()
    assert (img[mid, 11, :3] == bg).all() and (img[mid, 12, :3] != green).any()
    # Plant 2's tile is on fire: blended toward orange, not plain green
    assert img[mid, 15, 0] > green[0]
