#include "core/plant_cell.hpp"
#include "core/config.hpp"

#include <algorithm>

namespace pbg {

uint32_t effective_shade_radius() {
    return std::min<uint32_t>(get_config().leaf_shade_radius, kMaxShadeRadius);
}

float leaf_shade_efficiency(CellType type, float shade) {
    const auto& cfg = get_config();
    if (cfg.leaf_shade_radius == 0) return 1.0f;
    switch (type) {
        case CellType::SmallLeaf:
            return shade_efficiency(shade, cfg.small_leaf_shade_full, cfg.small_leaf_shade_zero);
        case CellType::BigLeaf:
            return shade_efficiency(shade, cfg.big_leaf_shade_full, cfg.big_leaf_shade_zero);
        default:
            return 1.0f;
    }
}

float PlantCell::light_efficiency() const {
    return leaf_shade_efficiency(type, static_cast<float>(shade));
}

float PlantCell::water_exposure_factor() const {
    const auto& cfg = get_config();
    return cfg.water_exposure_base + cfg.water_exposure_step * static_cast<float>(exposed_sides);
}

const CellCosts& get_cell_costs(CellType type) {
    const auto& cfg = get_config();

    switch (type) {
        case CellType::Primary:        return cfg.primary_costs;
        case CellType::SmallLeaf:      return cfg.small_leaf_costs;
        case CellType::BigLeaf:        return cfg.big_leaf_costs;
        case CellType::FiberRoot:      return cfg.fiber_root_costs;
        case CellType::TapRoot:        return cfg.tap_root_costs;
        case CellType::Anther:         return cfg.anther_costs;
        case CellType::Bark:           return cfg.bark_costs;
        case CellType::Thorn:          return cfg.thorn_costs;
        case CellType::FireStarter:    return cfg.fire_starter_costs;
        case CellType::StoreEnergy:    return cfg.store_energy_costs;
        case CellType::StoreWater:     return cfg.store_water_costs;
        case CellType::StoreNutrients: return cfg.store_nutrients_costs;
        case CellType::Haustorium:     return cfg.haustorium_costs;
        default: {
            static const CellCosts empty{};
            return empty;
        }
    }
}

}  // namespace pbg
