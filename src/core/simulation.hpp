#pragma once

#include "core/types.hpp"
#include "core/world.hpp"
#include "core/plant.hpp"
#include "core/brain.hpp"
#include "core/reproduction.hpp"
#include "core/profiling.hpp"
#include "core/thread_pool.hpp"
#include <vector>
#include <memory>
#include <functional>
#include <utility>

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
    size_t seeds_discarded = 0;  // launches whose seed could not survive a tick
    size_t seeds_germinated = 0;
    size_t plants_died = 0;
};

// One PLACE_CELL, REMOVE_CELL or TOGGLE_CELL a brain queued, and what became
// of it (see Simulation::enable_cell_action_log). For placements and removals
// only the first action a plant queues for a tile in a tick counts, so there
// is at most one such record per (plant, tile, tick); every toggle is recorded.
struct CellActionRecord {
    enum Kind : uint8_t { Place = 0, Remove = 1, Toggle = 2 };
    enum Outcome : uint8_t {
        Placed = 0,       // place: the cell was added
        Conflict = 1,     // place/remove: another plant targeted the same tile; all cancel
        OwnCell = 2,      // place: the plant already has a cell there
        Rejected = 3,     // place: failed the shape rules (not adjacent, blocked by a thorn, ...)
        OutOfBounds = 4,  // place: target off the world
        Removed = 5,      // remove: one of the plant's cells was removed
        NoCell = 6,       // remove/toggle: no cell of the plant's there (or its primary, for remove)
        Switched = 7,     // toggle: the cell changed state
        AlreadySet = 8,   // toggle: the cell was already in that state
    };
    uint64_t tick;
    uint64_t plant_id;
    Kind kind;
    int8_t dx;           // target relative to the plant's primary cell
    int8_t dy;
    CellType type;       // place: requested type; remove/toggle: the target cell's type (Empty if none)
    Outcome outcome;
    bool adjacent;       // place: target touched the plant's body at the start of the phase
    bool state;          // toggle: the state requested (true = enabled)
};

// Callback types for simulation events
using PlantCallback = std::function<void(const Plant&)>;
using SeedCallback = std::function<void(const Seed&)>;

// The simulation loop.
//
// Every tick phase is written so that its result does not depend on the
// order plants are processed in: phases either touch only one plant's own
// state, or read a snapshot and then commit changes grouped by the tile or
// plant they belong to, in a fixed order. That is what lets the phases run on
// several threads while giving bit-identical results for any thread count.
// All randomness comes from streams keyed by (seed, tick, purpose, entity);
// see rng.hpp.
class Simulation {
public:
    Simulation(uint32_t width, uint32_t height, uint64_t seed);

    // Accessors
    World& world() { return world_; }
    const World& world() const { return world_; }
    // Plants in ascending id order
    const std::vector<Plant>& plants() const { return plants_; }
    const std::vector<Seed>& seeds() const { return seeds_; }
    uint64_t tick() const { return tick_; }
    uint64_t next_plant_id() const { return next_plant_id_; }

    // Plant management
    Plant* add_plant(const GridCoord& pos, const std::vector<uint8_t>& genome,
                     const std::vector<uint8_t>& inactive_genome = {});
    Plant* find_plant(uint64_t id);
    const Plant* find_plant(uint64_t id) const;
    // Removes dead plants (in id order): each returns its remaining water and
    // nutrients to the soil, split evenly over the tiles of its cells (see
    // deposit_remains), its tiles are cleared and the death callback runs.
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

    // Event callbacks. They run on the calling thread, after the parallel
    // phases, in plant-id or seed order.
    void on_plant_death(PlantCallback callback) { on_plant_death_ = callback; }
    void on_plant_birth(PlantCallback callback) { on_plant_birth_ = callback; }
    void on_seed_launch(SeedCallback callback) { on_seed_launch_ = callback; }

    // Worker threads used for the parallel phases (default: hardware
    // concurrency). Results are identical for every thread count.
    void set_thread_count(unsigned int threads);
    unsigned int thread_count() const { return thread_count_; }
    // The pool the phases run on, for callers that copy simulation state
    // between ticks on the ticking thread (SimRunner); never null
    ThreadPool& thread_pool() const { return *pool_; }

