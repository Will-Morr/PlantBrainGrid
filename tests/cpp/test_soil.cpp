// Dynamic soil: static supply map, stock per tile, the periodic soil step
// (inflow slowed as the tile fills, diffusion), roots drawing from their own
// tile and dead plants returning water and nutrients to the soil.

#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers_floating_point.hpp>
#include "core/config.hpp"
#include "core/resources.hpp"
#include "core/simulation.hpp"
#include "core/thread_pool.hpp"
#include "core/world.hpp"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <memory>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <random>
#include <string>
#include <vector>

using namespace pbg;
using Catch::Matchers::WithinAbs;
using Catch::Matchers::WithinRel;

namespace {

// Restores the whole config when the test ends, even if it fails
struct ConfigGuard {
    Config saved = get_config();
    ~ConfigGuard() { get_config() = saved; }
};

struct SoilMaps {
    std::vector<float> water, nutrients;
    bool operator==(const SoilMaps& o) const {
        // Bitwise: determinism means identical bits, not approximately equal
        return water.size() == o.water.size() && nutrients.size() == o.nutrients.size() &&
               std::memcmp(water.data(), o.water.data(), water.size() * sizeof(float)) == 0 &&
               std::memcmp(nutrients.data(), o.nutrients.data(), nutrients.size() * sizeof(float)) == 0;
    }
};

SoilMaps soil_of(const World& world) {
    SoilMaps m;
    for (int32_t y = 0; y < static_cast<int32_t>(world.height()); ++y) {
        for (int32_t x = 0; x < static_cast<int32_t>(world.width()); ++x) {
            m.water.push_back(world.water_level(x, y));
            m.nutrients.push_back(world.nutrient_level(x, y));
        }
    }
    return m;
}

double total_water(const World& world) {
    double t = 0.0;
    for (int32_t y = 0; y < static_cast<int32_t>(world.height()); ++y)
        for (int32_t x = 0; x < static_cast<int32_t>(world.width()); ++x)
            t += world.water_level(x, y);
    return t;
}

void set_all_levels(World& world, float water, float nutrients) {
    for (int32_t y = 0; y < static_cast<int32_t>(world.height()); ++y) {
        for (int32_t x = 0; x < static_cast<int32_t>(world.width()); ++x) {
            world.water_level(x, y) = water;
            world.nutrient_level(x, y) = nutrients;
        }
    }
}

std::vector<uint8_t> halt_genome() {
    return std::vector<uint8_t>(256, 0);  // HALT at the start
}

// A plant with roots, leaves and plenty of resources, placed directly. Its
// brain only halts, so nothing else changes its body.
Plant* add_rooted_plant(Simulation& sim, GridCoord at) {
    Plant* p = sim.add_plant(at, halt_genome());
    REQUIRE(p != nullptr);
    p->resources() = Resources{1000.0f, 100.0f, 100.0f};
    REQUIRE(p->place_cell(CellType::FiberRoot, {at.x + 1, at.y}, sim.world()));
    REQUIRE(p->place_cell(CellType::TapRoot, {at.x - 1, at.y}, sim.world()));
    REQUIRE(p->place_cell(CellType::SmallLeaf, {at.x, at.y + 1}, sim.world()));
    REQUIRE(p->place_cell(CellType::FiberRoot, {at.x, at.y - 1}, sim.world()));
    p->resources() = Resources{1000.0f, 100.0f, 100.0f};
    return p;
}

}  // namespace

TEST_CASE("Soil supply is the terrain scaled by the supply scale", "[soil][world]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    REQUIRE(cfg.water_supply_scale == 0.028f);
    REQUIRE(cfg.nutrient_supply_scale == 0.0065625f);
    World scaled(80, 60, 77);

    cfg.water_supply_scale = 1.0f;
    cfg.nutrient_supply_scale = 1.0f;
    World raw(80, 60, 77);  // the old static terrain levels

    float raw_min_water = 1e9f;
    for (int32_t y = 0; y < 60; ++y) {
        for (int32_t x = 0; x < 80; ++x) {
            REQUIRE(scaled.water_supply_at(x, y) == raw.water_supply_at(x, y) * 0.028f);
            REQUIRE(scaled.nutrient_supply_at(x, y) == raw.nutrient_supply_at(x, y) * 0.0065625f);
            REQUIRE(raw.nutrient_supply_at(x, y) >= 0.0f);
            raw_min_water = std::min(raw_min_water, raw.water_supply_at(x, y));
        }
    }
    REQUIRE(raw_min_water == 0.0f);  // water_min rescale still applies
    REQUIRE_THROWS(scaled.water_supply_at(80, 0));
}

TEST_CASE("Starting stock is the supply scaled so the richest tile holds the initial level", "[soil][world]") {
    ConfigGuard guard;
    World world(80, 60, 5);
    float max_ws = 0.0f, max_ns = 0.0f;
    for (int32_t y = 0; y < 60; ++y) {
        for (int32_t x = 0; x < 80; ++x) {
            max_ws = std::max(max_ws, world.water_supply_at(x, y));
            max_ns = std::max(max_ns, world.nutrient_supply_at(x, y));
        }
    }
    REQUIRE(max_ws > 0.0f);
    REQUIRE(max_ns > 0.0f);
    float max_w = 0.0f, max_n = 0.0f, min_w = 1e9f, min_n = 1e9f;
    for (int32_t y = 0; y < 60; ++y) {
        for (int32_t x = 0; x < 80; ++x) {
            const float w = world.water_level(x, y), n = world.nutrient_level(x, y);
            REQUIRE(w == world.water_supply_at(x, y) * (100.0f / max_ws));
            REQUIRE(n == world.nutrient_supply_at(x, y) * (100.0f / max_ns));
            if (world.nutrient_supply_at(x, y) == 0.0f) REQUIRE(n == 0.0f);
            max_w = std::max(max_w, w); min_w = std::min(min_w, w);
            max_n = std::max(max_n, n); min_n = std::min(min_n, n);
        }
    }
    REQUIRE_THAT(max_w, WithinAbs(100.0f, 1e-3f));
    REQUIRE_THAT(max_n, WithinAbs(100.0f, 1e-3f));
    REQUIRE(min_w == 0.0f);  // the driest tile has no supply (water_min rescale)
    REQUIRE(min_n == 0.0f);  // nutrient-free land starts empty

    get_config().soil_initial_level = 37.0f;
    World other(80, 60, 5);
    float top = 0.0f;
    for (int32_t y = 0; y < 60; ++y)
        for (int32_t x = 0; x < 80; ++x) top = std::max(top, other.water_level(x, y));
    REQUIRE_THAT(top, WithinAbs(37.0f, 1e-3f));

    // reset_soil brings a changed map back to the starting stock, the same
    // for any number of threads
    SoilMaps fresh = soil_of(other);
    set_all_levels(other, 5.0f, 5.0f);
    ThreadPool pool(4);
    other.reset_soil(&pool);
    REQUIRE(soil_of(other) == fresh);
}

