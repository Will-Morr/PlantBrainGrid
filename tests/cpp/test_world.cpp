#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers_floating_point.hpp>
#include "core/world.hpp"
#include "core/config.hpp"

using namespace pbg;
using Catch::Matchers::WithinAbs;

TEST_CASE("World construction", "[world]") {
    SECTION("Creates grid with correct dimensions") {
        World world(100, 200, 42);
        REQUIRE(world.width() == 100);
        REQUIRE(world.height() == 200);
        REQUIRE(world.seed() == 42);
        REQUIRE(world.tick() == 0);
    }

    SECTION("All cells are initialized") {
        World world(50, 50, 123);
        for (int32_t y = 0; y < 50; ++y) {
            for (int32_t x = 0; x < 50; ++x) {
                const WorldCell& cell = world.cell_at(x, y);
                REQUIRE(world.water_level(x, y) >= 0.0f);
                REQUIRE(world.nutrient_level(x, y) >= 0.0f);
                REQUIRE(cell.fire_ticks == 0);
                REQUIRE_FALSE(cell.is_occupied());
            }
        }
    }
}

TEST_CASE("World bounds checking", "[world]") {
    World world(100, 100, 42);

    SECTION("in_bounds returns true for valid coordinates") {
        REQUIRE(world.in_bounds(0, 0));
        REQUIRE(world.in_bounds(99, 99));
        REQUIRE(world.in_bounds(50, 50));
        REQUIRE(world.in_bounds(GridCoord{25, 75}));
    }

    SECTION("in_bounds returns false for invalid coordinates") {
        REQUIRE_FALSE(world.in_bounds(-1, 0));
        REQUIRE_FALSE(world.in_bounds(0, -1));
        REQUIRE_FALSE(world.in_bounds(100, 0));
        REQUIRE_FALSE(world.in_bounds(0, 100));
        REQUIRE_FALSE(world.in_bounds(GridCoord{-5, 50}));
    }

    SECTION("cell_at throws for out of bounds") {
        REQUIRE_THROWS(world.cell_at(-1, 0));
        REQUIRE_THROWS(world.cell_at(100, 0));
        REQUIRE_THROWS(world.cell_at(GridCoord{0, 100}));
    }
}

TEST_CASE("World terrain generation", "[world]") {
    SECTION("Same seed produces identical terrain") {
        World w1(100, 100, 12345);
        World w2(100, 100, 12345);

        for (int32_t y = 0; y < 100; y += 10) {
            for (int32_t x = 0; x < 100; x += 10) {
                REQUIRE(w1.water_supply_at(x, y) == w2.water_supply_at(x, y));
                REQUIRE(w1.nutrient_supply_at(x, y) == w2.nutrient_supply_at(x, y));
            }
        }
    }

    SECTION("Different seeds produce different terrain") {
        World w1(100, 100, 100);
        World w2(100, 100, 200);

        int differences = 0;
        for (int32_t y = 0; y < 100; y += 5) {
            for (int32_t x = 0; x < 100; x += 5) {
                if (w1.water_supply_at(x, y) != w2.water_supply_at(x, y)) {
                    ++differences;
                }
            }
        }
        REQUIRE(differences > 100);  // Most cells should differ
    }

    SECTION("Terrain has variation") {
        // Terrain features are wide (perlin scales ~0.01), so sample enough
        // of the world to span several of them.
        constexpr int32_t kSize = 256;
        World world(kSize, kSize, 42);

        float min_water = 1e9f, max_water = -1e9f;
        float min_nutrient = 1e9f, max_nutrient = -1e9f;

        for (int32_t y = 0; y < kSize; ++y) {
            for (int32_t x = 0; x < kSize; ++x) {
                min_water = std::min(min_water, world.water_supply_at(x, y));
                max_water = std::max(max_water, world.water_supply_at(x, y));
                min_nutrient = std::min(min_nutrient, world.nutrient_supply_at(x, y));
                max_nutrient = std::max(max_nutrient, world.nutrient_supply_at(x, y));
            }
        }

        // supply = scale * (base + amplitude * perlin[-1,1]), water rescaled
        // below water_min
        const auto& cfg = get_config();
        REQUIRE(max_water - min_water > 1.5f * cfg.water_supply_scale);
        REQUIRE(max_nutrient - min_nutrient > 1.0f * cfg.nutrient_supply_scale);
    }

    SECTION("Water below water_min is rescaled so the driest tile is dry") {
        World world(100, 100, 42);
        float min_water = 1e9f;
        for (int32_t y = 0; y < 100; ++y)
            for (int32_t x = 0; x < 100; ++x)
                min_water = std::min(min_water, world.water_supply_at(x, y));
        REQUIRE(min_water == 0.0f);
    }

    SECTION("regenerate_terrain restores initial state") {
        World world(50, 50, 999);

        // Store original values
        float orig_supply = world.water_supply_at(25, 25);
        float orig_water = world.water_level(25, 25);
        float orig_nutrient = world.nutrient_level(25, 25);

        // Modify cell
        world.water_level(25, 25) = 3.0f;
        world.nutrient_level(25, 25) = 4.0f;

        // Regenerate
        world.regenerate_terrain();

        REQUIRE(world.water_supply_at(25, 25) == orig_supply);
        REQUIRE(world.water_level(25, 25) == orig_water);
        REQUIRE(world.nutrient_level(25, 25) == orig_nutrient);
    }
}

