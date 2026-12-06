// Rules that make a tick independent of processing order (see the tick
// description in simulation.hpp): placements judged against the state at the
// start of the action phase, haustorium payouts in thief-id order, mate ties
// to the lower id, and the statistics of the bit-sliced genetics.

#include <catch2/catch_test_macros.hpp>
#include "core/simulation.hpp"
#include "core/reproduction.hpp"
#include "core/brain_ops.hpp"
#include "core/config.hpp"

#include <array>
#include <cmath>
#include <vector>
#include <fstream>
#include <iterator>
#include <map>
#include <tuple>
#include <random>
#include <set>
#include <string>

using namespace pbg;

namespace {

// Genome that places the given cells (type, dx, dy) in order and halts; the
// next tick it jumps back and does the same again.
std::vector<uint8_t> placer(std::initializer_list<std::array<int, 3>> cells) {
    std::vector<uint8_t> g(1024, OP_HALT);
    size_t ip = NUM_REGISTERS;
    for (const auto& c : cells) {
        g[ip++] = OP_PLACE_CELL;
        g[ip++] = static_cast<uint8_t>(c[0]);
        g[ip++] = static_cast<uint8_t>(static_cast<int8_t>(c[1]));
        g[ip++] = static_cast<uint8_t>(static_cast<int8_t>(c[2]));
    }
    g[ip++] = OP_HALT;
    g[ip++] = OP_JUMP;  // execution resumes here next tick
    g[ip++] = NUM_REGISTERS;
    g[ip++] = 0;
    return g;
}

constexpr int kLeaf = static_cast<int>(CellType::SmallLeaf);
constexpr int kRoot = static_cast<int>(CellType::FiberRoot);

Plant* rich_plant(Simulation& sim, GridCoord pos, const std::vector<uint8_t>& genome) {
    Plant* p = sim.add_plant(pos, genome);
    REQUIRE(p != nullptr);
    p->resources() = Resources{250.0f, 250.0f, 250.0f};
    return p;
}

}  // namespace

TEST_CASE("A plant cannot build onto a cell placed in the same tick", "[rules]") {
    Simulation sim(40, 40, 1);
    sim.set_thread_count(2);
    rich_plant(sim, {20, 20}, placer({{kLeaf, 1, 0}, {kLeaf, 2, 0}}));

    sim.advance_tick();
    const Plant& p = sim.plants()[0];
    REQUIRE(p.find_cell({21, 20}) != nullptr);
    // (22,20) was not adjacent to the plant when the tick's actions started
    REQUIRE(p.find_cell({22, 20}) == nullptr);
    REQUIRE_FALSE(sim.world().cell_at(22, 20).is_occupied());

    // Next tick it is adjacent, so the same program now places it
    sim.advance_tick();
    REQUIRE(sim.plants()[0].find_cell({22, 20}) != nullptr);
    REQUIRE(sim.world().cell_at(22, 20).plant_id == sim.plants()[0].id());
}

TEST_CASE("The order of a plant's actions on different tiles does not matter", "[rules]") {
    auto run = [](std::vector<uint8_t> genome) {
        Simulation sim(40, 40, 3);
        rich_plant(sim, {20, 20}, genome);
        sim.advance_tick();
        sim.advance_tick();
        const Plant& p = sim.plants()[0];
        std::vector<std::pair<int, int>> cells;
        for (const auto& c : p.cells()) cells.push_back({c.position.x, c.position.y});
        std::sort(cells.begin(), cells.end());
        return std::make_tuple(cells, p.resources().energy, p.resources().water,
                               p.resources().nutrients);
    };
    auto a = run(placer({{kLeaf, 1, 0}, {kRoot, -1, 0}, {kLeaf, 0, 1}, {kRoot, 5, 5}}));
    auto b = run(placer({{kRoot, 5, 5}, {kLeaf, 0, 1}, {kRoot, -1, 0}, {kLeaf, 1, 0}}));
    REQUIRE(std::get<0>(a) == std::get<0>(b));
    REQUIRE(std::get<0>(a).size() == 4);  // primary + three adjacent cells
    REQUIRE(std::get<1>(a) == std::get<1>(b));
    REQUIRE(std::get<2>(a) == std::get<2>(b));
    REQUIRE(std::get<3>(a) == std::get<3>(b));
}

