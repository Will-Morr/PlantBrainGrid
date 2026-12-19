#include <catch2/catch_test_macros.hpp>

#include "core/brain_ops.hpp"
#include "core/config.hpp"
#include "core/simulation.hpp"

#include <algorithm>
#include <initializer_list>
#include <vector>

using namespace pbg;

namespace {

const GridCoord mother_position{20, 20};

struct MateFixture {
    Config previous_config = get_config();
    Simulation sim{110, 50, 1};
    std::vector<Seed> emitted;

    explicit MateFixture(float distance_bias = 1.0f) {
        auto& config = get_config();
        config.max_mate_distance = 32.0f;
        config.max_mate_search_radius = 64.0f;
        config.mate_distance_bias = distance_bias;
        config.mate_selection_noise = 0.0f;
        sim.set_thread_count(1);
        sim.on_seed_launch([this](const Seed& seed) { emitted.push_back(seed); });
    }

    ~MateFixture() { get_config() = previous_config; }

    Plant& add(GridCoord position, const std::vector<uint8_t>& genome) {
        Plant* plant = sim.add_plant(position, genome);
        REQUIRE(plant);
        plant->resources() = Resources{250.0f, 250.0f, 250.0f};
        return *plant;
    }

    uint64_t add_father(int distance, bool larger = false) {
        GridCoord position{mother_position.x + distance, mother_position.y};
        Plant& plant = add(position, std::vector<uint8_t>(1024, OP_HALT));
        REQUIRE(plant.place_cell(CellType::Anther, {position.x, position.y + 1}, sim.world()));
        if (larger) {
            REQUIRE(plant.place_cell(CellType::Bark, {position.x, position.y - 1}, sim.world()));
        }
        return plant.id();
    }
};

void put(std::vector<uint8_t>& genome, size_t ip, std::initializer_list<uint8_t> bytes) {
    std::copy(bytes.begin(), bytes.end(), genome.begin() + ip);
}

}  // namespace

TEST_CASE("S17 mate preference expires at the next VM execution", "[reproduction][mate_preferences]") {
    MateFixture fixture;
    std::vector<uint8_t> genome(1024, OP_HALT);
    put(genome, NUM_REGISTERS, {OP_JUMP, 0x6F, 0x02});
    put(genome, 0x026F, {OP_MATE_BY_SIZE, 255, 207, OP_HALT, OP_JUMP, 0x57, 0x03});
    put(genome, 0x0357, {OP_LAUNCH_SEED, 0, 100, 1, 1, 1, 0, 0, 0, OP_HALT});

    const auto mother_id = fixture.add(mother_position, genome).id();
    const auto nearby_id = fixture.add_father(10);
    fixture.add_father(20, true);

    REQUIRE(fixture.sim.advance_tick().seeds_launched == 0);
    const auto& previous = fixture.sim.find_plant(mother_id)->brain().mate_search();
    REQUIRE(previous.criteria.size() == 1);
    REQUIRE(previous.criteria.front().magnitude == 207);
    REQUIRE(previous.max_distance == 255.0f);
    REQUIRE(previous.selected_mate_id == 0);

    REQUIRE(fixture.sim.advance_tick().seeds_launched == 1);
    const auto& current = fixture.sim.find_plant(mother_id)->brain().mate_search();
    REQUIRE(current.criteria.empty());
    REQUIRE(current.max_distance == 0.0f);
    REQUIRE(current.selected_mate_id == nearby_id);
    REQUIRE(fixture.emitted.front().father_id == nearby_id);

    REQUIRE(fixture.sim.advance_tick().seeds_launched == 0);
    REQUIRE(fixture.sim.find_plant(mother_id)->brain().mate_search().selected_mate_id == 0);
}

