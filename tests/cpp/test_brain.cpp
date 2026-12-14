#include <catch2/catch_test_macros.hpp>
#include "core/brain.hpp"
#include "core/brain_ops.hpp"
#include "core/plant.hpp"
#include "core/world.hpp"
#include "core/simulation.hpp"
#include <random>

using namespace pbg;

// Program start offset (first 8 bytes are registers)
static constexpr int P = NUM_REGISTERS;

// Helper to create a plant for testing
static Plant make_test_plant(const std::vector<uint8_t>& genome) {
    Plant plant(1, {50, 50}, genome);
    plant.resources() = Resources{1000.0f, 1000.0f, 1000.0f};
    return plant;
}

// Shared test RNG — seeded deterministically
static Rng test_rng(12345);

TEST_CASE("Brain construction", "[brain]") {
    SECTION("Constructs from genome") {
        std::vector<uint8_t> genome = {1, 2, 3, 4, 5};
        Brain brain(genome);

        REQUIRE(brain.read(0) == 1);
        REQUIRE(brain.read(1) == 2);
        REQUIRE(brain.read(4) == 5);
    }

    SECTION("Pads genome to brain_size") {
        std::vector<uint8_t> genome = {1, 2, 3};
        Brain brain(genome);

        REQUIRE(brain.size() >= get_config().brain_size);
    }

    SECTION("Default construction creates zeroed memory") {
        Brain brain(256);
        for (size_t i = 0; i < 256; ++i) {
            REQUIRE(brain.read(i) == 0);
        }
    }

    SECTION("IP starts at NUM_REGISTERS") {
        Brain brain(256);
        REQUIRE(brain.ip() == NUM_REGISTERS);
    }
}

TEST_CASE("Brain memory operations", "[brain]") {
    Brain brain(256);

    SECTION("Write and read") {
        brain.write(100, 42);
        REQUIRE(brain.read(100) == 42);
    }

    SECTION("Raw read past memory returns 0") {
        REQUIRE(brain.read(10000) == 0);
    }

    SECTION("Raw write past memory is ignored") {
        brain.write(10000, 99);
        // No crash, no effect
        REQUIRE(brain.read(10000) == 0);
    }
}

TEST_CASE("Brain control flow instructions", "[brain]") {
    World world(100, 100, 42);

    SECTION("NOP advances IP") {
        std::vector<uint8_t> genome(P + 3, 0);
        genome[P]     = OP_NOP;
        genome[P + 1] = OP_NOP;
        genome[P + 2] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);
        REQUIRE(plant.brain().is_halted());
    }

    SECTION("HALT stops execution") {
        std::vector<uint8_t> genome(P + 3, 0);
        genome[P]     = OP_HALT;
        genome[P + 1] = OP_NOP;
        genome[P + 2] = OP_NOP;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);
        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 1);
    }

    SECTION("JUMP goes to address") {
        std::vector<uint8_t> genome(30, OP_NOP);
        genome[P]     = OP_JUMP;
        genome[P + 1] = 20;  // Low byte of address
        genome[P + 2] = 0;   // High byte of address
        genome[20]    = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == 21);
    }

    SECTION("JUMP_REL with positive offset") {
        std::vector<uint8_t> genome(30, OP_NOP);
        genome[P]     = OP_JUMP_REL;
        genome[P + 1] = 5;  // Jump forward 5 from ip=(P+2) → target=P+7
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
    }

    SECTION("JUMP_IF_ZERO jumps when zero") {
        std::vector<uint8_t> genome(40, OP_NOP);
        // mem[30] = 0 (default), so should jump
        genome[P]     = OP_JUMP_IF_ZERO;
        genome[P + 1] = 30;  // Test address low
        genome[P + 2] = 0;   // Test address high
        genome[P + 3] = 25;  // Jump address low
        genome[P + 4] = 0;   // Jump address high
        genome[25]    = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == 26);
    }

    SECTION("JUMP_IF_ZERO does not jump when non-zero") {
        std::vector<uint8_t> genome(40, OP_NOP);
        genome[30]    = 1;  // Non-zero value
        genome[P]     = OP_JUMP_IF_ZERO;
        genome[P + 1] = 30;
        genome[P + 2] = 0;
        genome[P + 3] = 25;
        genome[P + 4] = 0;
        genome[P + 5] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 6);
    }

    SECTION("CALL and RET") {
        std::vector<uint8_t> genome(30, OP_NOP);
        genome[P]     = OP_CALL;
        genome[P + 1] = 20;  // Call address
        genome[P + 2] = 0;
        genome[P + 3] = OP_HALT;  // Return here
        genome[20]    = OP_RET;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 4);
    }
}

