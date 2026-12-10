#include <catch2/catch_test_macros.hpp>
#include "core/sim_runner.hpp"
#include "core/brain_ops.hpp"

#include <algorithm>
#include <chrono>
#include <filesystem>
#include <thread>

using namespace pbg;

namespace {

Simulation make_sim(uint64_t seed = 21) {
    Simulation sim(80, 80, seed);
    sim.set_thread_count(3);
    sim.enable_auto_spawn(true, 80);
    return sim;
}

// Fetch frames until one satisfies pred (the runner publishes a new frame
// only after the previous one was fetched).
template <typename Pred>
std::shared_ptr<const Frame> frame_where(SimRunner& r, Pred pred, double timeout = 10.0) {
    auto deadline = std::chrono::steady_clock::now() + std::chrono::duration<double>(timeout);
    while (std::chrono::steady_clock::now() < deadline) {
        auto f = r.latest_frame();
        if (f && pred(*f)) return f;
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
    return nullptr;
}

}  // namespace

TEST_CASE("Running on a SimRunner gives the same simulation", "[runner][threads]") {
    Simulation direct = make_sim();
    direct.run(60);

    Simulation sim = make_sim();
    {
        SimRunner runner(sim);
        runner.set_paused(true);
        runner.set_viewport(0, 0, 80, 80);
        runner.start();
        runner.step(60);
        REQUIRE(runner.wait_for_tick(60, 30.0));
        // A viewer fetching frames the whole time must not change anything
        auto f = frame_where(runner, [](const Frame& f) { return f.tick == 60; });
        REQUIRE(f);
        runner.stop();
    }
    REQUIRE(sim.tick() == 60);
    REQUIRE(sim.state_hash() == direct.state_hash());
}

TEST_CASE("Frames show the viewport, stats and selected plant", "[runner]") {
    Simulation sim = make_sim();
    sim.run(20);
    const uint64_t selected = sim.plants()[0].id();

    SimRunner runner(sim);
    runner.set_paused(true);
    runner.set_viewport(-5, 10, 50, 200);  // clipped to the world
    runner.set_selected(selected);
    runner.start();

    auto f = frame_where(runner, [&](const Frame& f) { return f.selected.has_value(); });
    REQUIRE(f);
    runner.stop();

    REQUIRE(f->paused);
    REQUIRE(f->tick == 20);
    REQUIRE(f->plant_count == sim.plants().size());
    REQUIRE(f->x == 0);
    REQUIRE(f->y == 10);
    REQUIRE(f->width == 45);
    REQUIRE(f->height == 70);
    REQUIRE(f->stride == 1);
    REQUIRE(f->cols == 45);
    REQUIRE(f->rows == 70);
    for (int32_t r = 0; r < f->rows; ++r) {
        for (int32_t c = 0; c < f->cols; ++c) {
            const WorldCell& cell = sim.world().cell_at(f->x + c, f->y + r);
            const size_t i = static_cast<size_t>(r) * f->cols + c;
            REQUIRE(f->plant_id[i] == cell.plant_id);
            REQUIRE(f->cell_type[i] == (cell.is_occupied() ? static_cast<uint8_t>(cell.cell_type) : 0));
            REQUIRE(f->fire_ticks[i] == cell.fire_ticks);
        }
    }
    REQUIRE(f->selected->id == selected);
    REQUIRE(f->selected->alive);
    REQUIRE(f->selected->memory == sim.find_plant(selected)->brain().memory());
    REQUIRE(f->selected->cells.size() == sim.find_plant(selected)->cells().size());
}

TEST_CASE("The runner traces the selected plant across ticks", "[runner]") {
    Simulation sim = make_sim();
    sim.run(5);
    const uint64_t selected = sim.plants().back().id();

    SimRunner runner(sim);
    runner.set_paused(true);
    runner.set_selected(selected);
    runner.start();
    runner.step(3);
    REQUIRE(runner.wait_for_tick(8, 10.0));
    auto f = frame_where(runner, [](const Frame& f) { return f.tick == 8 && f.selected; });
    REQUIRE(f);
    runner.stop();
    if (f->selected->alive) REQUIRE(!f->selected->trace.empty());
    // Tracing is switched off again when the runner stops
    if (const Plant* p = sim.find_plant(selected)) {
        sim.advance_tick();
        REQUIRE_FALSE(p->brain().last_trace().has_value());
    }
}

TEST_CASE("Paused runners do not tick; running ones do, with or without a viewer",
          "[runner]") {
    Simulation sim = make_sim();
    SimRunner runner(sim);
    runner.set_paused(true);
    runner.start();
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
    REQUIRE_FALSE(runner.wait_for_tick(1, 0.05));

    runner.set_paused(false);  // no one fetches frames: must still run
    REQUIRE(runner.wait_for_tick(30, 30.0));
    runner.stop();
    const uint64_t at_stop = sim.tick();
    std::this_thread::sleep_for(std::chrono::milliseconds(30));
    REQUIRE(sim.tick() == at_stop);
}

TEST_CASE("Speed cap limits ticks per second", "[runner]") {
    Simulation sim(32, 32, 3);
    SimRunner runner(sim);
    runner.set_max_ticks_per_second(50.0);
    runner.start();
    std::this_thread::sleep_for(std::chrono::milliseconds(400));
    runner.stop();
    REQUIRE(sim.tick() >= 5);
    REQUIRE(sim.tick() <= 40);
}

TEST_CASE("Autosave writes loadable states", "[runner][serialization]") {
    const auto dir = std::filesystem::temp_directory_path() / "pbg_runner_autosave";
    std::filesystem::remove_all(dir);

    Simulation sim = make_sim();
    SimRunner runner(sim);
    runner.set_paused(true);
    runner.set_autosave(10, dir.string());
    runner.start();
    runner.step(25);
    REQUIRE(runner.wait_for_tick(25, 30.0));
    runner.stop();

    REQUIRE(std::filesystem::exists(dir / "0000000000000010"));
    REQUIRE(std::filesystem::exists(dir / "0000000000000020"));
    Simulation loaded(1, 1, 1);
    loaded.load_state((dir / "0000000000000020").string());
    REQUIRE(loaded.tick() == 20);
    std::filesystem::remove_all(dir);
}

TEST_CASE("A strided viewport samples every stride-th tile", "[runner]") {
    Simulation sim = make_sim();
    sim.run(15);
    SimRunner runner(sim);
    runner.set_paused(true);
    runner.set_viewport(3, 4, 70, 50, 3);
    runner.start();
    auto f = frame_where(runner, [](const Frame& f) { return f.stride == 3; });
    REQUIRE(f);
    runner.stop();
    REQUIRE(f->cols == 24);  // ceil(70 / 3)
    REQUIRE(f->rows == 17);  // ceil(50 / 3)
    for (int32_t r = 0; r < f->rows; ++r) {
        for (int32_t c = 0; c < f->cols; ++c) {
            const WorldCell& cell = sim.world().cell_at(3 + c * 3, 4 + r * 3);
            REQUIRE(f->plant_id[static_cast<size_t>(r) * f->cols + c] == cell.plant_id);
        }
    }
}

TEST_CASE("Frames carry soil and light only when asked", "[runner]") {
    Simulation sim = make_sim();
    sim.run(40);  // several soil steps
    // Two plants whose leaves shade each other
    for (int32_t i = 0; i < 2; ++i) {
        const GridCoord pos{30 + 4 * i, 31};
        if (sim.world().cell_at(pos).is_occupied()) continue;
        Plant* p = sim.add_plant(pos, std::vector<uint8_t>(256, OP_HALT));
        REQUIRE(p);
        p->resources() = Resources{200.0f, 200.0f, 200.0f};
        p->place_cell_free(CellType::BigLeaf, {pos.x + 1, pos.y}, sim.world());  // only BigLeaves cast
    }
    sim.run(2);
    SimRunner runner(sim);
    runner.set_paused(true);
    runner.set_viewport(2, 3, 70, 60, 2);
    runner.start();

    auto plain = frame_where(runner, [](const Frame& f) { return f.stride == 2; });
    REQUIRE(plain);
    REQUIRE(plain->layers == 0);
    REQUIRE(plain->water.empty());
    REQUIRE(plain->nutrients.empty());
    REQUIRE(plain->light.empty());
    REQUIRE(plain->shade.empty());
    REQUIRE_FALSE(plain->probe.valid);

    runner.set_layers(kFrameWater | kFrameNutrients | kFrameLight);
    runner.set_probe(11, 12);
    auto f = frame_where(runner, [](const Frame& f) { return f.layers == 7u && f.probe.valid; });
    REQUIRE(f);
    runner.set_layers(kFrameLight);
    auto light_only = frame_where(runner, [](const Frame& f) { return f.layers == kFrameLight; });
    REQUIRE(light_only);
    runner.stop();

    const World& world = sim.world();
    const size_t n = static_cast<size_t>(f->rows) * f->cols;
    REQUIRE(f->rows == 30);
    REQUIRE(f->cols == 35);
    REQUIRE(f->water.size() == n);
    REQUIRE(f->nutrients.size() == n);
    REQUIRE(f->light.size() == n);
    REQUIRE(f->shade.size() == n);
    std::vector<float> light(n);
    std::vector<uint16_t> shade(n);
    sim.copy_shade_view(2, 3, 72, 63, 2, shade.data(), light.data());
    bool any_shade = false;
    for (int32_t r = 0; r < f->rows; ++r) {
        for (int32_t c = 0; c < f->cols; ++c) {
            const int32_t x = 2 + c * 2, y = 3 + r * 2;
            const size_t i = static_cast<size_t>(r) * f->cols + c;
            REQUIRE(f->water[i] == world.water_level(x, y));
            REQUIRE(f->nutrients[i] == world.nutrient_level(x, y));
            REQUIRE(f->light[i] == light[i]);
            REQUIRE(f->shade[i] == world.shade_at(x, y));
            REQUIRE(f->shade[i] == shade[i]);
            any_shade = any_shade || light[i] < 1.0f;
        }
    }
    REQUIRE(any_shade);
    REQUIRE(light_only->light.size() == n);
    REQUIRE(light_only->shade.size() == n);
    REQUIRE(light_only->water.empty());
    REQUIRE(light_only->nutrients.empty());

    const TileProbe& p = f->probe;
    REQUIRE(p.x == 11);
    REQUIRE(p.y == 12);
    REQUIRE(p.plant_id == world.cell_at(11, 12).plant_id);
    REQUIRE(p.water == world.water_level(11, 12));
    REQUIRE(p.nutrients == world.nutrient_level(11, 12));
    REQUIRE(p.water_supply == world.water_supply_at(11, 12));
    REQUIRE(p.nutrient_supply == world.nutrient_supply_at(11, 12));
    REQUIRE(p.shade == world.shade_at(11, 12));
    float probe_light = 0.0f;
    sim.copy_shade_view(11, 12, 12, 13, 1, nullptr, &probe_light);
    REQUIRE(p.light == probe_light);
    REQUIRE(p.light == leaf_shade_efficiency(CellType::SmallLeaf, p.shade));
    REQUIRE(p.big_leaf_light == leaf_shade_efficiency(CellType::BigLeaf, p.shade));
}

TEST_CASE("Frames are recycled once the viewer lets go of them", "[runner]") {
    Simulation sim = make_sim();
    SimRunner runner(sim);
    runner.set_viewport(0, 0, 80, 80);
    runner.set_layers(kFrameWater);
    runner.set_frame_interval(0.0);
    runner.start();
    // A viewer that keeps only the latest frame: the arrays come back
    std::vector<const float*> seen;
    uint64_t last_seq = 0;
    for (int i = 0; i < 400 && seen.size() < 30; ++i) {
        auto f = frame_where(runner, [&](const Frame& f) { return f.sequence > last_seq; });
        REQUIRE(f);
        last_seq = f->sequence;
        REQUIRE(f->water.size() == 80u * 80u);
        seen.push_back(f->water.data());
    }
    runner.stop();
    std::sort(seen.begin(), seen.end());
    const size_t distinct = static_cast<size_t>(std::unique(seen.begin(), seen.end()) - seen.begin());
    REQUIRE(seen.size() == 30);
    REQUIRE(distinct <= 6);
}