TEST_CASE("Soil step timing", "[soil][world]") {
    ConfigGuard guard;
    World world(8, 8, 1);
    world.set_tick(0);
    REQUIRE(world.soil_step_due());
    world.set_tick(7);
    REQUIRE_FALSE(world.soil_step_due());
    world.set_tick(16);
    REQUIRE(world.soil_step_due());
    get_config().soil_update_interval = 0;  // disabled
    REQUIRE_FALSE(world.soil_step_due());
}

TEST_CASE("Soil inflow is supply x season x interval", "[soil][world]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    cfg.soil_blur_strength = 0.0f;  // inflow only
    World world(64, 64, 9);
    set_all_levels(world, 0.0f, 0.0f);
    const float interval = static_cast<float>(cfg.soil_update_interval);

    SECTION("Spring") {
        world.set_tick(cfg.seasons[0].start_tick + 7);
        REQUIRE(world.current_season_index() == 0);
        world.step_soil();
        for (int32_t y = 0; y < 64; y += 3) {
            for (int32_t x = 0; x < 64; x += 3) {
                REQUIRE(world.water_level(x, y) ==
                        world.water_supply_at(x, y) * (cfg.seasons[0].water_mult * interval));
                REQUIRE(world.nutrient_level(x, y) ==
                        world.nutrient_supply_at(x, y) * (cfg.seasons[0].nutrient_mult * interval));
            }
        }
    }

    SECTION("Winter has no water inflow") {
        world.set_tick(cfg.seasons[3].start_tick + 9);
        REQUIRE(world.current_season_index() == 3);
        REQUIRE(cfg.seasons[3].water_mult == 0.0f);
        world.step_soil();
        bool any_nutrients = false;
        for (int32_t y = 0; y < 64; ++y) {
            for (int32_t x = 0; x < 64; ++x) {
                REQUIRE(world.water_level(x, y) == 0.0f);
                REQUIRE(world.nutrient_level(x, y) ==
                        world.nutrient_supply_at(x, y) * (cfg.seasons[3].nutrient_mult * interval));
                any_nutrients |= world.nutrient_level(x, y) > 0.0f;
            }
        }
        REQUIRE(any_nutrients);
    }

    SECTION("Inflow alone never fills a tile past soil_capacity") {
        cfg.water_supply_scale = 50.0f;  // far more inflow than the room left
        cfg.nutrient_supply_scale = 50.0f;
        World wet(64, 64, 9);
        set_all_levels(wet, 99.99f, 10.0f);
        wet.set_tick(8);
        wet.step_soil();
        float max_level = 0.0f;
        for (int32_t y = 0; y < 64; ++y) {
            for (int32_t x = 0; x < 64; ++x) {
                REQUIRE(wet.water_level(x, y) <= cfg.soil_capacity);
                REQUIRE(wet.nutrient_level(x, y) <= cfg.soil_capacity);
                max_level = std::max(max_level, wet.nutrient_level(x, y));
            }
        }
        REQUIRE(max_level == cfg.soil_capacity);
    }
}

namespace {

// The D1 inflow rule, written out: factor 1 up to the falloff level, linear
// to 0 at the capacity, 0 above; the inflow is also limited to the room left
float expected_after_inflow(float level, float supply, float season_mult) {
    const auto& cfg = get_config();
    const float in = season_mult * static_cast<float>(cfg.soil_update_interval);
    const float room = cfg.soil_capacity - level;
    const float span = cfg.soil_capacity - cfg.soil_refill_falloff_level;
    const float factor = span > 0.0f ? std::min(1.0f, std::max(0.0f, room / span)) : 1.0f;
    return level + std::min(supply * in * factor, std::max(0.0f, room));
}

}  // namespace