TEST_CASE("Conflicting placements cancel and charge both plants", "[rules]") {
    Simulation sim(40, 40, 1);
    // Both plants target (20,20) from opposite sides
    rich_plant(sim, {19, 20}, placer({{kLeaf, 1, 0}}));
    rich_plant(sim, {21, 20}, placer({{kLeaf, -1, 0}}));
    TickStats stats = sim.advance_tick();
    REQUIRE(stats.placements_cancelled == 2);
    REQUIRE_FALSE(sim.world().cell_at(20, 20).is_occupied());
    REQUIRE(sim.plants()[0].cell_count() == 1);
    REQUIRE(sim.plants()[1].cell_count() == 1);
    // Both paid the leaf's build cost; their resources stay equal
    REQUIRE(sim.plants()[0].resources().energy == sim.plants()[1].resources().energy);
}

TEST_CASE("Haustoria drain a poor victim in thief-id order", "[rules]") {
    auto& cfg = get_config();
    const float rate = cfg.haustorium_steal_rate;
    std::vector<uint8_t> idle(1024, OP_HALT);

    Simulation sim(30, 30, 1);
    // Thieves either side of the victim's primary at (10,10). Look plants up
    // after adding them all: adding can move earlier ones.
    rich_plant(sim, {12, 10}, idle);
    rich_plant(sim, {8, 10}, idle);
    REQUIRE(sim.add_plant({10, 10}, idle) != nullptr);
    Plant* t1 = sim.find_plant(1);
    Plant* t2 = sim.find_plant(2);
    Plant* victim = sim.find_plant(3);
    REQUIRE(t1->place_cell(CellType::Haustorium, {11, 10}, sim.world()));
    REQUIRE(t2->place_cell(CellType::Haustorium, {9, 10}, sim.world()));
    t1->resources() = Resources{100.0f, 100.0f, 100.0f};
    t2->resources() = Resources{100.0f, 100.0f, 100.0f};

    // Give the victim less energy than two thieves can take. Upkeep charges
    // the primary's maintenance before haustoria run.
    const float maintenance = cfg.primary_costs.maintain_energy;
    victim->resources() = Resources{maintenance + rate * 1.5f, 100.0f, 100.0f};

    sim.advance_tick();
    const Plant* a = sim.find_plant(1);
    const Plant* b = sim.find_plant(2);
    REQUIRE(a != nullptr);
    REQUIRE(b != nullptr);
    // Same cells, same upkeep: the difference is what each one stole.
    const float diff = a->resources().energy - b->resources().energy;
    REQUIRE(diff > rate * 0.45f);   // the lower id got the full rate,
    REQUIRE(diff < rate * 0.55f);   // the higher id the remaining half
    REQUIRE(sim.find_plant(3)->resources().energy == 0.0f);
}

TEST_CASE("Equal mate scores go to the lower plant id", "[rules][reproduction]") {
    auto& cfg = get_config();
    const float saved_noise = cfg.mate_selection_noise;
    cfg.mate_selection_noise = 0.0f;

    World world(100, 100, 1);
    auto with_anther = [&](uint64_t id, GridCoord pos) {
        Plant p(id, pos, std::vector<uint8_t>(16, 0));
        p.resources() = Resources{100.0f, 100.0f, 100.0f};
        world.cell_at(pos).plant_id = id;
        REQUIRE(p.place_cell(CellType::Anther, {pos.x, pos.y + 1}, world));
        p.resources() = Resources{100.0f, 100.0f, 100.0f};
        return p;
    };
    std::vector<Plant> plants;
    plants.emplace_back(1, GridCoord{50, 50}, std::vector<uint8_t>(16, 0));
    // Two identical candidates at the same distance; storage order reversed
    plants.push_back(with_anther(9, {55, 50}));
    plants.push_back(with_anther(4, {45, 50}));

    MateSearchState search;
    search.criteria.push_back({MATE_CRIT_ENERGY, 1});
    REQUIRE(ReproductionSystem::select_mate(plants[0], plants, search, 0) == 4);

    cfg.mate_selection_noise = saved_noise;
}

