// plantbraingrid_bench: time the simulation per tick phase on fixed scenarios.
//
//   plantbraingrid_bench [options]
//     --scenario random|reproducer   (default random)
//     --world N         world is N x N                      (default 1024)
//     --plants N        random: auto-spawn floor;
//                       reproducer: number of founders      (default 8000)
//     --warmup N        untimed ticks before measuring      (default 20)
//     --ticks N         timed ticks                         (default 20)
//     --seed N          world seed                          (default 12345)
//     --threads N       worker threads, 0 = hardware        (default 0)
//     --hash            print a hash of the state after every timed tick,
//                       combined into one value, for checking that two
//                       builds produce identical simulations
//     --genome PATH     reproducer genome (default: the assembled example)
//     --ignite N        each tick, set fire to N random plant cells (and let
//                       any cell burn regardless of water), to exercise fire
//     --cluster F       reproducer: put the founders' lattice in the central
//                       F x F fraction of the map (0 < F <= 1, default 1)
//
// Scenarios:
//   random      random genomes, population held at --plants by auto-spawn.
//               Mostly single-cell plants that launch many asexual seeds.
//   reproducer  founders running examples/reproducer.asm spread on a
//               lattice. They grow leaves, roots and anthers and reproduce
//               sexually, so it exercises mate selection and placement.

#include "core/simulation.hpp"
#include "core/config.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <random>
#include <string>
#include <vector>

#ifndef PBG_REPRODUCER_BIN
#define PBG_REPRODUCER_BIN ""
#endif

using namespace pbg;

namespace {

struct Options {
    std::string scenario = "random";
    uint32_t world = 1024;
    size_t plants = 8000;
    int warmup = 20;
    int ticks = 20;
    uint64_t seed = 12345;
    unsigned threads = 0;
    bool hash = false;
    std::string genome = PBG_REPRODUCER_BIN;
    int ignite = 0;
    double cluster = 1.0;
};

[[noreturn]] void usage(const char* msg) {
    std::fprintf(stderr, "plantbraingrid_bench: %s\n", msg);
    std::exit(2);
}

Options parse(int argc, char** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        auto next = [&]() -> const char* {
            if (i + 1 >= argc) usage(("missing value for " + a).c_str());
            return argv[++i];
        };
        if (a == "--scenario") o.scenario = next();
        else if (a == "--world") o.world = static_cast<uint32_t>(std::atol(next()));
        else if (a == "--plants") o.plants = static_cast<size_t>(std::atol(next()));
        else if (a == "--warmup") o.warmup = std::atoi(next());
        else if (a == "--ticks") o.ticks = std::atoi(next());
        else if (a == "--seed") o.seed = std::strtoull(next(), nullptr, 10);
        else if (a == "--threads") o.threads = static_cast<unsigned>(std::atoi(next()));
        else if (a == "--hash") o.hash = true;
        else if (a == "--genome") o.genome = next();
        else if (a == "--ignite") o.ignite = std::atoi(next());
        else if (a == "--cluster") o.cluster = std::atof(next());
        else usage(("unknown option " + a).c_str());
    }
    if (o.scenario != "random" && o.scenario != "reproducer") usage("unknown scenario");
    if (!(o.cluster > 0.0 && o.cluster <= 1.0)) usage("--cluster must be in (0, 1]");
    return o;
}

