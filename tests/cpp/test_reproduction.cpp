#include <catch2/catch_test_macros.hpp>
#include "core/reproduction.hpp"
#include "core/brain_ops.hpp"
#include "core/world.hpp"
#include "core/config.hpp"
#include <cmath>
#include <unordered_set>

using namespace pbg;

static Plant make_test_plant(uint64_t id, const GridCoord& pos) {
    std::vector<uint8_t> genome(256);
    for (size_t i = 0; i < genome.size(); ++i) {
        genome[i] = static_cast<uint8_t>(i * id);  // Different genome per plant
    }
    Plant plant(id, pos, genome);
    plant.resources() = Resources{1000.0f, 1000.0f, 1000.0f};
    return plant;
}

TEST_CASE("Genome recombination", "[reproduction]") {
    Rng rng(42);

    // Set both active and inactive to same value per parent so the
    // random active/inactive pick doesn't affect these method-focused tests.
    std::vector<uint8_t> mother_active(100, 0xAA);
    std::vector<uint8_t> mother_inactive(100, 0xAA);
    std::vector<uint8_t> father_active(100, 0x55);
    std::vector<uint8_t> father_inactive(100, 0x55);

    SECTION("Mother75 biases toward mother's genome") {
        auto result = ReproductionSystem::recombine_genomes(
            mother_active, mother_inactive, father_active, father_inactive,
            RecombinationMethod::Mother75, rng);

        int mother_count = 0;
        for (auto byte : result.active) {
            if (byte == 0xAA) ++mother_count;
        }
        REQUIRE(mother_count > 60);
        REQUIRE(mother_count < 100);
    }

    SECTION("Father75 biases toward father's genome") {
        auto result = ReproductionSystem::recombine_genomes(
            mother_active, mother_inactive, father_active, father_inactive,
            RecombinationMethod::Father75, rng);

        int father_count = 0;
        for (auto byte : result.active) {
            if (byte == 0x55) ++father_count;
        }
        REQUIRE(father_count > 60);
        REQUIRE(father_count < 100);
    }

    SECTION("Alternating alternates bytes") {
        auto result = ReproductionSystem::recombine_genomes(
            mother_active, mother_inactive, father_active, father_inactive,
            RecombinationMethod::Alternating, rng);

        for (size_t i = 0; i < 100; ++i) {
            if (i % 2 == 0) {
                REQUIRE(result.active[i] == 0xAA);
            } else {
                REQUIRE(result.active[i] == 0x55);
            }
        }
    }

    SECTION("RandomMix produces mixed result") {
        auto result = ReproductionSystem::recombine_genomes(
            mother_active, mother_inactive, father_active, father_inactive,
            RecombinationMethod::RandomMix, rng);

        int mother_count = 0, father_count = 0;
        for (auto byte : result.active) {
            if (byte == 0xAA) ++mother_count;
            if (byte == 0x55) ++father_count;
        }
        REQUIRE(mother_count > 0);
        REQUIRE(father_count > 0);
    }

    SECTION("Mother75 favors mother") {
        int mother_total = 0, father_total = 0;

        for (int trial = 0; trial < 10; ++trial) {
            auto result = ReproductionSystem::recombine_genomes(
                mother_active, mother_inactive, father_active, father_inactive,
                RecombinationMethod::Mother75, rng);

            for (auto byte : result.active) {
                if (byte == 0xAA) ++mother_total;
                if (byte == 0x55) ++father_total;
            }
        }
        REQUIRE(mother_total > father_total * 2);
    }

    SECTION("Inactive brain gets the non-selected parent byte") {
        auto result = ReproductionSystem::recombine_genomes(
            mother_active, mother_inactive, father_active, father_inactive,
            RecombinationMethod::Alternating, rng);

        // Alternating: even→mother active, odd→father active
        // So inactive should be the opposite parent's contribution
        for (size_t i = 0; i < 100; ++i) {
            if (i % 2 == 0) {
                REQUIRE(result.active[i] == 0xAA);
                REQUIRE(result.inactive[i] == 0x55);
            } else {
                REQUIRE(result.active[i] == 0x55);
                REQUIRE(result.inactive[i] == 0xAA);
            }
        }
    }

    SECTION("All parent genes are preserved in child") {
        // With distinct active/inactive per parent, every byte from both
        // parents appears in either the child's active or inactive brain.
        std::vector<uint8_t> m_active(100, 0x11);
        std::vector<uint8_t> m_inactive(100, 0x22);
        std::vector<uint8_t> f_active(100, 0x33);
        std::vector<uint8_t> f_inactive(100, 0x44);

        auto result = ReproductionSystem::recombine_genomes(
            m_active, m_inactive, f_active, f_inactive,
            RecombinationMethod::RandomMix, rng);

        for (size_t i = 0; i < 100; ++i) {
            // One of active/inactive comes from mother, other from father
            uint8_t a = result.active[i];
            uint8_t b = result.inactive[i];
            // a and b should be one mother byte and one father byte
            bool a_from_mother = (a == 0x11 || a == 0x22);
            bool a_from_father = (a == 0x33 || a == 0x44);
            bool b_from_mother = (b == 0x11 || b == 0x22);
            bool b_from_father = (b == 0x33 || b == 0x44);
            // One from each parent
            REQUIRE(((a_from_mother && b_from_father) ||
                     (a_from_father && b_from_mother)));
        }
    }
}

