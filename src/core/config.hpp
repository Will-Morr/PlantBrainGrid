#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace pbg {

// A discrete season with multipliers for light, water, and nutrients.
// Seasons are ordered; start_tick is the offset within the cycle.
struct SeasonDef {
    std::string name;
    uint32_t start_tick = 0;
    float light_mult = 1.0f;
    float water_mult = 1.0f;
    float nutrient_mult = 1.0f;
};

struct CellCosts {
    float build_energy = 0.0f;
    float build_water = 0.0f;
    float build_nutrients = 0.0f;
    float maintain_energy = 0.0f;
    float maintain_water = 0.0f;
    float maintain_nutrients = 0.0f;
};

struct Config {
    // World
    uint32_t world_width = 512;
    uint32_t world_height = 512;
    float water_perlin_scale = 0.01f;
    float nutrient_perlin_scale = 0.009f;
    float water_base = 0.5f;
    float water_amplitude = 2.5f;
    float water_min = 0.3f;
    float nutrient_base = 0.0f;
    float nutrient_amplitude = 3.0f;

    // Soil. The Perlin terrain above gives each tile a static supply rate
    // (terrain value * *_supply_scale, units per tick); World::water_level /
    // nutrient_level are the stock currently in the tile (>= 0, no upper
    // bound). Every soil_update_interval ticks each tile gains
    //   min(supply * season multiplier * interval * factor,
    //       max(0, soil_capacity - level)),
    // factor = 1 up to soil_refill_falloff_level, falling linearly to 0 at
    // soil_capacity (0 above), and is then blurred with the tiles around it
    // (soil_blur_radius, soil_blur_strength). Inflow alone never fills a tile past
    // soil_capacity; deposits from dead plants and the blur may. 0 disables
    // the soil step (no inflow, no blur). Water supply scale 0.028 (doubled
    // from 0.014, before that 0.01, 0.025, 0.05 and 0.1), nutrient 0.0065625 (cut by
    // 30% from 0.009375, before that 0.0125 and 0.05); owner's decisions,
    // aiming for deaths from energy, water and nutrients at about 2:1:1.
    float water_supply_scale = 0.028f;
    float nutrient_supply_scale = 0.0065625f;
    float soil_capacity = 100.0f;
    float soil_refill_falloff_level = 75.0f;
    // A new world's stock follows the supply: soil_initial_level x tile supply
    // / highest supply on the map (per resource), so land with no supply
    // starts empty (World::reset_soil).
    float soil_initial_level = 100.0f;
    uint32_t soil_update_interval = 8;
    // Blur of the soil step: each tile moves soil_blur_strength (0..1) of the
    // way to the mean of the (2r+1) x (2r+1) square around it, r =
    // soil_blur_radius; the map edge mirrors, so the total is unchanged.
    // Radius 5 (owner's decision) so that a plant's roots draw down the land
    // around it instead of digging a hole in single tiles; strength 0.25
    // (cut by 75% from 1, owner's decision) to keep sharper gradients.
    // Radius or strength 0: no blur.
    uint32_t soil_blur_radius = 5;
    float soil_blur_strength = 0.25f;
    // A root draws its full rate from a tile holding at least this much and
    // proportionally less below it.
    float soil_draw_falloff_level = 50.0f;

    // Plants
    uint16_t brain_size = 1024;
    uint8_t vision_radius = 16;
    uint16_t max_instructions_per_tick = 3000;  // owner's decision, was 1000

    // Brain error penalties (non-fatal)
    float instruction_limit_penalty = 5.0f;