std::vector<uint8_t> load_genome(const std::string& path) {
    std::ifstream f(path, std::ios::binary);
    if (!f) usage(("cannot read genome " + path).c_str());
    return {std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
}

void seed_reproducers(Simulation& sim, const Options& o) {
    std::vector<uint8_t> genome = load_genome(o.genome);
    // Square lattice with o.plants points over the world (or its central
    // cluster x cluster part).
    const double side = o.world * o.cluster;
    const double lo = (o.world - side) / 2;
    const double spacing = std::max(
        2.0, std::sqrt(side * side / static_cast<double>(o.plants)));
    size_t placed = 0;
    for (double y = lo + spacing / 2; y < lo + side && placed < o.plants; y += spacing) {
        for (double x = lo + spacing / 2; x < lo + side && placed < o.plants; x += spacing) {
            Plant* p = sim.add_plant({static_cast<int32_t>(x), static_cast<int32_t>(y)}, genome);
            if (!p) continue;
            p->resources() = Resources{500.0f, 300.0f, 200.0f};
            ++placed;
        }
    }
}

size_t total_cells(const Simulation& sim) {
    size_t n = 0;
    for (const auto& p : sim.plants()) n += p.cell_count();
    return n;
}

}  // namespace

int main(int argc, char** argv) {
    Options o = parse(argc, argv);

    Simulation sim(o.world, o.world, o.seed);
    if (o.threads != 0) sim.set_thread_count(o.threads);
    if (o.scenario == "random") {
        sim.enable_auto_spawn(true, o.plants);
    } else {
        seed_reproducers(sim, o);
    }

    if (o.ignite > 0) get_config().fire_water_threshold = 1e9f;
    std::mt19937_64 fire_rng(o.seed);
    auto tick = [&]() {
        const auto& plants = sim.plants();
        for (int k = 0; k < o.ignite && !plants.empty(); ++k) {
            const Plant& p = plants[fire_rng() % plants.size()];
            sim.world().ignite(p.cells()[fire_rng() % p.cells().size()].position);
        }
        sim.advance_tick();
    };

    for (int i = 0; i < o.warmup; ++i) tick();

    sim.reset_phase_timings();
    uint64_t combined = 1469598103934665603ull;
    double hash_ms = 0.0;
    double max_tick_ms = 0.0;
    double phase_max[kNumTickPhases] = {};
    size_t plant_sum = 0, seed_sum = 0, cell_sum = 0;

    auto start = std::chrono::steady_clock::now();
    for (int i = 0; i < o.ticks; ++i) {
        const auto t0 = std::chrono::steady_clock::now();
        const PhaseTimings before = sim.phase_timings();
        tick();
        for (size_t p = 0; p < kNumTickPhases; ++p) {
            phase_max[p] = std::max(phase_max[p], sim.phase_timings().ms[p] - before.ms[p]);
        }
        max_tick_ms = std::max(max_tick_ms, std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - t0).count());
        plant_sum += sim.plants().size();
        seed_sum += sim.seeds().size();
        if (o.hash) {
            auto h0 = std::chrono::steady_clock::now();
            cell_sum += total_cells(sim);
            combined = (combined ^ sim.state_hash()) * 1099511628211ull;
            hash_ms += std::chrono::duration<double, std::milli>(
                std::chrono::steady_clock::now() - h0).count();
        }
    }
    double wall_ms = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - start).count() - hash_ms;

    const auto& t = sim.phase_timings();
    const double n = o.ticks > 0 ? o.ticks : 1;
    std::printf("scenario=%s world=%u^2 threads=%u ticks=%d plants=%zu seeds=%zu",
                o.scenario.c_str(), o.world, sim.thread_count(), o.ticks,
                static_cast<size_t>(plant_sum / n), static_cast<size_t>(seed_sum / n));
    if (o.hash) std::printf(" cells=%zu", static_cast<size_t>(cell_sum / n));
    std::printf("\n  %-16s %9.2f ms/tick  (max %.2f)\n", "total", wall_ms / n, max_tick_ms);
    for (size_t p = 0; p < kNumTickPhases; ++p) {
        std::printf("  %-16s %9.2f          (max %.2f)\n", tick_phase_name(static_cast<TickPhase>(p)),
                    t.ms[p] / n, phase_max[p]);
    }
    if (o.hash) {
        std::printf("hash=%016llx\n", static_cast<unsigned long long>(combined));
    }
    return 0;
}