TEST_CASE("Soil refill slows down as a tile fills; nothing clamps the stock", "[soil][world]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    REQUIRE(cfg.soil_refill_falloff_level == 75.0f);
    REQUIRE(cfg.soil_capacity == 100.0f);
    cfg.soil_blur_strength = 0.0f;  // inflow only
    const float levels[] = {0.0f, 30.0f, 74.0f, 75.0f, 80.0f, 87.5f, 95.0f,
                            99.0f, 99.99f, 100.0f, 100.5f, 140.0f, 1000.0f};
    const size_t nlev = std::size(levels);

    auto check = [&](float supply_scale) {
        cfg.water_supply_scale = supply_scale;
        cfg.nutrient_supply_scale = supply_scale;
        World world(48, 40, 9);
        for (int32_t y = 0; y < 40; ++y)
            for (int32_t x = 0; x < 48; ++x) {
                world.water_level(x, y) = levels[(x + y) % nlev];
                world.nutrient_level(x, y) = levels[(x + 2 * y) % nlev];
            }
        world.set_tick(8);
        const float wm = cfg.seasons[world.current_season_index()].water_mult;
        const float nm = cfg.seasons[world.current_season_index()].nutrient_mult;
        world.step_soil();
        for (int32_t y = 0; y < 40; ++y) {
            for (int32_t x = 0; x < 48; ++x) {
                const float lw = levels[(x + y) % nlev];
                const float ln = levels[(x + 2 * y) % nlev];
                REQUIRE(world.water_level(x, y) == expected_after_inflow(lw, world.water_supply_at(x, y), wm));
                REQUIRE(world.nutrient_level(x, y) ==
                        expected_after_inflow(ln, world.nutrient_supply_at(x, y), nm));
                // At or above the capacity nothing flows in, and nothing is taken away
                if (lw >= 100.0f) REQUIRE(world.water_level(x, y) == lw);
                if (lw <= 75.0f && lw + world.water_supply_at(x, y) * wm * 8.0f <= 100.0f) {
                    // Full rate up to the falloff level
                    REQUIRE(world.water_level(x, y) == lw + world.water_supply_at(x, y) * (wm * 8.0f));
                }
            }
        }
    };
    SECTION("Normal supply") { check(0.1f); }
    SECTION("Supply large enough to hit the room limit") { check(30.0f); }

    SECTION("Half way between the falloff level and the capacity: half rate") {
        World world(16, 16, 9);
        set_all_levels(world, 87.5f, 87.5f);
        world.set_tick(8);
        const float wm = cfg.seasons[0].water_mult;
        world.step_soil();
        const float s = world.water_supply_at(5, 5);
        REQUIRE(s > 0.0f);
        REQUIRE_THAT(world.water_level(5, 5), WithinAbs(87.5f + 0.5f * s * wm * 8.0f, 1e-5f));
    }

    SECTION("Falloff level at or above the capacity: full rate up to the capacity") {
        cfg.soil_refill_falloff_level = 100.0f;
        cfg.water_supply_scale = 30.0f;
        World world(16, 16, 9);
        set_all_levels(world, 90.0f, 120.0f);
        world.set_tick(8);
        const float wm = cfg.seasons[0].water_mult;
        world.step_soil();
        for (int32_t y = 0; y < 16; ++y) {
            for (int32_t x = 0; x < 16; ++x) {
                const float s = world.water_supply_at(x, y) * (wm * 8.0f);
                REQUIRE(world.water_level(x, y) == 90.0f + std::min(s, 10.0f));
                REQUIRE(world.nutrient_level(x, y) == 120.0f);
            }
        }
    }

    SECTION("The blur may carry soil past the capacity") {
        cfg.soil_blur_radius = 1;
        cfg.soil_blur_strength = 0.5f;
        cfg.water_supply_scale = 0.0f;
        World world(16, 16, 9);
        set_all_levels(world, 100.0f, 100.0f);
        world.water_level(8, 8) = 1000.0f;
        world.step_soil();
        // 3x3 mean around the spike is 200; every tile moves half way to its mean
        REQUIRE_THAT(world.water_level(8, 9), WithinAbs(150.0f, 1e-3f));
        REQUIRE_THAT(world.water_level(9, 9), WithinAbs(150.0f, 1e-3f));
        REQUIRE_THAT(world.water_level(8, 8), WithinAbs(600.0f, 1e-3f));
        REQUIRE_THAT(world.water_level(8, 10), WithinAbs(100.0f, 1e-3f));
    }
}

TEST_CASE("The soil blur conserves mass and stops at the edge", "[soil][world]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    cfg.water_supply_scale = 0.0f;  // no inflow: only the blur moves soil
    cfg.nutrient_supply_scale = 0.0f;
    World world(32, 24, 3);

    SECTION("Defaults: every tile moves a quarter of the way to the mean of the 11 x 11 square around it") {
        REQUIRE(cfg.soil_blur_radius == 5);
        REQUIRE(cfg.soil_blur_strength == 0.25f);
        set_all_levels(world, 0.0f, 0.0f);
        world.nutrient_level(15, 12) = 121.0f;
        world.step_soil();
        for (int32_t y = 0; y < 24; ++y) {
            for (int32_t x = 0; x < 32; ++x) {
                const bool inside = std::abs(x - 15) <= 5 && std::abs(y - 12) <= 5;
                const bool spike = x == 15 && y == 12;
                // mean 1 in the square: the spike 121 -> 121 + 0.25 (1 - 121)
                const float want = spike ? 91.0f : inside ? 0.25f : 0.0f;
                REQUIRE_THAT(world.nutrient_level(x, y), WithinAbs(want, 1e-4f));
            }
        }
    }

    SECTION("A spike in a corner spreads only onto the map (the edge mirrors)") {
        cfg.soil_blur_radius = 1;
        cfg.soil_blur_strength = 1.0f;
        set_all_levels(world, 0.0f, 0.0f);
        world.water_level(0, 0) = 90.0f;
        world.step_soil();
        // Of the 3 x 3 squares holding (0, 0), mirrored copies included: 4 are
        // centred on (0, 0), 2 on each edge neighbour, 1 on (1, 1)
        REQUIRE_THAT(world.water_level(0, 0), WithinAbs(40.0f, 1e-4f));
        REQUIRE_THAT(world.water_level(1, 0), WithinAbs(20.0f, 1e-4f));
        REQUIRE_THAT(world.water_level(0, 1), WithinAbs(20.0f, 1e-4f));
        REQUIRE_THAT(world.water_level(1, 1), WithinAbs(10.0f, 1e-4f));
        REQUIRE(world.water_level(2, 0) == 0.0f);
        REQUIRE_THAT(total_water(world), WithinAbs(90.0, 1e-3));
    }

    SECTION("Strength blends the tile with its neighbourhood mean") {
        cfg.soil_blur_radius = 2;
        cfg.soil_blur_strength = 0.25f;
        set_all_levels(world, 0.0f, 0.0f);
        world.nutrient_level(10, 10) = 100.0f;
        world.step_soil();
        REQUIRE_THAT(world.nutrient_level(10, 10), WithinAbs(75.0f + 1.0f, 1e-4f));
        REQUIRE_THAT(world.nutrient_level(12, 8), WithinAbs(1.0f, 1e-4f));
        REQUIRE(world.nutrient_level(13, 10) == 0.0f);
    }

    SECTION("Random levels: total is conserved, all corners and edges included") {
        std::mt19937 rng(1);
        std::uniform_real_distribution<float> level(0.0f, 100.0f);
        for (int32_t y = 0; y < 24; ++y)
            for (int32_t x = 0; x < 32; ++x)
                world.water_level(x, y) = level(rng);
        const double before = total_water(world);
        for (int i = 0; i < 20; ++i) world.step_soil();
        REQUIRE_THAT(total_water(world), WithinRel(before, 1e-5));
        for (int32_t y = 0; y < 24; ++y) {
            for (int32_t x = 0; x < 32; ++x) {
                REQUIRE(world.water_level(x, y) >= 0.0f);
                REQUIRE(world.water_level(x, y) <= 100.0f);
            }
        }
    }

    SECTION("A uniform map stays exactly uniform") {
        set_all_levels(world, 100.0f, 42.0f);
        world.step_soil();
        for (int32_t y = 0; y < 24; ++y) {
            for (int32_t x = 0; x < 32; ++x) {
                REQUIRE(world.water_level(x, y) == 100.0f);
                REQUIRE(world.nutrient_level(x, y) == 42.0f);
            }
        }
    }
}

