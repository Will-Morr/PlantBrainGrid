#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers_floating_point.hpp>
#include "core/resources.hpp"
#include "core/world.hpp"
#include "core/config.hpp"

using namespace pbg;
using Catch::Matchers::WithinAbs;
using Catch::Matchers::WithinRel;

// Helper to create a test plant with resources
static Plant make_test_plant(const GridCoord& pos = {50, 50}) {
    std::vector<uint8_t> genome(100, 0);
    Plant plant(1, pos, genome);
    plant.resources() = Resources{100.0f, 100.0f, 100.0f};
    return plant;
}

TEST_CASE("Leaf energy generation", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Small leaf generates energy based on light") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        // Place a small leaf
        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);

        float energy = ResourceSystem::calculate_leaf_energy(plant, world);
        float expected = cfg.small_leaf_energy_rate * world.current_light_multiplier();

        REQUIRE_THAT(energy, WithinRel(expected, 0.01f));
    }

    SECTION("Big leaf generates more energy than small leaf") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::BigLeaf, {51, 50}, world);

        float energy = ResourceSystem::calculate_leaf_energy(plant, world);
        float expected = cfg.big_leaf_energy_rate * world.current_light_multiplier();

        REQUIRE_THAT(energy, WithinRel(expected, 0.01f));
        REQUIRE(cfg.big_leaf_energy_rate > cfg.small_leaf_energy_rate);
    }

    SECTION("Disabled leaves don't generate energy") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);
        plant.toggle_cell({51, 50}, false);

        float energy = ResourceSystem::calculate_leaf_energy(plant, world);
        REQUIRE(energy == 0.0f);
    }

    SECTION("Multiple leaves stack energy") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);
        plant.place_cell(CellType::SmallLeaf, {49, 50}, world);
        plant.place_cell(CellType::SmallLeaf, {50, 51}, world);

        float energy = ResourceSystem::calculate_leaf_energy(plant, world);
        float expected = 3.0f * cfg.small_leaf_energy_rate * world.current_light_multiplier();

        REQUIRE_THAT(energy, WithinRel(expected, 0.01f));
    }
}

TEST_CASE("Root water extraction", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Root draws its full rate from a tile at or above the falloff level") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        GridCoord root_pos{51, 50};
        world.water_level(root_pos) = 80.0f;

        plant.place_cell(CellType::FiberRoot, root_pos, world);

        float extracted = ResourceSystem::calculate_root_water(plant, world);

        // No season multiplier on the draw
        REQUIRE_THAT(extracted, WithinAbs(cfg.fiber_root_water_rate, 1e-6f));
        // Calculating draws nothing
        REQUIRE(world.water_level(root_pos) == 80.0f);
    }

    SECTION("Draw falls off linearly below the falloff level") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        GridCoord root_pos{51, 50};
        world.water_level(root_pos) = 10.0f;

        plant.place_cell(CellType::FiberRoot, root_pos, world);

        float extracted = ResourceSystem::calculate_root_water(plant, world);
        REQUIRE_THAT(extracted, WithinAbs(cfg.fiber_root_water_rate * 10.0f / cfg.soil_draw_falloff_level, 1e-6f));
    }

    SECTION("Disabled roots don't extract water") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        GridCoord root_pos{51, 50};
        float initial_water = 50.0f;
        world.water_level(root_pos) = initial_water;

        plant.place_cell(CellType::FiberRoot, root_pos, world);
        plant.toggle_cell(root_pos, false);

        float extracted = ResourceSystem::calculate_root_water(plant, world);

        REQUIRE(extracted == 0.0f);
        ResourceSystem::process_tick(plant, world);
        REQUIRE(world.water_level(root_pos) == initial_water);
    }
}

