// Leaf shading (Part E: a summed shade map) and water upkeep by exposed
// sides (Part C): the shade map and its exactness, each plant's own-shade
// cache, the exposure cache and its refresh schedule, the light view, and
// that none of it breaks determinism or save/load.

#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers_floating_point.hpp>
#include "core/simulation.hpp"
#include "core/resources.hpp"
#include "core/brain_ops.hpp"
#include "core/config.hpp"
#include "core/rng.hpp"
#include "core/thread_pool.hpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <random>
#include <string>
#include <vector>

using namespace pbg;
using Catch::Matchers::WithinAbs;

namespace {

struct ConfigGuard {
    Config saved = get_config();
    ~ConfigGuard() { get_config() = saved; }
};

// Pins leaf_shade_radius to 10 (the default before 6) for tests whose plant
// layouts and expected points were written for it.
struct Radius10 {
    ConfigGuard guard;
    Radius10() { get_config().leaf_shade_radius = 10; }
};

// HALT wherever execution starts, so brains cost nothing and do nothing
std::vector<uint8_t> halt_genome() {
    return std::vector<uint8_t>(256, OP_HALT);
}

std::vector<uint8_t> example_genome(const std::string& name) {
    std::ifstream f(std::string(EXAMPLES_DIR) + "/" + name + ".bin", std::ios::binary);
    REQUIRE(f.good());
    return {std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
}

std::vector<uint8_t> reproducer_genome() { return example_genome("reproducer"); }

// A plant on a bare World (no Simulation): primary registered in the grid
Plant make_plant(World& world, uint64_t id, GridCoord pos) {
    Plant p(id, pos, halt_genome());
    world.set_occupant(pos, id, CellType::Primary);
    p.resources() = Resources{100.0f, 100.0f, 100.0f};
    return p;
}

// Add a halting plant with ample resources; returns its id (pointers into the
// plant list move when more plants are added)
uint64_t add(Simulation& sim, GridCoord pos) {
    Plant* p = sim.add_plant(pos, halt_genome());
    REQUIRE(p != nullptr);
    p->resources() = Resources{200.0f, 200.0f, 200.0f};
    return p->id();
}

const PlantCell& cell_at(const Plant& p, GridCoord pos) {
    const PlantCell* c = p.find_cell(pos);
    REQUIRE(c != nullptr);
    return *c;
}

int manhattan(GridCoord a, GridCoord b) { return std::abs(a.x - b.x) + std::abs(a.y - b.y); }

// The shade map by definition: every leaf tile on the grid adds R - d within
// distance R (brute force over the whole map)
uint32_t brute_shade(const World& world, int32_t x, int32_t y) {
    const int r = static_cast<int>(world.shade_radius());
    uint32_t sum = 0;
    for (int32_t ty = std::max(0, y - r); ty < std::min<int32_t>(world.height(), y + r); ++ty) {
        for (int32_t tx = std::max(0, x - r); tx < std::min<int32_t>(world.width(), x + r); ++tx) {
            if (!world.cell_at(tx, ty).casts_shade()) continue;
            const int d = manhattan({x, y}, {tx, ty});
            if (d < r) sum += static_cast<uint32_t>(r - d);
        }
    }
    return sum;
}

// A leaf's shade by definition: the map's points minus those of leaves the
// same plant owns on the grid
uint32_t brute_foreign_shade(const World& world, GridCoord pos, uint64_t plant_id) {
    const int r = static_cast<int>(world.shade_radius());
    uint32_t sum = 0;
    for (int32_t ty = std::max(0, pos.y - r); ty < std::min<int32_t>(world.height(), pos.y + r); ++ty) {
        for (int32_t tx = std::max(0, pos.x - r); tx < std::min<int32_t>(world.width(), pos.x + r); ++tx) {
            const WorldCell& t = world.cell_at(tx, ty);
            if (t.plant_id == 0 || t.cell_type != CellType::BigLeaf || t.plant_id == plant_id) continue;
            const int d = manhattan(pos, {tx, ty});
            if (d < r) sum += static_cast<uint32_t>(r - d);
        }
    }
    return sum;
}

}  // namespace

TEST_CASE("A leaf casts R - d points at Manhattan distance d", "[shade]") {
    const auto& cfg = get_config();
    REQUIRE(cfg.leaf_shade_radius == 6);
    World world(80, 80, 3);
    REQUIRE(world.shade_radius() == 6);
    Plant a = make_plant(world, 1, {40, 41});
    REQUIRE(a.place_cell_free(CellType::BigLeaf, {40, 40}, world));
    // Along a row and a column
    REQUIRE(world.shade_at(40, 40) == 6);  // its own tile
    REQUIRE(world.shade_at(41, 40) == 5);
    REQUIRE(world.shade_at(43, 40) == 3);
    REQUIRE(world.shade_at(45, 40) == 1);
    REQUIRE(world.shade_at(46, 40) == 0);
    REQUIRE(world.shade_at(40, 35) == 1);
    REQUIRE(world.shade_at(40, 34) == 0);
    // Manhattan, not Chebyshev: (2, 2) away is d = 4; (3, 3) is d = 6
    REQUIRE(world.shade_at(42, 42) == 2);
    REQUIRE(world.shade_at(38, 43) == 1);
    REQUIRE(world.shade_at(43, 43) == 0);
    REQUIRE(world.shade_at(43, 42) == 1);
    // Exactly the 61 tiles with d < 6 are touched, summing to 146
    uint32_t touched = 0, total = 0;
    for (int32_t y = 0; y < 80; ++y) {
        for (int32_t x = 0; x < 80; ++x) {
            const uint16_t v = world.shade_at(x, y);
            const int d = manhattan({x, y}, {40, 40});
            REQUIRE(v == (d < 6 ? 6 - d : 0));
            touched += v > 0;
            total += v;
        }
    }
    REQUIRE(touched == 61);
    REQUIRE(total == 146);
    // Only BigLeaves cast: SmallLeaves and other cell types add nothing
    World world2(80, 80, 3);
    Plant b = make_plant(world2, 1, {40, 41});
    REQUIRE(b.place_cell_free(CellType::SmallLeaf, {40, 40}, world2));
    REQUIRE(b.place_cell_free(CellType::FiberRoot, {41, 41}, world2));
    REQUIRE(b.place_cell_free(CellType::Thorn, {39, 41}, world2));
    for (int32_t y = 0; y < 80; ++y) {
        for (int32_t x = 0; x < 80; ++x) REQUIRE(world2.shade_at(x, y) == 0);
    }
    // Removing the BigLeaf takes its points away again
    REQUIRE(a.remove_cell({40, 40}, world));
    for (int32_t y = 0; y < 80; ++y) {
        for (int32_t x = 0; x < 80; ++x) REQUIRE(world.shade_at(x, y) == 0);
    }
}

TEST_CASE("Points from several leaves add up", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    World world(60, 60, 3);
    // Three plants' leaves around (30, 30); (30, 30) itself stays empty
    world.set_occupant({31, 30}, 7, CellType::BigLeaf);    // d 1 -> 9
    world.set_occupant({30, 27}, 8, CellType::BigLeaf);    // d 3 -> 7
    world.set_occupant({25, 31}, 9, CellType::BigLeaf);    // d 6 -> 4
    world.set_occupant({30, 41}, 9, CellType::BigLeaf);    // d 11 -> 0
    world.set_occupant({29, 30}, 9, CellType::TapRoot);    // not a leaf
    world.set_occupant({30, 31}, 9, CellType::SmallLeaf);  // casts nothing
    REQUIRE(world.shade_at(30, 30) == 9 + 7 + 4);
    for (int32_t y = 15; y < 45; ++y) {
        for (int32_t x = 15; x < 45; ++x) REQUIRE(world.shade_at(x, y) == brute_shade(world, x, y));
    }
    // A leaf replaced by another plant's leaf: unchanged; by a root: gone
    world.set_occupant({31, 30}, 10, CellType::BigLeaf);
    REQUIRE(world.shade_at(30, 30) == 20);
    world.set_occupant({31, 30}, 11, CellType::SmallLeaf);
    REQUIRE(world.shade_at(30, 30) == 11);
    world.clear_occupant({30, 27});
    REQUIRE(world.shade_at(30, 30) == 4);
    REQUIRE(world.shade_mismatches(nullptr) == 0);
}

TEST_CASE("Efficiency thresholds of small and big leaves", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    const auto& cfg = get_config();
    REQUIRE(cfg.small_leaf_shade_full == 0.0f);
    REQUIRE(cfg.small_leaf_shade_zero == 20.0f);
    REQUIRE(cfg.big_leaf_shade_full == 5.0f);
    REQUIRE(cfg.big_leaf_shade_zero == 25.0f);
    struct Row { uint16_t shade; float small, big; };
    const Row rows[] = {{0, 1.0f, 1.0f}, {5, 0.75f, 1.0f}, {10, 0.5f, 0.75f},
                        {20, 0.0f, 0.25f}, {25, 0.0f, 0.0f}, {30, 0.0f, 0.0f}};
    for (const Row& row : rows) {
        INFO("shade " << row.shade);
        REQUIRE(leaf_shade_efficiency(CellType::SmallLeaf, row.shade) == row.small);
        REQUIRE(leaf_shade_efficiency(CellType::BigLeaf, row.shade) == row.big);
        REQUIRE(leaf_shade_efficiency(CellType::FiberRoot, row.shade) == 1.0f);
    }

    // The same through a real leaf: foreign BigLeaves (of a plant that
    // exists only on the grid) placed so their points on A's leaf at
    // (21, 20) sum to the wanted shade; A's own leaf adds 10 to the map if it
    // is a BigLeaf, which A ignores.
    const std::vector<std::pair<uint16_t, std::vector<GridCoord>>> setups = {
        {0, {}},
        {5, {{26, 20}}},
        {10, {{22, 20}, {21, 29}}},
        {20, {{22, 20}, {21, 21}, {21, 12}}},
        {25, {{22, 20}, {21, 21}, {21, 17}}},
        {30, {{22, 20}, {21, 21}, {21, 19}, {28, 20}}},
    };
    for (CellType type : {CellType::SmallLeaf, CellType::BigLeaf}) {
        for (const auto& [want, foreign] : setups) {
            INFO("type " << static_cast<int>(type) << " shade " << want);
            World world(60, 60, 3);
            Plant a = make_plant(world, 1, {20, 20});
            REQUIRE(a.place_cell_free(type, {21, 20}, world));
            for (const GridCoord& p : foreign) world.set_occupant(p, 99, CellType::BigLeaf);
            REQUIRE(world.shade_at(21, 20) == (type == CellType::BigLeaf ? 10 : 0) + want);
            ResourceSystem::refresh_environment(a, world);
            const PlantCell& leaf = cell_at(a, {21, 20});
            REQUIRE(leaf.shade == want);
            const float eff = leaf_shade_efficiency(type, want);
            REQUIRE(leaf.light_efficiency() == eff);
            const float rate = type == CellType::SmallLeaf ? cfg.small_leaf_energy_rate
                                                           : cfg.big_leaf_energy_rate;
            const ResourceTickResult r = ResourceSystem::process_tick(a, world);
            REQUIRE(r.energy_generated == rate * world.current_light_multiplier() * eff);
            REQUIRE(ResourceSystem::current_leaf_shade(a, world)[1] == want);
        }
    }
}

TEST_CASE("A plant never shades itself", "[shade]") {
    // Plants with few leaves (own shade summed pairwise) and many (stamped
    // onto a scratch box), alone and next to a foreign plant
    for (int leaves : {1, 5, 32, 33, 120}) {
        INFO("leaves " << leaves);
        World world(100, 80, 3);
        Plant a = make_plant(world, 1, {20, 40});
        // A snake of leaves to the right, two rows high
        int placed = 0;
        for (int32_t x = 21; placed < leaves; ++x) {
            REQUIRE(a.place_cell_free(CellType::SmallLeaf, {x, 40}, world));
            if (++placed < leaves) {
                REQUIRE(a.place_cell_free(x % 3 ? CellType::BigLeaf : CellType::SmallLeaf,
                                          {x, 41}, world));
                ++placed;
            }
        }
        ResourceSystem::refresh_environment(a, world);
        for (const PlantCell& c : a.cells()) {
            REQUIRE(c.shade == 0);
            REQUIRE(c.light_efficiency() == 1.0f);
        }
        // A foreign plant's leaves just below (BigLeaves, which cast, and
        // SmallLeaves, which do not): each of A's leaves sees exactly the
        // foreign BigLeaves' points
        Plant b = make_plant(world, 2, {20, 44});
        for (int32_t x = 21; x < 30; ++x) {
            REQUIRE(b.place_cell_free(x % 2 ? CellType::BigLeaf : CellType::SmallLeaf, {x, 44}, world));
        }
        ResourceSystem::refresh_environment(a, world);
        ResourceSystem::refresh_environment(b, world);
        bool any = false;
        for (const Plant* p : {&a, &b}) {
            for (const PlantCell& c : p->cells()) {
                if (!c.is_leaf()) continue;
                REQUIRE(c.shade == brute_foreign_shade(world, c.position, p->id()));
                any |= c.shade > 0;
            }
        }
        REQUIRE(any);
    }
}

TEST_CASE("Disabled foreign leaves still shade", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    World world(40, 40, 3);
    Plant a = make_plant(world, 1, {10, 10});
    REQUIRE(a.place_cell_free(CellType::SmallLeaf, {11, 10}, world));
    Plant b = make_plant(world, 2, {15, 10});
    REQUIRE(b.place_cell_free(CellType::BigLeaf, {14, 10}, world));
    REQUIRE(b.toggle_cell({14, 10}, false));
    ResourceSystem::refresh_environment(a, world);
    REQUIRE(cell_at(a, {11, 10}).shade == 7);
}

TEST_CASE("Shading can be disabled and the radius changed", "[shade]") {
    ConfigGuard guard;
    auto& cfg = get_config();

    cfg.leaf_shade_radius = 0;
    {
        World world(40, 40, 3);
        REQUIRE(world.shade_radius() == 0);
        Plant a = make_plant(world, 1, {10, 10});
        REQUIRE(a.place_cell_free(CellType::SmallLeaf, {11, 10}, world));
        world.set_occupant({12, 10}, 9, CellType::BigLeaf);
        REQUIRE(world.shade_at(11, 10) == 0);
        ResourceSystem::refresh_environment(a, world);
        REQUIRE(cell_at(a, {11, 10}).shade == 0);
        REQUIRE(cell_at(a, {11, 10}).light_efficiency() == 1.0f);
        REQUIRE(leaf_shade_efficiency(CellType::SmallLeaf, 50) == 1.0f);
    }

    cfg.leaf_shade_radius = 4;
    {
        World world(40, 40, 3);
        REQUIRE(world.shade_radius() == 4);
        world.set_occupant({10, 10}, 9, CellType::BigLeaf);
        REQUIRE(world.shade_at(10, 10) == 4);
        REQUIRE(world.shade_at(13, 10) == 1);
        REQUIRE(world.shade_at(14, 10) == 0);
    }

    // Values above the cap act as the cap
    cfg.leaf_shade_radius = 1000;
    REQUIRE(effective_shade_radius() == kMaxShadeRadius);
}

TEST_CASE("Changing the radius mid-run rebuilds the map", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    ConfigGuard guard;
    Simulation sim(60, 60, 5);
    const uint64_t a_id = add(sim, {10, 10});
    const uint64_t b_id = add(sim, {15, 10});
    REQUIRE(sim.find_plant(a_id)->place_cell_free(CellType::SmallLeaf, {11, 10}, sim.world()));
    REQUIRE(sim.find_plant(b_id)->place_cell_free(CellType::BigLeaf, {14, 10}, sim.world()));
    sim.advance_tick();
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 10}).shade == 7);
    get_config().leaf_shade_radius = 5;
    sim.advance_tick();
    REQUIRE(sim.world().shade_radius() == 5);
    REQUIRE(sim.world().shade_mismatches(nullptr) == 0);
    REQUIRE(sim.world().shade_at(11, 10) == 2);  // A's SmallLeaf casts nothing
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 10}).shade == 2);
    get_config().leaf_shade_radius = 0;
    sim.advance_tick();
    REQUIRE(sim.world().shade_at(11, 10) == 0);
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 10}).shade == 0);
}