TEST_CASE("Brain arithmetic instructions", "[brain]") {
    World world(100, 100, 42);

    SECTION("LOAD_IMM stores value") {
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_LOAD_IMM;
        genome[P + 1] = 30;  // Address low
        genome[P + 2] = 0;   // Address high
        genome[P + 3] = 42;  // Value
        genome[P + 4] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(30) == 42);
    }

    SECTION("ADD") {
        std::vector<uint8_t> genome(50, 0);
        genome[35] = 10;  // First operand
        genome[37] = 5;   // Second operand

        genome[P]     = OP_ADD;
        genome[P + 1] = 40; genome[P + 2] = 0;   // Dest
        genome[P + 3] = 35; genome[P + 4] = 0;   // A
        genome[P + 5] = 37; genome[P + 6] = 0;   // B
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(40) == 15);
    }

    SECTION("SUB") {
        std::vector<uint8_t> genome(50, 0);
        genome[35] = 20;
        genome[37] = 8;

        genome[P]     = OP_SUB;
        genome[P + 1] = 40; genome[P + 2] = 0;
        genome[P + 3] = 35; genome[P + 4] = 0;
        genome[P + 5] = 37; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(40) == 12);
    }

    SECTION("DIV by zero returns zero") {
        std::vector<uint8_t> genome(50, 0);
        genome[35] = 100;
        genome[37] = 0;

        genome[P]     = OP_DIV;
        genome[P + 1] = 40; genome[P + 2] = 0;
        genome[P + 3] = 35; genome[P + 4] = 0;
        genome[P + 5] = 37; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(40) == 0);
    }

    SECTION("CMP_LT") {
        std::vector<uint8_t> genome(50, 0);
        genome[35] = 5;
        genome[37] = 10;

        genome[P]     = OP_CMP_LT;
        genome[P + 1] = 40; genome[P + 2] = 0;
        genome[P + 3] = 35; genome[P + 4] = 0;
        genome[P + 5] = 37; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(40) == 1);  // 5 < 10
    }
}

TEST_CASE("Brain sensing instructions", "[brain]") {
    World world(100, 100, 42);

    SECTION("SENSE_SELF_ENERGY") {
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_SENSE_SELF_ENERGY;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.resources().energy = 5.0f;

        plant.brain().execute_tick(plant, world, test_rng);

        uint8_t expected = static_cast<uint8_t>(std::min(255.0f, 5.0f * get_config().resource_sense_scale));
        REQUIRE(plant.brain().read(30) == expected);
    }

    SECTION("SENSE_CELL_COUNT") {
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_SENSE_CELL_COUNT;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = OP_HALT;

        auto plant = make_test_plant(genome);

        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(30) == 1);
    }
}

TEST_CASE("Brain action queueing", "[brain]") {
    World world(100, 100, 42);

    SECTION("PLACE_CELL queues action") {
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_PLACE_CELL;
        genome[P + 1] = static_cast<uint8_t>(CellType::SmallLeaf);
        genome[P + 2] = 1;   // dx
        genome[P + 3] = 0;   // dy
        genome[P + 4] = OP_HALT;

        auto plant = make_test_plant(genome);
        auto actions = plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(actions.size() == 1);
        REQUIRE(actions[0].type == ActionType::PlaceCell);
        REQUIRE(actions[0].cell_type == CellType::SmallLeaf);
        REQUIRE(actions[0].position == GridCoord{51, 50});
    }

    SECTION("LAUNCH_SEED queues action with params") {
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_LAUNCH_SEED;
        genome[P + 1] = 0;   // recomb method
        genome[P + 2] = 100; // energy
        genome[P + 3] = 50;  // water
        genome[P + 4] = 25;  // nutrients
        genome[P + 5] = 10;  // power
        genome[P + 6] = 5;   // dx
        genome[P + 7] = static_cast<uint8_t>(-3);  // dy (signed)
        genome[P + 8] = 1;   // placement mode (random)
        genome[P + 9] = OP_HALT;

        auto plant = make_test_plant(genome);
        auto actions = plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(actions.size() == 1);
        REQUIRE(actions[0].type == ActionType::LaunchSeed);
        REQUIRE(actions[0].seed_params.has_value());
        REQUIRE(actions[0].seed_params->energy == 100);
        REQUIRE(actions[0].seed_params->water == 50);
        REQUIRE(actions[0].seed_params->nutrients == 25);
        REQUIRE(actions[0].seed_params->launch_power == 10);
        REQUIRE(actions[0].seed_params->dx == 5);
        REQUIRE(actions[0].seed_params->dy == -3);
        REQUIRE(actions[0].seed_params->placement_mode == SeedPlacementMode::Random);
    }
}