    // Resources (income rates). Root and primary water/nutrient rates are
    // the most a cell draws from its own tile per tick, reached when the tile
    // holds at least soil_draw_falloff_level; the season acts on the soil's
    // inflow, not on the draw.
    // SmallLeaf at 1.5 (1.25 before; 0.75 before that) so that SmallLeaf and
    // BigLeaf both stay viable: the default founder (examples/reproducer.asm,
    // two SmallLeaves) holds the land with no nutrient supply, BigLeaf plants
    // the nutrient patches. 1.5 was tuned when every tile started with 100
    // nutrients, which let BigLeaf plants spread over nutrient-free land for
    // ~20-30k ticks (on 350x350 maps with 40 founders SmallLeaf came back on
    // 6 of 7 world seeds at 1.25 and on all 8 at 1.5). The starting stock
    // now follows the supply, so that phase is gone; the rate has not been
    // re-tuned since.
    float small_leaf_energy_rate = 1.5f;
    float big_leaf_energy_rate = 3.0f;  // owner's decision 2026-12-14, was 5.0
    float primary_water_rate = 0.2f;       // small water draw from primary cell
    float fiber_root_water_rate = 1.2f;
    float fiber_root_nutrient_rate = 2.5f;
    float tap_root_water_rate = 3.5f;      // tap root draws more water than a fiber root
    // Tap root nutrients: 0.25 (owner's decision 2026-12-14, was 0.12) so a
    // primary + tap root can keep one BigLeaf (0.2 N/tick) on a tile holding
    // 40+ nutrients. At 0.12 a BigLeaf mutant of a tap-root plant starved,
    // so BigLeaf could not come back once tap roots had taken over (it also
    // needed a FiberRoot mutation at the same time). Two BigLeaves still
    // need a FiberRoot.
    float tap_root_nutrient_rate = 0.25f;

    // Leaf shading (owner's decision, stepped since 2026-12-11; before that
    // only BigLeaves cast leaf_shade_radius - d points). Every leaf, small
    // or big, enabled or not, of any plant, adds "shade points" to every tile
    // at Manhattan distance d <= leaf_shade_radius from it: <leaf>_shade_near
    // points while d <= leaf_shade_near_radius (its own tile included),
    // <leaf>_shade_far beyond. Points from all leaves add up. A leaf's shade
    // is the points on its tile minus those cast there by its own plant's
    // leaves (itself included): a plant never shades itself. Its energy is
    // rate * season light * efficiency, where efficiency falls linearly from
    // 1 at <leaf>_shade_full points to 0 at <leaf>_shade_zero points and is
    // never below leaf_min_efficiency. leaf_shade_radius 0 disables shading
    // (efficiency 1). Radii above kMaxShadeRadius (40) act as 40 and points
    // above kMaxShadePoints (15) as 15, so a tile's sum fits 16 bits.
    uint32_t leaf_shade_radius = 10;
    uint32_t leaf_shade_near_radius = 5;
    uint32_t small_leaf_shade_near = 2;
    uint32_t small_leaf_shade_far = 1;
    uint32_t big_leaf_shade_near = 4;
    uint32_t big_leaf_shade_far = 2;
    float small_leaf_shade_full = 0.0f;
    float small_leaf_shade_zero = 50.0f;
    float big_leaf_shade_full = 0.0f;
    float big_leaf_shade_zero = 50.0f;
    float leaf_min_efficiency = 0.3f;

    // Water upkeep by exposure: a cell's water maintenance is maintain_water *
    // (water_exposure_base + water_exposure_step * exposed), where exposed is
    // the number of its 4 neighbouring tiles holding no plant cell (tiles off
    // the map count as exposed).
    float water_exposure_base = 0.75f;
    float water_exposure_step = 0.25f;

    // Exposed sides are cached per cell and recomputed by every plant in
    // the same tick, the one whose world tick is a multiple of
    // env_refresh_interval (the world tick the soil step uses), and on the
    // next upkeep after the plant's cell list changed. Values below 1 act as
    // 1. Keep it a multiple of soil_update_interval, so the refresh tick is
    // always also a soil-step tick and the periodic work peaks together.
    uint32_t env_refresh_interval = 16;