TEST_CASE("World seasons", "[world]") {
    World world(10, 10, 42);
    const auto& cfg = get_config();

    SECTION("Starts in first season (Spring)") {
        REQUIRE(world.current_season_index() == 0);
        REQUIRE(world.current_light_multiplier() == cfg.seasons[0].light_mult);
        REQUIRE(world.current_water_multiplier() == cfg.seasons[0].water_mult);
        REQUIRE(world.current_nutrient_multiplier() == cfg.seasons[0].nutrient_mult);
    }

    SECTION("Season changes at correct tick boundaries") {
        // Advance to Summer (tick 200)
        for (uint32_t i = 0; i < 200; ++i) {
            world.advance_tick();
        }
        REQUIRE(world.current_season_index() == 1);
        REQUIRE(world.current_light_multiplier() == cfg.seasons[1].light_mult);

        // Advance to Winter (tick 400)
        for (uint32_t i = 0; i < 200; ++i) {
            world.advance_tick();
        }
        REQUIRE(world.current_season_index() == 2);
        REQUIRE(world.current_light_multiplier() == cfg.seasons[2].light_mult);
    }

    SECTION("Seasons cycle after full period") {
        // Advance full cycle (600 ticks) to return to Spring
        for (uint32_t i = 0; i < cfg.season_cycle_length; ++i) {
            world.advance_tick();
        }
        REQUIRE(world.current_season_index() == 0);
        REQUIRE(world.current_light_multiplier() == cfg.seasons[0].light_mult);
    }

    SECTION("light follows the season") {
        float spring_light = world.current_light_multiplier();
        // Advance to Summer for a different light value
        for (uint32_t i = 0; i < 200; ++i) {
            world.advance_tick();
        }
        REQUIRE(world.current_season().name == "Summer");
        REQUIRE(world.current_light_multiplier() == get_config().seasons[1].light_mult);
        REQUIRE(world.current_light_multiplier() != spring_light);
    }
}