TEST_CASE("Brain error penalties", "[brain]") {
    World world(100, 100, 42);
    const auto& cfg = get_config();

    SECTION("Instruction limit penalty") {
        // Create infinite loop
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_JUMP;
        genome[P + 1] = P;   // Jump back to P forever
        genome[P + 2] = 0;

        auto plant = make_test_plant(genome);
        float initial_energy = plant.resources().energy;

        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.resources().energy < initial_energy);
        float penalty = initial_energy - plant.resources().energy;
        REQUIRE(penalty >= cfg.instruction_limit_penalty);
    }
}

TEST_CASE("Brain randomize instruction", "[brain]") {
    World world(100, 100, 42);

    SECTION("RANDOMIZE modifies memory range") {
        std::vector<uint8_t> genome(100, 0);
        genome[P]     = OP_RANDOMIZE;
        genome[P + 1] = 50;  // Start address low
        genome[P + 2] = 0;   // Start address high
        genome[P + 3] = 10;  // Length
        genome[P + 4] = OP_HALT;

        auto plant = make_test_plant(genome);

        for (int i = 50; i < 60; ++i) {
            REQUIRE(plant.brain().read(i) == 0);
        }

        plant.brain().execute_tick(plant, world, test_rng);

        int changed = 0;
        for (int i = 50; i < 60; ++i) {
            if (plant.brain().read(i) != 0) {
                ++changed;
            }
        }
        REQUIRE(changed > 0);
    }
}

TEST_CASE("Brain stack operations", "[brain]") {
    Brain brain(256);

    SECTION("Push and pop") {
        brain.push_stack(100);
        brain.push_stack(200);

        REQUIRE(brain.pop_stack() == 200);
        REQUIRE(brain.pop_stack() == 100);
    }

    SECTION("Pop empty stack returns the start of the code, not the registers") {
        REQUIRE(brain.stack_empty());
        REQUIRE(brain.pop_stack() == NUM_REGISTERS);
    }
}

TEST_CASE("Brain register addressing", "[brain]") {
    World world(100, 100, 42);

    SECTION("MSB clear — normal address") {
        // LOAD_IMM to address 30 (MSB clear) should work normally
        std::vector<uint8_t> genome(50, 0);
        genome[P]     = OP_LOAD_IMM;
        genome[P + 1] = 30;  // addr low  (0x001E — MSB clear)
        genome[P + 2] = 0;   // addr high
        genome[P + 3] = 99;  // value
        genome[P + 4] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(30) == 99);
    }

    SECTION("MSB set, second bit clear — register via modulo") {
        // Address with MSB set and bit 14 clear → register = addr % 8
        // 0x8003 = 1000 0000 0000 0011 → MSB=1, bit14=0, addr%8 = 3 → register 3
        std::vector<uint8_t> genome(50, 0);
        genome[3] = 0;  // Register 3 starts at 0
        genome[P]     = OP_LOAD_IMM;
        genome[P + 1] = 0x03;  // addr low byte
        genome[P + 2] = 0x80;  // addr high byte (MSB set, bit14 clear)
        genome[P + 3] = 77;    // value to store
        genome[P + 4] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        // Should have written to register 3 (memory address 3)
        REQUIRE(plant.brain().read(3) == 77);
    }

    SECTION("MSB set, second bit set — last referenced register") {
        // First: write to register 5 via modulo (0x8005 → reg 5)
        // Then:  write via last-register mode (0xC000 → bit14 set → last reg = 5)
        std::vector<uint8_t> genome(50, 0);

        // LOAD_IMM to register 5 via modulo addressing
        genome[P]     = OP_LOAD_IMM;
        genome[P + 1] = 0x05;  // addr low
        genome[P + 2] = 0x80;  // addr high (MSB=1, bit14=0) → reg 5
        genome[P + 3] = 42;    // value

        // LOAD_IMM via last-referenced register (should hit reg 5 again)
        genome[P + 4] = OP_LOAD_IMM;
        genome[P + 5] = 0x00;  // addr low  (doesn't matter for last-reg mode)
        genome[P + 6] = 0xC0;  // addr high (MSB=1, bit14=1) → last register
        genome[P + 7] = 99;    // overwrite with 99

        genome[P + 8] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        // Register 5 should now contain 99 (overwritten by second LOAD_IMM)
        REQUIRE(plant.brain().read(5) == 99);
    }

    SECTION("Register read via safe_read") {
        // Store a value in register 2, then use ADD to read it
        std::vector<uint8_t> genome(50, 0);
        genome[2] = 10;   // Register 2 = 10
        genome[40] = 5;   // Normal memory at 40 = 5

        // ADD dest=45 a=reg2(0x8002) b=addr40
        genome[P]      = OP_ADD;
        genome[P + 1]  = 45; genome[P + 2] = 0;     // dest (normal)
        genome[P + 3]  = 0x02; genome[P + 4] = 0x80; // a = register 2
        genome[P + 5]  = 40; genome[P + 6] = 0;      // b = normal addr 40
        genome[P + 7]  = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(45) == 15);  // 10 + 5
    }

    SECTION("Last register defaults to 0") {
        // Without any prior register access, last_register_ = 0
        // Using last-register mode should access register 0
        std::vector<uint8_t> genome(50, 0);
        genome[0] = 123;  // Register 0 = 123

        // LOAD_IMM: read dest via last-register mode
        // Actually LOAD_IMM writes — let's use COPY to read reg 0 → addr 40
        genome[P]     = OP_COPY;
        genome[P + 1] = 40; genome[P + 2] = 0;     // dest = normal addr 40
        genome[P + 3] = 0x00; genome[P + 4] = 0xC0; // src = last register (0)
        genome[P + 5] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().read(40) == 123);
    }
}