TEST_CASE("Soil step gives identical results on any number of threads", "[soil][threads]") {
    ConfigGuard guard;
    World serial(200, 150, 11);
    World pooled(200, 150, 11);
    std::mt19937 rng(2);
    // Some tiles above the capacity (deposits), most in the refill ramp or below
    std::uniform_real_distribution<float> level(0.0f, 130.0f);
    for (int32_t y = 0; y < 150; ++y) {
        for (int32_t x = 0; x < 200; ++x) {
            const float w = level(rng), n = level(rng);
            serial.water_level(x, y) = pooled.water_level(x, y) = w;
            serial.nutrient_level(x, y) = pooled.nutrient_level(x, y) = n;
        }
    }
    ThreadPool pool(5);
    for (uint64_t t = 8; t <= 800; t += 8) {
        serial.set_tick(t);
        pooled.set_tick(t);
        serial.step_soil(nullptr);
        pooled.step_soil(&pool);
    }
    REQUIRE(soil_of(serial) == soil_of(pooled));
}

TEST_CASE("Soil step matches a direct implementation of the rule", "[soil][world]") {
    ConfigGuard guard;
    const auto& cfg = get_config();
    ThreadPool pool(4);
    // Odd sizes: single rows and columns, chunks of one row, partial blocks
    const std::pair<uint32_t, uint32_t> sizes[] = {{1, 1}, {1, 37}, {37, 1}, {2, 2}, {17, 33}, {70, 49}};
    for (auto [w, h] : sizes) {
        INFO(w << "x" << h);
        World world(w, h, 31);
        std::mt19937 rng(w * 1000 + h);
        std::uniform_real_distribution<float> level(0.0f, 130.0f);
        for (uint32_t i = 0; i < w * h; ++i) {
            world.water_levels()[i] = level(rng);
            world.nutrient_levels()[i] = level(rng);
        }
        world.set_tick(8);
        const SeasonDef& season = world.current_season();
        // Inflow snapshot, then the mean of the mirrored (2r+1) x (2r+1) square:
        // horizontal sums left to right, then vertical sums top to bottom
        const int64_t r = cfg.soil_blur_radius;
        auto mirror = [](int64_t i, int64_t n) {
            while (i < 0 || i >= n) i = i < 0 ? -i - 1 : 2 * n - i - 1;
            return i;
        };
        auto expect = [&](const float* lv, const float* supply, float mult) {
            std::vector<float> snap(w * h), hs(w * h), out(w * h);
            for (uint32_t i = 0; i < w * h; ++i) snap[i] = expected_after_inflow(lv[i], supply[i], mult);
            for (int64_t y = 0; y < h; ++y) {
                for (int64_t x = 0; x < w; ++x) {
                    float sum = snap[y * w + mirror(x - r, w)];
                    for (int64_t k = 1; k <= 2 * r; ++k) sum += snap[y * w + mirror(x - r + k, w)];
                    hs[y * w + x] = sum;
                }
            }
            const float taps = static_cast<float>(2 * r + 1);
            for (int64_t y = 0; y < h; ++y) {
                for (int64_t x = 0; x < w; ++x) {
                    float sum = hs[mirror(y - r, h) * w + x];
                    for (int64_t k = 1; k <= 2 * r; ++k) sum += hs[mirror(y - r + k, h) * w + x];
                    const float c = snap[y * w + x];
                    out[y * w + x] = c + cfg.soil_blur_strength * (sum / (taps * taps) - c);
                }
            }
            return out;
        };
        const std::vector<float> want_w = expect(world.water_levels(), world.water_supply(), season.water_mult);
        const std::vector<float> want_n =
            expect(world.nutrient_levels(), world.nutrient_supply(), season.nutrient_mult);
        world.step_soil(&pool);
        for (uint32_t i = 0; i < w * h; ++i) {
            REQUIRE(world.water_levels()[i] == want_w[i]);
            REQUIRE(world.nutrient_levels()[i] == want_n[i]);
        }
    }
}

TEST_CASE("Root draw falls off below the falloff level", "[soil][resources]") {
    ConfigGuard guard;
    REQUIRE(get_config().soil_draw_falloff_level == 50.0f);
    REQUIRE(ResourceSystem::soil_draw(100.0f, 2.0f) == 2.0f);
    REQUIRE(ResourceSystem::soil_draw(50.0f, 2.0f) == 2.0f);
    REQUIRE_THAT(ResourceSystem::soil_draw(25.0f, 2.0f), WithinAbs(1.0f, 1e-6f));
    REQUIRE_THAT(ResourceSystem::soil_draw(5.0f, 2.0f), WithinAbs(0.2f, 1e-6f));
    REQUIRE(ResourceSystem::soil_draw(0.0f, 2.0f) == 0.0f);
    REQUIRE(ResourceSystem::soil_draw(-3.0f, 2.0f) == 0.0f);
    REQUIRE(ResourceSystem::soil_draw(30.0f, 0.0f) == 0.0f);
    // Never more than the tile holds
    REQUIRE(ResourceSystem::soil_draw(60.0f, 1000.0f) == 60.0f);
    REQUIRE(ResourceSystem::soil_draw(10.0f, 1000.0f) <= 10.0f);
}

