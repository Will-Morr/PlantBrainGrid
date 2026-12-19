"""Detailed VM traces join queued actions with their native resolver results."""

import _plantbraingrid as pbg
import pytest

PLACE, REMOVE, TOGGLE, LAUNCH = 0x60, 0x63, 0x62, 0x89
BARK = int(pbg.CellType.Bark)


def add(sim, x, program, energy=100):
    memory = [0] * 8 + program + [1]
    plant = sim.add_plant(pbg.GridCoord(x, 8), memory + [1] * (1024 - len(memory)))
    plant.resources().energy = energy
    plant.resources().water = plant.resources().nutrients = 100
    plant.brain().enable_tracing(True, detailed=True)
    return plant.id()


def results(sim, pid):
    return sim.find_plant(pid).brain().last_trace()["action_results"]


def test_actual_placement_renewal_duplicate_and_toggle_order():
    sim = pbg.Simulation(20, 20, 64)
    sim.set_thread_count(1)
    pid = add(sim, 8, [PLACE, BARK, 1, 0, PLACE, BARK, 1, 0, PLACE, BARK, 0, 0,
                       TOGGLE, 1, 0, 0, PLACE, BARK, 4, 0])
    sim.advance_tick()
    rows = results(sim, pid)
    assert [r["status"] for r in rows] == ["placed", "duplicate_tile", "own_cell", "no_cell", "rejected"]
    assert [r["build_cost_fraction"] for r in rows] == pytest.approx([1, 0, .3, 0, .3])
    assert [r["placement_batch_paid"] for r in rows] == [True, True, True, None, True]
    assert sim.world().cell_at(9, 8).plant_id == pid
    assert sim.world().cell_at(8, 8).cell_type == pbg.CellType.Primary


def test_conflict_can_charge_later_duplicate_placement_without_committing_a_cell():
    sim = pbg.Simulation(20, 20, 64)
    sim.set_thread_count(2)
    left = add(sim, 7, [REMOVE, 1, 0, PLACE, BARK, 1, 0])
    right = add(sim, 9, [PLACE, BARK, 255, 0])
    sim.advance_tick()
    assert [(r["status"], r["build_cost_fraction"], r["placement_batch_paid"])
            for r in results(sim, left)] == [("conflict", 0, True), ("duplicate_tile", 1, True)]
    assert [(r["status"], r["build_cost_fraction"]) for r in results(sim, right)] == [("conflict", 1)]
    assert sim.world().cell_at(8, 8).plant_id == 0


def test_seed_viability_and_actual_emission_are_joined_in_order():
    sim = pbg.Simulation(20, 20, 64)
    sim.set_thread_count(1)
    def launch(energy):
        return [LAUNCH, 0, energy, 0, 0, 5, 1, 0, 1]
    pid = add(sim, 8, launch(0) + launch(50))
    launched = []
    sim.on_seed_launch(lambda s: launched.append((s.mother_id, s.father_id)))
    sim.advance_tick()
    assert launched == [(pid, pid)]
    assert [(r["status"], r["father_id"]) for r in results(sim, pid)] == [
        ("seed_unviable", pid), ("seed_launched", pid)]


def test_fatal_seed_and_placement_results_available_at_death_callback():
    sim = pbg.Simulation(20, 20, 64)
    sim.set_thread_count(1)
    mother = add(sim, 6, [LAUNCH, 0, 255, 0, 0, 15, 1, 0, 1,
                         LAUNCH, 0, 32, 0, 0, 5, 1, 0, 1], energy=10)
    builder = add(sim, 13, [PLACE, BARK, 1, 0], energy=2)
    deaths = {}
    sim.on_plant_death(lambda plant: deaths.update({
        plant.id(): plant.brain().last_trace()["action_results"]
    }))
    sim.advance_tick()
    assert [r["status"] for r in deaths[mother]] == ["seed_unaffordable", "not_processed"]
    assert deaths[builder] == [{"status": "placed", "build_cost_fraction": 1,
                                "placement_batch_paid": False, "father_id": 0}]
    assert sim.world().cell_at(14, 8).plant_id == 0