TEST_CASE("Brain conditional jumps (GT/EQ/LT)", "[brain]") {
    World world(100, 100, 42);

    SECTION("JUMP_GT jumps when a > b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 10;  // a = 10
        genome[31] = 5;   // b = 5
        genome[P]     = OP_JUMP_GT;
        genome[P + 1] = 30; genome[P + 2] = 0;  // addr a
        genome[P + 3] = 31; genome[P + 4] = 0;  // addr b
        genome[P + 5] = 40; genome[P + 6] = 0;  // jump addr
        genome[40] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == 41);
    }

    SECTION("JUMP_GT does not jump when a <= b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 5;  // a = 5
        genome[31] = 10; // b = 10
        genome[P]     = OP_JUMP_GT;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = 31; genome[P + 4] = 0;
        genome[P + 5] = 40; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 8);
    }

    SECTION("JUMP_EQ jumps when a == b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 7;
        genome[31] = 7;
        genome[P]     = OP_JUMP_EQ;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = 31; genome[P + 4] = 0;
        genome[P + 5] = 40; genome[P + 6] = 0;
        genome[40] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == 41);
    }

    SECTION("JUMP_EQ does not jump when a != b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 7;
        genome[31] = 8;
        genome[P]     = OP_JUMP_EQ;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = 31; genome[P + 4] = 0;
        genome[P + 5] = 40; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 8);
    }

    SECTION("JUMP_LT jumps when a < b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 3;
        genome[31] = 10;
        genome[P]     = OP_JUMP_LT;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = 31; genome[P + 4] = 0;
        genome[P + 5] = 40; genome[P + 6] = 0;
        genome[40] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == 41);
    }

    SECTION("JUMP_LT does not jump when a >= b") {
        std::vector<uint8_t> genome(50, OP_NOP);
        genome[30] = 10;
        genome[31] = 10;
        genome[P]     = OP_JUMP_LT;
        genome[P + 1] = 30; genome[P + 2] = 0;
        genome[P + 3] = 31; genome[P + 4] = 0;
        genome[P + 5] = 40; genome[P + 6] = 0;
        genome[P + 7] = OP_HALT;

        auto plant = make_test_plant(genome);
        plant.brain().execute_tick(plant, world, test_rng);

        REQUIRE(plant.brain().is_halted());
        REQUIRE(plant.brain().ip() == P + 8);
    }
}

TEST_CASE("Place cells in all four directions", "[brain]") {
    // Genome: place SmallLeaf at (+1,0), (-1,0), (0,+1), (0,-1), then HALT.
    // -1 in two's complement is 0xFF.
    std::vector<uint8_t> genome(P + 17, 0);
    uint8_t leaf = static_cast<uint8_t>(CellType::SmallLeaf);

    // Right: dx=+1, dy=0
    genome[P]      = OP_PLACE_CELL;
    genome[P + 1]  = leaf;
    genome[P + 2]  = 1;
    genome[P + 3]  = 0;

    // Left: dx=-1, dy=0
    genome[P + 4]  = OP_PLACE_CELL;
    genome[P + 5]  = leaf;
    genome[P + 6]  = 0xFF;  // -1
    genome[P + 7]  = 0;

    // Down: dx=0, dy=+1
    genome[P + 8]  = OP_PLACE_CELL;
    genome[P + 9]  = leaf;
    genome[P + 10] = 0;
    genome[P + 11] = 1;

    // Up: dx=0, dy=-1
    genome[P + 12] = OP_PLACE_CELL;
    genome[P + 13] = leaf;
    genome[P + 14] = 0;
    genome[P + 15] = 0xFF;  // -1

    genome[P + 16] = OP_HALT;

    Simulation sim(100, 100, 42);
    Plant* plant = sim.add_plant({50, 50}, genome);
    REQUIRE(plant != nullptr);
    plant->resources() = Resources{1000.0f, 1000.0f, 1000.0f};

    // One tick runs the brain and resolves placements
    sim.advance_tick();

    // Primary cell + 4 placed cells = 5 total
    Plant* p = sim.find_plant(plant->id());
    REQUIRE(p != nullptr);
    REQUIRE(p->is_alive());
    REQUIRE(p->cell_count() == 5);

    // Verify each direction has a cell
    REQUIRE(p->find_cell({51, 50}) != nullptr);  // right
    REQUIRE(p->find_cell({49, 50}) != nullptr);  // left
    REQUIRE(p->find_cell({50, 51}) != nullptr);  // down
    REQUIRE(p->find_cell({50, 49}) != nullptr);  // up
}