TEST_CASE("Roots draw from their own tile and never below zero", "[soil][resources]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    World world(30, 30, 4);
    set_all_levels(world, 100.0f, 100.0f);
    Plant plant(1, {10, 10}, halt_genome());
    world.cell_at(10, 10).plant_id = 1;
    world.cell_at(10, 10).cell_type = CellType::Primary;
    plant.resources() = Resources{1e6f, 100.0f, 100.0f};
    REQUIRE(plant.place_cell(CellType::TapRoot, {11, 10}, world));
    plant.resources() = Resources{1e6f, 100.0f, 100.0f};

    world.water_level(11, 10) = 60.0f;
    world.nutrient_level(11, 10) = 60.0f;
    world.water_level(10, 10) = 60.0f;
    const float neighbour_before = world.water_level(12, 10);

    ResourceTickResult r = ResourceSystem::process_tick(plant, world);
    REQUIRE_THAT(r.water_extracted, WithinAbs(cfg.tap_root_water_rate + cfg.primary_water_rate, 1e-5f));
    REQUIRE_THAT(world.water_level(11, 10), WithinAbs(60.0f - cfg.tap_root_water_rate, 1e-5f));
    REQUIRE_THAT(world.nutrient_level(11, 10), WithinAbs(60.0f - cfg.tap_root_nutrient_rate, 1e-5f));
    REQUIRE_THAT(world.water_level(10, 10), WithinAbs(60.0f - cfg.primary_water_rate, 1e-5f));
    REQUIRE(world.nutrient_level(10, 10) == 100.0f);  // the primary draws water only
    REQUIRE(world.water_level(12, 10) == neighbour_before);

    // With no inflow the tile drains towards zero but never below it
    for (int i = 0; i < 3000; ++i) {
        plant.resources() = Resources{1e6f, 0.0f, 0.0f};
        ResourceSystem::process_tick(plant, world);
        REQUIRE(world.water_level(11, 10) >= 0.0f);
        REQUIRE(world.water_level(10, 10) >= 0.0f);
    }
    REQUIRE(world.water_level(11, 10) < 1.0f);
}

TEST_CASE("A plant never draws more than it can store", "[soil][resources]") {
    ConfigGuard guard;
    auto& cfg = get_config();
    World world(30, 30, 4);
    set_all_levels(world, 100.0f, 100.0f);
    Plant plant(1, {10, 10}, halt_genome());
    world.cell_at(10, 10).plant_id = 1;
    world.cell_at(10, 10).cell_type = CellType::Primary;
    plant.resources() = Resources{1e6f, 100.0f, 100.0f};
    REQUIRE(plant.place_cell(CellType::TapRoot, {11, 10}, world));
    REQUIRE(plant.place_cell(CellType::FiberRoot, {9, 10}, world));
    const float cap = cfg.base_resource_cap;
    const float want_water = cfg.tap_root_water_rate + cfg.fiber_root_water_rate + cfg.primary_water_rate;
    const float want_nutrients = cfg.tap_root_nutrient_rate + cfg.fiber_root_nutrient_rate;

    SECTION("Partly full: every draw is scaled by the same factor") {
        plant.resources() = Resources{1e6f, cap - 1.0f, cap - 0.5f};
        ResourceTickResult r = ResourceSystem::process_tick(plant, world);
        const float fw = 1.0f / want_water;
        const float fn = 0.5f / want_nutrients;
        REQUIRE_THAT(r.water_extracted, WithinAbs(1.0f, 1e-5f));
        REQUIRE_THAT(r.nutrients_extracted, WithinAbs(0.5f, 1e-5f));
        REQUIRE_THAT(world.water_level(11, 10), WithinAbs(100.0f - cfg.tap_root_water_rate * fw, 1e-4f));
        REQUIRE_THAT(world.water_level(9, 10), WithinAbs(100.0f - cfg.fiber_root_water_rate * fw, 1e-4f));
        REQUIRE_THAT(world.water_level(10, 10), WithinAbs(100.0f - cfg.primary_water_rate * fw, 1e-4f));
        REQUIRE_THAT(world.nutrient_level(9, 10),
                     WithinAbs(100.0f - cfg.fiber_root_nutrient_rate * fn, 1e-4f));
        // Income filled the store exactly, then maintenance was paid
        REQUIRE_THAT(plant.resources().water, WithinAbs(cap - r.water_maintenance, 1e-3f));
    }

    SECTION("Full: nothing is drawn") {
        plant.resources() = Resources{1e6f, cap, cap};
        ResourceTickResult r = ResourceSystem::process_tick(plant, world);
        REQUIRE(r.water_extracted == 0.0f);
        REQUIRE(r.nutrients_extracted == 0.0f);
        REQUIRE(world.water_level(11, 10) == 100.0f);
        REQUIRE(world.nutrient_level(9, 10) == 100.0f);
        REQUIRE(world.water_level(10, 10) == 100.0f);
    }

    SECTION("Over the cap (a store cell was lost): nothing drawn, clamped") {
        plant.resources() = Resources{1e6f, cap + 50.0f, cap};
        ResourceTickResult r = ResourceSystem::process_tick(plant, world);
        REQUIRE(r.water_extracted == 0.0f);
        REQUIRE(world.water_level(11, 10) == 100.0f);
        REQUIRE_THAT(plant.resources().water, WithinAbs(cap - r.water_maintenance, 1e-3f));
    }

    SECTION("Room to spare: full draw") {
        plant.resources() = Resources{1e6f, 0.0f, 0.0f};
        ResourceTickResult r = ResourceSystem::process_tick(plant, world);
        REQUIRE_THAT(r.water_extracted, WithinAbs(want_water, 1e-5f));
        REQUIRE_THAT(r.nutrients_extracted, WithinAbs(want_nutrients, 1e-5f));
    }
}

