"""Snapshot trait maps count plants and color their complete occupied footprint."""

import numpy as np
import _plantbraingrid as pbg

from tools.generate_overview import plant_type_composition


def test_leaf_and_root_categories_cover_every_cell_of_the_owner():
    sim = pbg.Simulation(35, 12, 64)
    sim.set_thread_count(1)
    world = sim.world()
    genome = [1] * 1024
    traits = [
        (),
        (pbg.CellType.SmallLeaf, pbg.CellType.FiberRoot),
        (pbg.CellType.BigLeaf, pbg.CellType.TapRoot),
        (pbg.CellType.SmallLeaf, pbg.CellType.BigLeaf, pbg.CellType.FiberRoot, pbg.CellType.TapRoot),
        (pbg.CellType.TapRoot,),
    ]
    footprints = []
    for i, kinds in enumerate(traits):
        x, y = 3 + i * 6, 5
        origin = pbg.GridCoord(x, y)
        plant = sim.add_plant(origin, genome)
        plant.resources().energy = 300
        plant.resources().water = 300
        plant.resources().nutrients = 300

        neighbors = [(x + 1, y), (x - 1, y), (x, y - 1), (x, y + 1)]
        for kind, (cell_x, cell_y) in zip(kinds, neighbors):
            cell = pbg.GridCoord(cell_x, cell_y)
            assert plant.place_cell(kind, cell, world)
            if i == 3 and kind in (pbg.CellType.BigLeaf, pbg.CellType.FiberRoot):
                assert plant.toggle_cell(cell, False)
        footprints.append([(x, y), *neighbors[:len(kinds)]])

    maps, counts = plant_type_composition(sim)
    expected = np.zeros((2, 12, 35), dtype=np.uint8)
    for cells, leaf, root in zip(footprints, [1, 2, 3, 4, 1], [1, 2, 3, 4, 3]):
        for x, y in cells:
            expected[:, y, x] = [leaf, root]

    np.testing.assert_array_equal(maps, expected)
    np.testing.assert_array_equal(counts, [[0, 2, 1, 1, 1], [0, 1, 1, 2, 1]])