TEST_CASE("Recombination methods pick the mother at the documented rates", "[rules][reproduction]") {
    const size_t n = 64 * 400;
    std::vector<uint8_t> mother(n, 1), father(n, 2);
    auto mother_share = [&](RecombinationMethod m) {
        Rng rng(5);
        auto r = ReproductionSystem::recombine_genomes(mother, mother, father, father, m, rng);
        size_t from_mother = 0;
        for (size_t i = 0; i < n; ++i) {
            REQUIRE(r.active[i] != r.inactive[i]);  // one byte from each parent
            if (r.active[i] == 1) ++from_mother;
        }
        return static_cast<double>(from_mother) / n;
    };
    REQUIRE(std::abs(mother_share(RecombinationMethod::Mother75) - 0.75) < 0.02);
    REQUIRE(std::abs(mother_share(RecombinationMethod::Father75) - 0.25) < 0.02);
    REQUIRE(std::abs(mother_share(RecombinationMethod::RandomMix) - 0.50) < 0.02);
    REQUIRE(mother_share(RecombinationMethod::Alternating) == 0.5);
}

TEST_CASE("Each parent sends its active or inactive byte with equal odds", "[rules][reproduction]") {
    const size_t n = 64 * 400;
    std::vector<uint8_t> m_active(n, 10), m_inactive(n, 11), f_active(n, 20), f_inactive(n, 21);
    Rng rng(6);
    auto r = ReproductionSystem::recombine_genomes(m_active, m_inactive, f_active, f_inactive,
                                                   RecombinationMethod::RandomMix, rng);
    size_t m_active_sent = 0, f_active_sent = 0;
    for (size_t i = 0; i < n; ++i) {
        for (uint8_t b : {r.active[i], r.inactive[i]}) {
            if (b == 10) ++m_active_sent;
            if (b == 20) ++f_active_sent;
        }
    }
    REQUIRE(std::abs(static_cast<double>(m_active_sent) / n - 0.5) < 0.02);
    REQUIRE(std::abs(static_cast<double>(f_active_sent) / n - 0.5) < 0.02);
}

TEST_CASE("Point mutations hit bytes at the configured rate", "[rules][reproduction]") {
    const size_t n = 200000;
    for (float rate : {0.001f, 0.05f}) {
        std::vector<uint8_t> genome(n, 0x5A), original = genome;
        Rng rng(7);
        ReproductionSystem::apply_mutations(genome, rate, rng);
        size_t changed = 0;
        for (size_t i = 0; i < n; ++i) changed += genome[i] != original[i];
        // A mutated byte keeps its value 1/256 of the time; the block
        // mutation adds at most mutation_block_max_size more.
        const double expected = n * rate * 255.0 / 256.0;
        const double sigma = std::sqrt(n * rate);
        INFO("rate=" << rate << " changed=" << changed << " expected=" << expected);
        REQUIRE(std::abs(changed - expected) < 5 * sigma + get_config().mutation_block_max_size);
    }
}

TEST_CASE("Random streams are keyed, not shared", "[rules]") {
    // Same key, same stream; any differing input, an unrelated stream.
    Rng a(rng_key(1, 2, RngPurpose::Seed, 3, 4));
    Rng b(rng_key(1, 2, RngPurpose::Seed, 3, 4));
    for (int i = 0; i < 10; ++i) REQUIRE(a() == b());
    const uint64_t base = rng_key(1, 2, RngPurpose::Seed, 3, 4);
    REQUIRE(rng_key(0, 2, RngPurpose::Seed, 3, 4) != base);
    REQUIRE(rng_key(1, 0, RngPurpose::Seed, 3, 4) != base);
    REQUIRE(rng_key(1, 2, RngPurpose::Brain, 3, 4) != base);
    REQUIRE(rng_key(1, 2, RngPurpose::Seed, 0, 4) != base);
    REQUIRE(rng_key(1, 2, RngPurpose::Seed, 3, 0) != base);

    // Uniform helpers stay in range
    Rng r(9);
    for (int i = 0; i < 10000; ++i) {
        float u = r.uniform();
        REQUIRE(u >= 0.0f);
        REQUIRE(u < 1.0f);
        REQUIRE(r.below(7) < 7u);
    }
}

