"""Leaf shading and water exposure through the Python bindings."""

import pytest

try:
    import _plantbraingrid as pbg
    import numpy as np
    BINDINGS_AVAILABLE = True
except ImportError:
    BINDINGS_AVAILABLE = False

pytestmark = pytest.mark.skipif(not BINDINGS_AVAILABLE, reason="C++ bindings not built")

HALT = 0x01  # OP_HALT


def halting_plant(sim, x, y):
    p = sim.add_plant(pbg.GridCoord(x, y), [HALT] * 256)
    p.resources().energy = 200.0
    p.resources().water = 200.0
    p.resources().nutrients = 200.0
    return p.id()


def test_config_fields():
    cfg = pbg.get_config()
    for name in ("leaf_shade_radius", "leaf_shade_near_radius", "small_leaf_shade_near",
                 "small_leaf_shade_far", "big_leaf_shade_near", "big_leaf_shade_far",
                 "small_leaf_shade_full", "small_leaf_shade_zero", "big_leaf_shade_full",
                 "big_leaf_shade_zero", "leaf_min_efficiency"):
        assert hasattr(cfg, name)
    assert cfg.water_exposure_base == pytest.approx(0.75)
    assert cfg.water_exposure_step == pytest.approx(0.25)
    assert cfg.env_refresh_interval == 16
    assert not hasattr(cfg, "env_refresh_band_rows")
    assert cfg.primary_costs.maintain_water == pytest.approx(0.05)
    assert pbg.MAX_SHADE_RADIUS == 40


def eff(shade, full, zero, floor):
    return max(floor, min(1.0, max(0.0, 1.0 - (shade - full) / (zero - full))))


def test_leaf_shade_efficiency():
    cfg = pbg.get_config()
    small, big = pbg.CellType.SmallLeaf, pbg.CellType.BigLeaf
    floor = cfg.leaf_min_efficiency
    for shade in (0, 5, 10, 25, 40, 60, 200):
        assert pbg.leaf_shade_efficiency(small, shade) == pytest.approx(
            eff(shade, cfg.small_leaf_shade_full, cfg.small_leaf_shade_zero, floor))
        assert pbg.leaf_shade_efficiency(big, shade) == pytest.approx(
            eff(shade, cfg.big_leaf_shade_full, cfg.big_leaf_shade_zero, floor))
    assert pbg.leaf_shade_efficiency(small, 1000) == pytest.approx(floor)
    assert pbg.leaf_shade_efficiency(pbg.CellType.FiberRoot, 40) == 1.0


def test_cell_cache_and_shade_map():
    sim = pbg.Simulation(40, 30, 3)
    a = halting_plant(sim, 10, 10)
    b = halting_plant(sim, 15, 10)
    w = sim.world()
    cfg = pbg.get_config()
    near = cfg.big_leaf_shade_near  # two BigLeaves 3 apart, within the near radius
    assert cfg.leaf_shade_near_radius >= 3
    assert sim.find_plant(a).place_cell(pbg.CellType.BigLeaf, pbg.GridCoord(11, 10), w)
    assert sim.find_plant(b).place_cell(pbg.CellType.BigLeaf, pbg.GridCoord(14, 10), w)
    assert sim.find_plant(a).env_dirty()
    # The map is current at once
    assert w.shade_at(11, 10) == 2 * near
    assert w.shade_radius() == cfg.leaf_shade_radius
    sim.advance_tick()

    pa = sim.find_plant(a)
    assert not pa.env_dirty()
    leaf = next(c for c in pa.cells() if c.type == pbg.CellType.BigLeaf)
    assert leaf.shade == near                 # B's leaf; A's own excluded
    assert leaf.light_efficiency == pytest.approx(pbg.leaf_shade_efficiency(pbg.CellType.BigLeaf, near))
    assert leaf.exposed_sides == 3
    primary = next(c for c in pa.cells() if c.type == pbg.CellType.Primary)
    assert primary.shade == 0
    assert primary.light_efficiency == 1.0
    assert primary.exposed_sides == 3
    assert list(pbg.ResourceSystem.current_leaf_shade(pa, w)) == [-1, near]

    view = w.view(0, 0, 40, 30)
    shade, light = view["shade"], view["light"]
    assert shade.dtype == np.uint16 and shade.shape == (30, 40)
    assert light.dtype == np.float32 and light.shape == (30, 40)
    assert shade[10, 11] == 2 * near
    assert shade[25, 35] == 0
    expect = np.vectorize(lambda v: pbg.leaf_shade_efficiency(pbg.CellType.SmallLeaf, float(v)))(shade)
    assert np.allclose(light, expect)
    terrain = w.terrain_view(5, 5, 20, 10)
    assert np.array_equal(terrain["light"], light[5:15, 5:25])
    assert np.array_equal(terrain["shade"], shade[5:15, 5:25])
    assert np.array_equal(terrain["water"], view["water"][5:15, 5:25])
    assert np.array_equal(terrain["water_supply"], view["water_supply"][5:15, 5:25])
    assert w.shade_mismatches() == 0
    table = sim.leaf_table()
    assert sorted(table["shade"].tolist()) == [near, near]
    assert sorted(zip(table["x"].tolist(), table["y"].tolist())) == [(11, 10), (14, 10)]
    assert sorted(table["plant_id"].tolist()) == sorted([a, b])
    assert np.allclose(table["efficiency"], pbg.leaf_shade_efficiency(pbg.CellType.BigLeaf, near))
    # The parallel copy matches per-tile reads
    for (y, x) in [(0, 0), (10, 11), (29, 39), (17, 4)]:
        cell = w.cell_at(x, y)
        assert view["water"][y, x] == cell.water_level
        assert view["water_supply"][y, x] == w.water_supply_at(x, y)
        assert view["plant_id"][y, x] == cell.plant_id
        assert view["shade"][y, x] == w.shade_at(x, y)