// ─── Loop skipping ──────────────────────────────────────────────────────────
// A brain that returns to an instruction with nothing changed since its last
// visit skips ahead to the instruction limit. Tracing turns skipping off, so a
// traced brain is the full-length reference.

namespace {

struct BrainRun {
    std::vector<uint8_t> memory;
    uint16_t ip;
    uint8_t last_register;
    float energy;
    std::vector<std::tuple<int, int, int, int, bool>> actions;  // type, x, y, cell, toggle
    size_t criteria;
    uint32_t skipped;
};

BrainRun run_brain(const std::vector<uint8_t>& genome, bool trace, int ticks, uint64_t seed) {
    World world(100, 100, 7);
    Plant plant(1, {50, 50}, genome);
    plant.resources() = Resources{1e6f, 1e6f, 1e6f};
    plant.brain().enable_tracing(trace);
    BrainRun r{};
    for (int t = 0; t < ticks; ++t) {
        Rng rng(seed + t);
        auto actions = plant.brain().execute_tick(plant, world, rng);
        for (const auto& a : actions) {
            r.actions.emplace_back(static_cast<int>(a.type), a.position.x, a.position.y,
                                   static_cast<int>(a.cell_type), a.toggle_state);
        }
        r.skipped += plant.brain().last_skipped_instructions();
    }
    r.memory = plant.brain().memory();
    r.ip = plant.brain().ip();
    r.last_register = plant.brain().last_register();
    r.energy = plant.resources().energy;
    r.criteria = plant.brain().mate_search().criteria.size();
    return r;
}

void require_same(const BrainRun& fast, const BrainRun& full) {
    REQUIRE(fast.memory == full.memory);
    REQUIRE(fast.ip == full.ip);
    REQUIRE(fast.last_register == full.last_register);
    REQUIRE(fast.energy == full.energy);
    REQUIRE(fast.actions == full.actions);
    REQUIRE(fast.criteria == full.criteria);
}

std::vector<uint8_t> program(std::initializer_list<uint8_t> code) {
    std::vector<uint8_t> g(1024, 0);
    std::copy(code.begin(), code.end(), g.begin() + P);
    return g;
}

}  // namespace

TEST_CASE("A loop that changes nothing is skipped with identical results", "[brain][loops]") {
    // JUMP to itself forever
    auto g = program({OP_JUMP, P, 0});
    auto fast = run_brain(g, false, 3, 1);
    auto full = run_brain(g, true, 3, 1);
    require_same(fast, full);
    REQUIRE(fast.skipped > 2900);
    REQUIRE(full.skipped == 0);
}

TEST_CASE("A loop rewriting the same value is skipped", "[brain][loops]") {
    // [P+100] = 5; then forever: COPY [P+101] <- [P+100]; JUMP back
    auto g = program({OP_LOAD_IMM, P + 100, 0, 5,
                      OP_COPY, P + 101, 0, P + 100, 0,
                      OP_JUMP, P + 4, 0});
    auto fast = run_brain(g, false, 2, 1);
    require_same(fast, run_brain(g, true, 2, 1));
    REQUIRE(fast.skipped > 0);
}

TEST_CASE("Loops with effects run in full", "[brain][loops]") {
    SECTION("a counter changes memory every pass") {
        auto g = program({OP_ADD, P + 100, 0, P + 100, 0, P + 101, 0,
                          OP_JUMP, P, 0});
        g[P + 101] = 1;
        auto fast = run_brain(g, false, 2, 1);
        require_same(fast, run_brain(g, true, 2, 1));
        REQUIRE(fast.skipped == 0);
    }
    SECTION("a read past the end of memory wraps and loops are still skipped") {
        auto g = program({OP_COPY, P + 100, 0, 0xFF, 0x3F,  // 0x3FFF wraps to 1023
                          OP_JUMP, P, 0});
        auto fast = run_brain(g, false, 2, 1);
        require_same(fast, run_brain(g, true, 2, 1));
        REQUIRE(fast.skipped > 0);
    }
    SECTION("queuing an action every pass") {
        auto g = program({OP_PLACE_CELL, 2, 1, 0, OP_JUMP, P, 0});
        auto fast = run_brain(g, false, 1, 1);
        auto full = run_brain(g, true, 1, 1);
        require_same(fast, full);
        REQUIRE(fast.skipped == 0);
        REQUIRE(full.actions.size() > 100);
    }
}

