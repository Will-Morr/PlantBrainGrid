#include "core/world.hpp"
#include "core/plant_cell.hpp"
#include "core/thread_pool.hpp"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <limits>
#include <memory>
#include <stdexcept>
#include <thread>

namespace pbg {

namespace {

// Runs fn(begin, end) over [0, n) in chunks of `grain`, on `pool` or inline
template <typename Fn>
void run_chunked(ThreadPool* pool, size_t n, size_t grain, Fn&& fn) {
    if (pool) {
        pool->parallel_for(n, grain, fn);
    } else if (n > 0) {
        fn(size_t{0}, n);
    }
}

// Maps at least this many tiles get a temporary pool for terrain generation
// when the caller gives none
constexpr size_t kTerrainPoolTiles = size_t{1} << 20;

// Rows per chunk of the per-tile loops (terrain, soil step)
constexpr size_t kTerrainRows = 16;

}  // namespace

World::World(uint32_t width, uint32_t height, uint64_t seed, ThreadPool* pool)
    : width_(width)
    , height_(height)
    , seed_(seed)
    , rng_(seed)
    , water_perlin_(seed)
    , nutrient_perlin_(seed + 12345)  // Different seed for nutrients
{
    initialize_terrain(pool);
}

size_t World::checked_index(int32_t x, int32_t y) const {
    if (!in_bounds(x, y)) {
        throw std::out_of_range("World: coordinates out of bounds");
    }
    return index(x, y);
}

bool World::in_bounds(int32_t x, int32_t y) const {
    return x >= 0 && x < static_cast<int32_t>(width_) &&
           y >= 0 && y < static_cast<int32_t>(height_);
}

bool World::in_bounds(const GridCoord& coord) const {
    return in_bounds(coord.x, coord.y);
}

WorldCell& World::cell_at(int32_t x, int32_t y) {
    return cells_[checked_index(x, y)];
}

const WorldCell& World::cell_at(int32_t x, int32_t y) const {
    return cells_[checked_index(x, y)];
}

WorldCell& World::cell_at(const GridCoord& coord) {
    return cell_at(coord.x, coord.y);
}

const WorldCell& World::cell_at(const GridCoord& coord) const {
    return cell_at(coord.x, coord.y);
}

void World::initialize_terrain(ThreadPool* pool) {
    // The Perlin terrain (water rescaled at water_min, nutrients clamped at 0)
    // gives each tile its supply rate; the starting stock follows the supply
    // (reset_soil).
    // Parallel over row chunks; every tile's value is computed the same way
    // whatever the chunking, and the minimum is exact, so the result does not
    // depend on the thread count.
    const auto& cfg = get_config();
    const size_t n = static_cast<size_t>(width_) * height_;
    std::unique_ptr<ThreadPool> own_pool;
    if (!pool && n >= kTerrainPoolTiles) {
        own_pool = std::make_unique<ThreadPool>(std::max(1u, std::thread::hardware_concurrency()));
        pool = own_pool.get();
    }
    // Sized without initialising: every element is written below, in
    // parallel (fresh vectors, so nothing of an old map's pages is kept)
    cells_ = TileArray<WorldCell>(n);
    water_ = TileArray<float>(n);
    nutrients_ = TileArray<float>(n);
    water_supply_ = TileArray<float>(n);
    nutrient_supply_ = TileArray<float>(n);
    shade_ = TileArray<uint16_t>(n);
    shade_radius_ = effective_shade_radius();
    burning_.clear();
    if (n == 0) return;

    const size_t chunks = (height_ + kTerrainRows - 1) / kTerrainRows;
    std::vector<float> chunk_min(chunks, std::numeric_limits<float>::max());
    run_chunked(pool, chunks, 1, [&](size_t cb, size_t ce) {
        for (size_t c = cb; c < ce; ++c) {
            const size_t y0 = c * kTerrainRows;
            const size_t y1 = std::min<size_t>(height_, y0 + kTerrainRows);
            float lo = std::numeric_limits<float>::max();
            for (size_t y = y0; y < y1; ++y) {
                for (size_t x = 0; x < width_; ++x) {
                    const size_t i = y * width_ + x;
                    const float water = water_perlin_.scaled_noise(
                        static_cast<float>(x), static_cast<float>(y),
                        cfg.water_perlin_scale, cfg.water_base, cfg.water_amplitude);
                    lo = std::min(lo, water);
                    water_supply_[i] = water;
                    const float nutrient = nutrient_perlin_.scaled_noise(
                        static_cast<float>(x), static_cast<float>(y),
                        cfg.nutrient_perlin_scale, cfg.nutrient_base, cfg.nutrient_amplitude);
                    // Clamp to non-negative values (water is rescaled below instead)
                    nutrient_supply_[i] = std::max(0.0f, nutrient);
                }
            }
            chunk_min[c] = lo;
        }
    });
    const float raw_water_min = *std::min_element(chunk_min.begin(), chunk_min.end());

    // water_min is an inflection point: water above it is unchanged, water
    // below it is rescaled linearly so the driest tile on the map becomes 0.
    // Then both maps are scaled to per-tick supply; reset_soil sets the stock.
    const bool rescale = raw_water_min < cfg.water_min;
    const float span = cfg.water_min - raw_water_min;
    run_chunked(pool, n, kTerrainRows * width_, [&](size_t b, size_t e) {
        for (size_t i = b; i < e; ++i) {
            float water = water_supply_[i];
            if (rescale && water < cfg.water_min) {
                water = cfg.water_min * (water - raw_water_min) / span;
            }
            water_supply_[i] = water * cfg.water_supply_scale;
            nutrient_supply_[i] *= cfg.nutrient_supply_scale;
            cells_[i] = WorldCell{};
            shade_[i] = 0;
        }
    });
    reset_soil(pool);
}

void World::reset_soil(ThreadPool* pool) {
    // Starting stock = soil_initial_level x (tile supply / highest supply on
    // the map), per resource: the richest tile starts at soil_initial_level
    // and a tile with no supply starts empty. The maximum is exact whatever
    // the chunking, so the result does not depend on the thread count.
    const size_t n = static_cast<size_t>(width_) * height_;
    if (n == 0) return;
    const size_t grain = kTerrainRows * width_;
    const size_t chunks = (n + grain - 1) / grain;
    std::vector<float> max_water(chunks, 0.0f), max_nutrient(chunks, 0.0f);
    run_chunked(pool, chunks, 1, [&](size_t cb, size_t ce) {
        for (size_t c = cb; c < ce; ++c) {
            const size_t e = std::min(n, (c + 1) * grain);
            float mw = 0.0f, mn = 0.0f;
            for (size_t i = c * grain; i < e; ++i) {
                mw = std::max(mw, water_supply_[i]);
                mn = std::max(mn, nutrient_supply_[i]);
            }
            max_water[c] = mw;
            max_nutrient[c] = mn;
        }
    });
    const float level = get_config().soil_initial_level;
    const float mw = *std::max_element(max_water.begin(), max_water.end());
    const float mn = *std::max_element(max_nutrient.begin(), max_nutrient.end());
    const float kw = mw > 0.0f ? level / mw : 0.0f;
    const float kn = mn > 0.0f ? level / mn : 0.0f;
    run_chunked(pool, n, grain, [&](size_t b, size_t e) {
        for (size_t i = b; i < e; ++i) {
            water_[i] = water_supply_[i] * kw;
            nutrients_[i] = nutrient_supply_[i] * kn;
        }
    });
}

void World::regenerate_terrain(ThreadPool* pool) {
    // Reset RNG and Perlin generators
    rng_.seed(seed_);
    water_perlin_.reseed(seed_);
    nutrient_perlin_.reseed(seed_ + 12345);

    initialize_terrain(pool);
}

size_t World::current_season_index() const {
    const auto& cfg = get_config();
    if (cfg.seasons.empty()) return 0;

    uint32_t cycle_tick = static_cast<uint32_t>(tick_ % cfg.season_cycle_length);

    // Find the season with the largest start_tick <= cycle_tick
    size_t idx = 0;
    for (size_t i = 1; i < cfg.seasons.size(); ++i) {
        if (cfg.seasons[i].start_tick <= cycle_tick) {
            idx = i;
        }
    }
    return idx;
}

const SeasonDef& World::current_season() const {
    const auto& cfg = get_config();
    return cfg.seasons[current_season_index()];
}

float World::current_light_multiplier() const {
    return current_season().light_mult;
}

float World::current_water_multiplier() const {
    return current_season().water_mult;
}

float World::current_nutrient_multiplier() const {
    return current_season().nutrient_mult;
}

void World::ignite(const GridCoord& coord) {
    if (!in_bounds(coord)) return;

    WorldCell& cell = cell_at(coord);
    const auto& cfg = get_config();

    // Only ignite cells that have something to burn. Bark never catches
    // fire, so it can't pass fire on (e.g. from a FireStarter beside it).
    if (!cell.is_occupied() || cell.is_fireproof()) return;
    // Don't ignite if already on fire or too wet
    if (cell.fire_ticks > 0) return;
    if (water_[index(coord.x, coord.y)] >= cfg.fire_water_threshold) return;

    cell.fire_ticks = cfg.fire_destroy_ticks;
    burning_.push_back(index(coord.x, coord.y));
}

void World::set_fire_ticks(const GridCoord& coord, uint16_t ticks) {
    if (!in_bounds(coord)) return;
    cell_at(coord).fire_ticks = ticks;
    if (ticks > 0) burning_.push_back(index(coord.x, coord.y));
}

void World::update_fire() {
    const auto& cfg = get_config();

    burned_out_positions_.clear();
    std::vector<GridCoord> spread_sources;

    // Visit only cells that may be burning, in row-major order (the order a
    // full grid scan would use), so results match scanning every cell.
    std::sort(burning_.begin(), burning_.end());
    burning_.erase(std::unique(burning_.begin(), burning_.end()), burning_.end());

    std::vector<size_t> still_burning;
    still_burning.reserve(burning_.size());
    for (size_t idx : burning_) {
        WorldCell& cell = cells_[idx];
        GridCoord pos{static_cast<int32_t>(idx % width_), static_cast<int32_t>(idx / width_)};

        if (cell.fire_ticks == 0) continue;

        // Fire on a tile with no cell immediately goes out
        if (!cell.is_occupied()) {
            cell.fire_ticks = 0;
            continue;
        }

        --cell.fire_ticks;

        if (cell.fire_ticks == 0) {
            burned_out_positions_.push_back(pos);
        } else {
            still_burning.push_back(idx);
            uint16_t ticks_burned = cfg.fire_destroy_ticks - cell.fire_ticks;
            if (ticks_burned >= cfg.fire_spread_ticks) {
                spread_sources.push_back(pos);
            }
        }
    }
    // Spreading below calls ignite(), which appends to burning_.
    burning_ = std::move(still_burning);

    // Spread to adjacent occupied, non-fireproof cells only
    static const GridCoord offsets[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};
    for (const auto& src : spread_sources) {
        for (const auto& off : offsets) {
            GridCoord neighbor = src + off;
            if (!in_bounds(neighbor)) continue;
            const WorldCell& ncell = cell_at(neighbor);
            if (!ncell.is_occupied() || ncell.is_fireproof()) continue;
            ignite(neighbor);
        }
    }
}

std::vector<size_t> World::burning_tiles() const {
    // burning_ is a superset of the burning tiles (see its declaration)
    std::vector<size_t> out;
    out.reserve(burning_.size());
    for (size_t idx : burning_) {
        if (cells_[idx].fire_ticks > 0) out.push_back(idx);
    }
    std::sort(out.begin(), out.end());
    out.erase(std::unique(out.begin(), out.end()), out.end());
    return out;
}

float World::water_supply_at(int32_t x, int32_t y) const {
    if (!in_bounds(x, y)) {
        throw std::out_of_range("World::water_supply_at: coordinates out of bounds");
    }
    return water_supply_[index(x, y)];
}

float World::nutrient_supply_at(int32_t x, int32_t y) const {
    if (!in_bounds(x, y)) {
        throw std::out_of_range("World::nutrient_supply_at: coordinates out of bounds");
    }
    return nutrient_supply_[index(x, y)];
}

bool World::soil_step_due() const {
    const uint32_t interval = get_config().soil_update_interval;
    return interval > 0 && tick_ % interval == 0;
}

namespace {

// Per-thread scratch row of the soil step, reused across steps
thread_local std::vector<float> t_soil_row;

// level + inflow for one row. The inflow supply * in is scaled by
// clamp((cap - level) / span, 0, 1) (1 up to the falloff level, 0 at the
// capacity; span = cap - falloff, and with span <= 0 the factor is 1) and
// limited to max(0, cap - level).
template <bool kRamp>
void soil_inflow_row(const float* level, const float* supply, float in, float cap, float span,
                     size_t w, float* out) {
    for (size_t x = 0; x < w; ++x) {
        const float l = level[x];
        const float room = cap - l;
        const float factor = kRamp ? std::min(1.0f, std::max(0.0f, room / span)) : 1.0f;
        out[x] = l + std::min(supply[x] * in * factor, std::max(0.0f, room));
    }
}

// Index i mirrored back into [0, n): -1 -> 0, -2 -> 1, n -> n - 1, ... (the
// map edge acts as a mirror, so the blur neither loses nor gains anything
// there)
inline size_t mirror_index(int64_t i, int64_t n) {
    while (i < 0 || i >= n) i = i < 0 ? -i - 1 : 2 * n - i - 1;
    return static_cast<size_t>(i);
}

}  // namespace

void World::step_soil(ThreadPool* pool) {
    // Per resource, two parallel passes over rows:
    //   1. inflow, written back to the stock row, and the horizontal sum of
    //      the 2r+1 tiles around each tile, written to soil_scratch_;
    //   2. the vertical sum of 2r+1 scratch rows = the sum over the
    //      (2r+1) x (2r+1) square, blended into the stock row.
    // Pass 1 reads and writes only its own stock row; pass 2 reads scratch
    // rows (which nothing writes then) and its own stock row. Every tile's
    // value is a fixed sequence of float operations, so the result does not
    // depend on the chunking or the thread count.
    const auto& cfg = get_config();
    const size_t w = width_;
    const size_t h = height_;
    if (w == 0 || h == 0) return;
    const float interval = static_cast<float>(std::max<uint32_t>(1, cfg.soil_update_interval));
    const float cap = cfg.soil_capacity;
    const float span = cfg.soil_capacity - cfg.soil_refill_falloff_level;
    const bool ramp = span > 0.0f;
    const float strength = std::min(1.0f, std::max(0.0f, cfg.soil_blur_strength));
    const size_t r = strength > 0.0f ? cfg.soil_blur_radius : 0;
    const size_t taps = 2 * r + 1;
    // Divided, not multiplied by a reciprocal: a flat map then stays exactly flat
    const float count = static_cast<float>(taps * taps);
    if (r > 0 && soil_scratch_.size() != w * h) soil_scratch_ = TileArray<float>(w * h);

    auto one = [&](float* level, const float* supply, float in) {
        run_chunked(pool, h, kTerrainRows, [&](size_t yb, size_t ye) {
            std::vector<float>& buf = t_soil_row;
            if (buf.size() < w + 2 * r) buf.resize(w + 2 * r);
            float* row = buf.data() + r;   // row[-r .. w + r)
            for (size_t y = yb; y < ye; ++y) {
                float* lv = level + y * w;
                if (ramp) soil_inflow_row<true>(lv, supply + y * w, in, cap, span, w, row);
                else soil_inflow_row<false>(lv, supply + y * w, in, cap, span, w, row);
                std::copy_n(row, w, lv);
                if (r == 0) continue;
                for (size_t k = 1; k <= r; ++k) {
                    row[-static_cast<ptrdiff_t>(k)] = row[mirror_index(-static_cast<int64_t>(k), w)];
                    row[w + k - 1] = row[mirror_index(static_cast<int64_t>(w + k - 1), w)];
                }
                float* out = &soil_scratch_[y * w];
                std::copy_n(row - r, w, out);
                for (size_t k = 1; k < taps; ++k) {
                    const float* src = row - r + k;
                    for (size_t x = 0; x < w; ++x) out[x] += src[x];
                }
            }
        });
        if (r == 0) return;
        run_chunked(pool, h, kTerrainRows, [&](size_t yb, size_t ye) {
            std::vector<float>& buf = t_soil_row;
            if (buf.size() < w) buf.resize(w);
            float* sum = buf.data();
            for (size_t y = yb; y < ye; ++y) {
                const int64_t y0 = static_cast<int64_t>(y) - static_cast<int64_t>(r);
                std::copy_n(&soil_scratch_[mirror_index(y0, h) * w], w, sum);
                for (size_t k = 1; k < taps; ++k) {
                    const float* src = &soil_scratch_[mirror_index(y0 + static_cast<int64_t>(k), h) * w];
                    for (size_t x = 0; x < w; ++x) sum[x] += src[x];
                }
                float* lv = level + y * w;
                for (size_t x = 0; x < w; ++x) lv[x] += strength * (sum[x] / count - lv[x]);
            }
        });
    };
    one(water_.data(), water_supply_.data(), current_water_multiplier() * interval);
    one(nutrients_.data(), nutrient_supply_.data(), current_nutrient_multiplier() * interval);
}

namespace {

// Adds the footprint of a leaf at (x, y), radius r >= 1, to rows [ylo, yhi)
// of the row-major map `out` of width w (plain adds; the caller owns those
// rows)
void add_footprint(uint16_t* out, int32_t w, int32_t h, int32_t x, int32_t y, int32_t r,
                   int32_t ylo, int32_t yhi) {
    const int32_t y0 = std::max({0, ylo, y - (r - 1)});
    const int32_t y1 = std::min({h, yhi, y + r});
    for (int32_t yy = y0; yy < y1; ++yy) {
        const int32_t ady = yy < y ? y - yy : yy - y;
        const int32_t span = r - 1 - ady;
        const int32_t x0 = std::max(0, x - span);
        const int32_t x1 = std::min(w - 1, x + span);
        uint16_t* row = out + static_cast<size_t>(yy) * static_cast<size_t>(w);
        const int32_t top = r - ady;  // points on (x, yy)
        for (int32_t xx = x0; xx <= x1; ++xx) {
            row[xx] = static_cast<uint16_t>(row[xx] + (top - (xx < x ? x - xx : xx - x)));
        }
    }
}

}  // namespace

void World::stamp_shade(int32_t x, int32_t y, bool add) {
    // Relaxed atomic adds: other threads may stamp overlapping footprints in
    // the same phase (nothing reads the map until the phase is over).
    // Subtracting may wrap a tile through 0 for a moment; the end result is
    // exact (arithmetic modulo 2^16, and every tile's true sum fits).
    const int32_t r = static_cast<int32_t>(shade_radius_);
    if (r == 0) return;
    const int32_t w = static_cast<int32_t>(width_);
    const int32_t h = static_cast<int32_t>(height_);
    const int32_t y0 = std::max(0, y - (r - 1));
    const int32_t y1 = std::min(h, y + r);
    for (int32_t yy = y0; yy < y1; ++yy) {
        const int32_t ady = yy < y ? y - yy : yy - y;
        const int32_t span = r - 1 - ady;
        const int32_t x0 = std::max(0, x - span);
        const int32_t x1 = std::min(w - 1, x + span);
        uint16_t* row = shade_.data() + static_cast<size_t>(yy) * width_;
        const int32_t top = r - ady;
        for (int32_t xx = x0; xx <= x1; ++xx) {
            const uint16_t v = static_cast<uint16_t>(top - (xx < x ? x - xx : xx - x));
            if (add) {
                __atomic_fetch_add(row + xx, v, __ATOMIC_RELAXED);
            } else {
                __atomic_fetch_sub(row + xx, v, __ATOMIC_RELAXED);
            }
        }
    }
}

void World::set_occupant(const GridCoord& pos, uint64_t plant_id, CellType type) {
    WorldCell& c = cell_at(pos);
    const bool had_leaf = c.casts_shade();
    c.plant_id = plant_id;
    if (plant_id != 0) c.cell_type = type;
    const bool has_leaf = c.casts_shade();
    if (had_leaf != has_leaf) stamp_shade(pos.x, pos.y, has_leaf);
}

void World::compute_shade(ThreadPool* pool, uint16_t* out) const {
    // Each chunk of rows owns its output rows and adds the footprints of
    // every leaf within reach of them (rows up to R - 1 outside the chunk),
    // so chunks never write the same tile and the result is exact.
    const int32_t w = static_cast<int32_t>(width_);
    const int32_t h = static_cast<int32_t>(height_);
    const int32_t r = static_cast<int32_t>(shade_radius_);
    const size_t chunks = (height_ + kTerrainRows - 1) / kTerrainRows;
    const WorldCell* cells = cells_.data();
    run_chunked(pool, chunks, 1, [&](size_t cb, size_t ce) {
        for (size_t c = cb; c < ce; ++c) {
            const int32_t ylo = static_cast<int32_t>(c * kTerrainRows);
            const int32_t yhi = std::min(h, ylo + static_cast<int32_t>(kTerrainRows));
            std::fill(out + static_cast<size_t>(ylo) * width_, out + static_cast<size_t>(yhi) * width_,
                      uint16_t{0});
            if (r == 0) continue;
            const int32_t sy0 = std::max(0, ylo - (r - 1));
            const int32_t sy1 = std::min(h, yhi + (r - 1));
            for (int32_t sy = sy0; sy < sy1; ++sy) {
                const WorldCell* row = cells + static_cast<size_t>(sy) * width_;
                for (int32_t sx = 0; sx < w; ++sx) {
                    if (row[sx].casts_shade()) add_footprint(out, w, h, sx, sy, r, ylo, yhi);
                }
            }
        }
    });
}

void World::rebuild_shade(ThreadPool* pool) {
    shade_radius_ = effective_shade_radius();
    if (shade_.size() != cells_.size()) shade_ = TileArray<uint16_t>(cells_.size());
    compute_shade(pool, shade_.data());
}

size_t World::shade_mismatches(ThreadPool* pool) const {
    TileArray<uint16_t> fresh(cells_.size());
    compute_shade(pool, fresh.data());
    const size_t n = cells_.size();
    constexpr size_t kGrain = size_t{1} << 16;
    std::vector<size_t> counts((n + kGrain - 1) / kGrain, 0);
    run_chunked(pool, n, kGrain, [&](size_t b, size_t e) {
        size_t k = 0;
        for (size_t i = b; i < e; ++i) k += fresh[i] != shade_[i] ? 1 : 0;
        counts[b / kGrain] = k;
    });
    size_t total = 0;
    for (size_t k : counts) total += k;
    return total;
}

void World::copy_shade_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                            uint16_t* shade, float* light, ThreadPool* pool) const {
    stride = std::max(1, stride);
    x0 = std::clamp(x0, 0, static_cast<int32_t>(width_));
    y0 = std::clamp(y0, 0, static_cast<int32_t>(height_));
    x1 = std::clamp(x1, x0, static_cast<int32_t>(width_));
    y1 = std::clamp(y1, y0, static_cast<int32_t>(height_));
    const size_t cols = static_cast<size_t>((x1 - x0 + stride - 1) / stride);
    const size_t rows = static_cast<size_t>((y1 - y0 + stride - 1) / stride);
    if (rows == 0 || cols == 0 || (!shade && !light)) return;
    const auto& cfg = get_config();
    const bool disabled = cfg.leaf_shade_radius == 0;
    const float full = cfg.small_leaf_shade_full;
    const float zero = cfg.small_leaf_shade_zero;
    const size_t s = static_cast<size_t>(stride);
    run_chunked(pool, rows, 8, [&](size_t begin, size_t end) {
        for (size_t r = begin; r < end; ++r) {
            const uint16_t* src = shade_.data() + index(x0, y0 + static_cast<int32_t>(r * s));
            const size_t dst = r * cols;
            if (shade) {
                for (size_t c = 0; c < cols; ++c) shade[dst + c] = src[c * s];
            }
            if (light) {
                for (size_t c = 0; c < cols; ++c) {
                    light[dst + c] = disabled ? 1.0f
                        : shade_efficiency(static_cast<float>(src[c * s]), full, zero);
                }
            }
        }
    });
}

uint8_t World::exposed_sides(int32_t x, int32_t y) const {
    const int32_t w = static_cast<int32_t>(width_);
    const int32_t h = static_cast<int32_t>(height_);
    const WorldCell* c = cells_.data();
    const size_t i = static_cast<size_t>(y) * static_cast<size_t>(w) + static_cast<size_t>(x);
    uint8_t exposed = 0;
    exposed += (y == 0 || c[i - w].plant_id == 0) ? 1 : 0;
    exposed += (x + 1 >= w || c[i + 1].plant_id == 0) ? 1 : 0;
    exposed += (y + 1 >= h || c[i + w].plant_id == 0) ? 1 : 0;
    exposed += (x == 0 || c[i - 1].plant_id == 0) ? 1 : 0;
    return exposed;
}

void World::advance_tick() {
    ++tick_;
    update_fire();
}

uint64_t World::rng_state() const {
    // Note: std::mt19937_64 doesn't have a simple state getter
    // For full determinism, we'd need to serialize the full state
    // This is a simplified version
    return tick_;  // Placeholder - full implementation would serialize RNG state
}

void World::set_rng_state(uint64_t state) {
    // Placeholder - full implementation would deserialize RNG state
    (void)state;
}

}  // namespace pbg