def test_soil_config_and_bark_costs():
    cfg = pbg.get_config()
    assert cfg.soil_capacity == pytest.approx(100.0)
    assert cfg.soil_refill_falloff_level == pytest.approx(75.0)
    assert cfg.bark_costs.build_nutrients == 0.0
    assert cfg.bark_costs.maintain_nutrients == 0.0


def test_cell_at_reads_and_writes_soil_through_to_the_world():
    sim = pbg.Simulation(20, 16, 4)
    w = sim.world()
    tile = w.cell_at(3, 5)
    assert tile.water_level == pytest.approx(w.water_level_at(3, 5)) and tile.water_level > 0
    tile.water_level = 12.5
    tile.nutrient_level = 250.0  # no upper bound on the stock
    assert w.water_level_at(3, 5) == 12.5
    assert w.nutrient_level_at(3, 5) == 250.0
    assert w.cell_at(pbg.GridCoord(3, 5)).water_level == 12.5
    w.set_water_level(3, 5, 7.0)
    assert tile.water_level == 7.0  # a live view, not a copy
    view = w.view(0, 0, 20, 16)
    assert view["water"][5, 3] == 7.0
    assert view["nutrients"][5, 3] == 250.0
    w.set_nutrient_level(4, 5, 1.0)
    assert w.terrain_view(0, 0, 20, 16)["nutrients"][5, 4] == 1.0

    pid = halting_plant(sim, 3, 5)
    assert tile.is_occupied() and tile.plant_id == pid
    assert tile.cell_type == pbg.CellType.Primary
    assert (tile.x, tile.y) == (3, 5)
    with pytest.raises(IndexError):
        w.cell_at(20, 0)
    with pytest.raises(IndexError):
        w.water_level_at(0, 16)


def test_tile_view_keeps_the_world_alive():
    world = pbg.World(10, 10, 1)
    tile = world.cell_at(2, 2)
    del world
    import gc
    gc.collect()
    tile.water_level = 3.0
    assert tile.water_level == 3.0


def test_dead_plant_returns_water_and_nutrients():
    sim = pbg.Simulation(30, 30, 2)
    pid = halting_plant(sim, 10, 10)
    p = sim.find_plant(pid)
    assert p.place_cell(pbg.CellType.Bark, pbg.GridCoord(11, 10), sim.world())
    w = sim.world()
    for x in (10, 11):
        w.set_water_level(x, 10, 0.0)
        w.set_nutrient_level(x, 10, 0.0)
    p = sim.find_plant(pid)
    water, nutrients = p.resources().water, p.resources().nutrients
    p.kill()
    sim.remove_dead_plants()
    assert sim.plant_count() == 0
    for x in (10, 11):
        assert w.water_level_at(x, 10) == pytest.approx(water / 2)
        assert w.nutrient_level_at(x, 10) == pytest.approx(nutrients / 2)