TEST_CASE("World fire system", "[world]") {
    // Use custom config for fire tests
    auto& cfg = get_config();
    uint16_t orig_spread = cfg.fire_spread_ticks;
    uint16_t orig_destroy = cfg.fire_destroy_ticks;
    float orig_threshold = cfg.fire_water_threshold;

    cfg.fire_spread_ticks = 2;
    cfg.fire_destroy_ticks = 5;
    cfg.fire_water_threshold = 100.0f;

    World world(20, 20, 42);

    SECTION("ignite starts fire") {
        GridCoord pos{10, 10};
        world.water_level(pos) = 0.0f;  // Ensure it can ignite
        world.cell_at(pos).plant_id = 1;
        world.cell_at(pos).cell_type = CellType::SmallLeaf;

        REQUIRE_FALSE(world.cell_at(pos).is_on_fire());
        world.ignite(pos);
        REQUIRE(world.cell_at(pos).is_on_fire());
        REQUIRE(world.cell_at(pos).fire_ticks == cfg.fire_destroy_ticks);
    }

    SECTION("wet cells don't ignite") {
        GridCoord pos{10, 10};
        world.water_level(pos) = 150.0f;  // Above threshold
        world.cell_at(pos).plant_id = 1;
        world.cell_at(pos).cell_type = CellType::SmallLeaf;

        world.ignite(pos);
        REQUIRE_FALSE(world.cell_at(pos).is_on_fire());
    }

    SECTION("fire decrements each tick") {
        GridCoord pos{10, 10};
        world.water_level(pos) = 0.0f;
        world.cell_at(pos).plant_id = 1;
        world.cell_at(pos).cell_type = CellType::SmallLeaf;
        world.ignite(pos);

        uint16_t initial_ticks = world.cell_at(pos).fire_ticks;
        world.update_fire();

        REQUIRE(world.cell_at(pos).fire_ticks == initial_ticks - 1);
    }

    SECTION("fire spreads to occupied neighbors after spread_ticks") {
        GridCoord center{10, 10};
        GridCoord right{11, 10};
        GridCoord left{9, 10};

        // Place fake occupants on center and neighbors so fire can spread there
        world.cell_at(center).plant_id = 1; world.cell_at(center).cell_type = CellType::SmallLeaf;
        world.cell_at(right).plant_id = 1;  world.cell_at(right).cell_type = CellType::SmallLeaf;
        world.cell_at(left).plant_id = 1;   world.cell_at(left).cell_type = CellType::SmallLeaf;

        // Ensure center and neighbors can burn
        world.water_level(center) = 0.0f;
        world.water_level(right) = 0.0f;
        world.water_level(left) = 0.0f;

        world.ignite(center);

        // Before spread_ticks, neighbors shouldn't be on fire
        for (uint16_t i = 0; i < cfg.fire_spread_ticks - 1; ++i) {
            world.update_fire();
        }
        REQUIRE_FALSE(world.cell_at(right).is_on_fire());

        // After spread_ticks, occupied neighbors should ignite
        world.update_fire();
        REQUIRE(world.cell_at(right).is_on_fire());
        REQUIRE(world.cell_at(left).is_on_fire());
    }

    SECTION("fire does not spread to empty (unoccupied) neighbors") {
        GridCoord center{10, 10};
        GridCoord right{11, 10};

        // center has an occupant so it can ignite; right is empty
        world.cell_at(center).plant_id = 1;
        world.cell_at(center).cell_type = CellType::SmallLeaf;
        world.water_level(center) = 0.0f;
        world.water_level(right) = 0.0f;

        world.ignite(center);

        for (uint16_t i = 0; i < cfg.fire_spread_ticks + 2; ++i) {
            world.update_fire();
        }
        REQUIRE_FALSE(world.cell_at(right).is_on_fire());
    }

    SECTION("fire does not spread to fireproof neighbors") {
        GridCoord center{10, 10};
        GridCoord right{11, 10};

        world.cell_at(center).plant_id = 1; world.cell_at(center).cell_type = CellType::SmallLeaf;
        world.cell_at(right).plant_id = 1;  world.cell_at(right).cell_type = CellType::Bark;

        world.water_level(center) = 0.0f;
        world.water_level(right) = 0.0f;

        world.ignite(center);

        for (uint16_t i = 0; i < cfg.fire_spread_ticks + 2; ++i) {
            world.update_fire();
        }
        REQUIRE_FALSE(world.cell_at(right).is_on_fire());
    }

    SECTION("bark cannot be ignited directly, so it never relays fire") {
        // A FireStarter ignites its neighbours directly. Bark beside it must
        // not catch fire and pass it to the leaf behind it.
        GridCoord bark{10, 10};
        GridCoord leaf{9, 10};
        world.cell_at(bark).plant_id = 1; world.cell_at(bark).cell_type = CellType::Bark;
        world.cell_at(leaf).plant_id = 1; world.cell_at(leaf).cell_type = CellType::SmallLeaf;
        world.water_level(bark) = 0.0f;
        world.water_level(leaf) = 0.0f;

        world.ignite(bark);
        REQUIRE_FALSE(world.cell_at(bark).is_on_fire());
        for (uint16_t i = 0; i < cfg.fire_destroy_ticks + 2; ++i) {
            world.update_fire();
        }
        REQUIRE_FALSE(world.cell_at(leaf).is_on_fire());
    }

    SECTION("fire burns out after destroy_ticks") {
        GridCoord pos{10, 10};
        world.water_level(pos) = 0.0f;
        world.cell_at(pos).plant_id = 1;
        world.cell_at(pos).cell_type = CellType::SmallLeaf;

        world.ignite(pos);

        for (uint16_t i = 0; i < cfg.fire_destroy_ticks; ++i) {
            REQUIRE(world.cell_at(pos).is_on_fire());
            world.update_fire();
        }
        REQUIRE_FALSE(world.cell_at(pos).is_on_fire());
    }

    SECTION("out of bounds ignite is safe") {
        REQUIRE_NOTHROW(world.ignite({-1, -1}));
        REQUIRE_NOTHROW(world.ignite({100, 100}));
    }

    // Restore original config
    cfg.fire_spread_ticks = orig_spread;
    cfg.fire_destroy_ticks = orig_destroy;
    cfg.fire_water_threshold = orig_threshold;
}

TEST_CASE("World tick advancement", "[world]") {
    World world(10, 10, 42);

    SECTION("advance_tick increments tick counter") {
        REQUIRE(world.tick() == 0);
        world.advance_tick();
        REQUIRE(world.tick() == 1);
        world.advance_tick();
        world.advance_tick();
        REQUIRE(world.tick() == 3);
    }
}
