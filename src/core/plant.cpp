#include "core/plant.hpp"
#include "core/brain.hpp"
#include "core/world.hpp"
#include "core/config.hpp"
#include <algorithm>

namespace pbg {

Plant::Plant(uint64_t id, const GridCoord& primary_pos, const std::vector<uint8_t>& genome,
             const std::vector<uint8_t>& inactive_genome)
    : id_(id)
    , primary_pos_(primary_pos)
    , brain_(std::make_unique<Brain>(genome, inactive_genome))
{
    // Create primary cell
    PlantCell primary;
    primary.type = CellType::Primary;
    primary.position = primary_pos;
    primary.plant_id = id_;
    primary.enabled = true;

    add_cell_internal(primary);
}

Plant::~Plant() = default;

Plant::Plant(Plant&&) noexcept = default;
Plant& Plant::operator=(Plant&&) noexcept = default;

Brain& Plant::brain() {
    return *brain_;
}

const Brain& Plant::brain() const {
    return *brain_;
}

void Plant::add_cell_internal(const PlantCell& cell) {
    cells_.push_back(cell);
    cells_.back().plant_id = id_;
    env_dirty_ = true;
    if (cell.type == CellType::Anther && cell.enabled) ++enabled_anther_count_;
}

void Plant::remove_cell_internal(const GridCoord& pos) {
    auto it = std::find_if(cells_.begin(), cells_.end(),
        [&pos](const PlantCell& c) { return c.position == pos; });

    if (it != cells_.end()) {
        if (it->type == CellType::Anther && it->enabled) --enabled_anther_count_;
        cells_.erase(it);
        env_dirty_ = true;
    }
}

PlantCell* Plant::find_cell(const GridCoord& pos) {
    auto it = std::find_if(cells_.begin(), cells_.end(),
        [&pos](const PlantCell& c) { return c.position == pos; });
    return it != cells_.end() ? &(*it) : nullptr;
}

const PlantCell* Plant::find_cell(const GridCoord& pos) const {
    auto it = std::find_if(cells_.begin(), cells_.end(),
        [&pos](const PlantCell& c) { return c.position == pos; });
    return it != cells_.end() ? &(*it) : nullptr;
}

bool Plant::is_adjacent_to_plant(const GridCoord& pos, const World& world) const {
    static const GridCoord offsets[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};

    for (const auto& offset : offsets) {
        GridCoord neighbor = pos + offset;
        if (world.in_bounds(neighbor) && world.cell_at(neighbor).plant_id == id_) {
            return true;
        }
    }
    return false;
}

bool Plant::is_blocked_by_thorn(const GridCoord& pos, const World& world, uint64_t self_id) {
    static const GridCoord offsets[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};

    for (const auto& offset : offsets) {
        GridCoord neighbor = pos + offset;
        if (!world.in_bounds(neighbor)) continue;

        const WorldCell& wc = world.cell_at(neighbor);
        if (wc.is_occupied() && wc.plant_id != self_id &&
            wc.blocks_placement()) {
            return true;
        }
    }
    return false;
}

bool Plant::place_cell_shape_ok(CellType type, const GridCoord& pos, const World& world) const {
    return placement_shape_ok(type, pos, world, false);
}

bool Plant::placement_shape_ok(CellType type, const GridCoord& pos, const World& world,
                               bool target_cleared) const {
    if (!alive_) return false;
    if (!is_valid_placeable_cell(type)) return false;
    if (!world.in_bounds(pos)) return false;
    if (!target_cleared && world.cell_at(pos).is_occupied()) return false;
    if (!is_adjacent_to_plant(pos, world)) return false;
    if (is_blocked_by_thorn(pos, world, id_)) return false;
    return true;
}

void Plant::restore_cells(std::vector<PlantCell> cells) {
    cells_ = std::move(cells);
    enabled_anther_count_ = 0;
    env_dirty_ = true;
    for (auto& cell : cells_) {
        cell.plant_id = id_;
        if (cell.type == CellType::Anther && cell.enabled) ++enabled_anther_count_;
    }
}

void Plant::add_cell_entry(CellType type, const GridCoord& pos) {
    PlantCell cell(type, pos);
    cell.plant_id = id_;
    add_cell_internal(cell);
}

bool Plant::remove_cell_entry(const GridCoord& pos) {
    if (pos == primary_pos_ || !find_cell(pos)) return false;
    remove_cell_internal(pos);
    return true;
}

void Plant::do_place_cell_internal(CellType type, const GridCoord& pos, World& world) {
    PlantCell cell(type, pos);
    cell.plant_id = id_;
    add_cell_internal(cell);
    world.set_occupant(pos, id_, type);

    if (type == CellType::FireStarter) {
        static const GridCoord offsets[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};
        for (const auto& offset : offsets) {
            world.ignite(pos + offset);
        }
    }
}

bool Plant::can_place_cell(CellType type, const GridCoord& pos, const World& world) const {
    if (!place_cell_shape_ok(type, pos, world)) return false;
    const CellCosts& cost = get_cell_costs(type);
    return resources_.energy >= cost.build_energy &&
           resources_.water >= cost.build_water &&
           resources_.nutrients >= cost.build_nutrients;
}

bool Plant::place_cell(CellType type, const GridCoord& pos, World& world) {
    if (!can_place_cell(type, pos, world)) return false;
    const CellCosts& cost = get_cell_costs(type);
    if (!pay_cost(cost)) return false;
    do_place_cell_internal(type, pos, world);
    return true;
}

bool Plant::place_cell_free(CellType type, const GridCoord& pos, World& world) {
    if (!place_cell_shape_ok(type, pos, world)) return false;
    do_place_cell_internal(type, pos, world);
    return true;
}

void Plant::force_deduct_placement_cost(CellType type) {
    const CellCosts& cost = get_cell_costs(type);
    resources_.energy -= cost.build_energy;
    resources_.water -= cost.build_water;
    resources_.nutrients -= cost.build_nutrients;
}

bool Plant::remove_cell(const GridCoord& pos, World& world) {
    if (!alive_) return false;

    // Can't remove primary cell
    if (pos == primary_pos_) return false;

    PlantCell* cell = find_cell(pos);
    if (!cell) return false;

    // Clear world grid reference and extinguish fire, if the tile is still
    // ours (never touch a tile another plant now owns)
    if (world.in_bounds(pos)) {
        WorldCell& wc = world.cell_at(pos);
        if (wc.plant_id == id_ || wc.plant_id == 0) {
            world.clear_occupant(pos);
            wc.fire_ticks = 0;
        }
    }

    remove_cell_internal(pos);
    return true;
}

size_t Plant::prune_detached_cells(World& world) {
    if (cells_.size() <= 1) return 0;
    auto key = [](const GridCoord& c) {
        return (static_cast<uint64_t>(static_cast<uint32_t>(c.y)) << 32) |
               static_cast<uint32_t>(c.x);
    };
    // Sorted (key, index) pairs so neighbours are found by binary search.
    std::vector<std::pair<uint64_t, uint32_t>> index;
    index.reserve(cells_.size());
    for (uint32_t i = 0; i < cells_.size(); ++i) index.push_back({key(cells_[i].position), i});
    std::sort(index.begin(), index.end());
    auto lookup = [&](const GridCoord& c) -> int64_t {
        auto it = std::lower_bound(index.begin(), index.end(),
                                   std::make_pair(key(c), uint32_t{0}));
        return (it != index.end() && it->first == key(c)) ? static_cast<int64_t>(it->second) : -1;
    };

    const int64_t root = lookup(primary_pos_);
    if (root < 0) return 0;  // primary gone: the plant dies in upkeep
    std::vector<uint8_t> reached(cells_.size(), 0);
    std::vector<uint32_t> stack{static_cast<uint32_t>(root)};
    reached[root] = 1;
    size_t reached_count = 1;
    static const GridCoord offsets[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};
    while (!stack.empty()) {
        const GridCoord at = cells_[stack.back()].position;
        stack.pop_back();
        for (const auto& off : offsets) {
            const int64_t n = lookup(at + off);
            if (n >= 0 && !reached[n]) {
                reached[n] = 1;
                ++reached_count;
                stack.push_back(static_cast<uint32_t>(n));
            }
        }
    }
    if (reached_count == cells_.size()) return 0;

    std::vector<GridCoord> detached;
    for (size_t i = 0; i < cells_.size(); ++i) {
        if (!reached[i]) detached.push_back(cells_[i].position);
    }
    for (const auto& pos : detached) remove_cell(pos, world);
    return detached.size();
}

bool Plant::toggle_cell(const GridCoord& pos, bool enabled) {
    if (!alive_) return false;

    PlantCell* cell = find_cell(pos);
    if (!cell) return false;

    if (cell->type == CellType::Anther && cell->enabled != enabled) {
        if (enabled) ++enabled_anther_count_;
        else --enabled_anther_count_;
    }
    cell->enabled = enabled;
    return true;
}

void Plant::kill() {
    alive_ = false;
}

bool Plant::pay_cost(const CellCosts& cost) {
    return pay_cost(cost.build_energy, cost.build_water, cost.build_nutrients);
}

bool Plant::pay_cost(float energy, float water, float nutrients) {
    if (resources_.energy < energy ||
        resources_.water < water ||
        resources_.nutrients < nutrients) {
        return false;
    }

    resources_.energy -= energy;
    resources_.water -= water;
    resources_.nutrients -= nutrients;
    return true;
}

size_t Plant::cull_old_cells(uint32_t max_cell_age, World& world) {
    // Primary cell is exempt from cell-age death (whole-plant lifespan is
    // governed by max_plant_age, not per-cell age).
    std::vector<GridCoord> to_remove;
    for (const auto& cell : cells_) {
        if (cell.position != primary_pos_ && cell.age_ticks >= max_cell_age &&
            cell.type != CellType::StoreEnergy &&
            cell.type != CellType::StoreWater &&
            cell.type != CellType::StoreNutrients) {
            to_remove.push_back(cell.position);
        }
    }

    for (const auto& pos : to_remove) {
        remove_cell(pos, world);
    }
    return to_remove.size();
}

}  // namespace pbg