TEST_CASE("Root nutrient extraction", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Root draws nutrients from its tile, which loses them") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        GridCoord root_pos{51, 50};
        float initial_nutrients = 30.0f;
        world.nutrient_level(root_pos) = initial_nutrients;

        plant.place_cell(CellType::FiberRoot, root_pos, world);

        const float expected = cfg.fiber_root_nutrient_rate * initial_nutrients / cfg.soil_draw_falloff_level;
        REQUIRE_THAT(ResourceSystem::calculate_root_nutrients(plant, world), WithinAbs(expected, 1e-6f));

        const float before = plant.resources().nutrients;
        ResourceTickResult r = ResourceSystem::process_tick(plant, world);
        REQUIRE_THAT(r.nutrients_extracted, WithinAbs(expected, 1e-6f));
        REQUIRE_THAT(world.nutrient_level(root_pos), WithinAbs(initial_nutrients - expected, 1e-5f));
        REQUIRE_THAT(plant.resources().nutrients,
                     WithinAbs(before + expected - r.nutrients_maintenance, 1e-4f));
    }
}

TEST_CASE("Maintenance costs", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Primary cell has maintenance cost") {
        auto plant = make_test_plant();

        Resources maintenance = ResourceSystem::calculate_maintenance(plant);

        REQUIRE(maintenance.energy >= cfg.primary_costs.maintain_energy);
    }

    SECTION("Leaves have water maintenance cost") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);

        Resources maintenance = ResourceSystem::calculate_maintenance(plant);

        REQUIRE(maintenance.water >= cfg.small_leaf_costs.maintain_water);

        // With the exposure cache refreshed: leaf and primary each have 3
        // exposed sides (1.5x)
        ResourceSystem::refresh_environment(plant, world);
        maintenance = ResourceSystem::calculate_maintenance(plant);
        REQUIRE_THAT(maintenance.water,
                     WithinAbs(1.5f * (cfg.small_leaf_costs.maintain_water + cfg.primary_costs.maintain_water), 1e-6f));
    }

    SECTION("Big leaves need nutrients to maintain") {
        auto plant1 = make_test_plant({40, 50});
        auto plant2 = make_test_plant({60, 50});

        world.cell_at(plant1.primary_position()).plant_id = plant1.id();
        world.cell_at(plant1.primary_position()).cell_type = CellType::Primary;
        world.cell_at(plant2.primary_position()).plant_id = plant2.id();
        world.cell_at(plant2.primary_position()).cell_type = CellType::Primary;

        plant1.place_cell(CellType::SmallLeaf, {41, 50}, world);
        plant2.place_cell(CellType::BigLeaf, {61, 50}, world);

        Resources m1 = ResourceSystem::calculate_maintenance(plant1);
        Resources m2 = ResourceSystem::calculate_maintenance(plant2);

        // BigLeaf's extra upkeep is nutrients; water follows each leaf's config
        REQUIRE(m2.nutrients > m1.nutrients);
        REQUIRE((m2.water > m1.water) ==
                (cfg.big_leaf_costs.maintain_water > cfg.small_leaf_costs.maintain_water));
    }

    SECTION("Maintenance applies even to disabled cells") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);
        Resources m1 = ResourceSystem::calculate_maintenance(plant);

        plant.toggle_cell({51, 50}, false);
        Resources m2 = ResourceSystem::calculate_maintenance(plant);

        // Maintenance should be the same whether enabled or not
        REQUIRE(m1.water == m2.water);
    }
}

