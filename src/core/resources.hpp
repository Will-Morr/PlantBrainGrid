#pragma once

#include "core/types.hpp"
#include "core/plant.hpp"
#include <vector>

namespace pbg {

class World;

// Result of resource tick for debugging/visualization
struct ResourceTickResult {
    float energy_generated = 0.0f;
    float water_extracted = 0.0f;      // drawn from the soil (after the storage limit)
    float nutrients_extracted = 0.0f;
    float energy_maintenance = 0.0f;
    float water_maintenance = 0.0f;
    float nutrients_maintenance = 0.0f;
    float net_energy = 0.0f;
    float net_water = 0.0f;
    float net_nutrients = 0.0f;
};

class ResourceSystem {
public:
    // Process one tick of resource flow for a plant: leaf income (rate *
    // season light * shade efficiency, from the World's shade map minus the
    // plant's own leaves' share), soil draw by enabled roots and the primary
    // cell (subtracted from the plant's own tiles, never more than the plant
    // has room to store), clamp to the caps, then maintenance (water scaled
    // by each cell's exposed sides). First refreshes exposure when
    // refresh_due or the plant is dirty, and the own-shade cache when the
    // plant is dirty. Writes only the plant and the soil of the tiles holding
    // its cells (reads the shade map). Returns detailed results.
    static ResourceTickResult process_tick(Plant& plant, World& world, bool refresh_due = false);

    // Recompute every cell's exposed_sides and the own-shade cache from the
    // grid, set each leaf's cached shade from the current map, and clear the
    // plant's dirty flag.
    static void refresh_environment(Plant& plant, World& world);
    // The parts of it: exposure only (the periodic refresh), own shade only
    static void refresh_exposure(Plant& plant, const World& world);
    static void refresh_own_shade(Plant& plant, const World& world);

    // own[k] = the shade points the plant's own leaves (on the map; enabled
    // or not; cell k itself included) put on cell k's tile, at the World's
    // shade radius. Only entries of leaf cells are meaningful.
    static void compute_own_shade(const std::vector<PlantCell>& cells, const World& world,
                                  std::vector<uint16_t>& own);

    // Shade each of the plant's cells would see now (map minus own share),
    // computed from scratch; -1 on cells that are not leaves. Changes nothing.
    static std::vector<int32_t> current_leaf_shade(const Plant& plant, const World& world);

    // What one cell with maximum rate max_rate draws from a tile holding
    // `level`: the full rate at soil_draw_falloff_level or more, proportionally
    // less below, never more than the tile holds and never negative.
    static float soil_draw(float level, float max_rate);

    // Energy the plant's enabled leaves earn at their cached shade
    // (refresh_environment first for current values)
    static float calculate_leaf_energy(const Plant& plant, const World& world);

    // Water / nutrients the plant's enabled roots would draw from their tiles
    // this tick (not counting the primary cell's water or the storage limit).
    // Changes nothing.
    static float calculate_root_water(const Plant& plant, const World& world);
    static float calculate_root_nutrients(const Plant& plant, const World& world);

    // Total maintenance, water scaled by each cell's cached exposed sides
    static Resources calculate_maintenance(const Plant& plant);

    // Calculate resource storage caps based on store cells
    static Resources calculate_caps(const Plant& plant);

    // Clamp plant resources to their caps
    static void clamp_to_caps(Plant& plant);
};

}  // namespace pbg
