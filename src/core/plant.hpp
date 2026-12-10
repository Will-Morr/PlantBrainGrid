#pragma once

#include "core/types.hpp"
#include "core/plant_cell.hpp"
#include <vector>
#include <cstdint>
#include <memory>

namespace pbg {

// Forward declarations
class World;
class Brain;

struct Resources {
    float energy = 0.0f;
    float water = 0.0f;
    float nutrients = 0.0f;

    Resources() = default;
    Resources(float e, float w, float n) : energy(e), water(w), nutrients(n) {}

    Resources operator+(const Resources& other) const {
        return {energy + other.energy, water + other.water, nutrients + other.nutrients};
    }

    Resources& operator+=(const Resources& other) {
        energy += other.energy;
        water += other.water;
        nutrients += other.nutrients;
        return *this;
    }

    Resources& operator-=(const Resources& other) {
        energy -= other.energy;
        water -= other.water;
        nutrients -= other.nutrients;
        return *this;
    }

    void clamp_non_negative() {
        if (energy < 0) energy = 0;
        if (water < 0) water = 0;
        if (nutrients < 0) nutrients = 0;
    }
};

class Plant {
public:
    Plant(uint64_t id, const GridCoord& primary_pos, const std::vector<uint8_t>& genome,
          const std::vector<uint8_t>& inactive_genome = {});
    ~Plant();

    // Disable copying (plants own resources)
    Plant(const Plant&) = delete;
    Plant& operator=(const Plant&) = delete;

    // Enable moving
    Plant(Plant&&) noexcept;
    Plant& operator=(Plant&&) noexcept;

    // Accessors
    uint64_t id() const { return id_; }
    const GridCoord& primary_position() const { return primary_pos_; }
    bool is_alive() const { return alive_; }
    uint64_t age() const { return age_; }
    const Resources& resources() const { return resources_; }
    Resources& resources() { return resources_; }
    const std::vector<PlantCell>& cells() const { return cells_; }
    size_t cell_count() const { return cells_.size(); }
    // True if the plant has at least one enabled Anther cell (can father seeds)
    bool has_enabled_anther() const { return enabled_anther_count_ > 0; }

    // Brain access
    Brain& brain();
    const Brain& brain() const;

    // Cell management
    bool can_place_cell(CellType type, const GridCoord& pos, const World& world) const;
    bool place_cell(CellType type, const GridCoord& pos, World& world);
    // Place cell without affordability check or cost payment (cost must be pre-paid externally)
    bool place_cell_free(CellType type, const GridCoord& pos, World& world);
    bool remove_cell(const GridCoord& pos, World& world);
    // Remove every cell not connected to the primary cell through a chain of
    // this plant's cells (4-neighbour). A plant's body must stay in one piece:
    // anything cut off (by age, fire, thorns, displacement or REMOVE_CELL)
    // dies. Returns the number of cells removed.
    size_t prune_detached_cells(World& world);
    bool toggle_cell(const GridCoord& pos, bool enabled);

    // Change only the plant's own cell list, not the world grid. The
    // simulation uses these when it commits a tick's actions, writing the grid
    // and the plants in separate passes.
    void add_cell_entry(CellType type, const GridCoord& pos);
    bool remove_cell_entry(const GridCoord& pos);

    // Placement checks without side effects: type, bounds, an empty target,
    // adjacency to this plant's cells and thorn blocking. If target_cleared is
    // true the target tile is treated as empty (its occupant is being
    // displaced).
    bool placement_shape_ok(CellType type, const GridCoord& pos, const World& world,
                            bool target_cleared) const;

    // Force-deduct placement cost regardless of current resources (may go negative)
    void force_deduct_placement_cost(CellType type);

    // Find cell at position (returns nullptr if not found)
    PlantCell* find_cell(const GridCoord& pos);
    const PlantCell* find_cell(const GridCoord& pos) const;

    // Check if position is next to one of this plant's cells, as recorded in
    // the world grid (the grid and a living plant's cell list always agree)
    bool is_adjacent_to_plant(const GridCoord& pos, const World& world) const;

    // Check if position is blocked by thorns (from other plants)
    static bool is_blocked_by_thorn(const GridCoord& pos, const World& world, uint64_t self_id);

    // Kill the plant
    void kill();

    // Tick age
    void advance_age() { ++age_; }

    // Restore saved state: age, and the full cell list in its saved order
    // (the first cell must be the primary). Does not touch the world grid.
    // restore_cells marks the environment cache dirty; a save that holds the
    // flag sets it back with set_env_dirty.
    void set_age(uint64_t age) { age_ = age; }
    void restore_cells(std::vector<PlantCell> cells);

    // Environment cache: each cell's exposed_sides, and the shade the
    // plant's own leaves cast on each of its cells (own_shade). Dirty
    // whenever the cell list changes (any add, remove or restore; a new plant
    // starts dirty), so upkeep refreshes it before the next resource tick.
    bool env_dirty() const { return env_dirty_; }
    void set_env_dirty(bool dirty) { env_dirty_ = dirty; }
    // Mutable cells for the environment cache only (exposed_sides, shade);
    // never add or remove through this.
    std::vector<PlantCell>& cells_for_env_refresh() { return cells_; }
    // Shade points the plant's own leaves (all of them, enabled or not)
    // cast on each cell's tile, index-aligned with cells(); valid only while
    // the plant is not dirty and own_shade_radius() is the world's shade
    // radius. Derived from the cell list (not saved): a plant restored from
    // a save has radius kOwnShadeUnset, which forces a recompute.
    static constexpr uint32_t kOwnShadeUnset = 0xFFFFFFFFu;
    const std::vector<uint16_t>& own_shade() const { return own_shade_; }
    std::vector<uint16_t>& own_shade_for_refresh() { return own_shade_; }
    uint32_t own_shade_radius() const { return own_shade_radius_; }
    void set_own_shade_radius(uint32_t radius) { own_shade_radius_ = radius; }

    // Increment every cell's age_ticks by 1
    void advance_cell_ages() {
        for (auto& cell : cells_) {
            ++cell.age_ticks;
        }
    }

    // Remove non-primary cells that have reached max_cell_age.
    // The primary cell is exempt — plant-level death is handled via max_plant_age.
    size_t cull_old_cells(uint32_t max_cell_age, World& world);

    // Pay resource cost
    bool pay_cost(const CellCosts& cost);
    bool pay_cost(float energy, float water, float nutrients);

private:
    uint64_t id_;
    GridCoord primary_pos_;
    bool alive_ = true;
    uint64_t age_ = 0;

    Resources resources_;
    std::vector<PlantCell> cells_;
    uint32_t enabled_anther_count_ = 0;
    bool env_dirty_ = true;
    uint32_t own_shade_radius_ = kOwnShadeUnset;
    std::vector<uint16_t> own_shade_;

    std::unique_ptr<Brain> brain_;

    void add_cell_internal(const PlantCell& cell);
    void remove_cell_internal(const GridCoord& pos);
    bool place_cell_shape_ok(CellType type, const GridCoord& pos, const World& world) const;
    void do_place_cell_internal(CellType type, const GridCoord& pos, World& world);
};

}  // namespace pbg