TEST_CASE("Full resource tick", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Resource tick updates plant resources") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        // Add a leaf and root
        GridCoord leaf_pos{51, 50};
        GridCoord root_pos{49, 50};
        world.water_level(root_pos) = 100.0f;
        world.nutrient_level(root_pos) = 50.0f;

        plant.place_cell(CellType::SmallLeaf, leaf_pos, world);
        plant.place_cell(CellType::FiberRoot, root_pos, world);

        float initial_energy = plant.resources().energy;
        float initial_water = plant.resources().water;

        ResourceTickResult result = ResourceSystem::process_tick(plant, world);

        // Should have generated energy and extracted water
        REQUIRE(result.energy_generated > 0.0f);
        REQUIRE(result.water_extracted > 0.0f);

        // Should have paid maintenance
        REQUIRE(result.energy_maintenance > 0.0f);
        REQUIRE(result.water_maintenance > 0.0f);
    }

    SECTION("Dead plant doesn't process resources") {
        auto plant = make_test_plant();
        plant.kill();

        float initial_energy = plant.resources().energy;

        ResourceTickResult result = ResourceSystem::process_tick(plant, world);

        REQUIRE(result.energy_generated == 0.0f);
        REQUIRE(plant.resources().energy == initial_energy);
    }

    SECTION("Maintenance is deducted from resources each tick") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;
        // Start with ample resources so maintenance is the only change
        plant.resources() = Resources{1000.0f, 1000.0f, 1000.0f};

        float energy_before = plant.resources().energy;
        ResourceSystem::process_tick(plant, world);

        // Primary cell has energy maintenance cost; energy must decrease
        REQUIRE(plant.resources().energy < energy_before);
    }
}

TEST_CASE("Anther maintenance cost", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Anther cell has energy maintenance cost") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::Anther, {51, 50}, world);

        Resources maintenance = ResourceSystem::calculate_maintenance(plant);

        REQUIRE(maintenance.energy >= cfg.primary_costs.maintain_energy + cfg.anther_costs.maintain_energy);
    }

    SECTION("Anther energy maintenance matches config") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        Resources base = ResourceSystem::calculate_maintenance(plant);
        plant.place_cell(CellType::Anther, {51, 50}, world);
        Resources with_anther = ResourceSystem::calculate_maintenance(plant);

        float delta = with_anther.energy - base.energy;
        REQUIRE_THAT(delta, WithinAbs(cfg.anther_costs.maintain_energy, 0.001f));
    }
}

TEST_CASE("Bark maintenance cost", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Bark cell has no upkeep") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        Resources base = ResourceSystem::calculate_maintenance(plant);
        plant.place_cell(CellType::Bark, {51, 50}, world);
        Resources with_bark = ResourceSystem::calculate_maintenance(plant);

        float water_delta = with_bark.water - base.water;
        float nutrient_delta = with_bark.nutrients - base.nutrients;
        REQUIRE_THAT(water_delta,    WithinAbs(cfg.bark_costs.maintain_water,     0.001f));
        REQUIRE_THAT(nutrient_delta, WithinAbs(cfg.bark_costs.maintain_nutrients, 0.001f));
    }

    SECTION("Bark has no energy maintenance cost") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        Resources base = ResourceSystem::calculate_maintenance(plant);
        plant.place_cell(CellType::Bark, {51, 50}, world);
        Resources with_bark = ResourceSystem::calculate_maintenance(plant);

        REQUIRE(with_bark.energy == base.energy);
    }
}

TEST_CASE("Seasonal light affects energy", "[resources]") {
    World world(100, 100, 42);
    auto& cfg = get_config();

    SECTION("Energy varies with season") {
        auto plant = make_test_plant();
        world.cell_at(plant.primary_position()).plant_id = plant.id();
        world.cell_at(plant.primary_position()).cell_type = CellType::Primary;

        plant.place_cell(CellType::SmallLeaf, {51, 50}, world);

        // Spring
        world.set_tick(cfg.seasons[0].start_tick);
        REQUIRE(world.current_season().name == "Spring");
        float energy_spring = ResourceSystem::calculate_leaf_energy(plant, world);

        // Summer
        world.set_tick(cfg.seasons[1].start_tick);
        REQUIRE(world.current_season().name == "Summer");

        float energy_summer = ResourceSystem::calculate_leaf_energy(plant, world);

        // Leaf energy scales with the season's light multiplier
        float ratio = world.current_light_multiplier() / cfg.seasons[0].light_mult;
        REQUIRE_THAT(energy_summer, WithinRel(energy_spring * ratio, 0.01f));
    }
}
