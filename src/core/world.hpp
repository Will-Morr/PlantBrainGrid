#pragma once

#include "core/types.hpp"
#include "core/config.hpp"
#include "core/perlin.hpp"
#include <vector>
#include <random>
#include <cstdint>

namespace pbg {

// One grid tile (24 bytes). Light is the same everywhere and lives on the
// World (current_light_multiplier), not on each tile.
struct WorldCell {
    uint64_t plant_id = 0;    // 0 = unoccupied
    float water_level = 0.0f;
    float nutrient_level = 0.0f;
    uint16_t fire_ticks = 0;  // 0 = not on fire
    CellType cell_type = CellType::Primary;  // valid only when plant_id != 0

    bool is_on_fire() const { return fire_ticks > 0; }
    bool is_occupied() const { return plant_id != 0; }
    bool is_fireproof() const { return cell_type == CellType::Bark; }
    bool blocks_placement() const { return cell_type == CellType::Thorn; }
};
static_assert(sizeof(WorldCell) == 24, "WorldCell layout changed; keep it compact");

class World {
public:
    World(uint32_t width, uint32_t height, uint64_t seed);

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

    // Simulation tick
    void advance_tick();
    void set_tick(uint64_t tick) { tick_ = tick; }

    // Random number generation (for determinism)
    std::mt19937_64& rng() { return rng_; }
    uint64_t rng_state() const;
    void set_rng_state(uint64_t state);

    // Reset/regenerate terrain
    void regenerate_terrain();

private:
    uint32_t width_;
    uint32_t height_;
    uint64_t seed_;
    uint64_t tick_ = 0;

    std::vector<WorldCell> cells_;
    std::vector<GridCoord> burned_out_positions_;
    // Indices of cells that may be burning. Only ignite() sets fire_ticks
    // non-zero, so this is a superset of the burning cells. Entries whose fire
    // was put out elsewhere are dropped by the next update_fire().
    std::vector<size_t> burning_;
    std::mt19937_64 rng_;
    PerlinNoise water_perlin_;
    PerlinNoise nutrient_perlin_;

    size_t index(int32_t x, int32_t y) const;
    void initialize_terrain();
};

}  // namespace pbg
