#pragma once

#include "core/types.hpp"
#include "core/config.hpp"
#include "core/perlin.hpp"
#include "core/plant_cell.hpp"
#include <memory>
#include <new>
#include <utility>
#include <vector>
#include <random>
#include <cstdint>

namespace pbg {

class ThreadPool;

// Allocator whose value-initialisation (vector(n), resize(n)) leaves the
// elements unwritten, for per-tile arrays that are then filled in parallel:
// the pages are first touched (and zeroed by the OS) by the threads filling
// them, instead of one thread writing the whole map first. Only for types
// whose every element the owner writes before reading (trivially copyable).
template <typename T>
struct UninitAllocator : std::allocator<T> {
    template <typename U> struct rebind { using other = UninitAllocator<U>; };
    UninitAllocator() = default;
    template <typename U> UninitAllocator(const UninitAllocator<U>&) noexcept {}
    template <typename U> void construct(U*) noexcept {}
    template <typename U, typename... Args>
    void construct(U* p, Args&&... args) { ::new (static_cast<void*>(p)) U(std::forward<Args>(args)...); }
};
template <typename T>
using TileArray = std::vector<T, UninitAllocator<T>>;

// One grid tile (16 bytes). Light is the same everywhere and lives on the
// World (current_light_multiplier), not on each tile. The soil (stock and
// static supply rates) lives in separate per-tile arrays on the World.
struct WorldCell {
    uint64_t plant_id = 0;    // 0 = unoccupied
    uint16_t fire_ticks = 0;  // 0 = not on fire
    CellType cell_type = CellType::Primary;  // valid only when plant_id != 0

    bool is_on_fire() const { return fire_ticks > 0; }
    bool is_occupied() const { return plant_id != 0; }
    // True if the tile holds a leaf (small or big): leaves cast shade
    bool casts_shade() const {
        return plant_id != 0 && (cell_type == CellType::SmallLeaf || cell_type == CellType::BigLeaf);
    }
    bool is_fireproof() const { return cell_type == CellType::Bark; }
    bool blocks_placement() const { return cell_type == CellType::Thorn; }
};
static_assert(sizeof(WorldCell) == 16, "WorldCell layout changed; keep it compact");

class World {
public:
    // Terrain generation runs in parallel on `pool` when given (on a
    // temporary pool for large maps otherwise); the result is the same.
    World(uint32_t width, uint32_t height, uint64_t seed, ThreadPool* pool = nullptr);

    // Accessors
    uint32_t width() const { return width_; }
    uint32_t height() const { return height_; }
    uint64_t seed() const { return seed_; }
    uint64_t tick() const { return tick_; }

    // Cell access
    WorldCell& cell_at(int32_t x, int32_t y);
    const WorldCell& cell_at(int32_t x, int32_t y) const;
    WorldCell& cell_at(const GridCoord& coord);
    const WorldCell& cell_at(const GridCoord& coord) const;

    // Bounds checking
    bool in_bounds(int32_t x, int32_t y) const;
    bool in_bounds(const GridCoord& coord) const;
    // Row-major tile index y * width + x (no bounds check)
    size_t index(int32_t x, int32_t y) const {
        return static_cast<size_t>(y) * width_ + static_cast<size_t>(x);
    }
    size_t tile_count() const { return cells_.size(); }

    // Soil stock: water and nutrients currently stored in a tile (>= 0; no
    // upper bound, see Config::soil_capacity). Bounds-checked like cell_at;
    // the non-const overloads return a reference to assign through.
    float& water_level(int32_t x, int32_t y) { return water_[checked_index(x, y)]; }
    float water_level(int32_t x, int32_t y) const { return water_[checked_index(x, y)]; }
    float& water_level(const GridCoord& c) { return water_level(c.x, c.y); }
    float water_level(const GridCoord& c) const { return water_level(c.x, c.y); }
    float& nutrient_level(int32_t x, int32_t y) { return nutrients_[checked_index(x, y)]; }
    float nutrient_level(int32_t x, int32_t y) const { return nutrients_[checked_index(x, y)]; }
    float& nutrient_level(const GridCoord& c) { return nutrient_level(c.x, c.y); }
    float nutrient_level(const GridCoord& c) const { return nutrient_level(c.x, c.y); }
    // Raw row-major stock arrays (tile_count() floats each), for tight loops
    float* water_levels() { return water_.data(); }
    const float* water_levels() const { return water_.data(); }
    float* nutrient_levels() { return nutrients_.data(); }
    const float* nutrient_levels() const { return nutrients_.data(); }

    // Seasons
    size_t current_season_index() const;
    const SeasonDef& current_season() const;
    float current_light_multiplier() const;
    float current_water_multiplier() const;
    float current_nutrient_multiplier() const;

    // Fire
    void ignite(const GridCoord& coord);
    // Set a tile's fire counter directly (restoring a saved state)
    void set_fire_ticks(const GridCoord& coord, uint16_t ticks);
    void update_fire();
    const std::vector<GridCoord>& burned_out_positions() const { return burned_out_positions_; }

    // Soil supply: units per tick flowing into a tile before the season
    // multiplier. Static, a function of the seed and the terrain config.
    float water_supply_at(int32_t x, int32_t y) const;
    float nutrient_supply_at(int32_t x, int32_t y) const;
    const float* water_supply() const { return water_supply_.data(); }  // row-major, tile_count()
    const float* nutrient_supply() const { return nutrient_supply_.data(); }