TEST_CASE("Mutation application", "[reproduction]") {
    Rng rng(42);

    SECTION("Zero mutation rate still applies one block mutation") {
        // Per-byte mutations are suppressed, but a block mutation always
        // fires: either random bytes or a copy from elsewhere in the genome.
        // Either way the changed bytes form one block of at most
        // mutation_block_max_size bytes. (A copy onto itself, or random bytes
        // equal to the old ones, can leave the genome unchanged, so check over
        // many seeds.)
        const auto& cfg = get_config();
        std::vector<uint8_t> original(100);
        for (size_t i = 0; i < original.size(); ++i) original[i] = static_cast<uint8_t>(i * 7);

        int changed_runs = 0;
        for (uint64_t k = 0; k < 50; ++k) {
            Rng r(k);
            std::vector<uint8_t> genome = original;
            ReproductionSystem::apply_mutations(genome, 0.0f, r);

            size_t first = genome.size(), last = 0;
            for (size_t i = 0; i < genome.size(); ++i) {
                if (genome[i] != original[i]) {
                    first = std::min(first, i);
                    last = i;
                }
            }
            if (first == genome.size()) continue;
            ++changed_runs;
            REQUIRE(last - first + 1 <= cfg.mutation_block_max_size);
        }
        REQUIRE(changed_runs >= 45);
    }

    SECTION("High mutation rate changes genome") {
        std::vector<uint8_t> genome(100, 42);
        std::vector<uint8_t> original = genome;

        ReproductionSystem::apply_mutations(genome, 1.0f, rng);

        // Most bytes should have changed
        int changes = 0;
        for (size_t i = 0; i < 100; ++i) {
            if (genome[i] != original[i]) ++changes;
        }
        REQUIRE(changes > 50);
    }

    SECTION("Mutations stay within bounds") {
        std::vector<uint8_t> genome(100, 128);

        ReproductionSystem::apply_mutations(genome, 1.0f, rng);

        for (auto byte : genome) {
            REQUIRE(byte >= 0);
            REQUIRE(byte <= 255);
        }
    }
}