TEST_CASE("S13 criterion after launch applies before seed emission", "[reproduction][mate_preferences]") {
    MateFixture fixture(0.0f);
    std::vector<uint8_t> genome(1024, OP_HALT);
    put(genome, NUM_REGISTERS, {OP_JUMP, 0x57, 0x03});
    put(genome, 0x0357, {OP_LAUNCH_SEED, 0, 100, 1, 1, 1, 0, 0, 0});
    put(genome, 0x0360, {OP_NOP, OP_NOP, OP_NOP, OP_NOP, OP_MATE_BY_DISTANCE, 93, 40, OP_HALT});

    const auto mother_id = fixture.add(mother_position, genome).id();
    const auto far_id = fixture.add_father(20);
    const auto near_id = fixture.add_father(10);
    REQUIRE(far_id < near_id);  // A tie without the explicit criterion goes to the smaller ID.

    REQUIRE(fixture.sim.advance_tick().seeds_launched == 1);
    const auto& search = fixture.sim.find_plant(mother_id)->brain().mate_search();
    REQUIRE(search.criteria.size() == 1);
    REQUIRE(search.criteria.front().type == MATE_CRIT_DISTANCE);
    REQUIRE(search.selected_mate_id == near_id);
    REQUIRE(fixture.emitted.front().father_id == near_id);
}

TEST_CASE("Zero mate scoring weight still supplies a radius", "[reproduction][mate_preferences]") {
    uint8_t radius = 45;
    int father_distance = 45;
    bool expect_outcross = true;

    SECTION("Candidate exactly on the explicit radius is eligible") {}
    SECTION("A radius below the floor preserves local eligibility") {
        radius = 1;
        father_distance = 32;
    }
    SECTION("A radius beyond the cap cannot extend eligibility") {
        radius = 255;
        father_distance = 65;
        expect_outcross = false;
    }

    MateFixture fixture;
    std::vector<uint8_t> genome(1024, OP_HALT);
    put(genome, NUM_REGISTERS, {OP_MATE_BY_SIZE, radius, 0,
                               OP_LAUNCH_SEED, 0, 100, 1, 1, 1, 0, 0, 0, OP_HALT});
    const auto mother_id = fixture.add(mother_position, genome).id();
    const auto father_id = fixture.add_father(father_distance);

    REQUIRE(fixture.sim.advance_tick().seeds_launched == 1);
    const auto& search = fixture.sim.find_plant(mother_id)->brain().mate_search();
    REQUIRE(search.criteria.front().magnitude == 0);
    REQUIRE(search.selected_mate_id == (expect_outcross ? father_id : 0));
    REQUIRE(fixture.emitted.front().father_id == (expect_outcross ? father_id : mother_id));
}

TEST_CASE("Mate search needs at least one viable queued seed", "[reproduction][mate_preferences]") {
    bool later_viable = false;
    SECTION("A paid but nonviable seed does not start a search") {}
    SECTION("An affordable viable seed after a paid small seed starts the search") {
        later_viable = true;
    }

    MateFixture fixture;
    std::vector<uint8_t> genome(1024, OP_HALT);
    put(genome, NUM_REGISTERS, {OP_MATE_BY_SIZE, 63, 200,
                               OP_LAUNCH_SEED, 0, 0, 1, 1, 1, 0, 0, 0});
    if (later_viable) {
        put(genome, NUM_REGISTERS + 12, {OP_LAUNCH_SEED, 0, 100, 1, 1, 1, 0, 0, 0});
    }
    const auto mother_id = fixture.add(mother_position, genome).id();
    const auto father_id = fixture.add_father(40);

    const auto stats = fixture.sim.advance_tick();
    REQUIRE(stats.seeds_discarded == 1);
    REQUIRE(stats.seeds_launched == (later_viable ? 1 : 0));
    if (later_viable) {
        REQUIRE(fixture.emitted.front().father_id == father_id);
    }
    const auto* mother = fixture.sim.find_plant(mother_id);
    REQUIRE(mother);
    REQUIRE(mother->brain().mate_search().selected_mate_id == (later_viable ? father_id : 0));
}