TEST_CASE("Mate search radius is clamped between the floor and the cap", "[rules][reproduction]") {
    auto& cfg = get_config();
    const float floor = cfg.max_mate_distance, cap = cfg.max_mate_search_radius;
    REQUIRE(floor < cap);

    World world(400, 400, 1);
    auto with_anther = [&](uint64_t id, GridCoord pos) {
        Plant p(id, pos, std::vector<uint8_t>(16, 0));
        p.resources() = Resources{100.0f, 100.0f, 100.0f};
        world.cell_at(pos).plant_id = id;
        REQUIRE(p.place_cell(CellType::Anther, {pos.x, pos.y + 1}, world));
        return p;
    };
    // A lone candidate at a given distance east of the mother at (100,100)
    auto selected = [&](int distance, float brain_radius) {
        std::vector<Plant> plants;
        plants.emplace_back(1, GridCoord{100, 100}, std::vector<uint8_t>(16, 0));
        plants.push_back(with_anther(2, {100 + distance, 100}));
        world.cell_at(100 + distance, 100).plant_id = 0;
        world.cell_at(100 + distance, 101).plant_id = 0;
        MateSearchState search;
        search.max_distance = brain_radius;
        search.criteria.push_back({MATE_CRIT_SIZE, 1});
        return ReproductionSystem::select_mate(plants[0], plants, search, 0) == 2;
    };

    const int below_floor = static_cast<int>(floor) - 2;
    const int between = static_cast<int>((floor + cap) / 2);
    const int beyond_cap = static_cast<int>(cap) + 2;

    REQUIRE(selected(below_floor, 0.0f));       // floor applies with no brain radius
    REQUIRE_FALSE(selected(between, 0.0f));
    REQUIRE(selected(between, cap));            // brain can widen up to the cap
    REQUIRE_FALSE(selected(beyond_cap, 255.0f));  // but never past it
}

TEST_CASE("Word-at-a-time recombination matches the byte-by-byte rule", "[rules][reproduction]") {
    // Reference: bit (i % 64) of four words drawn every 64 bytes, in the
    // order m_src, f_src, pick_a[, pick_b], decides byte i.
    auto reference = [](const std::vector<uint8_t>& ma, const std::vector<uint8_t>& mi,
                         const std::vector<uint8_t>& fa, const std::vector<uint8_t>& fi,
                         RecombinationMethod method, Rng rng) {
        const size_t n = ma.size();
        RecombinationResult r;
        r.active.resize(n);
        r.inactive.resize(n);
        uint64_t m_src = 0, f_src = 0, a = 0, b = 0;
        for (size_t i = 0; i < n; ++i) {
            const unsigned bit = i % 64;
            if (bit == 0) {
                m_src = rng(); f_src = rng(); a = rng();
                b = (method == RecombinationMethod::Mother75 ||
                     method == RecombinationMethod::Father75) ? rng() : 0;
            }
            uint8_t m = ((m_src >> bit) & 1) ? ma[i] : mi[i];
            uint8_t f = ((f_src >> bit) & 1) ? fa[i] : fi[i];
            bool pa = (a >> bit) & 1, pb = (b >> bit) & 1;
            bool pick = method == RecombinationMethod::Mother75 ? (pa || pb)
                      : method == RecombinationMethod::Father75 ? (pa && pb)
                      : method == RecombinationMethod::RandomMix ? pa
                      : (i % 2 == 0);
            r.active[i] = pick ? m : f;
            r.inactive[i] = pick ? f : m;
        }
        return r;
    };

    Rng fill(11);
    for (size_t n : {size_t{1024}, size_t{1027}, size_t{5}, size_t{130}}) {
        std::vector<uint8_t> ma(n), mi(n), fa(n), fi(n);
        for (auto* v : {&ma, &mi, &fa, &fi}) for (auto& x : *v) x = static_cast<uint8_t>(fill());
        for (auto method : {RecombinationMethod::RandomMix, RecombinationMethod::Alternating,
                            RecombinationMethod::Mother75, RecombinationMethod::Father75}) {
            Rng rng(n * 31 + static_cast<uint64_t>(method));
            auto got = ReproductionSystem::recombine_genomes(ma, mi, fa, fi, method, rng);
            auto want = reference(ma, mi, fa, fi, method, Rng(n * 31 + static_cast<uint64_t>(method)));
            INFO("n=" << n << " method=" << static_cast<int>(method));
            REQUIRE(got.active == want.active);
            REQUIRE(got.inactive == want.inactive);
        }
    }
}