TEST_CASE("Shade at the map edges", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    // Footprints are clipped at the edges; nothing wraps around
    World world(30, 20, 3);
    world.set_occupant({0, 0}, 5, CellType::BigLeaf);
    world.set_occupant({29, 19}, 6, CellType::BigLeaf);
    world.set_occupant({29, 0}, 7, CellType::BigLeaf);
    REQUIRE(world.shade_at(0, 0) == 10);
    REQUIRE(world.shade_at(9, 0) == 1);
    REQUIRE(world.shade_at(0, 9) == 1);
    REQUIRE(world.shade_at(0, 19) == 0);  // nothing from (0, 0) wraps
    REQUIRE(world.shade_at(29, 19) == 10);
    REQUIRE(world.shade_at(29, 10) == 1);
    REQUIRE(world.shade_at(29, 9) == 1);  // only (29, 0), 9 away
    for (int32_t y = 0; y < 20; ++y) {
        for (int32_t x = 0; x < 30; ++x) REQUIRE(world.shade_at(x, y) == brute_shade(world, x, y));
    }
    REQUIRE(world.shade_mismatches(nullptr) == 0);
}

TEST_CASE("The largest radius fits 16 bits", "[shade]") {
    // Every tile a leaf: the centre collects R + 2R(R^2 - 1)/3 points
    ConfigGuard guard;
    get_config().leaf_shade_radius = kMaxShadeRadius;
    const int32_t n = 2 * static_cast<int32_t>(kMaxShadeRadius) + 1;
    World world(static_cast<uint32_t>(n), static_cast<uint32_t>(n), 3);
    for (int32_t y = 0; y < n; ++y) {
        for (int32_t x = 0; x < n; ++x) world.set_occupant({x, y}, 1 + (x + y) % 3, CellType::BigLeaf);
    }
    const uint32_t r = kMaxShadeRadius;
    const uint32_t expected = r + 2 * r * (r * r - 1) / 3;
    REQUIRE(expected < 65536);
    REQUIRE(world.shade_at(n / 2, n / 2) == expected);
    ThreadPool pool(3);
    REQUIRE(world.shade_mismatches(&pool) == 0);
}

