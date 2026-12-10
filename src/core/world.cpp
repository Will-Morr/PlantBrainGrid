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

// Per-thread rolling rows of the soil step, reused across steps
thread_local std::vector<float> t_soil_rows;

// Floats per block when writing a diffused row back: blocks whose bits did
// not change are not written, so their cache lines stay clean (most tiles of
// a settled map do not change).
constexpr size_t kSoilBlock = 16;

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

// One diffusion row: new = c + d * sum(n - c) over the neighbours on the map,
// summed above, right, below, left. Rows off the map are passed as `cur`
// (their terms are then exactly 0).
void soil_diffuse_row(const float* above, const float* cur, const float* below, float d,
                      size_t w, float* out) {
    if (w == 1) {
        const float c = cur[0];
        out[0] = c + d * ((above[0] - c) + (below[0] - c));
        return;
    }
    {
        const float c = cur[0];
        out[0] = c + d * (((above[0] - c) + (cur[1] - c)) + (below[0] - c));
    }
    for (size_t x = 1; x + 1 < w; ++x) {
        const float c = cur[x];
        out[x] = c + d * ((((above[x] - c) + (cur[x + 1] - c)) + (below[x] - c)) + (cur[x - 1] - c));
    }
    {
        const size_t x = w - 1;
        const float c = cur[x];
        out[x] = c + d * (((above[x] - c) + (below[x] - c)) + (cur[x - 1] - c));
    }
}

// Copies src over dst, skipping blocks that are already bit-identical
void store_changed(const float* src, float* dst, size_t w) {
    for (size_t x = 0; x < w; x += kSoilBlock) {
        const size_t bytes = std::min(kSoilBlock, w - x) * sizeof(float);
        if (std::memcmp(src + x, dst + x, bytes) != 0) std::memcpy(dst + x, src + x, bytes);
    }
}

}  // namespace

void World::step_soil(ThreadPool* pool) {
    // One pass over the stock arrays. Inflow (the diffusion snapshot) is
    // computed a row at a time into a rolling 3-row window, so each tile is
    // read and written once. A chunk never reads rows another chunk writes:
    // the inflow of each chunk's first and last row is computed beforehand
    // (stage 1) into soil_edge_ and read from there by the chunks next to it.
    const auto& cfg = get_config();
    const size_t w = width_;
    const size_t h = height_;
    if (w == 0 || h == 0) return;
    const float interval = static_cast<float>(std::max<uint32_t>(1, cfg.soil_update_interval));
    const float water_in = current_water_multiplier() * interval;
    const float nutrient_in = current_nutrient_multiplier() * interval;
    const float cap = cfg.soil_capacity;
    const float span = cfg.soil_capacity - cfg.soil_refill_falloff_level;
    const bool ramp = span > 0.0f;
    const float d = cfg.soil_diffusion;
    const size_t chunks = (h + kTerrainRows - 1) / kTerrainRows;

    // Inflow of row y into water[0..w) and nutrients[0..w)
    auto inflow = [&](size_t y, float* water, float* nutrients) {
        const size_t row = y * w;
        if (ramp) {
            soil_inflow_row<true>(&water_[row], &water_supply_[row], water_in, cap, span, w, water);
            soil_inflow_row<true>(&nutrients_[row], &nutrient_supply_[row], nutrient_in, cap, span, w, nutrients);
        } else {
            soil_inflow_row<false>(&water_[row], &water_supply_[row], water_in, cap, span, w, water);
            soil_inflow_row<false>(&nutrients_[row], &nutrient_supply_[row], nutrient_in, cap, span, w, nutrients);
        }
    };
    // Edge rows: per chunk, [first row water, first nutrients, last water, last nutrients]
    soil_edge_.resize(chunks * 4 * w);
    auto edge = [&](size_t chunk, size_t k) { return &soil_edge_[(chunk * 4 + k) * w]; };

    auto for_chunks = [&](const auto& fn) {
        run_chunked(pool, chunks, 1, [&](size_t b, size_t e) { for (size_t c = b; c < e; ++c) fn(c); });
    };

    // Stage 1: inflow of each chunk's first and last row (reads only)
    for_chunks([&](size_t c) {
        const size_t first = c * kTerrainRows;
        const size_t last = std::min(h, first + kTerrainRows) - 1;
        inflow(first, edge(c, 0), edge(c, 1));
        if (last != first) {
            inflow(last, edge(c, 2), edge(c, 3));
        } else {
            std::copy_n(edge(c, 0), 2 * w, edge(c, 2));
        }
    });

    // Stage 2: diffuse each row from the snapshot window and write it back
    for_chunks([&](size_t c) {
        const size_t first = c * kTerrainRows;
        const size_t last = std::min(h, first + kTerrainRows) - 1;
        std::vector<float>& buf = t_soil_rows;
        if (buf.size() < 8 * w) buf.resize(8 * w);
        // Three row slots of (water, nutrients), rotated, and the output row
        float* slot[3] = {&buf[0], &buf[2 * w], &buf[4 * w]};
        float* out_w = &buf[6 * w];
        float* out_n = &buf[7 * w];
        const float* cur_w = edge(c, 0);
        const float* cur_n = edge(c, 1);
        const float* above_w = first > 0 ? edge(c - 1, 2) : cur_w;
        const float* above_n = first > 0 ? edge(c - 1, 3) : cur_n;
        int next_slot = 0;
        for (size_t y = first; y <= last; ++y) {
            const float* below_w;
            const float* below_n;
            if (y == last) {
                const bool more = y + 1 < h;
                below_w = more ? edge(c + 1, 0) : cur_w;
                below_n = more ? edge(c + 1, 1) : cur_n;
            } else if (y + 1 == last) {
                below_w = edge(c, 2);
                below_n = edge(c, 3);
            } else {
                float* sw = slot[next_slot];
                next_slot = (next_slot + 1) % 3;
                inflow(y + 1, sw, sw + w);
                below_w = sw;
                below_n = sw + w;
            }

            soil_diffuse_row(above_w, cur_w, below_w, d, w, out_w);
            soil_diffuse_row(above_n, cur_n, below_n, d, w, out_n);
            store_changed(out_w, &water_[y * w], w);
            store_changed(out_n, &nutrients_[y * w], w);
            above_w = cur_w; above_n = cur_n;
            cur_w = below_w; cur_n = below_n;
        }
    });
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