TEST_CASE("A plant reproduces asexually when no mate is within range", "[rules][reproduction]") {
    // Mother: LAUNCH_SEED (RandomMix, small resources, power 1, exact, no
    // direction) then HALT. A potential father with an anther sits either
    // inside or outside the mate search radius.
    std::vector<uint8_t> mother_genome(1024, OP_HALT);
    const uint8_t launch[] = {OP_LAUNCH_SEED, 0, 10, 10, 10, 1, 0, 0, 0};
    std::copy(std::begin(launch), std::end(launch), mother_genome.begin() + NUM_REGISTERS);
    std::vector<uint8_t> idle(1024, OP_HALT);
    const auto& cfg = get_config();

    auto launch_with_father_at = [&](int distance) {
        Simulation sim(300, 60, 1);
        rich_plant(sim, {20, 30}, mother_genome);
        Plant* father = rich_plant(sim, {20 + distance, 30}, idle);
        REQUIRE(father->place_cell(CellType::Anther, {20 + distance, 31}, sim.world()));
        father->resources() = Resources{250.0f, 250.0f, 250.0f};
        std::vector<Seed> launched;
        sim.on_seed_launch([&](const Seed& s) { launched.push_back(s); });
        sim.advance_tick();
        REQUIRE(launched.size() == 1);
        return launched[0];
    };

    // Within the configured floor radius: sexual, with that father
    Seed near = launch_with_father_at(static_cast<int>(cfg.max_mate_distance) - 5);
    REQUIRE(near.mother_id == 1);
    REQUIRE(near.father_id == 2);

    // Beyond the cap: an anther exists, but not in range, so asexual
    Seed far = launch_with_father_at(static_cast<int>(cfg.max_mate_search_radius) + 20);
    REQUIRE(far.mother_id == 1);
    REQUIRE(far.father_id == 1);
}

TEST_CASE("A mate in range is chosen even with nothing to rank by", "[rules][reproduction]") {
    auto& cfg = get_config();
    const float saved_bias = cfg.mate_distance_bias, saved_noise = cfg.mate_selection_noise;
    cfg.mate_distance_bias = 0.0f;
    cfg.mate_selection_noise = 0.0f;

    World world(100, 100, 1);
    std::vector<Plant> plants;
    plants.emplace_back(1, GridCoord{50, 50}, std::vector<uint8_t>(16, 0));
    for (uint64_t id : {3u, 2u}) {
        GridCoord pos{50 + static_cast<int32_t>(id) * 3, 50};
        Plant p(id, pos, std::vector<uint8_t>(16, 0));
        p.resources() = Resources{100.0f, 100.0f, 100.0f};
        world.cell_at(pos).plant_id = id;
        REQUIRE(p.place_cell(CellType::Anther, {pos.x, pos.y + 1}, world));
        plants.push_back(std::move(p));
    }
    MateSearchState search;  // no criteria
    // All scores tie at 0; the lower id wins
    REQUIRE(ReproductionSystem::select_mate(plants[0], plants, search, 0) == 2);

    cfg.mate_distance_bias = saved_bias;
    cfg.mate_selection_noise = saved_noise;
}

TEST_CASE("Launches that cannot make a viable seed are counted and dropped", "[rules][reproduction]") {
    // LAUNCH_SEED with energy byte 0: the seed would carry no energy
    std::vector<uint8_t> genome(1024, OP_HALT);
    const uint8_t launch[] = {OP_LAUNCH_SEED, 0, /*energy*/ 0, 10, 10, /*power*/ 3, 0, 0, 1};
    std::copy(std::begin(launch), std::end(launch), genome.begin() + NUM_REGISTERS);

    Simulation sim(60, 60, 1);
    rich_plant(sim, {30, 30}, genome);
    const float energy_before = sim.plants()[0].resources().energy;
    size_t callbacks = 0;
    sim.on_seed_launch([&](const Seed&) { ++callbacks; });

    TickStats st = sim.advance_tick();
    REQUIRE(st.seeds_launched == 0);
    REQUIRE(st.seeds_discarded == 1);
    REQUIRE(callbacks == 0);
    REQUIRE(sim.seeds().empty());
    REQUIRE(sim.plants().size() == 1);  // no doomed seedling either
    // The mother still paid the launch
    REQUIRE(sim.plants()[0].resources().energy < energy_before);
}

// ─── A plant's body stays connected to its primary cell ─────────────────────

namespace {

// Cells of living plants that cannot be reached from their plant's primary
// cell through that plant's own cells (4-neighbour).
size_t detached_cells(const Simulation& sim) {
    size_t detached = 0;
    for (const Plant& p : sim.plants()) {
        if (!p.is_alive()) continue;
        std::set<std::pair<int, int>> own, seen;
        for (const auto& c : p.cells()) own.insert({c.position.x, c.position.y});
        std::vector<std::pair<int, int>> stack{{p.primary_position().x, p.primary_position().y}};
        seen.insert(stack.back());
        while (!stack.empty()) {
            auto [x, y] = stack.back();
            stack.pop_back();
            for (auto [dx, dy] : {std::pair{0, 1}, {1, 0}, {0, -1}, {-1, 0}}) {
                std::pair<int, int> n{x + dx, y + dy};
                if (own.count(n) && seen.insert(n).second) stack.push_back(n);
            }
        }
        detached += own.size() - seen.size();
    }
    return detached;
}

uint8_t off(int d) { return static_cast<uint8_t>(static_cast<int8_t>(d)); }

}  // namespace