TEST_CASE("Shade view: raw points and a new SmallLeaf's light", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    Simulation sim(60, 50, 5);
    const uint64_t a_id = add(sim, {10, 10});
    const uint64_t b_id = add(sim, {15, 10});
    REQUIRE(sim.find_plant(a_id)->place_cell_free(CellType::SmallLeaf, {11, 10}, sim.world()));
    REQUIRE(sim.find_plant(b_id)->place_cell_free(CellType::BigLeaf, {14, 10}, sim.world()));
    sim.advance_tick();
    const Plant* a = sim.find_plant(a_id);
    REQUIRE(a != nullptr);

    const int32_t w = 60, h = 50;
    std::vector<uint16_t> shade(static_cast<size_t>(w) * h);
    std::vector<float> light(shade.size());
    sim.copy_shade_view(0, 0, w, h, 1, shade.data(), light.data());
    auto at = [&](int x, int y) { return static_cast<size_t>(y) * w + x; };
    for (int32_t y = 0; y < h; ++y) {
        for (int32_t x = 0; x < w; ++x) {
            REQUIRE(shade[at(x, y)] == sim.world().shade_at(x, y));
            REQUIRE(light[at(x, y)] == leaf_shade_efficiency(CellType::SmallLeaf, shade[at(x, y)]));
        }
    }
    REQUIRE(shade[at(11, 10)] == 7);  // B's BigLeaf 3 away; A's SmallLeaf casts nothing
    REQUIRE_THAT(light[at(11, 10)], WithinAbs(0.65f, 1e-6f));  // a new plant's SmallLeaf there
    REQUIRE(cell_at(*a, {11, 10}).shade == 7);  // A itself sees only B's points
    REQUIRE(shade[at(12, 10)] == 8);
    REQUIRE(light[at(50, 40)] == 1.0f);

    // Serial and parallel give identical bits; stride and clipping
    std::vector<float> serial(light.size());
    sim.world().copy_shade_view(0, 0, w, h, 1, nullptr, serial.data(), nullptr);
    REQUIRE(std::memcmp(light.data(), serial.data(), light.size() * sizeof(float)) == 0);
    std::vector<uint16_t> strided(4 * 5);
    sim.copy_shade_view(10, 10, 30, 26, 4, strided.data(), nullptr);  // 4 rows x 5 cols
    for (int r = 0; r < 4; ++r) {
        for (int c = 0; c < 5; ++c) REQUIRE(strided[r * 5 + c] == shade[at(10 + 4 * c, 10 + 4 * r)]);
    }
    std::vector<uint16_t> clipped(3 * 4, 9999);
    sim.copy_shade_view(56, 47, 70, 60, 1, clipped.data(), nullptr);  // clipped to 4 x 3
    for (int r = 0; r < 3; ++r) {
        for (int c = 0; c < 4; ++c) REQUIRE(clipped[r * 4 + c] == shade[at(56 + c, 47 + r)]);
    }
}

