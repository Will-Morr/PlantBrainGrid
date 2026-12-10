#pragma once

#include "core/types.hpp"
#include "core/config.hpp"
#include <cstdint>

namespace pbg {

struct PlantCell {
    CellType type = CellType::Empty;
    GridCoord position{0, 0};
    bool enabled = true;
    // Environment cache (fits in padding). Neighbouring tiles (of 4) holding
    // no plant cell; off the map counts. Refreshed by the periodic and dirty
    // environment refresh (ResourceSystem); before the first: 1 (multiplier
    // 1.0 at the default config).
    uint8_t exposed_sides = 1;
    // Leaves: shade points from other plants' leaves on this tile (World
    // shade map minus the plant's own contribution), as of the last upkeep
    // or refresh; upkeep recomputes it before using it. 0 on other cells.
    uint16_t shade = 0;
    uint64_t plant_id = 0;  // Owner plant ID
    uint64_t age_ticks = 0; // How many ticks this cell has been alive

    PlantCell() = default;
    PlantCell(CellType type_, const GridCoord& pos_)
        : type(type_), position(pos_) {}

    bool is_anther() const {
        return type == CellType::Anther;
    }

    bool is_leaf() const {
        return type == CellType::SmallLeaf || type == CellType::BigLeaf;
    }

    // Only BigLeaves cast shade; every leaf (small or big) is shaded
    bool casts_shade() const {
        return type == CellType::BigLeaf;
    }

    bool is_fireproof() const {
        return type == CellType::Bark;
    }

    bool blocks_placement() const {
        return type == CellType::Thorn;
    }

    // Fraction of a leaf's full output it earns at the cached shade (1 on
    // other cells)
    float light_efficiency() const;
    // Multiplier on this cell's maintain_water at the cached exposure
    float water_exposure_factor() const;
};
static_assert(sizeof(PlantCell) == 32, "PlantCell layout changed; keep the cache in padding");

// Largest shade radius used: a tile's summed points, at most
// R + 2R(R^2 - 1)/3 (every tile within reach a leaf), must fit 16 bits
constexpr uint32_t kMaxShadeRadius = 40;

// The radius actually used (leaf_shade_radius capped at kMaxShadeRadius)
uint32_t effective_shade_radius();

// Efficiency at `shade` points with the given thresholds: 1 up to `full`,
// falling linearly to 0 at `zero`, 0 beyond (a step at `full` when zero <=
// full)
inline float shade_efficiency(float shade, float full, float zero) {
    if (shade <= full) return 1.0f;
    if (!(zero > full) || shade >= zero) return 0.0f;
    return 1.0f - (shade - full) / (zero - full);
}

// Efficiency of a leaf of `type` at `shade` points of foreign shade, with the
// configured thresholds (small_leaf_shade_* / big_leaf_shade_*); 1 for other
// types and while shading is disabled (leaf_shade_radius 0)
float leaf_shade_efficiency(CellType type, float shade);

// Returns build and maintenance costs for a given cell type
const CellCosts& get_cell_costs(CellType type);

}  // namespace pbg