TEST_CASE("Removing a cell kills the cells it cut off", "[rules]") {
    // P A B in a row; the brain removes A and builds onto B in the same tick.
    std::vector<uint8_t> g(1024, OP_HALT);
    size_t ip = NUM_REGISTERS;
    for (uint8_t b : {OP_REMOVE_CELL, off(1), off(0),
                      OP_PLACE_CELL, static_cast<uint8_t>(kLeaf), off(3), off(0), OP_HALT}) {
        g[ip++] = b;
    }
    Simulation sim(40, 40, 1);
    Plant* p = rich_plant(sim, {20, 20}, g);
    REQUIRE(p->place_cell_free(CellType::SmallLeaf, {21, 20}, sim.world()));
    REQUIRE(p->place_cell_free(CellType::SmallLeaf, {22, 20}, sim.world()));

    sim.advance_tick();
    const Plant& after = sim.plants()[0];
    REQUIRE(after.cell_count() == 1);
    for (int x : {21, 22, 23}) {
        INFO("x=" << x);
        REQUIRE(after.find_cell({x, 20}) == nullptr);
        REQUIRE_FALSE(sim.world().cell_at(x, 20).is_occupied());
    }
}

TEST_CASE("Losing a cell to an enemy thorn kills the cells beyond it", "[rules]") {
    std::vector<uint8_t> idle(1024, OP_HALT);
    Simulation sim(40, 40, 1);
    Plant* victim = rich_plant(sim, {20, 20}, idle);
    const uint64_t victim_id = victim->id();
    for (int x : {21, 22, 23}) {
        REQUIRE(victim->place_cell_free(CellType::SmallLeaf, {x, 20}, sim.world()));
    }
    Plant* enemy = rich_plant(sim, {21, 22}, idle);
    REQUIRE(enemy->place_cell_free(CellType::Thorn, {21, 21}, sim.world()));

    sim.advance_tick();
    const Plant* v = sim.find_plant(victim_id);
    REQUIRE(v != nullptr);
    REQUIRE(v->cell_count() == 1);  // only the primary is left
    for (int x : {21, 22, 23}) REQUIRE_FALSE(sim.world().cell_at(x, 20).is_occupied());
}

TEST_CASE("No plant keeps cells detached from its primary", "[rules]") {
    // Plants grow long arms into each other (displacement), then random
    // cells burn and the inner arm cells die of age first, cutting arms off.
    struct AgeGuard {
        uint32_t saved = get_config().max_cell_age;
        ~AgeGuard() { get_config().max_cell_age = saved; }
    } guard;
    get_config().max_cell_age = 25;

    // One block per tick for the first 7 ticks, each trying every arm cell
    // (only those next to the plant succeed), then nothing: arms are built
    // once and never repaired.
    std::vector<uint8_t> genome(1024, OP_HALT);
    {
        size_t ip = NUM_REGISTERS;
        for (int block = 0; block < 7; ++block) {
            for (int d = 1; d <= 7; ++d) {
                for (auto [dx, dy] : {std::pair{d, 0}, {0, d}, {-d, 0}, {0, -d}}) {
                    for (uint8_t b : {OP_PLACE_CELL,
                                      static_cast<uint8_t>(d % 2 ? kLeaf : kRoot),
                                      off(dx), off(dy)}) {
                        genome[ip++] = b;
                    }
                }
            }
            genome[ip++] = OP_HALT;  // the next tick resumes after this
        }
        REQUIRE(ip < genome.size());
    }

    Simulation sim(80, 80, 64);
    sim.set_thread_count(3);
    for (int y = 5; y < 80; y += 10) {
        for (int x = 5; x < 80; x += 10) {
            Plant* p = sim.add_plant({x, y}, genome);
            REQUIRE(p != nullptr);
        }
    }
    std::mt19937 rng(64);
    size_t burned = 0;
    for (int t = 0; t < 40; ++t) {
        // Keep the plants fed: every placement attempt is charged
        std::vector<uint64_t> ids;
        for (const Plant& p : sim.plants()) ids.push_back(p.id());
        for (uint64_t id : ids) sim.find_plant(id)->resources() = Resources{300.0f, 300.0f, 300.0f};
        const auto& plants = sim.plants();
        for (int k = 0; k < 2 && !plants.empty(); ++k) {
            const Plant& p = plants[rng() % plants.size()];
            const GridCoord pos = p.cells()[rng() % p.cells().size()].position;
            if (pos != p.primary_position()) sim.world().ignite(pos);
        }
        sim.advance_tick();
        burned += sim.world().burned_out_positions().size();
        INFO("tick " << t);
        REQUIRE(detached_cells(sim) == 0);
    }
    REQUIRE(burned > 20);
}