    // Soil step (inflow slowed as the tile fills, then one diffusion pass),
    // due every soil_update_interval ticks of the world tick. step_soil runs
    // it unconditionally, parallel over row chunks on `pool` (serial if
    // null); results do not depend on the thread count. It allocates nothing
    // after the first call.
    bool soil_step_due() const;
    void step_soil(ThreadPool* pool = nullptr);

    // Indices of the burning tiles (fire_ticks > 0), ascending (row-major
    // order). Built from the burning list, not by scanning the grid.
    std::vector<size_t> burning_tiles() const;

    // Raw row-major tile array (index y * width + x), for tight loops. Write
    // plant_id and cell_type only through set_occupant / clear_occupant (or
    // call rebuild_shade afterwards), or the shade map goes out of step.
    const WorldCell* cells_data() const { return cells_.data(); }
    WorldCell* cells_data() { return cells_.data(); }

    // ── Occupancy writes ────────────────────────────────────────────────
    // Every change of a tile's plant_id / cell_type in the simulation goes
    // through these, which keep the shade map exact: a leaf appearing on a
    // tile adds its footprint, one disappearing subtracts it (a leaf
    // replaced by a leaf changes nothing). The map is updated with relaxed
    // atomic adds, so calls on different tiles may run in parallel; integer
    // adds commute, so the result does not depend on their order.
    // set_occupant with plant_id 0 clears the tile (cell_type is then kept,
    // as before). No bounds check beyond cell_at's.
    void set_occupant(const GridCoord& pos, uint64_t plant_id, CellType type);
    void clear_occupant(const GridCoord& pos) { set_occupant(pos, 0, CellType::Empty); }

    // ── Shade map ───────────────────────────────────────────────────────
    // Shade points per tile: every leaf on the grid adds its kernel's points
    // (shade_kernel(): near / far points by Manhattan distance, out to the
    // kernel radius) to each tile in reach, clipped at the map edges. Always
    // current (see set_occupant); derived state, not saved.
    const ShadeKernel& shade_kernel() const { return shade_kernel_; }
    uint32_t shade_radius() const { return static_cast<uint32_t>(shade_kernel_.radius); }
    const uint16_t* shade_points() const { return shade_.data(); }  // row-major
    uint16_t shade_at(int32_t x, int32_t y) const { return shade_[checked_index(x, y)]; }
    // Recompute the whole map from the grid with the configured kernel
    // (pbg::shade_kernel()): after writing plant_id / cell_type directly
    // (loading a save), or when the shade settings changed.
    // Parallel over row chunks on `pool` (serial if null).
    void rebuild_shade(ThreadPool* pool);
    // Tiles where the map differs from a from-scratch rebuild with the
    // current kernel (0 when it is exact). For tests and debugging; parallel.
    size_t shade_mismatches(ThreadPool* pool) const;
    // Every stride-th tile of [x0, x1) x [y0, y1) (inside the world),
    // row-major into ceil(h/stride) x ceil(w/stride) values: `shade` gets the
    // raw points and `light` what a new SmallLeaf of a new plant would get
    // there (leaf_shade_efficiency, before the season multiplier); either
    // may be null. Parallel over row chunks on `pool` (serial if null).
    void copy_shade_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                         uint16_t* shade, float* light, ThreadPool* pool) const;

    // Neighbouring tiles of (x, y) (of 4) holding no plant cell; tiles off
    // the map count.
    uint8_t exposed_sides(int32_t x, int32_t y) const;

    // Simulation tick (fire only; the Simulation runs the soil step)
    void advance_tick();
    void set_tick(uint64_t tick) { tick_ = tick; }

    // Random number generation (for determinism)
    std::mt19937_64& rng() { return rng_; }
    uint64_t rng_state() const;
    void set_rng_state(uint64_t state);

    // Reset/regenerate terrain (supply maps, soil back to the starting stock,
    // grid cleared)
    void regenerate_terrain(ThreadPool* pool = nullptr);
    // Set every tile's stock to a new world's starting stock:
    // soil_initial_level x (tile supply / highest supply on the map)
    void reset_soil(ThreadPool* pool = nullptr);

private:
    uint32_t width_;
    uint32_t height_;
    uint64_t seed_;
    uint64_t tick_ = 0;

    TileArray<WorldCell> cells_;
    std::vector<GridCoord> burned_out_positions_;
    // Indices of cells that may be burning. Only ignite() sets fire_ticks
    // non-zero, so this is a superset of the burning cells. Entries whose fire
    // was put out elsewhere are dropped by the next update_fire().
    std::vector<size_t> burning_;
    std::mt19937_64 rng_;
    PerlinNoise water_perlin_;
    PerlinNoise nutrient_perlin_;
    TileArray<float> water_;             // soil stock, row-major
    TileArray<float> nutrients_;
    TileArray<float> water_supply_;      // row-major, per tick
    TileArray<float> nutrient_supply_;
    // Soil step scratch: inflow of the first and last row of each row chunk
    TileArray<float> soil_scratch_;   // horizontal sums of the soil blur (one resource at a time)
    TileArray<uint16_t> shade_;          // shade points, row-major
    ShadeKernel shade_kernel_;           // kernel the map was built with

    size_t checked_index(int32_t x, int32_t y) const;
    void initialize_terrain(ThreadPool* pool);
    // Add (or subtract) the footprint of a leaf of `type` at (x, y) to the map
    void stamp_shade(int32_t x, int32_t y, CellType type, bool add);
    // The map with shade_kernel_, computed from the grid into `out`
    void compute_shade(ThreadPool* pool, uint16_t* out) const;
};

}  // namespace pbg
