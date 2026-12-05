// Whole-simulation determinism: same seed, same result, for any thread count.
//
// These compare Simulation::state_hash() after every tick, so any divergence
// (including in brain memory, cell lists, seeds or the grid) is caught at the
// tick it happens.

#include <catch2/catch_test_macros.hpp>
#include "core/simulation.hpp"
#include "core/config.hpp"

#include <cstdio>
#include <fstream>
#include <string>
#include <iterator>
#include <random>
#include <vector>

using namespace pbg;

namespace {

enum class Scenario { Random, Reproducer, Fire };

std::vector<uint8_t> reproducer_genome() {
    std::ifstream f(std::string(EXAMPLES_DIR) + "/reproducer.bin", std::ios::binary);
    REQUIRE(f.good());
    return {std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
}

// Runs a scenario and returns the state hash after every tick.
std::vector<uint64_t> run_hashes(Scenario scenario, uint64_t seed, unsigned threads, int ticks) {
    auto& cfg = get_config();
    const float saved_threshold = cfg.fire_water_threshold;

    std::vector<uint64_t> hashes;
    size_t burned = 0;
    {
        Simulation sim(96, 96, seed);
        sim.set_thread_count(threads);

        if (scenario == Scenario::Reproducer) {
            auto genome = reproducer_genome();
            for (int y = 12; y < 96; y += 24) {
                for (int x = 12; x < 96; x += 24) {
                    Plant* p = sim.add_plant({x, y}, genome);
                    REQUIRE(p != nullptr);
                    p->resources() = Resources{500.0f, 300.0f, 200.0f};
                }
            }
        } else {
            sim.enable_auto_spawn(true, 60);
        }

        if (scenario == Scenario::Fire) cfg.fire_water_threshold = 1e9f;
        std::mt19937 fire_rng(static_cast<uint32_t>(seed));

        for (int t = 0; t < ticks; ++t) {
            if (scenario == Scenario::Fire) {
                // Ignite cells of random plants (empty tiles cannot burn)
                const auto& plants = sim.plants();
                for (int k = 0; k < 3 && !plants.empty(); ++k) {
                    const Plant& p = plants[fire_rng() % plants.size()];
                    sim.world().ignite(p.cells()[fire_rng() % p.cells().size()].position);
                }
            }
            sim.advance_tick();
            hashes.push_back(sim.state_hash());
            if (scenario == Scenario::Fire) {
                burned += sim.world().burned_out_positions().size();
            }
        }
    }
    cfg.fire_water_threshold = saved_threshold;
    // The fire scenario must actually burn cells to be worth anything
    if (scenario == Scenario::Fire) REQUIRE(burned > 20);
    return hashes;
}

int ticks_for(Scenario s) { return s == Scenario::Reproducer ? 120 : 40; }

}  // namespace

TEST_CASE("Same seed gives an identical simulation", "[determinism]") {
    for (Scenario s : {Scenario::Random, Scenario::Reproducer, Scenario::Fire}) {
        auto a = run_hashes(s, 42, 4, ticks_for(s));
        auto b = run_hashes(s, 42, 4, ticks_for(s));
        REQUIRE(a == b);
    }
}

TEST_CASE("Different seeds give different simulations", "[determinism]") {
    auto a = run_hashes(Scenario::Random, 1, 4, 20);
    auto b = run_hashes(Scenario::Random, 2, 4, 20);
    REQUIRE(a != b);
}

TEST_CASE("Results do not depend on the thread count", "[determinism][threads]") {
    for (Scenario s : {Scenario::Random, Scenario::Reproducer, Scenario::Fire}) {
        auto one = run_hashes(s, 7, 1, ticks_for(s));
        for (unsigned threads : {3u, 8u}) {
            INFO("threads=" << threads);
            REQUIRE(run_hashes(s, 7, threads, ticks_for(s)) == one);
        }
    }
}

TEST_CASE("Thread count can be set", "[threads]") {
    Simulation sim(16, 16, 1);
    sim.set_thread_count(3);
    REQUIRE(sim.thread_count() == 3);
    sim.set_thread_count(0);
    REQUIRE(sim.thread_count() == 1);
}

TEST_CASE("Save and load resume a simulation exactly", "[determinism][serialization]") {
    auto& cfg = get_config();
    const float saved_threshold = cfg.fire_water_threshold;
    const std::string path = "/tmp/pbg_resume_test.bin";

    for (Scenario s : {Scenario::Random, Scenario::Reproducer, Scenario::Fire}) {
        INFO("scenario=" << static_cast<int>(s));
        cfg.fire_water_threshold = (s == Scenario::Fire) ? 1e9f : saved_threshold;

        Simulation a(96, 96, 11);
        if (s == Scenario::Reproducer) {
            auto genome = reproducer_genome();
            for (int y = 12; y < 96; y += 24) {
                for (int x = 12; x < 96; x += 24) {
                    Plant* p = a.add_plant({x, y}, genome);
                    p->resources() = Resources{500.0f, 300.0f, 200.0f};
                }
            }
        } else {
            a.enable_auto_spawn(true, 60);
        }

        std::mt19937 fire_rng(3);
        auto step = [&](Simulation& sim, std::mt19937& rng) {
            if (s == Scenario::Fire) {
                const auto& plants = sim.plants();
                for (int k = 0; k < 3 && !plants.empty(); ++k) {
                    const Plant& p = plants[rng() % plants.size()];
                    sim.world().ignite(p.cells()[rng() % p.cells().size()].position);
                }
            }
            sim.advance_tick();
        };

        const int before = (s == Scenario::Reproducer) ? 110 : 30;
        for (int t = 0; t < before; ++t) step(a, fire_rng);
        a.save_state(path);
        const uint64_t saved_hash = a.state_hash();
        std::mt19937 fire_rng_b = fire_rng;

        std::vector<uint64_t> continued;
        for (int t = 0; t < 40; ++t) {
            step(a, fire_rng);
            continued.push_back(a.state_hash());
        }

        Simulation b(10, 10, 999);  // replaced by the file's world
        if (s != Scenario::Reproducer) b.enable_auto_spawn(true, 60);
        b.load_state(path);
        REQUIRE(b.world().width() == 96);
        REQUIRE(b.world().seed() == 11);
        REQUIRE(b.state_hash() == saved_hash);

        std::vector<uint64_t> resumed;
        for (int t = 0; t < 40; ++t) {
            step(b, fire_rng_b);
            resumed.push_back(b.state_hash());
        }
        REQUIRE(resumed == continued);
    }
    cfg.fire_water_threshold = saved_threshold;
    std::remove(path.c_str());
}