    // Cell costs (build and maintenance per cell type). Water maintenance is
    // scaled by the cell's exposed sides (see water_exposure_base). Placing a
    // cell costs only energy (owner's experiment: BigLeaf no longer needs 10
    // nutrients, Bark no longer 1 water). Roots cost 0.5 energy a tick to
    // keep (owner's decision, was 0.2 FiberRoot / 0.1 TapRoot), so a plant's
    // roots must be paid for by its leaves.
    //                                    build                  maintain
    //                              energy  water  nutrients  energy  water  nutrients
    CellCosts primary_costs         = { 10,  0,   0,   0.1,   0.05, 0   };
    CellCosts small_leaf_costs      = { 10,  0,   0,   0,     0.2,  0   };
    CellCosts big_leaf_costs        = { 20,  0,   0,   0,     0.2,  0.2 };  // build 20 (was 15, before that 25), upkeep 0.2 W + 0.2 N (was 0.15 + 0.3): about a 2x SmallLeaf that needs nutrients; owner's decision 2026-12-14
    CellCosts fiber_root_costs      = { 8,   0,   0,   0.5,   0.05, 0   };  // energy 0.5 (was 0.2)
    CellCosts tap_root_costs        = { 12,  0,   0,   0.5,   0.05, 0   };  // energy 0.5 (was 0.1)
    CellCosts anther_costs          = { 10,  0,   0,   0.2,   0.05, 0   };
    CellCosts bark_costs            = { 5,   0,   0,   0,     0,    0   };  // no upkeep
    CellCosts thorn_costs           = { 5,   0,   0,   0,     0.01, 0.01};
    CellCosts fire_starter_costs    = { 30,  0,   0,   0,     0.05, 0   };
    CellCosts store_energy_costs   = { 10,  0,   0,   0.01,  0.01, 0   };
    CellCosts store_water_costs    = { 10,  0,   0,   0.01,  0.01, 0   };
    CellCosts store_nutrients_costs= { 10,  0,   0,   0.01,  0.01, 0   };
    CellCosts haustorium_costs     = { 10,  0,   0,   0.1,  0.05, 0   };

    // Resource storage caps
    float base_resource_cap = 300.0f;         // Base max for each resource
    float store_capacity_bonus = 300.0f;      // Extra cap per store cell

    // Haustorium
    float haustorium_steal_rate = 0.5f;       // Resources stolen per adjacent enemy per tick

    // Reproduction
    float mutation_rate = 0.001f;
    uint16_t mutation_block_min_size = 1;   // min bytes in per-seed block mutation
    uint16_t mutation_block_max_size = 8;  // max bytes in per-seed block mutation
    // Mate search radius: the brain's MATE_BY_* radius, raised to at least
    // max_mate_distance and capped at max_mate_search_radius. The cap bounds
    // the cost of each search on dense maps (it is O(plants within radius)).
    float max_mate_distance = 32.0f;
    float max_mate_search_radius = 64.0f;
    float mate_distance_bias = 1.0f;   // Score penalty per unit of distance (always applied)
    float mate_selection_noise = 5.0f; // Random noise added to each candidate's score
    float seed_launch_distance_per_energy = 2.0f;

    // Fire
    uint16_t fire_spread_ticks = 6;
    uint16_t fire_destroy_ticks = 12;
    float fire_water_threshold = 999.9f;

    // Old age
    uint32_t max_cell_age = 1000;   // ticks before a cell dies of old age (0 = disabled)
    // PLACE_CELL on a tile that already holds one of the plant's own cells
    // renews that cell (its age restarts at 0) for this fraction of the
    // placed type's build cost (owner's decision, was 10% with no renewal).
    // A rejected PLACE_CELL (not adjacent, blocked by a thorn, occupied by
    // nothing it may displace, or off the map) pays the same fraction (owner's
    // decision, was the full build cost).
    float own_cell_replace_cost = 0.3f;
    uint32_t max_plant_age = 5000; // ticks before a plant dies of old age (0 = disabled); owner's decision 2026-12-14, was 2500

    // Seasons (discrete). 250 ticks each, a 1000-tick year (owner's decision,
    // was 200 / 800). Spring starts at year tick 1, so year tick 0 is the
    // last tick of winter: a save at a multiple of 1000 ticks (every
    // checkpoint) is taken at the end of winter. A year tick before the
    // first season's start belongs to the last season.
    uint32_t season_cycle_length = 1000;
    std::vector<SeasonDef> seasons = {
        {"Spring",  1,   1.0f, 1.5f, 2.0f},
        {"Summer",  251, 1.2f, 1.0f, 1.5f},
        {"Fall",    501, 0.7f, 1.0f, 1.0f},
        {"Winter",  751, 0.3f, 0.0f, 1.0f},
    };

    // Scaling for brain sensing (convert float resources to 0-255 byte)
    float resource_sense_scale = 2.55f;  // 100 resource = 255 byte value
};

// Global config instance (can be modified before simulation starts)
inline Config& get_config() {
    static Config config;
    return config;
}

}  // namespace pbg