TEST_CASE("Water upkeep scales with exposed sides", "[exposure]") {
    const auto& cfg = get_config();
    REQUIRE(cfg.water_exposure_base == 0.75f);
    REQUIRE(cfg.water_exposure_step == 0.25f);
    const float pw = cfg.primary_costs.maintain_water;
    REQUIRE(pw == 0.05f);

    World world(40, 40, 3);
    Plant a = make_plant(world, 1, {10, 10});
    auto primary_exposed = [&] {
        ResourceSystem::refresh_environment(a, world);
        return cell_at(a, {10, 10}).exposed_sides;
    };
    auto primary_water = [&] {
        // A lone cell type's water upkeep: the plant total minus its other cells
        Resources m = ResourceSystem::calculate_maintenance(a);
        float others = 0.0f;
        for (const PlantCell& c : a.cells()) {
            if (c.position != GridCoord{10, 10}) {
                others += get_cell_costs(c.type).maintain_water * c.water_exposure_factor();
            }
        }
        return m.water - others;
    };

    // 4 exposed: a lone primary (1.75x)
    REQUIRE(primary_exposed() == 4);
    REQUIRE_THAT(primary_water(), WithinAbs(pw * 1.75f, 1e-6f));
    const ResourceTickResult r = ResourceSystem::process_tick(a, world);
    REQUIRE(r.water_maintenance == pw * (0.75f + 0.25f * 4));

    // 3: one own neighbour
    REQUIRE(a.place_cell_free(CellType::FiberRoot, {11, 10}, world));
    REQUIRE(primary_exposed() == 3);
    REQUIRE_THAT(primary_water(), WithinAbs(pw * 1.5f, 1e-6f));
    REQUIRE(cell_at(a, {11, 10}).exposed_sides == 3);

    // 2: a foreign cell counts as an occupant
    Plant b = make_plant(world, 2, {9, 10});
    REQUIRE(primary_exposed() == 2);
    REQUIRE_THAT(primary_water(), WithinAbs(pw * 1.25f, 1e-6f));

    // 1, then 0
    REQUIRE(a.place_cell_free(CellType::Anther, {10, 11}, world));
    REQUIRE(primary_exposed() == 1);
    REQUIRE_THAT(primary_water(), WithinAbs(pw * 1.0f, 1e-6f));
    REQUIRE(b.place_cell_free(CellType::Bark, {9, 9}, world));
    REQUIRE(b.place_cell_free(CellType::Bark, {10, 9}, world));
    REQUIRE(primary_exposed() == 0);
    REQUIRE_THAT(primary_water(), WithinAbs(pw * 0.75f, 1e-6f));

    // Removing a neighbour exposes the side again (after a refresh)
    REQUIRE(b.remove_cell({10, 9}, world));
    REQUIRE(primary_exposed() == 1);
}