TEST_CASE("Seed creation", "[reproduction]") {
    Rng rng(42);
    World world(100, 100, 42);
    auto mother = make_test_plant(1, {50, 50});
    auto father = make_test_plant(2, {60, 60});

    SECTION("Seed creation deducts resources") {
        QueuedAction::SeedParams params;
        params.recomb_method = RecombinationMethod::RandomMix;
        params.energy = 100;  // Scaled value
        params.water = 50;
        params.nutrients = 25;
        params.launch_power = 10;
        params.dx = 1;
        params.dy = 0;
        params.placement_mode = SeedPlacementMode::Exact;

        float initial_energy = mother.resources().energy;

        auto seed = ReproductionSystem::create_seed(mother, father, params, rng);

        REQUIRE(seed.has_value());
        REQUIRE(mother.resources().energy < initial_energy);
    }

    SECTION("A seed too poor to survive its first tick is not made") {
        // The mother still pays what she can; no seed comes back.
        mother.resources() = Resources{5.0f, 40.0f, 30.0f};

        QueuedAction::SeedParams params;
        params.energy = 100;
        params.water = 50;
        params.nutrients = 25;
        params.launch_power = 10;  // more than her 5 energy: nothing left for the seed
        params.recomb_method = RecombinationMethod::RandomMix;

        auto seed = ReproductionSystem::create_seed(mother, father, params, rng);
        REQUIRE_FALSE(seed.has_value());
        REQUIRE(mother.resources().energy == 0.0f);
        REQUIRE(mother.resources().water < 40.0f);       // charged as before
        REQUIRE(mother.resources().nutrients < 30.0f);
    }

    SECTION("Seeds at the viability threshold are made") {
        const auto& cfg = get_config();
        const float min_energy = ReproductionSystem::min_viable_seed_energy();
        REQUIRE(min_energy == cfg.primary_costs.maintain_energy);
        mother.resources() = Resources{100.0f, 100.0f, 100.0f};

        QueuedAction::SeedParams params{};
        params.recomb_method = RecombinationMethod::RandomMix;
        params.launch_power = 1;
        // Smallest energy byte whose scaled value reaches the threshold
        params.energy = static_cast<uint8_t>(std::ceil(min_energy * cfg.resource_sense_scale));
        auto seed = ReproductionSystem::create_seed(mother, father, params, rng);
        REQUIRE(seed.has_value());
        REQUIRE(seed->energy >= min_energy);

        params.energy = 0;
        REQUIRE_FALSE(ReproductionSystem::create_seed(mother, father, params, rng).has_value());
    }

    SECTION("seed_energy_for predicts the seed's energy") {
        QueuedAction::SeedParams params{};
        params.energy = 255;
        params.launch_power = 30;
        const auto& cfg = get_config();
        REQUIRE(ReproductionSystem::seed_energy_for(params, 20.0f) == 0.0f);
        REQUIRE(ReproductionSystem::seed_energy_for(params, 1000.0f) ==
                255.0f / cfg.resource_sense_scale);
        REQUIRE(ReproductionSystem::seed_energy_for(params, 31.0f) == 1.0f);
    }
}

TEST_CASE("Seed germination", "[reproduction]") {
    World world(100, 100, 42);

    SECTION("Seed germinates on empty tile") {
        Seed seed;
        seed.genome = std::vector<uint8_t>(100, 0);
        seed.energy = 50.0f;
        seed.water = 30.0f;
        seed.nutrients = 20.0f;
        seed.position = {50, 50};
        seed.in_flight = false;

        auto plant = ReproductionSystem::try_germinate(seed, 1, world);

        REQUIRE(plant.has_value());
        REQUIRE(plant->primary_position() == seed.position);
        REQUIRE(plant->resources().energy == seed.energy);
    }

    SECTION("Seed fails to germinate on occupied tile") {
        // Create occupying plant
        std::vector<uint8_t> genome(100, 0);
        Plant blocker(1, {50, 50}, genome);
        world.cell_at(50, 50).plant_id = blocker.id();
        world.cell_at(50, 50).cell_type = CellType::Primary;

        Seed seed;
        seed.genome = std::vector<uint8_t>(100, 0);
        seed.position = {50, 50};
        seed.in_flight = false;

        auto plant = ReproductionSystem::try_germinate(seed, 2, world);

        REQUIRE_FALSE(plant.has_value());
    }

    SECTION("Seed fails to germinate out of bounds") {
        Seed seed;
        seed.genome = std::vector<uint8_t>(100, 0);
        seed.position = {-10, -10};
        seed.in_flight = false;

        auto plant = ReproductionSystem::try_germinate(seed, 1, world);

        REQUIRE_FALSE(plant.has_value());
    }

    SECTION("Seed fails to germinate on fire") {
        // Set up an occupied cell so it can be ignited
        world.cell_at(50, 50).plant_id = 1;
        world.cell_at(50, 50).cell_type = CellType::SmallLeaf;
        world.cell_at(50, 50).water_level = 0.0f;
        world.ignite({50, 50});

        // Remove the occupant so the seed could theoretically germinate
        // (simulating the plant having been burned away but fire still active)
        world.cell_at(50, 50).plant_id = 0;

        Seed seed;
        seed.genome = std::vector<uint8_t>(100, 0);
        seed.position = {50, 50};
        seed.in_flight = false;

        auto plant = ReproductionSystem::try_germinate(seed, 1, world);

        REQUIRE_FALSE(plant.has_value());
    }
}