TEST_CASE("A lone root settles at a level between empty and full", "[soil][resources]") {
    ConfigGuard guard;
    const auto& cfg = get_config();
    World world(64, 64, 21);
    // The wettest tile away from the edge, so the root has some inflow
    GridCoord root{0, 0};
    float best = -1.0f;
    for (int32_t y = 4; y < 60; ++y) {
        for (int32_t x = 4; x < 60; ++x) {
            const float s = world.water_supply_at(x, y) + world.nutrient_supply_at(x, y);
            if (s > best) { best = s; root = {x, y}; }
        }
    }
    REQUIRE(world.water_supply_at(root.x, root.y) > 0.0f);
    REQUIRE(world.nutrient_supply_at(root.x, root.y) > 0.0f);

    const GridCoord primary{root.x - 1, root.y};
    Plant plant(1, primary, halt_genome());
    world.cell_at(primary).plant_id = 1;
    world.cell_at(primary).cell_type = CellType::Primary;
    plant.resources() = Resources{1e6f, 100.0f, 100.0f};
    REQUIRE(plant.place_cell(CellType::FiberRoot, root, world));

    // Mean root-tile level over each season cycle
    const uint32_t cycle = cfg.season_cycle_length;
    std::vector<double> water_means, nutrient_means;
    double water_sum = 0.0, nutrient_sum = 0.0;
    for (uint32_t t = 1; t <= 8 * cycle; ++t) {
        world.advance_tick();
        if (world.soil_step_due()) world.step_soil();
        plant.resources() = Resources{1e6f, 0.0f, 0.0f};  // storage never limits
        ResourceSystem::process_tick(plant, world);
        water_sum += world.water_level(root);
        nutrient_sum += world.nutrient_level(root);
        if (t % cycle == 0) {
            water_means.push_back(water_sum / cycle);
            nutrient_means.push_back(nutrient_sum / cycle);
            water_sum = nutrient_sum = 0.0;
        }
    }
    INFO("water means " << water_means.front() << " ... " << water_means.back()
         << ", nutrient means " << nutrient_means.front() << " ... " << nutrient_means.back());
    // Drawn down from full, but not to nothing...
    REQUIRE(water_means.back() > 1.0);
    REQUIRE(water_means.back() < 95.0);
    REQUIRE(nutrient_means.back() > 1.0);
    REQUIRE(nutrient_means.back() < 95.0);
    // ...and settled: the last two cycles look alike
    const size_t n = water_means.size();
    REQUIRE_THAT(water_means[n - 1], WithinRel(water_means[n - 2], 0.05));
    REQUIRE_THAT(nutrient_means[n - 1], WithinRel(nutrient_means[n - 2], 0.05));
}

TEST_CASE("Soil in a running simulation", "[soil][determinism]") {
    ConfigGuard guard;

    SECTION("Plants change the soil and the state hash sees it") {
        Simulation sim(48, 48, 8);
        add_rooted_plant(sim, {20, 20});
        sim.run(20);
        REQUIRE(sim.world().water_level(21, 20) < 100.0f);
        REQUIRE(sim.world().nutrient_level(21, 20) < 100.0f);
        // Diffusion has started to pull soil in from around the plant
        REQUIRE(sim.world().nutrient_level(23, 20) < 100.0f);

        const uint64_t h = sim.state_hash();
        sim.world().nutrient_level(40, 40) -= 1.0f;  // an empty tile
        REQUIRE(sim.state_hash() != h);
    }

    SECTION("Soil is identical for any thread count") {
        SoilMaps reference;
        for (unsigned threads : {1u, 3u, 8u}) {
            INFO("threads=" << threads);
            Simulation sim(96, 80, 12);
            sim.set_thread_count(threads);
            for (int y = 10; y < 80; y += 20)
                for (int x = 10; x < 96; x += 20) add_rooted_plant(sim, {x, y});
            sim.run(150);
            SoilMaps m = soil_of(sim.world());
            if (threads == 1) reference = m;
            else REQUIRE(m == reference);
        }
    }

    SECTION("Save, load and continue matches an uninterrupted run") {
        const std::string path = "/tmp/pbg_soil_resume_test.bin";
        Simulation a(64, 64, 13);
        for (int y = 10; y < 64; y += 20)
            for (int x = 10; x < 64; x += 20) add_rooted_plant(a, {x, y});
        a.run(29);  // between two soil steps
        REQUIRE(a.save_state(path));
        const SoilMaps saved = soil_of(a.world());
        a.run(40);

        Simulation b(8, 8, 1);
        b.load_state(path);
        REQUIRE(soil_of(b.world()) == saved);
        b.run(40);
        REQUIRE(soil_of(b.world()) == soil_of(a.world()));
        REQUIRE(b.state_hash() == a.state_hash());
        std::remove(path.c_str());
    }

    SECTION("A version 2 save loads with soil at the starting stock") {
        const std::string path = "/tmp/pbg_soil_v2_test.bin";
        Simulation a(40, 30, 14);
        add_rooted_plant(a, {20, 15});
        a.run(30);
        REQUIRE(a.save_state(path));

        // Turn the file into version 2: patch the version, drop the v3/v4-only
        // per-cell (v4: u16 shade, u8 exposed_sides) and per-plant (u8 env_dirty)
        // fields and the soil section
        std::vector<char> bytes;
        {
            std::ifstream f(path, std::ios::binary);
            bytes.assign(std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>());
        }
        const size_t soil_bytes = sizeof(uint64_t) + 40 * 30 * 2 * sizeof(float);
        REQUIRE(bytes.size() > soil_bytes);
        uint64_t tiles;
        std::memcpy(&tiles, &bytes[bytes.size() - soil_bytes], sizeof(tiles));
        REQUIRE(tiles == 40 * 30);
        bytes.resize(bytes.size() - soil_bytes);
        std::vector<char> out;
        size_t at = 0;
        auto copy = [&](size_t n) { out.insert(out.end(), bytes.begin() + at, bytes.begin() + at + n); at += n; };
        auto skip = [&](size_t n) { at += n; };
        auto peek = [&](auto v) { std::memcpy(&v, &bytes[at], sizeof(v)); return v; };
        copy(40 + 8);  // header, world tick
        const uint64_t fires = peek(uint64_t{});
        copy(8 + fires * 11);
        const uint64_t plants = peek(uint64_t{});
        copy(8);
        for (uint64_t i = 0; i < plants; ++i) {
            copy(8 + 4 + 4 + 1 + 8 + 12);
            const uint32_t cells = peek(uint32_t{});
            copy(4);
            for (uint32_t c = 0; c < cells; ++c) { copy(1 + 4 + 4 + 1 + 8); skip(2 + 1); }
            for (int g = 0; g < 2; ++g) { const uint64_t n = peek(uint64_t{}); copy(8 + n); }
            copy(2 + 1);
            skip(1);
        }
        copy(bytes.size() - at);  // seeds
        const uint32_t v2 = 2;
        std::memcpy(&out[4], &v2, sizeof(v2));
        {
            std::ofstream f(path, std::ios::binary | std::ios::trunc);
            f.write(out.data(), static_cast<std::streamsize>(out.size()));
        }

        Simulation b(8, 8, 1);
        b.load_state(path);
        REQUIRE(b.tick() == a.tick());
        REQUIRE(b.plants().size() == a.plants().size());
        // The starting stock of a new world of that seed and size
        World fresh(40, 30, 14);
        REQUIRE(b.world().water_level(21, 15) == fresh.water_level(21, 15));
        REQUIRE(b.world().nutrient_level(21, 15) == fresh.nutrient_level(21, 15));
        b.run(5);  // and it keeps running
        std::remove(path.c_str());
    }
}