TEST_CASE("Tiles off the map count as exposed", "[exposure]") {
    World world(20, 20, 3);
    Plant corner = make_plant(world, 1, {0, 0});
    ResourceSystem::refresh_environment(corner, world);
    REQUIRE(corner.cells()[0].exposed_sides == 4);

    Plant edge = make_plant(world, 2, {0, 10});
    REQUIRE(edge.place_cell_free(CellType::SmallLeaf, {1, 10}, world));
    ResourceSystem::refresh_environment(edge, world);
    REQUIRE(cell_at(edge, {0, 10}).exposed_sides == 3);  // left off-map, right own leaf
    REQUIRE(cell_at(edge, {1, 10}).exposed_sides == 3);

    Plant far = make_plant(world, 3, {19, 19});
    ResourceSystem::refresh_environment(far, world);
    REQUIRE(far.cells()[0].exposed_sides == 4);
}

TEST_CASE("Every cell type has a water upkeep", "[exposure]") {
    const auto& cfg = get_config();
    for (const CellCosts* c : {&cfg.primary_costs, &cfg.fiber_root_costs, &cfg.tap_root_costs,
                               &cfg.anther_costs, &cfg.fire_starter_costs, &cfg.haustorium_costs}) {
        REQUIRE(c->maintain_water == 0.05f);
    }
    // Unchanged ones
    REQUIRE(cfg.small_leaf_costs.maintain_water == 0.2f);
    REQUIRE(cfg.big_leaf_costs.maintain_water == 0.2f);
    REQUIRE(cfg.bark_costs.maintain_water == 0.01f);
    REQUIRE(cfg.thorn_costs.maintain_water == 0.01f);
    REQUIRE(cfg.store_water_costs.maintain_water == 0.02f);
}

TEST_CASE("Every change to a plant's cell list marks it dirty", "[shade][exposure]") {
    World world(40, 40, 3);
    Plant a = make_plant(world, 1, {10, 10});
    REQUIRE(a.env_dirty());  // new plants start dirty
    auto refreshed = [&] { ResourceSystem::refresh_environment(a, world); return !a.env_dirty(); };

    REQUIRE(refreshed());
    REQUIRE(a.place_cell_free(CellType::SmallLeaf, {11, 10}, world));
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());
    a.add_cell_entry(CellType::FiberRoot, {12, 10});
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());
    REQUIRE(a.remove_cell_entry({12, 10}));
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());
    REQUIRE(a.remove_cell({11, 10}, world));
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());
    a.restore_cells(std::vector<PlantCell>(a.cells()));
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());

    // Toggling is not a change to the cell list
    REQUIRE(a.place_cell_free(CellType::SmallLeaf, {11, 10}, world));
    REQUIRE(refreshed());
    REQUIRE(a.toggle_cell({11, 10}, false));
    REQUIRE_FALSE(a.env_dirty());

    // Pruning and culling go through remove_cell
    a.add_cell_entry(CellType::Bark, {30, 30});  // detached
    REQUIRE(refreshed());
    REQUIRE(a.prune_detached_cells(world) == 1);
    REQUIRE(a.env_dirty());
    REQUIRE(refreshed());
    a.advance_cell_ages();
    REQUIRE(a.cull_old_cells(1, world) == 1);
    REQUIRE(a.env_dirty());
}