// Helper: create a plant and give it an Anther cell via a world.
static Plant make_plant_with_anther(uint64_t id, const GridCoord& pos, World& world) {
    auto plant = make_test_plant(id, pos);
    world.cell_at(pos).plant_id = id;
    world.cell_at(pos).cell_type = CellType::Primary;
    GridCoord anther_pos{pos.x + 1, pos.y};
    plant.place_cell(CellType::Anther, anther_pos, world);
    return plant;
}

TEST_CASE("Mate selection", "[reproduction]") {
    Rng rng(42);

    SECTION("Selects mate within distance") {
        World world(200, 200, 42);
        auto mother     = make_test_plant(1, {50, 50});
        auto candidate1 = make_plant_with_anther(2, {55, 50}, world);  // Distance 5
        auto candidate2 = make_plant_with_anther(3, {100, 100}, world); // Distance ~70

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(candidate1));
        all_plants.push_back(std::move(candidate2));

        MateSearchState search;
        search.max_distance = 20.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        // Should select candidate1 (within range), not candidate2 (out of range)
        REQUIRE(selected == 2);
    }

    SECTION("Returns 0 with no valid mates") {
        auto mother = make_test_plant(1, {50, 50});

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        REQUIRE(selected == 0);
    }

    SECTION("Distance criterion favors closer mates") {
        World world(200, 200, 42);
        auto mother = make_test_plant(1, {50, 50});
        auto close  = make_plant_with_anther(2, {52, 50}, world);  // Distance 2
        auto far    = make_plant_with_anther(3, {60, 50}, world);  // Distance 10

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(close));
        all_plants.push_back(std::move(far));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_DISTANCE, 10});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        REQUIRE(selected == 2);  // Should select closer mate
    }

    SECTION("Default distance bias favors closer mates without explicit criterion") {
        auto& cfg = get_config();
        float orig_bias = cfg.mate_distance_bias;
        float orig_noise = cfg.mate_selection_noise;
        cfg.mate_distance_bias = 1.0f;
        cfg.mate_selection_noise = 0.0f;  // Disable noise for deterministic test

        World world(200, 200, 42);
        auto mother = make_test_plant(1, {50, 50});
        auto close  = make_plant_with_anther(2, {52, 50}, world);  // Distance 2
        auto far    = make_plant_with_anther(3, {70, 50}, world);  // Distance 20

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(close));
        all_plants.push_back(std::move(far));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        // Closer plant selected purely due to default distance bias
        REQUIRE(selected == 2);

        cfg.mate_distance_bias = orig_bias;
        cfg.mate_selection_noise = orig_noise;
    }
}

TEST_CASE("Anther gate in mate selection", "[reproduction]") {
    Rng rng(42);

    SECTION("Plant without anther cannot be selected as mate") {
        auto mother = make_test_plant(1, {50, 50});
        auto no_anther = make_test_plant(2, {55, 50});   // no anther cell

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(no_anther));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        REQUIRE(selected == 0);  // No eligible mate
    }

    SECTION("Plant with anther can be selected as mate") {
        World world(100, 100, 42);
        auto mother = make_test_plant(1, {50, 50});
        auto with_anther = make_test_plant(2, {55, 50});

        // Register with world and add an anther cell
        world.cell_at(with_anther.primary_position()).plant_id = with_anther.id();
        world.cell_at(with_anther.primary_position()).cell_type = CellType::Primary;
        with_anther.place_cell(CellType::Anther, {56, 50}, world);

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(with_anther));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        REQUIRE(selected == 2);  // Selects the plant with anther
    }

    SECTION("Disabled anther does not qualify") {
        World world(100, 100, 42);
        auto mother = make_test_plant(1, {50, 50});
        auto disabled_anther = make_test_plant(2, {55, 50});

        world.cell_at(disabled_anther.primary_position()).plant_id = disabled_anther.id();
        world.cell_at(disabled_anther.primary_position()).cell_type = CellType::Primary;
        disabled_anther.place_cell(CellType::Anther, {56, 50}, world);
        disabled_anther.toggle_cell({56, 50}, false);

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(disabled_anther));

        MateSearchState search;
        search.max_distance = 100.0f;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});

        uint64_t selected = ReproductionSystem::select_mate(
            all_plants[0], all_plants, search, /*noise_key=*/42);

        REQUIRE(selected == 0);  // Disabled anther doesn't count
    }
}