namespace {

// Runs random genomes with and without loop skipping and requires identical
// results. Half the genomes are biased toward control flow so loops are common.
void check_random_genomes_loop_skipping(uint64_t seed, int count) {
    std::mt19937_64 gen(seed);
    uint64_t skipped_total = 0;
    for (int i = 0; i < count; ++i) {
        std::vector<uint8_t> g(1024);
        for (auto& b : g) b = static_cast<uint8_t>(gen());
        if (i % 2) {
            for (size_t k = 0; k < g.size(); k += 3) {
                if (gen() % 2) g[k] = static_cast<uint8_t>(gen() % 0x0B);
            }
        }
        auto fast = run_brain(g, false, 4, i);
        auto full = run_brain(g, true, 4, i);
        INFO("seed " << seed << " genome " << i);
        require_same(fast, full);
        skipped_total += fast.skipped;
    }
    REQUIRE(skipped_total > 0);
}

}  // namespace

TEST_CASE("Loop skipping never changes what a brain does (random genomes)", "[brain][loops]") {
    check_random_genomes_loop_skipping(2024, 300);
}

// Ten times as many genomes. Hidden from the default run; run it after
// changing the brain VM or loop skipping: ./plantbraingrid_tests "[slow]"
TEST_CASE("Loop skipping never changes what a brain does (many random genomes)",
          "[.][slow][brain][loops]") {
    check_random_genomes_loop_skipping(2024, 3000);
}

// ─── Tracing ────────────────────────────────────────────────────────────────

TEST_CASE("A trace records each step's operands, data accesses and actions", "[brain][trace]") {
    // [P+100] = 7; COPY r3 <- [P+100]; JUMP_IF_ZERO r3 (not taken);
    // PLACE_CELL SmallLeaf (+1,0); HALT
    const uint8_t reg3[2] = {0x03, 0x80};  // MSB set: register 3
    auto g = program({OP_LOAD_IMM, P + 100, 0, 7,
                      OP_COPY, reg3[0], reg3[1], P + 100, 0,
                      OP_JUMP_IF_ZERO, reg3[0], reg3[1], 0, 0,
                      OP_PLACE_CELL, static_cast<uint8_t>(CellType::SmallLeaf), 1, 0,
                      OP_HALT});
    Plant plant = make_test_plant(g);
    plant.brain().enable_tracing(true);
    Rng rng(1);
    auto actions = plant.brain().execute_tick(plant, World(100, 100, 7), rng);

    const auto& t = plant.brain().last_trace();
    REQUIRE(t.has_value());
    REQUIRE(t->start_ip == P);
    REQUIRE(t->halted);
    REQUIRE(t->end_ip == P + 19);
    REQUIRE(t->steps.size() == 5);

    const auto& load = t->steps[0];
    REQUIRE(load.opcode == OP_LOAD_IMM);
    REQUIRE(load.args == std::vector<uint8_t>{P + 100, 0, 7});
    REQUIRE(load.next_ip == P + 4);
    REQUIRE(load.reads.empty());
    REQUIRE(load.writes.size() == 1);
    REQUIRE(load.writes[0].addr == P + 100);
    REQUIRE(load.writes[0].old_value == 0);
    REQUIRE(load.writes[0].new_value == 7);

    const auto& copy = t->steps[1];
    REQUIRE(copy.reads.size() == 1);
    REQUIRE(copy.reads[0].addr == P + 100);
    REQUIRE(copy.reads[0].value == 7);
    REQUIRE(copy.writes.size() == 1);
    REQUIRE(copy.writes[0].addr == 3);  // register resolved
    REQUIRE(copy.writes[0].new_value == 7);

    const auto& jz = t->steps[2];
    REQUIRE(jz.next_ip == P + 14);  // fell through
    REQUIRE(jz.action == -1);

    const auto& place = t->steps[3];
    REQUIRE(place.action == 0);
    REQUIRE(t->actions.size() == 1);
    REQUIRE(t->actions[0].type == ActionType::PlaceCell);
    REQUIRE(t->actions[0].position == GridCoord{51, 50});
    REQUIRE(actions.size() == 1);
}

