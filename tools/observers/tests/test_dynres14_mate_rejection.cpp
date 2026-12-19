// Standalone check for the archived release's fatal seed shortfall rule.
#include "core/brain_ops.hpp"
#include "core/simulation.hpp"

#include <algorithm>
#include <cassert>
#include <iterator>
#include <vector>

using namespace pbg;

int main() {
    Simulation sim(110, 50, 1);
    sim.set_thread_count(1);
    std::vector<uint8_t> genome(1024, OP_HALT);
    const uint8_t program[] = {OP_MATE_BY_SIZE, 63, 200,
                               OP_LAUNCH_SEED, 0, 255, 1, 1, 1, 0, 0, 0};
    std::copy(std::begin(program), std::end(program), genome.begin() + NUM_REGISTERS);
    Plant* mother = sim.add_plant({20, 20}, genome);
    assert(mother);
    const auto mother_id = mother->id();
    mother->resources() = Resources{15.0f, 250.0f, 250.0f};

    Plant* father = sim.add_plant({60, 20}, std::vector<uint8_t>(1024, OP_HALT));
    assert(father);
    father->resources() = Resources{250.0f, 250.0f, 250.0f};
    assert(father->place_cell(CellType::Anther, {60, 21}, sim.world()));

    bool saw_mother_die = false;
    sim.on_plant_death([&](const Plant& plant) {
        if (plant.id() == mother_id) {
            const auto& search = plant.brain().mate_search();
            assert(search.criteria.size() == 1);
            assert(search.selected_mate_id == 0);
            saw_mother_die = true;
        }
    });
    const auto stats = sim.advance_tick();
    assert(stats.seeds_discarded == 1);
    assert(stats.seeds_launched == 0);
    assert(saw_mother_die);
}