TEST_CASE("MATE_BY_CELL_COUNT selects by cell type count", "[reproduction]") {
    auto& cfg = get_config();
    float orig_bias  = cfg.mate_distance_bias;
    float orig_noise = cfg.mate_selection_noise;
    cfg.mate_distance_bias  = 0.0f;  // disable so only cell-count score decides
    cfg.mate_selection_noise = 0.0f;

    World world(200, 200, 42);
    // Mother at (50,50).  Both candidates at equal distance (10) to the right.
    auto mother = make_test_plant(1, {50, 50});

    // Candidate 2: has exactly 3 SmallLeaf cells (matches target=3 → deviation 0 → score 255)
    auto match = make_plant_with_anther(2, {60, 50}, world);
    world.cell_at({61, 50}).plant_id  = match.id();
    world.cell_at({61, 50}).cell_type = CellType::SmallLeaf;
    match.place_cell(CellType::SmallLeaf, {62, 50}, world);
    match.place_cell(CellType::SmallLeaf, {60, 51}, world);
    match.place_cell(CellType::SmallLeaf, {60, 49}, world);

    // Candidate 3: has 0 SmallLeaf cells (deviation 3 → score 252)
    auto nomatch = make_plant_with_anther(3, {40, 50}, world);

    std::vector<Plant> all_plants;
    all_plants.push_back(std::move(mother));
    all_plants.push_back(std::move(match));
    all_plants.push_back(std::move(nomatch));

    MateSearchState search;
    search.max_distance = 50.0f;
    // param1=cell_type (SmallLeaf=2), param2=target count (3), magnitude=10
    search.criteria.push_back({MATE_CRIT_CELL_COUNT, 10,
                                static_cast<uint8_t>(CellType::SmallLeaf), 3});

    Rng rng(42);
    uint64_t selected = ReproductionSystem::select_mate(
        all_plants[0], all_plants, search, /*noise_key=*/42);

    REQUIRE(selected == 2);  // candidate with matching leaf count wins

    cfg.mate_distance_bias  = orig_bias;
    cfg.mate_selection_noise = orig_noise;
}

TEST_CASE("MATE_BY_CELL_COUNT can target every cell type", "[reproduction]") {
    // The type byte maps to a cell type as in PLACE_CELL (byte % 14), so
    // types 10-13 (stores, Haustorium) can be targeted; 27 = 13 + 14.
    auto& cfg = get_config();
    float orig_bias  = cfg.mate_distance_bias;
    float orig_noise = cfg.mate_selection_noise;
    cfg.mate_distance_bias  = 0.0f;
    cfg.mate_selection_noise = 0.0f;

    for (uint8_t type_byte : {uint8_t{13}, uint8_t{27}}) {
        World world(200, 200, 42);
        auto mother = make_test_plant(1, {50, 50});
        // Candidate 2 has no Haustorium. Equal scores go to the lower id, so
        // it wins unless the Haustorium count is what's actually compared.
        auto other = make_plant_with_anther(2, {40, 50}, world);
        // Candidate 3 has exactly the target of 2 Haustoria
        auto match = make_plant_with_anther(3, {60, 50}, world);
        match.place_cell(CellType::Haustorium, {60, 51}, world);
        match.place_cell(CellType::Haustorium, {60, 49}, world);
        REQUIRE(match.cell_count() == 4);

        std::vector<Plant> all_plants;
        all_plants.push_back(std::move(mother));
        all_plants.push_back(std::move(other));
        all_plants.push_back(std::move(match));

        MateSearchState search;
        search.max_distance = 50.0f;
        search.criteria.push_back({MATE_CRIT_CELL_COUNT, 10, type_byte, 2});

        INFO("type byte " << int(type_byte));
        REQUIRE(ReproductionSystem::select_mate(all_plants[0], all_plants, search, 42) == 3);
    }

    cfg.mate_distance_bias  = orig_bias;
    cfg.mate_selection_noise = orig_noise;
}