TEST_CASE("The cell action log records each placement and its outcome", "[rules][cell_action_log]") {
    using R = CellActionRecord;
    Simulation sim(40, 40, 1);
    sim.enable_cell_action_log(true);
    // Plant A: one valid leaf, one leaf two tiles out (not adjacent yet), one
    // on its own primary, and one off the west edge of the world
    rich_plant(sim, {1, 20}, placer({{kLeaf, 1, 0}, {kLeaf, 0, 2}, {kLeaf, 0, 0}, {kLeaf, -3, 0}}));
    // Plants B and C both target (20,20)
    rich_plant(sim, {19, 20}, placer({{kLeaf, 1, 0}}));
    rich_plant(sim, {21, 20}, placer({{kLeaf, -1, 0}}));
    sim.advance_tick();

    auto log = sim.take_cell_action_log();
    REQUIRE(sim.take_cell_action_log().empty());  // taking clears it
    const uint64_t a = sim.plants()[0].id();
    std::map<std::pair<int, int>, R> mine;
    size_t conflicts = 0;
    for (const R& r : log) {
        REQUIRE(r.tick == 0);
        REQUIRE(r.type == CellType::SmallLeaf);
        if (r.plant_id == a) mine[{r.dx, r.dy}] = r;
        else {
            REQUIRE(r.outcome == R::Conflict);
            REQUIRE(r.adjacent);
            ++conflicts;
        }
    }
    REQUIRE(conflicts == 2);
    REQUIRE(mine.size() == 4);
    REQUIRE(mine.at({1, 0}).outcome == R::Placed);
    REQUIRE(mine.at({1, 0}).adjacent);
    REQUIRE(mine.at({0, 2}).outcome == R::Rejected);
    REQUIRE_FALSE(mine.at({0, 2}).adjacent);
    REQUIRE(mine.at({0, 0}).outcome == R::OwnCell);
    REQUIRE(mine.at({-3, 0}).outcome == R::OutOfBounds);
    REQUIRE_FALSE(mine.at({-3, 0}).adjacent);

    // Next tick the leaf at (+1,0) is its own cell
    sim.advance_tick();
    log = sim.take_cell_action_log();
    bool saw_own = false;
    for (const R& r : log) {
        if (r.plant_id == a && r.dx == 1 && r.dy == 0) {
            REQUIRE(r.tick == 1);
            REQUIRE(r.outcome == R::OwnCell);
            saw_own = true;
        }
    }
    REQUIRE(saw_own);

    sim.enable_cell_action_log(false);
    sim.advance_tick();
    REQUIRE(sim.take_cell_action_log().empty());
}

TEST_CASE("The cell action log only observes and is thread-count invariant",
          "[rules][cell_action_log][threads]") {
    auto run = [](bool log_on, unsigned threads) {
        Simulation sim(64, 64, 11);
        sim.set_thread_count(threads);
        sim.enable_auto_spawn(true, 40);
        sim.enable_cell_action_log(log_on);
        std::vector<uint64_t> hashes;
        std::vector<std::tuple<uint64_t, uint64_t, int, int, int, int, int, bool, bool>> records;
        for (int t = 0; t < 40; ++t) {
            sim.advance_tick();
            hashes.push_back(sim.state_hash());
            for (const auto& r : sim.take_cell_action_log()) {
                records.emplace_back(r.tick, r.plant_id, static_cast<int>(r.kind), r.dx, r.dy,
                                     static_cast<int>(r.type), static_cast<int>(r.outcome),
                                     r.adjacent, r.state);
            }
        }
        return std::make_pair(hashes, records);
    };
    auto off = run(false, 4);
    auto on1 = run(true, 1);
    auto on8 = run(true, 8);
    REQUIRE(off.second.empty());
    REQUIRE(on1.first == off.first);
    REQUIRE(on8.first == off.first);
    REQUIRE(on1.second.size() > 50);
    REQUIRE(on1.second == on8.second);
}

