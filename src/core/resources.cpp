#include "core/resources.hpp"
#include "core/world.hpp"
#include "core/config.hpp"
#include <algorithm>
#include <cstdlib>

namespace pbg {

namespace {

// A tile a plant draws from this tick, and how much (before the storage limit)
struct SoilDraw {
    size_t tile;  // row-major tile index
    float water;
    float nutrients;
};

// Per-thread scratch for process_tick, reused so upkeep does not allocate
thread_local std::vector<SoilDraw> t_draws;

}  // namespace

float ResourceSystem::soil_draw(float level, float max_rate) {
    if (!(level > 0.0f) || !(max_rate > 0.0f)) return 0.0f;
    const float falloff = get_config().soil_draw_falloff_level;
    const float draw = (falloff > 0.0f && level < falloff) ? max_rate * (level / falloff) : max_rate;
    return std::min(draw, level);
}

namespace {

// Plants with at most this many leaf x caster pairs (squared) sum their own
// shade pairwise; larger ones stamp their casters' footprints onto a scratch
// map of their leaves' bounding box
constexpr size_t kPairwiseLeaves = 32;
// Largest bounding box (tiles) stamped; beyond it, pairwise
constexpr size_t kMaxOwnShadeBox = size_t{1} << 22;

thread_local std::vector<uint32_t> t_leaves;
thread_local std::vector<uint32_t> t_casters;
thread_local std::vector<uint16_t> t_own_box;

}  // namespace

void ResourceSystem::compute_own_shade(const std::vector<PlantCell>& cells, const World& world,
                                       std::vector<uint16_t>& own) {
    // own[k] = sum over the plant's shade-casting leaves j on the map
    // (BigLeaves; k itself if it is one) of R - d(k, j) where d < R: what its
    // own leaves add to the shade map on leaf k's tile. Only leaf entries are
    // used.
    own.assign(cells.size(), 0);
    const int32_t r = static_cast<int32_t>(world.shade_radius());
    if (r == 0) return;
    std::vector<uint32_t>& leaves = t_leaves;
    std::vector<uint32_t>& casters = t_casters;
    leaves.clear();
    casters.clear();
    for (uint32_t k = 0; k < cells.size(); ++k) {
        if (cells[k].is_leaf() && world.in_bounds(cells[k].position)) {
            leaves.push_back(k);
            if (cells[k].casts_shade()) casters.push_back(k);
        }
    }
    const size_t n = leaves.size();
    if (n == 0 || casters.empty()) return;

    auto pairwise = [&] {
        for (uint32_t k : leaves) {
            const GridCoord pk = cells[k].position;
            uint32_t sum = 0;
            for (uint32_t j : casters) {
                const GridCoord pj = cells[j].position;
                const int32_t d = std::abs(pk.x - pj.x) + std::abs(pk.y - pj.y);
                if (d < r) sum += static_cast<uint32_t>(r - d);
            }
            own[k] = static_cast<uint16_t>(sum);
        }
    };
    if (n * casters.size() <= kPairwiseLeaves * kPairwiseLeaves) {
        pairwise();
        return;
    }
    int32_t bx0 = cells[leaves[0]].position.x, bx1 = bx0;
    int32_t by0 = cells[leaves[0]].position.y, by1 = by0;
    for (uint32_t k : leaves) {
        const GridCoord p = cells[k].position;
        bx0 = std::min(bx0, p.x); bx1 = std::max(bx1, p.x);
        by0 = std::min(by0, p.y); by1 = std::max(by1, p.y);
    }
    const size_t bw = static_cast<size_t>(bx1 - bx0 + 1);
    const size_t bh = static_cast<size_t>(by1 - by0 + 1);
    if (bw * bh > kMaxOwnShadeBox) {
        pairwise();
        return;
    }
    // Stamp every caster's footprint, clipped to the bounding box of all
    // leaves (only leaf tiles are read back, and they all lie inside it)
    std::vector<uint16_t>& box = t_own_box;
    box.assign(bw * bh, 0);
    for (uint32_t k : casters) {
        const int32_t x = cells[k].position.x - bx0;
        const int32_t y = cells[k].position.y - by0;
        const int32_t y0 = std::max(0, y - (r - 1));
        const int32_t y1 = std::min(static_cast<int32_t>(bh), y + r);
        for (int32_t yy = y0; yy < y1; ++yy) {
            const int32_t ady = std::abs(yy - y);
            const int32_t span = r - 1 - ady;
            const int32_t x0 = std::max(0, x - span);
            const int32_t x1 = std::min(static_cast<int32_t>(bw) - 1, x + span);
            uint16_t* row = &box[static_cast<size_t>(yy) * bw];
            for (int32_t xx = x0; xx <= x1; ++xx) {
                row[xx] = static_cast<uint16_t>(row[xx] + (r - ady - std::abs(xx - x)));
            }
        }
    }
    for (uint32_t k : leaves) {
        const GridCoord p = cells[k].position;
        own[k] = box[static_cast<size_t>(p.y - by0) * bw + static_cast<size_t>(p.x - bx0)];
    }
}

namespace {

// Foreign shade on cell k: the map on its tile minus the plant's own share
inline uint16_t foreign_shade(const PlantCell& cell, uint16_t own, const World& world) {
    if (!world.in_bounds(cell.position)) return 0;
    const int32_t v = static_cast<int32_t>(world.shade_points()[world.index(cell.position.x, cell.position.y)]) -
                      static_cast<int32_t>(own);
    return static_cast<uint16_t>(std::max(0, v));
}

}  // namespace

void ResourceSystem::refresh_exposure(Plant& plant, const World& world) {
    for (PlantCell& cell : plant.cells_for_env_refresh()) {
        const GridCoord p = cell.position;
        cell.exposed_sides = world.in_bounds(p) ? world.exposed_sides(p.x, p.y) : 4;
    }
}

void ResourceSystem::refresh_own_shade(Plant& plant, const World& world) {
    compute_own_shade(plant.cells(), world, plant.own_shade_for_refresh());
    plant.set_own_shade_radius(world.shade_radius());
}

void ResourceSystem::refresh_environment(Plant& plant, World& world) {
    refresh_exposure(plant, world);
    refresh_own_shade(plant, world);
    const std::vector<uint16_t>& own = plant.own_shade();
    std::vector<PlantCell>& cells = plant.cells_for_env_refresh();
    for (size_t k = 0; k < cells.size(); ++k) {
        cells[k].shade = cells[k].is_leaf() ? foreign_shade(cells[k], own[k], world) : 0;
    }
    plant.set_env_dirty(false);
}

std::vector<int32_t> ResourceSystem::current_leaf_shade(const Plant& plant, const World& world) {
    std::vector<uint16_t> own;
    compute_own_shade(plant.cells(), world, own);
    std::vector<int32_t> out(plant.cells().size(), -1);
    for (size_t k = 0; k < out.size(); ++k) {
        const PlantCell& cell = plant.cells()[k];
        if (cell.is_leaf()) out[k] = foreign_shade(cell, own[k], world);
    }
    return out;
}

ResourceTickResult ResourceSystem::process_tick(Plant& plant, World& world, bool refresh_due) {
    ResourceTickResult result;

    if (!plant.is_alive()) {
        return result;
    }

    // Exposure: on its schedule, and never used from a stale or default
    // value after the cell list changed. Own shade: whenever the cell list
    // (or the map's radius) changed since it was computed.
    if (refresh_due || plant.env_dirty()) refresh_exposure(plant, world);
    if (plant.env_dirty() || plant.own_shade_radius() != world.shade_radius()) {
        refresh_own_shade(plant, world);
    }
    plant.set_env_dirty(false);

    const auto& cfg = get_config();
    const float light = world.current_light_multiplier();
    // Same as leaf_shade_efficiency(), without a config lookup per leaf
    const bool shading = cfg.leaf_shade_radius != 0;
    auto efficiency = [&](uint16_t shade, float full, float zero) {
        return shading ? shade_efficiency(static_cast<float>(shade), full, zero) : 1.0f;
    };
    const std::vector<uint16_t>& own = plant.own_shade();
    const float exposure_base = cfg.water_exposure_base;
    const float exposure_step = cfg.water_exposure_step;

    // 1. One pass over the cells: leaf energy, what each root would draw from
    // its tile, maintenance and storage caps
    std::vector<SoilDraw>& draws = t_draws;
    draws.clear();
    float* soil_water = world.water_levels();
    float* soil_nutrients = world.nutrient_levels();
    float water_want = 0.0f;
    float nutrients_want = 0.0f;
    Resources maintenance;
    Resources caps(cfg.base_resource_cap, cfg.base_resource_cap, cfg.base_resource_cap);

    std::vector<PlantCell>& cells = plant.cells_for_env_refresh();
    for (size_t k = 0; k < cells.size(); ++k) {
        PlantCell& cell = cells[k];
        // All cells pay maintenance, even if disabled
        const CellCosts& cost = get_cell_costs(cell.type);
        maintenance.energy += cost.maintain_energy;
        maintenance.water += cost.maintain_water *
                             (exposure_base + exposure_step * static_cast<float>(cell.exposed_sides));
        maintenance.nutrients += cost.maintain_nutrients;

        float water_rate = 0.0f;
        float nutrient_rate = 0.0f;
        switch (cell.type) {
            case CellType::SmallLeaf: {
                const uint16_t shade = foreign_shade(cell, own[k], world);
                if (cell.shade != shade) cell.shade = shade;
                if (cell.enabled) {
                    result.energy_generated += cfg.small_leaf_energy_rate * light *
                        efficiency(shade, cfg.small_leaf_shade_full, cfg.small_leaf_shade_zero);
                }
                continue;
            }
            case CellType::BigLeaf: {
                const uint16_t shade = foreign_shade(cell, own[k], world);
                if (cell.shade != shade) cell.shade = shade;
                if (cell.enabled) {
                    result.energy_generated += cfg.big_leaf_energy_rate * light *
                        efficiency(shade, cfg.big_leaf_shade_full, cfg.big_leaf_shade_zero);
                }
                continue;
            }
            case CellType::StoreEnergy:    caps.energy += cfg.store_capacity_bonus; continue;
            case CellType::StoreWater:     caps.water += cfg.store_capacity_bonus; continue;
            case CellType::StoreNutrients: caps.nutrients += cfg.store_capacity_bonus; continue;
            case CellType::FiberRoot:
                water_rate = cfg.fiber_root_water_rate;
                nutrient_rate = cfg.fiber_root_nutrient_rate;
                break;
            case CellType::TapRoot:
                water_rate = cfg.tap_root_water_rate;
                nutrient_rate = cfg.tap_root_nutrient_rate;
                break;
            default:
                continue;
        }
        if (!cell.enabled || !world.in_bounds(cell.position)) continue;
        const size_t tile = world.index(cell.position.x, cell.position.y);
        const SoilDraw d{tile, soil_draw(soil_water[tile], water_rate),
                         soil_draw(soil_nutrients[tile], nutrient_rate)};
        if (d.water > 0.0f || d.nutrients > 0.0f) {
            water_want += d.water;
            nutrients_want += d.nutrients;
            draws.push_back(d);
        }
    }

    // The primary cell draws a little water from its own tile
    if (world.in_bounds(plant.primary_position())) {
        const size_t tile = world.index(plant.primary_position().x, plant.primary_position().y);
        const float w = soil_draw(soil_water[tile], cfg.primary_water_rate);
        if (w > 0.0f) {
            water_want += w;
            draws.push_back({tile, w, 0.0f});
        }
    }

    // 2. Never take more than the plant can store: scale every cell's draw by
    // the same factor so the total fits the free storage
    Resources& res = plant.resources();
    const float water_free = std::max(0.0f, caps.water - res.water);
    const float nutrients_free = std::max(0.0f, caps.nutrients - res.nutrients);
    const float water_scale = water_want > water_free ? water_free / water_want : 1.0f;
    const float nutrients_scale = nutrients_want > nutrients_free ? nutrients_free / nutrients_want : 1.0f;
    for (const SoilDraw& d : draws) {
        const float w = d.water * water_scale;
        const float n = d.nutrients * nutrients_scale;
        soil_water[d.tile] -= w;
        soil_nutrients[d.tile] -= n;
        result.water_extracted += w;
        result.nutrients_extracted += n;
    }

    // 3. Add the income to the plant's pool and clamp to the storage caps
    res.energy += result.energy_generated;
    res.water += result.water_extracted;
    res.nutrients += result.nutrients_extracted;
    res.energy = std::min(res.energy, caps.energy);
    res.water = std::min(res.water, caps.water);
    res.nutrients = std::min(res.nutrients, caps.nutrients);

    // 4. Pay maintenance costs
    result.energy_maintenance = maintenance.energy;
    result.water_maintenance = maintenance.water;
    result.nutrients_maintenance = maintenance.nutrients;
    res.energy -= maintenance.energy;
    res.water -= maintenance.water;
    res.nutrients -= maintenance.nutrients;

    // Calculate net changes
    result.net_energy = result.energy_generated - result.energy_maintenance;
    result.net_water = result.water_extracted - result.water_maintenance;
    result.net_nutrients = result.nutrients_extracted - result.nutrients_maintenance;

    return result;
}

float ResourceSystem::calculate_leaf_energy(const Plant& plant, const World& world) {
    const auto& cfg = get_config();
    float total_energy = 0.0f;
    float light = world.current_light_multiplier();

    for (const auto& cell : plant.cells()) {
        if (!cell.enabled) continue;

        if (cell.type == CellType::SmallLeaf) {
            total_energy += cfg.small_leaf_energy_rate * light * cell.light_efficiency();
        } else if (cell.type == CellType::BigLeaf) {
            total_energy += cfg.big_leaf_energy_rate * light * cell.light_efficiency();
        }
    }

    return total_energy;
}

float ResourceSystem::calculate_root_water(const Plant& plant, const World& world) {
    const auto& cfg = get_config();
    float total = 0.0f;
    for (const auto& cell : plant.cells()) {
        if (!cell.enabled || !world.in_bounds(cell.position)) continue;
        if (cell.type == CellType::FiberRoot) {
            total += soil_draw(world.water_level(cell.position), cfg.fiber_root_water_rate);
        } else if (cell.type == CellType::TapRoot) {
            total += soil_draw(world.water_level(cell.position), cfg.tap_root_water_rate);
        }
    }
    return total;
}

float ResourceSystem::calculate_root_nutrients(const Plant& plant, const World& world) {
    const auto& cfg = get_config();
    float total = 0.0f;
    for (const auto& cell : plant.cells()) {
        if (!cell.enabled || !world.in_bounds(cell.position)) continue;
        if (cell.type == CellType::FiberRoot) {
            total += soil_draw(world.nutrient_level(cell.position), cfg.fiber_root_nutrient_rate);
        } else if (cell.type == CellType::TapRoot) {
            total += soil_draw(world.nutrient_level(cell.position), cfg.tap_root_nutrient_rate);
        }
    }
    return total;
}

Resources ResourceSystem::calculate_maintenance(const Plant& plant) {
    Resources total;

    for (const auto& cell : plant.cells()) {
        // All cells pay maintenance, even if disabled
        const CellCosts& cost = get_cell_costs(cell.type);
        total.energy += cost.maintain_energy;
        total.water += cost.maintain_water * cell.water_exposure_factor();
        total.nutrients += cost.maintain_nutrients;
    }

    return total;
}

Resources ResourceSystem::calculate_caps(const Plant& plant) {
    const auto& cfg = get_config();
    Resources caps(cfg.base_resource_cap, cfg.base_resource_cap, cfg.base_resource_cap);

    for (const auto& cell : plant.cells()) {
        if (cell.type == CellType::StoreEnergy) {
            caps.energy += cfg.store_capacity_bonus;
        } else if (cell.type == CellType::StoreWater) {
            caps.water += cfg.store_capacity_bonus;
        } else if (cell.type == CellType::StoreNutrients) {
            caps.nutrients += cfg.store_capacity_bonus;
        }
    }

    return caps;
}

void ResourceSystem::clamp_to_caps(Plant& plant) {
    Resources caps = calculate_caps(plant);
    if (plant.resources().energy > caps.energy) plant.resources().energy = caps.energy;
    if (plant.resources().water > caps.water) plant.resources().water = caps.water;
    if (plant.resources().nutrients > caps.nutrients) plant.resources().nutrients = caps.nutrients;
}

}  // namespace pbg