// ─── D2: dead plants return water and nutrients to the soil ─────────────────

namespace {

struct Death {
    uint64_t id;
    Resources res;
    std::vector<GridCoord> tiles;
};

// Records what each plant has when it is removed
std::vector<Death>* watch_deaths(Simulation& sim) {
    auto* log = new std::vector<Death>();
    sim.on_plant_death([log](const Plant& p) {
        Death d{p.id(), p.resources(), {}};
        for (const auto& c : p.cells()) d.tiles.push_back(c.position);
        log->push_back(d);
    });
    return log;
}

// Plant at `at` with free cells of the given types at the given offsets
Plant* add_body(Simulation& sim, GridCoord at, std::initializer_list<std::pair<CellType, GridCoord>> cells) {
    Plant* p = sim.add_plant(at, halt_genome());
    REQUIRE(p != nullptr);
    for (const auto& [type, off] : cells) {
        REQUIRE(p->place_cell_free(type, {at.x + off.x, at.y + off.y}, sim.world()));
    }
    return p;
}

void zero_soil(World& world, const std::vector<GridCoord>& tiles) {
    for (const auto& t : tiles) {
        world.water_level(t) = 0.0f;
        world.nutrient_level(t) = 0.0f;
    }
}

}  // namespace

TEST_CASE("Dead plants return their water and nutrients to the soil", "[soil][death]") {
    ConfigGuard guard;
    Simulation sim(40, 40, 3);
    std::unique_ptr<std::vector<Death>> deaths(watch_deaths(sim));
    const GridCoord at{20, 20};
    const std::vector<GridCoord> tiles{{20, 20}, {21, 20}, {19, 20}, {20, 21}};
    const GridCoord outside{25, 25};
    const float outside_water = sim.world().water_level(outside);

    SECTION("Starvation (energy): water and nutrients split evenly over its 4 tiles") {
        add_body(sim, at, {{CellType::FiberRoot, {1, 0}}, {CellType::Bark, {-1, 0}},
                           {CellType::TapRoot, {0, 1}}})
            ->resources() = Resources{0.05f, 40.0f, 12.0f};  // less energy than the upkeep
        zero_soil(sim.world(), tiles);                    // so the roots draw nothing
        sim.advance_tick();
        REQUIRE(sim.plants().empty());
        REQUIRE(deaths->size() == 1);
        const Death& d = deaths->front();
        REQUIRE(d.res.energy < 0.0f);
        // What was left after this tick's upkeep (water upkeep only)
        REQUIRE(d.res.water > 39.0f);
        REQUIRE(d.res.water < 40.0f);
        REQUIRE(d.res.nutrients == 12.0f);  // no nutrient upkeep for these cells
        REQUIRE(d.tiles.size() == 4);
        for (const auto& t : tiles) {
            REQUIRE(std::find(d.tiles.begin(), d.tiles.end(), t) != d.tiles.end());
            REQUIRE(sim.world().water_level(t) == d.res.water / 4.0f);
            REQUIRE(sim.world().nutrient_level(t) == d.res.nutrients / 4.0f);
            REQUIRE_FALSE(sim.world().cell_at(t).is_occupied());
        }
        REQUIRE(sim.world().water_level(outside) == outside_water);
    }

    SECTION("Starvation (water): negative water deposits nothing, nutrients still do") {
        add_body(sim, at, {{CellType::FiberRoot, {1, 0}}, {CellType::Bark, {-1, 0}},
                           {CellType::TapRoot, {0, 1}}})
            ->resources() = Resources{100.0f, 0.01f, 8.0f};
        zero_soil(sim.world(), tiles);
        sim.advance_tick();
        REQUIRE(sim.plants().empty());
        const Death& d = deaths->front();
        REQUIRE(d.res.water < 0.0f);
        for (const auto& t : tiles) {
            REQUIRE(sim.world().water_level(t) == 0.0f);
            REQUIRE(sim.world().nutrient_level(t) == d.res.nutrients / 4.0f);
        }
        REQUIRE(d.res.nutrients == 8.0f);
    }

    SECTION("Old age: deposits added to what the tiles hold, with no clamp") {
        get_config().max_plant_age = 3;
        Plant* p = add_body(sim, at, {{CellType::Bark, {1, 0}}, {CellType::Bark, {-1, 0}},
                                      {CellType::SmallLeaf, {0, 1}}});
        p->resources() = Resources{100.0f, 300.0f, 50.0f};
        for (const auto& t : tiles) {
            sim.world().water_level(t) = 95.0f;
            sim.world().nutrient_level(t) = 30.0f;
        }
        sim.world().water_level(at) = 0.0f;  // the primary draws nothing
        for (int i = 0; i < 3 && !sim.plants().empty(); ++i) sim.advance_tick();
        REQUIRE(sim.plants().empty());
        const Death& d = deaths->front();
        REQUIRE(d.res.water > 290.0f);
        REQUIRE(d.res.energy > 0.0f);
        const float w = d.res.water / 4.0f;
        const float n = d.res.nutrients / 4.0f;
        REQUIRE(sim.world().water_level(at) == 0.0f + w);
        for (const auto& t : tiles) {
            if (t == at) continue;
            REQUIRE(sim.world().water_level(t) == 95.0f + w);  // well above 100
            REQUIRE(sim.world().nutrient_level(t) == 30.0f + n);
        }
        REQUIRE(sim.world().water_level(at.x + 1, at.y) > get_config().soil_capacity);
    }

    SECTION("Primary destroyed by fire: deposits on every listed cell, the primary included") {
        get_config().fire_water_threshold = 1e9f;
        get_config().soil_update_interval = 0;  // no diffusion onto the zeroed tiles
        Plant* p = add_body(sim, at, {{CellType::Bark, {1, 0}}, {CellType::Bark, {-1, 0}},
                                      {CellType::Bark, {0, 1}}});
        p->resources() = Resources{100.0f, 60.0f, 20.0f};
        zero_soil(sim.world(), tiles);
        sim.world().ignite(at);
        REQUIRE(sim.world().cell_at(at).is_on_fire());
        for (int i = 0; i < 40 && !sim.plants().empty(); ++i) sim.advance_tick();
        REQUIRE(sim.plants().empty());
        const Death& d = deaths->front();
        REQUIRE(d.tiles.size() == 4);
        for (const auto& t : tiles) {
            REQUIRE(sim.world().water_level(t) == d.res.water / 4.0f);
            REQUIRE(sim.world().nutrient_level(t) == d.res.nutrients / 4.0f);
            REQUIRE_FALSE(sim.world().cell_at(t).is_on_fire());
        }
    }

    SECTION("Cells off the map lose their share; no cells deposits on the primary") {
        // A plant whose (restored) cell list has a cell off the map
        Plant* p = sim.add_plant({0, 5}, halt_genome());
        std::vector<PlantCell> cells{PlantCell(CellType::Primary, {0, 5}),
                                     PlantCell(CellType::Bark, {-1, 5})};
        p->restore_cells(cells);
        p->resources() = Resources{1.0f, 10.0f, 6.0f};
        sim.world().water_level(0, 5) = 0.0f;
        sim.world().nutrient_level(0, 5) = 0.0f;
        p->kill();
        // A plant with no cells at all
        Plant* q = sim.add_plant({30, 30}, halt_genome());
        q->restore_cells({});
        q->resources() = Resources{1.0f, 7.0f, 3.0f};
        sim.world().water_level(30, 30) = 1.0f;
        sim.world().nutrient_level(30, 30) = 2.0f;
        q->kill();
        sim.remove_dead_plants();
        REQUIRE(sim.plants().empty());
        REQUIRE(sim.world().water_level(0, 5) == 5.0f);
        REQUIRE(sim.world().nutrient_level(0, 5) == 3.0f);
        REQUIRE(sim.world().water_level(30, 30) == 8.0f);
        REQUIRE(sim.world().nutrient_level(30, 30) == 5.0f);
    }
}