TEST_CASE("Brain coverage counts the bytes fetched as code", "[rules][coverage]") {
    Simulation sim(40, 40, 1);
    Plant* p = rich_plant(sim, {20, 20}, placer({{kLeaf, 1, 0}, {kRoot, -1, 0}}));
    p->brain().enable_coverage(true);
    sim.advance_tick();
    const auto& cov = sim.plants()[0].brain().coverage();
    REQUIRE(cov.size() == sim.plants()[0].brain().size());
    // Two 4-byte PLACE_CELLs then HALT, starting after the registers
    for (size_t a = 0; a < cov.size(); ++a) {
        INFO("address " << a);
        const bool code = a >= NUM_REGISTERS && a < NUM_REGISTERS + 9u;
        REQUIRE(cov[a] == (code ? 1u : 0u));
    }
    Plant* q = sim.find_plant(sim.plants()[0].id());
    q->brain().enable_coverage(false);
    REQUIRE(q->brain().coverage().empty());
}

TEST_CASE("Brain coverage only observes", "[rules][coverage][threads]") {
    auto run = [](bool coverage, unsigned threads) {
        Simulation sim(64, 64, 5);
        sim.set_thread_count(threads);
        sim.enable_auto_spawn(true, 40);
        std::vector<uint64_t> hashes;
        for (int t = 0; t < 40; ++t) {
            if (coverage) {
                std::vector<uint64_t> ids;
                for (const auto& p : sim.plants()) ids.push_back(p.id());
                for (uint64_t id : ids) {
                    Plant* p = sim.find_plant(id);
                    if (!p->brain().coverage_enabled()) p->brain().enable_coverage(true);
                }
            }
            sim.advance_tick();
            hashes.push_back(sim.state_hash());
        }
        return hashes;
    };
    const auto off = run(false, 4);
    REQUIRE(run(true, 1) == off);
    REQUIRE(run(true, 8) == off);
}

TEST_CASE("The cell action log records removes and toggles and their outcomes",
          "[rules][cell_action_log]") {
    using R = CellActionRecord;
    // Toggle (+1,0) off twice, toggle an empty tile, remove the primary, remove
    // (+1,0), remove an empty tile
    std::vector<uint8_t> g(1024, OP_HALT);
    size_t ip = NUM_REGISTERS;
    for (uint8_t b : {OP_TOGGLE_CELL, off(1), off(0), uint8_t{0},
                      OP_TOGGLE_CELL, off(1), off(0), uint8_t{0},
                      OP_TOGGLE_CELL, off(5), off(5), uint8_t{1},
                      OP_REMOVE_CELL, off(0), off(0),
                      OP_REMOVE_CELL, off(1), off(0),
                      OP_REMOVE_CELL, off(3), off(3), OP_HALT}) {
        g[ip++] = b;
    }
    Simulation sim(40, 40, 1);
    sim.enable_cell_action_log(true);
    Plant* p = rich_plant(sim, {20, 20}, g);
    REQUIRE(p->place_cell_free(CellType::SmallLeaf, {21, 20}, sim.world()));
    sim.advance_tick();
    REQUIRE(sim.plants()[0].find_cell({21, 20}) == nullptr);

    std::vector<std::tuple<int, int, int, int, int>> got;  // kind, dx, dy, outcome, type
    for (const R& r : sim.take_cell_action_log()) {
        got.emplace_back(r.kind, r.dx, r.dy, r.outcome, static_cast<int>(r.type));
    }
    std::sort(got.begin(), got.end());
    const int leaf = static_cast<int>(CellType::SmallLeaf);
    const int empty = static_cast<int>(CellType::Empty);
    const int primary = static_cast<int>(CellType::Primary);
    std::vector<std::tuple<int, int, int, int, int>> want = {
        {R::Remove, 0, 0, R::NoCell, primary},
        {R::Remove, 1, 0, R::Removed, leaf},
        {R::Remove, 3, 3, R::NoCell, empty},
        {R::Toggle, 1, 0, R::Switched, leaf},
        {R::Toggle, 1, 0, R::AlreadySet, leaf},
        {R::Toggle, 5, 5, R::NoCell, empty},
    };
    std::sort(want.begin(), want.end());
    REQUIRE(got == want);
}
