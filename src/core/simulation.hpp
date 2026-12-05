#pragma once

#include "core/types.hpp"
#include "core/world.hpp"
#include "core/plant.hpp"
#include "core/brain.hpp"
#include "core/reproduction.hpp"
#include "core/profiling.hpp"
#include "core/thread_pool.hpp"
#include <memory>
#include <vector>
#include <unordered_map>
#include <functional>

namespace pbg {

// Statistics for a simulation tick
struct TickStats {
    uint64_t tick = 0;
    size_t plant_count = 0;
    size_t seed_count = 0;
    size_t cells_placed = 0;
    size_t cells_removed = 0;
    size_t placements_cancelled = 0;  // Due to conflicts
    size_t seeds_launched = 0;
    size_t seeds_germinated = 0;
    size_t plants_died = 0;
};

// Callback types for simulation events
using PlantCallback = std::function<void(const Plant&)>;
using SeedCallback = std::function<void(const Seed&)>;

class Simulation {
public:
    Simulation(uint32_t width, uint32_t height, uint64_t seed);

    // Accessors
    World& world() { return world_; }
    const World& world() const { return world_; }
    const std::vector<Plant>& plants() const { return plants_; }
    const std::vector<Seed>& seeds() const { return seeds_; }
    uint64_t tick() const { return tick_; }
    uint64_t next_plant_id() const { return next_plant_id_; }

    // Plant management
    Plant* add_plant(const GridCoord& pos, const std::vector<uint8_t>& genome,
                     const std::vector<uint8_t>& inactive_genome = {});
    Plant* find_plant(uint64_t id);
    const Plant* find_plant(uint64_t id) const;
    void remove_dead_plants();

    // Seed management
    void add_seed(Seed seed);
    void update_seeds();
    void germinate_seeds();

    // Main simulation tick
    TickStats advance_tick();

    // Run multiple ticks
    void run(uint64_t num_ticks);

    // Auto-spawn: place plants with randomized brains when population falls below threshold
    void enable_auto_spawn(bool enable, size_t min_population = 10,
                           float energy = 100.0f, float water = 50.0f,
                           float nutrients = 30.0f);
    bool auto_spawn_enabled() const { return auto_spawn_enabled_; }
    size_t auto_spawn_min_population() const { return auto_spawn_min_population_; }

    // Event callbacks
    void on_plant_death(PlantCallback callback) { on_plant_death_ = callback; }
    void on_plant_birth(PlantCallback callback) { on_plant_birth_ = callback; }
    void on_seed_launch(SeedCallback callback) { on_seed_launch_ = callback; }

    // Worker threads used for the parallel phases (default: hardware
    // concurrency). Results are identical for every thread count.
    void set_thread_count(unsigned int threads);
    unsigned int thread_count() const { return thread_count_; }

    // Wall-clock time per tick phase, accumulated since the last reset
    const PhaseTimings& phase_timings() const { return timings_; }
    void reset_phase_timings() { timings_.reset(); }

    // Hash of the full simulation state: tick, plants (including cells, brain
    // memory and resources), seeds and the occupied/burning parts of the grid.
    // Two runs are bit-identical exactly when their hashes match every tick.
    uint64_t state_hash() const;

    // Serialization
    void save_state(const std::string& filename) const;
    void load_state(const std::string& filename);

private:
    World world_;
    std::vector<Plant> plants_;
    std::vector<Seed> seeds_;
    uint64_t tick_ = 0;
    uint64_t next_plant_id_ = 1;
    PhaseTimings timings_;
    unsigned int thread_count_;
    std::unique_ptr<ThreadPool> pool_;

    // Plant id -> index in plants_, kept in step with plants_
    std::unordered_map<uint64_t, size_t> plant_index_;
    void reindex_plants();

    MateIndex mate_index_;
    std::vector<uint32_t> mate_scratch_;

    // Callbacks
    PlantCallback on_plant_death_;
    PlantCallback on_plant_birth_;
    SeedCallback on_seed_launch_;

    // Auto-spawn state
    bool auto_spawn_enabled_ = false;
    size_t auto_spawn_min_population_ = 10;
    float auto_spawn_energy_ = 100.0f;
    float auto_spawn_water_ = 50.0f;
    float auto_spawn_nutrients_ = 30.0f;

    // Process brain actions for all plants
    // Returns map of position -> list of (plant_id, action)
    std::unordered_map<GridCoord, std::vector<std::pair<uint64_t, QueuedAction>>>
        collect_all_actions();

    // Resolve conflicts and apply actions
    TickStats apply_actions(
        std::unordered_map<GridCoord, std::vector<std::pair<uint64_t, QueuedAction>>>& actions);

    // Process resource flow for all plants
    void process_resources();

    // Check for plant deaths (primary cell destroyed)
    void check_plant_deaths();

    // Process fire damage to plant cells
    void process_fire_damage();

    // Thorns damage adjacent cells belonging to other plants
    void process_thorn_damage();

    // Haustoria steal resources from adjacent enemy plants
    void process_haustorium();

    // Kill plants that have run out of energy or water
    void check_starvation();

    // Kill plants/cells that have reached max age
    void check_old_age();

    // Spawn a plant with a randomized genome at a random empty position
    Plant* spawn_random_plant();

    // Check if auto-spawn should fire and do so
    void check_auto_spawn();

    // Returns true if any living plant (other than the given one) has an enabled Anther cell
    bool any_plant_has_anther(uint64_t exclude_id = 0) const;
};

}  // namespace pbg