TEST_CASE("A new leaf earns from the current map at its first resource tick", "[shade][exposure]") {
    Radius10 radius10;  // the layout below is built for radius 10
    const auto& cfg = get_config();
    REQUIRE(cfg.env_refresh_interval == 16);
    Simulation sim(40, 40, 5);
    const uint64_t a_id = add(sim, {10, 10});
    const uint64_t b_id = add(sim, {14, 10});
    Plant* a = nullptr;
    Plant* b = nullptr;
    // Advance to a tick where the periodic refresh is not due (it is when
    // the world tick, advanced at the start of the tick, is a multiple of 16)
    sim.advance_tick();
    while ((sim.world().tick() + 1) % 16 == 0) sim.advance_tick();
    a = sim.find_plant(a_id);
    b = sim.find_plant(b_id);
    a->resources() = Resources{100.0f, 100.0f, 100.0f};
    REQUIRE_FALSE(a->env_dirty());

    // Leaves 2 apart. The map has both at once; the cells' cached values
    // wait for upkeep
    REQUIRE(a->place_cell_free(CellType::SmallLeaf, {11, 10}, sim.world()));
    REQUIRE(b->place_cell_free(CellType::BigLeaf, {13, 10}, sim.world()));
    REQUIRE(sim.world().shade_at(11, 10) == 8);  // B's BigLeaf; A's SmallLeaf casts nothing
    REQUIRE(a->env_dirty());
    REQUIRE(cell_at(*a, {11, 10}).shade == 0);

    const float e0 = a->resources().energy;
    const float w0 = a->resources().water;
    sim.advance_tick();
    a = sim.find_plant(a_id);
    REQUIRE(a != nullptr);
    REQUIRE_FALSE(a->env_dirty());
    const PlantCell& leaf = cell_at(*a, {11, 10});
    REQUIRE(leaf.shade == 8);
    REQUIRE(leaf.exposed_sides == 3);
    REQUIRE(cell_at(*a, {10, 10}).exposed_sides == 3);

    // The first resource tick already used them: 8 points -> 0.6
    const float light = sim.world().current_light_multiplier();
    REQUIRE_THAT(a->resources().energy - e0,
                 WithinAbs(cfg.small_leaf_energy_rate * light * 0.6f - cfg.primary_costs.maintain_energy, 1e-4f));
    const float water_upkeep = cfg.small_leaf_costs.maintain_water * 1.5f +
                               cfg.primary_costs.maintain_water * 1.5f;
    REQUIRE_THAT(a->resources().water - w0,
                 WithinAbs(cfg.primary_water_rate - water_upkeep, 1e-4f));
}

TEST_CASE("A neighbour's new leaf shades from the next upkeep on", "[shade]") {
    Radius10 radius10;  // the layout below is built for radius 10
    // The map is always current, so shading has no staleness: B's leaf,
    // placed between ticks, already shades A in the next tick, whatever A's
    // exposure schedule
    Simulation sim(40, 60, 5);
    const uint64_t a_id = add(sim, {10, 37});
    const uint64_t b_id = add(sim, {15, 37});
    REQUIRE(sim.find_plant(a_id)->place_cell_free(CellType::SmallLeaf, {11, 37}, sim.world()));
    for (int t = 0; t < 5; ++t) sim.advance_tick();
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 37}).shade == 0);
    REQUIRE_FALSE(sim.find_plant(a_id)->env_dirty());

    REQUIRE(sim.find_plant(b_id)->place_cell_free(CellType::BigLeaf, {14, 37}, sim.world()));
    sim.advance_tick();
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 37}).shade == 7);
    REQUIRE(cell_at(*sim.find_plant(b_id), {14, 37}).shade == 0);  // A's SmallLeaf casts nothing
    // And stops at once when it is removed
    REQUIRE(sim.find_plant(b_id)->remove_cell({14, 37}, sim.world()));
    sim.advance_tick();
    REQUIRE(cell_at(*sim.find_plant(a_id), {11, 37}).shade == 0);
}

TEST_CASE("Every plant refreshes its exposure in the same tick, a soil-step tick", "[exposure]") {
    // The periodic refresh runs for every plant in the tick whose world tick
    // is a multiple of env_refresh_interval, wherever the plant is; that is
    // also a soil-step tick (16 is a multiple of soil_update_interval 8).
    // Observed through a neighbour's cell appearing next to the primary.
    const auto& cfg = get_config();
    REQUIRE(cfg.env_refresh_interval == 16);
    REQUIRE(cfg.env_refresh_interval % cfg.soil_update_interval == 0);
    for (int32_t y : {3, 15, 16, 31, 47, 200}) {
        INFO("y=" << y);
        Simulation sim(30, 220, 5);
        const uint64_t a_id = add(sim, {10, y});
        const uint64_t b_id = add(sim, {12, y});
        for (int t = 0; t < 1 + y % 7; ++t) sim.advance_tick();
        REQUIRE(cell_at(*sim.find_plant(a_id), {10, y}).exposed_sides == 4);
        REQUIRE(sim.find_plant(b_id)->place_cell_free(CellType::Bark, {11, y}, sim.world()));
        while (cell_at(*sim.find_plant(a_id), {10, y}).exposed_sides == 4) {
            REQUIRE(sim.tick() < 40);
            sim.advance_tick();
        }
        REQUIRE(sim.world().tick() % 16 == 0);
        REQUIRE(sim.world().tick() == sim.tick());
        REQUIRE(sim.world().soil_step_due());
    }
}

TEST_CASE("env_refresh_interval below 1 refreshes exposure every tick", "[exposure]") {
    ConfigGuard guard;
    get_config().env_refresh_interval = 0;
    Simulation sim(40, 40, 5);
    const uint64_t a_id = add(sim, {10, 10});
    const uint64_t b_id = add(sim, {12, 10});
    sim.advance_tick();
    REQUIRE(sim.find_plant(b_id)->place_cell_free(CellType::Bark, {11, 10}, sim.world()));
    sim.advance_tick();
    REQUIRE(cell_at(*sim.find_plant(a_id), {10, 10}).exposed_sides == 3);
}

