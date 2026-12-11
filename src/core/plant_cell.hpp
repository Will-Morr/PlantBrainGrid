#pragma once

#include "core/types.hpp"
#include "core/config.hpp"
#include <algorithm>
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

    // Every leaf (small or big) casts shade and is shaded
    bool casts_shade() const { return is_leaf(); }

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

// Largest shade radius and per-leaf points used: a tile's summed points, at
// most (2R^2 + 2R + 1) tiles within reach x 15 points, must fit 16 bits
constexpr uint32_t kMaxShadeRadius = 40;
constexpr uint32_t kMaxShadePoints = 15;

// The shade a leaf casts (from the config, clamped to the limits above):
// `near` points on tiles at Manhattan distance d <= near_radius, `far` points
// for near_radius < d <= radius, none beyond. radius 0: no shading.
struct ShadeKernel {
    int32_t radius = 0;
    int32_t near_radius = 0;
    uint16_t small_near = 0, small_far = 0, big_near = 0, big_far = 0;

    uint16_t near_points(CellType t) const { return t == CellType::BigLeaf ? big_near : small_near; }
    uint16_t far_points(CellType t) const { return t == CellType::BigLeaf ? big_far : small_far; }
    // Points a leaf of type t casts at distance d
    uint16_t at(CellType t, int32_t d) const {
        if (d > radius) return 0;
        return d <= near_radius ? near_points(t) : far_points(t);
    }
    // Distinct for every distinct kernel; never Plant::kOwnShadeUnset
    uint32_t key() const {
        return static_cast<uint32_t>(radius) | static_cast<uint32_t>(near_radius) << 6 |
               static_cast<uint32_t>(small_near) << 12 | static_cast<uint32_t>(small_far) << 16 |
               static_cast<uint32_t>(big_near) << 20 | static_cast<uint32_t>(big_far) << 24;
    }
    bool operator==(const ShadeKernel& o) const { return key() == o.key(); }
    bool operator!=(const ShadeKernel& o) const { return key() != o.key(); }

    // Calls f(xx, yy, points) for every tile within reach of a leaf of type t
    // at (x, y), restricted to columns [0, w) and rows [ylo, yhi)
    template <class F>
    void for_each_tile(CellType t, int32_t x, int32_t y, int32_t w, int32_t ylo, int32_t yhi,
                       F&& f) const {
        if (radius == 0) return;
        const uint16_t n = near_points(t);
        const uint16_t fa = far_points(t);
        const int32_t y0 = std::max(ylo, y - radius);
        const int32_t y1 = std::min(yhi, y + radius + 1);
        for (int32_t yy = y0; yy < y1; ++yy) {
            const int32_t ady = yy < y ? y - yy : yy - y;
            const int32_t span = radius - ady;
            const int32_t nspan = near_radius - ady;  // < 0: no near tiles on this row
            const int32_t x0 = std::max(0, x - span);
            const int32_t x1 = std::min(w - 1, x + span);
            for (int32_t xx = x0; xx <= x1; ++xx) {
                const int32_t adx = xx < x ? x - xx : xx - x;
                f(xx, yy, adx <= nspan ? n : fa);
            }
        }
    }
};

// The kernel the configuration asks for (leaf_shade_radius etc., clamped)
ShadeKernel shade_kernel();

// Efficiency at `shade` points with the given thresholds: 1 up to `full`,
// falling linearly to 0 at `zero`, 0 beyond (a step at `full` when zero <=
// full)
inline float shade_efficiency(float shade, float full, float zero) {
    if (shade <= full) return 1.0f;
    if (!(zero > full) || shade >= zero) return 0.0f;
    return 1.0f - (shade - full) / (zero - full);
}

// Efficiency of a leaf of `type` at `shade` points of foreign shade, with the
// configured thresholds (small_leaf_shade_* / big_leaf_shade_*) and floor
// (leaf_min_efficiency); 1 for other types and while shading is disabled
// (leaf_shade_radius 0)
float leaf_shade_efficiency(CellType type, float shade);

// Returns build and maintenance costs for a given cell type
const CellCosts& get_cell_costs(CellType type);

}  // namespace pbg