    // Copy every stride-th grid tile of [x0, x1) x [y0, y1) (inside the
    // world) into row-major arrays of ceil(h/stride) x ceil(w/stride), in
    // parallel. cell_type is 0 on unoccupied tiles. water and nutrients
    // (the soil stock) are copied too when not null.
    void copy_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                   uint64_t* plant_id, uint8_t* cell_type, uint16_t* fire_ticks,
                   float* water = nullptr, float* nutrients = nullptr) const;

    // Shade map of the same tiles (see World::copy_shade_view: raw shade
    // points, and/or light = what a new SmallLeaf of a new plant would get,
    // 0..1 before the season multiplier; either may be null), in parallel
    // over row chunks. Safe between ticks (not while another thread ticks).
    void copy_shade_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                         uint16_t* shade, float* light) const;

    // Opt-in record of every cell placement, removal and toggle brains
    // attempt, for analysis. It only observes: the simulation evolves
    // identically with it on or off, and the records (placements and removals
    // in tile order, then toggles in plant order) are the same for any thread
    // count. Records accumulate until taken.
    void enable_cell_action_log(bool enable) { cell_action_log_enabled_ = enable; }
    bool cell_action_log_enabled() const { return cell_action_log_enabled_; }
    std::vector<CellActionRecord> take_cell_action_log() { return std::exchange(cell_action_log_, {}); }

    // Wall-clock time per tick phase, accumulated since the last reset
    const PhaseTimings& phase_timings() const { return timings_; }
    void reset_phase_timings() { timings_.reset(); }

    // Hash of the full simulation state: tick, plants (including cells, brain
    // memory and resources), seeds, the occupied/burning parts of the grid and
    // the soil stock of every tile.
    // Two runs are bit-identical exactly when their hashes match every tick.
    uint64_t state_hash() const;

    // Serialization
    // Atomic (temp file + rename). Returns false if the save could not be written.
    bool save_state(const std::string& filename) const;
    void load_state(const std::string& filename);

private:
    // Declared before world_: the world's terrain is generated on the pool
    unsigned int thread_count_;
    std::unique_ptr<ThreadPool> pool_;
    World world_;
    std::vector<Plant> plants_;  // ascending id order (ids are never reused)
    std::vector<Seed> seeds_;
    uint64_t tick_ = 0;
    uint64_t next_plant_id_ = 1;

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

    PhaseTimings timings_;

    bool cell_action_log_enabled_ = false;
    std::vector<CellActionRecord> cell_action_log_;
    std::vector<std::vector<CellActionRecord>> plant_toggle_log_;  // by plant index, per tick

    // Per-tick scratch, reused across ticks
    std::vector<std::vector<QueuedAction>> plant_actions_;  // by plant index
    std::vector<std::vector<Seed>> plant_seeds_;            // by plant index
    std::vector<uint32_t> plant_discarded_;                 // by plant index
    MateIndex mate_index_;

    size_t index_of(uint64_t id) const;  // plants_.size() if absent

    // A dead plant's water and nutrients (each only if > 0) split evenly
    // over the tiles of its cells (on its primary tile with no cells);
    // shares of cells off the map are lost
    void deposit_remains(const Plant& plant);

    // Tick phases, in order
    void process_fire_damage();
    void process_upkeep();        // primary check, resources, starvation
    void run_brains();
    void select_mates();
    // Also applies toggles and ages. Returns seeds launched; counts
    // non-viable launches in `discarded`.
    size_t create_seeds(size_t& discarded);
    void check_old_age();
    TickStats apply_actions();
    void check_starvation();
    void process_thorn_damage();
    void process_haustorium();

    // Spawn a plant with a randomized genome at a random empty position
    Plant* spawn_random_plant(uint64_t attempt_key);

    // Check if auto-spawn should fire and do so
    void check_auto_spawn();
};

}  // namespace pbg