TEST_CASE("Death deposits account for every unit of water and nutrients", "[soil][death]") {
    ConfigGuard guard;
    Simulation sim(64, 64, 5);
    std::unique_ptr<std::vector<Death>> deaths(watch_deaths(sim));
    // Plants of different sizes and resources, some with negative water
    std::mt19937 rng(9);
    std::uniform_real_distribution<float> amount(-5.0f, 80.0f);
    for (int y = 4; y < 60; y += 6) {
        for (int x = 4; x < 60; x += 6) {
            Plant* p = add_body(sim, {x, y}, {{CellType::Bark, {1, 0}}, {CellType::SmallLeaf, {0, 1}}});
            if ((x + y) % 4 == 0) REQUIRE(p->place_cell_free(CellType::FiberRoot, {x - 1, y}, sim.world()));
            p->resources() = Resources{10.0f, amount(rng), amount(rng)};
        }
    }
    auto totals = [&]() {
        double w = 0.0, n = 0.0;
        for (size_t i = 0; i < sim.world().tile_count(); ++i) {
            w += sim.world().water_levels()[i];
            n += sim.world().nutrient_levels()[i];
        }
        return std::make_pair(w, n);
    };
    double plant_water = 0.0, plant_nutrients = 0.0;
    for (const auto& p : sim.plants()) {
        plant_water += std::max(0.0f, p.resources().water);
        plant_nutrients += std::max(0.0f, p.resources().nutrients);
    }
    const auto before = totals();
    for (const auto& p : sim.plants()) const_cast<Plant&>(p).kill();
    sim.remove_dead_plants();
    const auto after = totals();
    REQUIRE(deaths->size() == 100);
    REQUIRE_THAT(after.first - before.first, WithinRel(plant_water, 1e-5));
    REQUIRE_THAT(after.second - before.second, WithinRel(plant_nutrients, 1e-5));
    // Deaths are reported in id order
    for (size_t i = 1; i < deaths->size(); ++i) REQUIRE((*deaths)[i - 1].id < (*deaths)[i].id);
}

TEST_CASE("Death deposits are identical for any thread count and survive save/load", "[soil][death][threads][determinism]") {
    ConfigGuard guard;
    get_config().max_plant_age = 37;  // everyone dies (and deposits) during the run
    auto build = [](unsigned threads) {
        auto sim = std::make_unique<Simulation>(96, 80, 12);
        sim->set_thread_count(threads);
        for (int y = 10; y < 80; y += 9)
            for (int x = 10; x < 90; x += 9) add_rooted_plant(*sim, {x, y});
        return sim;
    };
    std::unique_ptr<Simulation> ref = build(1);
    ref->run(30);
    const std::string path = "/tmp/pbg_death_deposit_resume.bin";
    REQUIRE(ref->save_state(path));
    ref->run(30);
    REQUIRE(ref->plants().empty());
    const SoilMaps ref_soil = soil_of(ref->world());
    for (unsigned threads : {3u, 8u}) {
        INFO("threads=" << threads);
        std::unique_ptr<Simulation> sim = build(threads);
        sim->run(60);
        REQUIRE(soil_of(sim->world()) == ref_soil);
        REQUIRE(sim->state_hash() == ref->state_hash());
    }
    Simulation loaded(8, 8, 1);
    loaded.load_state(path);
    loaded.run(30);
    REQUIRE(soil_of(loaded.world()) == ref_soil);
    REQUIRE(loaded.state_hash() == ref->state_hash());
    std::remove(path.c_str());
}