namespace {

// A dense lattice of reproducer and bigleaf_reproducer founders (leaves 2
// tiles from their neighbours'; only BigLeaves cast shade) plus random
// auto-spawned plants (random genomes place every
// cell type, thorns and fire starters included), so shading, exposure,
// displacement, thorn and fire damage and frequent cell list changes all
// happen.
void setup_dense(Simulation& sim) {
    const auto small = reproducer_genome();
    const auto big = example_genome("bigleaf_reproducer");
    for (int y = 4; y < 60; y += 4) {
        for (int x = 4; x < 60; x += 4) {
            Plant* p = sim.add_plant({x, y}, (x + y) % 8 ? small : big);
            REQUIRE(p != nullptr);
            p->resources() = Resources{300.0f, 200.0f, 100.0f};
        }
    }
    sim.enable_auto_spawn(true, 260);
}

bool any_shaded_leaf(const Simulation& sim) {
    for (const Plant& p : sim.plants()) {
        for (const PlantCell& c : p.cells()) {
            if (c.is_leaf() && c.shade > 0) return true;
        }
    }
    return false;
}

// Every living plant's leaves: cached shade = map minus own leaves (by
// definition, from the grid), right after a tick's upkeep... checked against
// current_leaf_shade, which the next upkeep would charge
void check_leaf_shade(const Simulation& sim) {
    for (const Plant& p : sim.plants()) {
        if (!p.is_alive()) continue;
        const auto now = ResourceSystem::current_leaf_shade(p, sim.world());
        for (size_t k = 0; k < p.cells().size(); ++k) {
            const PlantCell& c = p.cells()[k];
            if (!c.is_leaf()) continue;
            REQUIRE(now[k] == static_cast<int32_t>(brute_foreign_shade(sim.world(), c.position, p.id())));
        }
    }
}

}  // namespace

TEST_CASE("The shade map stays exact through long randomized runs", "[shade][threads]") {
    // Fire (set on random cells every tick), thorns, displacement, deaths,
    // old age, germination: after each, the map must equal a from-scratch
    // rebuild, on any number of threads, and the runs must agree
    ConfigGuard guard;
    get_config().fire_water_threshold = 1e9f;  // anything burns
    get_config().max_cell_age = 120;           // cells die of old age too
    auto run = [](unsigned threads) {
        Simulation sim(64, 64, 17);
        sim.set_thread_count(threads);
        setup_dense(sim);
        std::vector<uint64_t> hashes;
        uint64_t fires = 0;
        size_t deaths = 0;
        bool shaded = false;
        sim.on_plant_death([&](const Plant&) { ++deaths; });
        for (int t = 0; t < 400; ++t) {
            // A few fires on plant cells, chosen from the state (deterministic)
            Rng rng(rng_key(17, sim.tick(), RngPurpose::Spawn, 99));
            for (int k = 0; k < 3 && !sim.plants().empty(); ++k) {
                const Plant& p = sim.plants()[rng.below(static_cast<uint32_t>(sim.plants().size()))];
                sim.world().ignite(p.cells()[rng.below(static_cast<uint32_t>(p.cells().size()))].position);
                ++fires;
            }
            sim.advance_tick();
            hashes.push_back(sim.state_hash());
            if (t % 50 == 49) {
                INFO("threads " << threads << " tick " << sim.tick());
                REQUIRE(sim.world().shade_mismatches(&sim.thread_pool()) == 0);
                check_leaf_shade(sim);
                shaded |= any_shaded_leaf(sim);
            }
        }
        REQUIRE(sim.world().shade_mismatches(nullptr) == 0);
        REQUIRE(fires > 0);
        REQUIRE(deaths > 50);
        REQUIRE(shaded);
        return hashes;
    };
    const auto one = run(1);
    REQUIRE(run(3) == one);
    REQUIRE(run(8) == one);
}

TEST_CASE("Shading and exposure give identical results on any number of threads", "[shade][exposure][threads]") {
    auto run = [](unsigned threads) {
        Simulation sim(64, 64, 11);
        sim.set_thread_count(threads);
        setup_dense(sim);
        std::vector<uint64_t> hashes;
        bool shaded = false;
        for (int t = 0; t < 160; ++t) {
            sim.advance_tick();
            hashes.push_back(sim.state_hash());
            shaded |= any_shaded_leaf(sim);
        }
        REQUIRE(shaded);
        return hashes;
    };
    const auto one = run(1);
    REQUIRE(run(3) == one);
    REQUIRE(run(8) == one);
}

TEST_CASE("Save, load and continue matches an uninterrupted run with shaded plants", "[shade][exposure][serialization][determinism]") {
    const std::string path =
        (std::filesystem::temp_directory_path() / "pbg_env_save_test.bin").string();
    Simulation sim(64, 64, 11);
    setup_dense(sim);

    // Run to a tick mid-interval with shaded leaves and some plant whose
    // cache is dirty (it changed its cells this tick)
    auto any_dirty = [&] {
        for (const Plant& p : sim.plants()) if (p.env_dirty()) return true;
        return false;
    };
    int guard = 0;
    do {
        sim.advance_tick();
        REQUIRE(++guard < 2000);
    } while (sim.tick() < 60 || sim.tick() % 16 == 0 || !any_dirty() || !any_shaded_leaf(sim));

    REQUIRE(sim.save_state(path));
    Simulation loaded(8, 8, 1);
    loaded.set_thread_count(3);
    loaded.load_state(path);
    loaded.enable_auto_spawn(true, 260);  // a setting, not saved state
    std::remove(path.c_str());
    REQUIRE(loaded.state_hash() == sim.state_hash());

    // Cached values came back as saved; the map was rebuilt identically
    for (size_t i = 0; i < sim.plants().size(); ++i) {
        const Plant& p = sim.plants()[i];
        const Plant& q = loaded.plants()[i];
        REQUIRE(p.env_dirty() == q.env_dirty());
        for (size_t c = 0; c < p.cells().size(); ++c) {
            REQUIRE(p.cells()[c].shade == q.cells()[c].shade);
            REQUIRE(p.cells()[c].exposed_sides == q.cells()[c].exposed_sides);
        }
    }
    REQUIRE(loaded.world().shade_radius() == sim.world().shade_radius());
    REQUIRE(std::memcmp(loaded.world().shade_points(), sim.world().shade_points(),
                        sim.world().tile_count() * sizeof(uint16_t)) == 0);

    for (int t = 0; t < 150; ++t) {
        sim.advance_tick();
        loaded.advance_tick();
        INFO("tick " << sim.tick());
        REQUIRE(loaded.state_hash() == sim.state_hash());
    }
    REQUIRE(loaded.world().shade_mismatches(nullptr) == 0);
}