TEST_CASE("RANDOMIZE wraps past the end of memory", "[brain]") {
    // RANDOMIZE [0x03FE], 4: bytes 1022, 1023, then 0 and 1 (registers)
    auto g = program({OP_RANDOMIZE, 0xFE, 0x03, 4, OP_HALT});
    Plant plant = make_test_plant(g);
    plant.brain().enable_tracing(true);
    Rng rng(1);
    plant.brain().execute_tick(plant, World(100, 100, 7), rng);
    const auto& w = plant.brain().last_trace()->steps[0].writes;
    REQUIRE(w.size() == 4);
    REQUIRE(w[0].addr == 1022);
    REQUIRE(w[1].addr == 1023);
    REQUIRE(w[2].addr == 0);
    REQUIRE(w[3].addr == 1);
    for (const auto& x : w) REQUIRE(plant.brain().memory()[x.addr] == x.new_value);
}

TEST_CASE("A dx, dy pair is two offsets or an address holding them", "[brain]") {
    auto place = [](uint8_t b0, uint8_t b1, std::vector<std::pair<int, uint8_t>> mem = {}) {
        auto g = program({OP_PLACE_CELL, 2, b0, b1, OP_HALT});
        for (auto [a, v] : mem) g[a] = v;
        Plant plant = make_test_plant(g);
        Rng rng(1);
        auto acts = plant.brain().execute_tick(plant, World(100, 100, 7), rng);
        REQUIRE(acts.size() == 1);
        return std::make_pair(acts[0].position.x - 50, acts[0].position.y - 50);
    };
    // Second byte within -64..63: immediate offsets, clamped to -31..31
    REQUIRE(place(1, 0xFF) == std::make_pair(1, -1));
    REQUIRE(place(0x3F, 0xC0) == std::make_pair(31, -31));   // 63, -64
    // 0x40..0x7F: memory address = first byte + the second's two low bits
    REQUIRE(place(P + 100, 0x40, {{P + 100, 0xFF}, {P + 101, 1}}) == std::make_pair(-1, 1));
    REQUIRE(place(0x10, 0x41, {{0x110, 2}, {0x111, 0x80}}) == std::make_pair(2, -31));
    // The address wraps at the end of memory: 1023, then 0
    REQUIRE(place(0xFF, 0x43, {{1023, 3}, {0, 0}}) == std::make_pair(3, 0));
    // 0x80..0x9F: register b0 % 8, then the next register (wrapping at 8)
    REQUIRE(place(13, 0x80, {{5, 2}, {6, 0xFE}}) == std::make_pair(2, -2));
    REQUIRE(place(7, 0x9C, {{7, 1}, {0, 1}}) == std::make_pair(1, 1));
}

TEST_CASE("LAUNCH_SEED reads its direction as a dx, dy pair", "[brain]") {
    auto launch = [](uint8_t b0, uint8_t b1) {
        auto g = program({OP_LOAD_IMM, 0x02, 0x80, 5,      // r2 = 5
                          OP_LOAD_IMM, 0x03, 0x80, 0xFD,   // r3 = -3
                          OP_LAUNCH_SEED, 0, 10, 10, 10, 15, b0, b1, 0,
                          OP_HALT});
        Plant plant = make_test_plant(g);
        Rng rng(1);
        auto acts = plant.brain().execute_tick(plant, World(100, 100, 7), rng);
        REQUIRE(acts.size() == 1);
        REQUIRE(acts[0].type == ActionType::LaunchSeed);
        REQUIRE(acts[0].seed_params.has_value());
        return std::make_pair(int(acts[0].seed_params->dx), int(acts[0].seed_params->dy));
    };
    REQUIRE(launch(0xF8, 0x00) == std::make_pair(-8, 0));    // immediate
    REQUIRE(launch(100, 0x00) == std::make_pair(31, 0));     // clamped like any offset
    REQUIRE(launch(2, 0x80) == std::make_pair(5, -3));       // registers r2, r3
    REQUIRE(launch(0, 0xA0) == std::make_pair(-3, 0));       // last register (r3), then r4
}

TEST_CASE("A dx, dy pair can read from the last register used", "[brain]") {
    // LOAD_IMM [r3], 1 makes r3 the last register; r4 holds dy
    auto g = program({OP_LOAD_IMM, 0x03, 0x80, 1,
                      OP_LOAD_IMM, 0x04, 0x00, 0xFF,   // memory byte 4 = register 4
                      OP_PLACE_CELL, 2, 0x00, 0xA0,
                      OP_HALT});
    Plant plant = make_test_plant(g);
    Rng rng(1);
    auto acts = plant.brain().execute_tick(plant, World(100, 100, 7), rng);
    REQUIRE(acts.size() == 1);
    REQUIRE(acts[0].position.x - 50 == 1);
    REQUIRE(acts[0].position.y - 50 == -1);
}