TEST_CASE("Landing position calculation", "[reproduction]") {
    Rng rng(42);
    GridCoord launch{50, 50};

    SECTION("Exact mode respects direction") {
        QueuedAction::SeedParams params;
        params.launch_power = 10;
        params.dx = 1;
        params.dy = 0;
        params.placement_mode = SeedPlacementMode::Exact;

        GridCoord landing = ReproductionSystem::calculate_landing_position(
            launch, params, rng);

        // Should land to the right (positive x)
        REQUIRE(landing.x > launch.x);
        REQUIRE(landing.y == launch.y);
    }

    SECTION("Random mode produces varied positions") {
        QueuedAction::SeedParams params;
        params.launch_power = 20;
        params.placement_mode = SeedPlacementMode::Random;

        std::unordered_set<GridCoord> positions;
        for (int i = 0; i < 20; ++i) {
            GridCoord landing = ReproductionSystem::calculate_landing_position(
                launch, params, rng);
            positions.insert(landing);
        }

        // Should have variety
        REQUIRE(positions.size() > 5);
    }
}

TEST_CASE("Indexed mate selection matches the linear scan", "[reproduction][mate_index]") {
    // Scatter plants over a world, about half with an anther (some disabled,
    // some dead), and check that every mother picks the same mate through the
    // index as through select_mate.
    World world(300, 300, 7);
    std::mt19937_64 layout(99);
    std::vector<Plant> plants;
    uint64_t id = 1;
    for (int i = 0; i < 400; ++i) {
        GridCoord pos{static_cast<int32_t>(layout() % 298), static_cast<int32_t>(layout() % 300)};
        if (world.cell_at(pos).is_occupied() || world.cell_at({pos.x + 1, pos.y}).is_occupied()) continue;
        Plant p = (layout() % 2) ? make_plant_with_anther(id, pos, world) : make_test_plant(id, pos);
        world.cell_at(pos).plant_id = id;
        if (p.has_enabled_anther() && layout() % 5 == 0) p.toggle_cell({pos.x + 1, pos.y}, false);
        if (layout() % 10 == 0) p.kill();
        plants.push_back(std::move(p));
        ++id;
    }

    MateIndex index;
    index.build(plants, world.width(), world.height());

    size_t found = 0;
    for (size_t m = 0; m < plants.size(); ++m) {
        MateSearchState search;
        search.max_distance = static_cast<float>(layout() % 256);
        search.criteria.push_back({MATE_CRIT_ENERGY, static_cast<uint8_t>(layout() % 4)});

        uint64_t linear = ReproductionSystem::select_mate(plants[m], plants, search, m);
        uint64_t indexed = ReproductionSystem::select_mate_indexed(
            plants[m], plants, index, search, m);
        REQUIRE(linear == indexed);
        if (linear != 0) ++found;
    }
    REQUIRE(found > 0);
}

TEST_CASE("Mate index only holds plants that can father seeds", "[reproduction][mate_index]") {
    World world(100, 100, 1);
    std::vector<Plant> plants;
    plants.push_back(make_plant_with_anther(1, {10, 10}, world));
    plants.push_back(make_test_plant(2, {20, 20}));               // no anther
    plants.push_back(make_plant_with_anther(3, {30, 30}, world));
    plants[2].toggle_cell({31, 30}, false);                        // disabled anther
    plants.push_back(make_plant_with_anther(4, {40, 40}, world));
    plants[3].kill();                                              // dead

    MateIndex index;
    index.build(plants, world.width(), world.height());
    REQUIRE(index.size() == 1);

    std::vector<uint32_t> out;
    index.candidates_near({50, 50}, 100.0f, out);
    REQUIRE(out == std::vector<uint32_t>{0});
    index.candidates_near({99, 99}, 10.0f, out);
    REQUIRE(out.empty());
}