namespace {

// Rewrites a version 4 save as version 3, the layout of the nearest-leaf
// shading rule: per cell u8 shade_distance (here `distance`) instead of the
// u16 shade; everything else is the same
std::vector<char> v4_to_v3(const std::vector<char>& bytes, uint8_t distance) {
    std::vector<char> out;
    size_t at = 0;
    auto copy = [&](size_t n) { out.insert(out.end(), bytes.begin() + at, bytes.begin() + at + n); at += n; };
    auto peek = [&](auto v) { std::memcpy(&v, &bytes[at], sizeof(v)); return v; };
    copy(40 + 8);
    const uint64_t fires = peek(uint64_t{});
    copy(8 + fires * 11);
    const uint64_t plants = peek(uint64_t{});
    copy(8);
    for (uint64_t i = 0; i < plants; ++i) {
        copy(8 + 4 + 4 + 1 + 8 + 12);
        const uint32_t cells = peek(uint32_t{});
        copy(4);
        for (uint32_t c = 0; c < cells; ++c) {
            copy(1 + 4 + 4 + 1 + 8);
            at += 2;  // u16 shade
            out.push_back(static_cast<char>(distance));
            copy(1);  // exposed_sides
        }
        for (int g = 0; g < 2; ++g) { const uint64_t n = peek(uint64_t{}); copy(8 + n); }
        copy(2 + 1 + 1);  // ip, last_register, env_dirty
    }
    copy(bytes.size() - at);  // seeds, soil
    const uint32_t v3 = 3;
    std::memcpy(&out[4], &v3, sizeof(v3));
    return out;
}

}  // namespace

TEST_CASE("Version 3 saves load with every plant dirty and the map rebuilt", "[shade][serialization]") {
    const std::string dir = std::filesystem::temp_directory_path().string();
    const std::string v4 = dir + "/pbg_env_v4_test.bin";
    const std::string v3 = dir + "/pbg_env_v3_test.bin";
    Simulation sim(64, 64, 11);
    setup_dense(sim);
    for (int t = 0; t < 70; ++t) sim.advance_tick();
    REQUIRE(any_shaded_leaf(sim));
    REQUIRE(sim.save_state(v4));
    {
        std::ifstream f(v4, std::ios::binary);
        std::vector<char> bytes{std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
        REQUIRE(bytes[4] == 4);
        const std::vector<char> old = v4_to_v3(bytes, 3);
        std::ofstream o(v3, std::ios::binary | std::ios::trunc);
        o.write(old.data(), static_cast<std::streamsize>(old.size()));
    }

    Simulation a(8, 8, 1);  // from the version 3 file
    a.load_state(v3);
    Simulation b(8, 8, 1);  // from the version 4 file, then every plant dirty
    b.load_state(v4);
    std::remove(v3.c_str());
    std::remove(v4.c_str());
    REQUIRE(a.plants().size() == sim.plants().size());
    REQUIRE(a.world().shade_mismatches(nullptr) == 0);
    REQUIRE(std::memcmp(a.world().shade_points(), sim.world().shade_points(),
                        sim.world().tile_count() * sizeof(uint16_t)) == 0);
    for (size_t i = 0; i < a.plants().size(); ++i) {
        const Plant& p = a.plants()[i];
        REQUIRE(p.env_dirty());
        for (size_t c = 0; c < p.cells().size(); ++c) {
            REQUIRE(p.cells()[c].exposed_sides == sim.plants()[i].cells()[c].exposed_sides);
            REQUIRE(p.cells()[c].shade == 0);  // the old distance is not used
        }
        b.find_plant(p.id())->set_env_dirty(true);
    }
    a.enable_auto_spawn(true, 260);
    b.enable_auto_spawn(true, 260);
    for (int t = 0; t < 40; ++t) {
        a.advance_tick();
        b.advance_tick();
        REQUIRE(a.state_hash() == b.state_hash());
    }
    REQUIRE(any_shaded_leaf(a));
    REQUIRE(a.world().shade_mismatches(nullptr) == 0);
}

TEST_CASE("Version 1 saves load with every plant dirty", "[shade][serialization]") {
    const std::string path =
        (std::filesystem::temp_directory_path() / "pbg_env_v1_test.bin").string();
    {
        std::ofstream f(path, std::ios::binary);
        auto put = [&](auto v) { f.write(reinterpret_cast<const char*>(&v), sizeof(v)); };
        put(uint32_t{0x50424753}); put(uint32_t{1});
        put(uint64_t{5}); put(uint64_t{3});
        put(uint32_t{32}); put(uint32_t{32}); put(uint64_t{5});
        put(uint64_t{1});
        put(uint64_t{2}); put(int32_t{10}); put(int32_t{10}); put(true); put(uint64_t{0});
        put(50.0f); put(50.0f); put(50.0f);
        const std::vector<uint8_t> genome = halt_genome();
        for (int k = 0; k < 2; ++k) {
            put(uint64_t{genome.size()});
            f.write(reinterpret_cast<const char*>(genome.data()), static_cast<std::streamsize>(genome.size()));
        }
    }
    Simulation sim(8, 8, 1);
    sim.load_state(path);
    std::remove(path.c_str());
    REQUIRE(sim.plants().size() == 1);
    REQUIRE(sim.plants()[0].env_dirty());
    sim.advance_tick();
    REQUIRE_FALSE(sim.plants()[0].env_dirty());
    REQUIRE(sim.plants()[0].cells()[0].exposed_sides == 4);
}