TEST_CASE("A trace records wrapped and RANDOMIZE writes", "[brain][trace]") {
    // COPY [0x7000] <- [P]  (wraps to address 0); RANDOMIZE [P+200], 3; HALT
    auto g = program({OP_COPY, 0x00, 0x70, P, 0,
                      OP_RANDOMIZE, P + 200, 0, 3,
                      OP_HALT});
    Plant plant = make_test_plant(g);
    plant.brain().enable_tracing(true);
    Rng rng(1);
    plant.brain().execute_tick(plant, World(100, 100, 7), rng);

    const auto& t = plant.brain().last_trace();
    REQUIRE(t->steps[0].writes.size() == 1);
    REQUIRE(t->steps[0].writes[0].addr == 0x7000 % 1024);
    const auto& rnd = t->steps[1];
    REQUIRE(rnd.writes.size() == 3);
    for (int i = 0; i < 3; ++i) {
        REQUIRE(rnd.writes[i].addr == P + 200 + i);
        REQUIRE(rnd.writes[i].new_value == plant.brain().read(P + 200 + i));
    }
}

// ─── The instruction pointer never wraps into the registers ─────────────────

namespace {

// One traced tick of a 1024-byte brain starting at `start_ip`.
ExecutionTrace trace_tick(std::vector<uint8_t> genome, uint16_t start_ip) {
    genome.resize(1024, OP_NOP);
    World world(100, 100, 7);
    Plant plant(1, {50, 50}, genome);
    plant.resources() = Resources{1e6f, 1e6f, 1e6f};
    plant.brain().set_ip(start_ip);
    plant.brain().enable_tracing(true);
    Rng rng(1);
    plant.brain().execute_tick(plant, world, rng);
    REQUIRE(plant.brain().last_trace().has_value());
    return *plant.brain().last_trace();
}

void require_no_register_fetch(const ExecutionTrace& trace) {
    for (const auto& step : trace.steps) {
        INFO("step at ip " << step.ip);
        REQUIRE(step.ip >= NUM_REGISTERS);
    }
}

}  // namespace

TEST_CASE("RET with an empty stack resumes at the start of the code", "[brain]") {
    // r0 holds HALT and r1-r3 a JUMP to r0; executing the registers would
    // halt or spin there. The code is a lone RET.
    std::vector<uint8_t> g(1024, OP_NOP);
    g[0] = OP_HALT;
    g[1] = OP_JUMP; g[2] = 1; g[3] = 0;
    g[P] = OP_RET;
    g[P + 1] = OP_HALT;

    auto trace = trace_tick(g, P);
    REQUIRE(trace.steps.size() >= 2);
    REQUIRE(trace.steps[0].ip == P);
    REQUIRE(trace.steps[0].next_ip == NUM_REGISTERS);
    REQUIRE(trace.steps[1].ip == NUM_REGISTERS);
    require_no_register_fetch(trace);

    // Loop skipping agrees with full execution (RET -> 8 -> RET is a loop)
    require_same(run_brain(g, false, 3, 1), run_brain(g, true, 3, 1));
}

TEST_CASE("Running off the end of memory resumes at the start of the code", "[brain]") {
    std::vector<uint8_t> g(1024, OP_NOP);
    g[0] = OP_HALT;  // a register byte that would halt if executed

    SECTION("sequential execution") {
        g[P] = OP_HALT;
        auto trace = trace_tick(g, 1020);  // NOPs at 1020..1023
        REQUIRE(trace.steps.back().ip == P);
        REQUIRE(trace.steps.back().opcode == OP_HALT);
        REQUIRE(trace.end_ip == P + 1);
        require_no_register_fetch(trace);
    }

    SECTION("operands straddling the end continue at the start of the code") {
        // JUMP at 1022: low byte at 1023, high byte at 8 (not at 0)
        g[1022] = OP_JUMP;
        g[1023] = 0x40;
        g[P] = 0x00;
        g[0] = 0x55;
        g[0x40] = OP_HALT;
        auto trace = trace_tick(g, 1022);
        REQUIRE(trace.steps[0].args == std::vector<uint8_t>{0x40, 0x00});
        REQUIRE(trace.steps[0].next_ip == 0x40);
    }

    SECTION("a relative jump past the end") {
        // JUMP_REL +10 from 1020: 1022 + 10 = 1032, i.e. 8 bytes into the code
        g[1020] = OP_JUMP_REL;
        g[1021] = 10;
        g[P + 8] = OP_HALT;
        auto trace = trace_tick(g, 1020);
        REQUIRE(trace.steps[0].next_ip == P + 8);
        REQUIRE(trace.steps.back().ip == P + 8);
        require_no_register_fetch(trace);
    }

    SECTION("an explicit jump into the registers still runs them") {
        g[P] = OP_JUMP; g[P + 1] = 0; g[P + 2] = 0;
        auto trace = trace_tick(g, P);
        REQUIRE(trace.steps.back().ip == 0);
        REQUIRE(trace.steps.back().opcode == OP_HALT);
    }
}
