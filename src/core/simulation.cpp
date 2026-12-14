#include "core/simulation.hpp"
#include "core/resources.hpp"
#include "core/config.hpp"
#include "core/rng.hpp"
#include <algorithm>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <optional>
#include <thread>

namespace pbg {

namespace {

// Work-chunk sizes for parallel loops. Chunks are fixed by index, not by
// thread, so per-chunk outputs concatenated in chunk order are deterministic.
constexpr size_t kPlantGrain = 64;
constexpr size_t kGroupGrain = 256;
constexpr size_t kSeedGrain = 1024;

const GridCoord kNeighbours[] = {{0, -1}, {1, 0}, {0, 1}, {-1, 0}};

// Sort key for a grid position. In-bounds positions sort in row-major order;
// the key is unique for any coordinate, in bounds or not.
uint64_t pos_key(const GridCoord& p) {
    return (static_cast<uint64_t>(static_cast<uint32_t>(p.y) ^ 0x80000000u) << 32) |
           (static_cast<uint32_t>(p.x) ^ 0x80000000u);
}

// Runs fn(begin, end, chunk) over [0, n) and returns one output per chunk, in
// chunk order. Lets a parallel loop emit variable-length results that are
// then merged deterministically.
template <typename Out, typename Fn>
std::vector<Out> parallel_chunks(ThreadPool& pool, size_t n, size_t grain, Fn&& fn) {
    const size_t chunks = (n + grain - 1) / grain;
    std::vector<Out> out(chunks);
    pool.parallel_for(n, grain, [&](size_t begin, size_t end) {
        fn(begin, end, out[begin / grain]);
    });
    return out;
}

template <typename T>
std::vector<T> concat(std::vector<std::vector<T>>&& parts) {
    size_t total = 0;
    for (const auto& p : parts) total += p.size();
    std::vector<T> out;
    out.reserve(total);
    for (auto& p : parts) {
        std::move(p.begin(), p.end(), std::back_inserter(out));
    }
    return out;
}

// Stable parallel counting sort of `items` into `buckets` buckets, by
// bucket_of(item). Returns the start offset of each bucket (size buckets+1).
// Items keep their relative order within a bucket.
template <typename T, typename BucketOf>
std::vector<size_t> bucket_sort(ThreadPool& pool, std::vector<T>& items, size_t buckets,
                                BucketOf&& bucket_of) {
    const size_t n = items.size();
    // Up to 32 chunks, but keep the per-chunk histograms to about 4M counters
    // in total when there are many buckets.
    const size_t max_chunks = std::clamp<size_t>((size_t{1} << 22) / std::max<size_t>(1, buckets), 1, 32);
    const size_t grain = std::max<size_t>({8192, n / max_chunks + 1, 1});
    const size_t chunks = std::max<size_t>(1, (n + grain - 1) / grain);
    std::vector<uint32_t> bucket(n);
    std::vector<size_t> hist(chunks * buckets, 0);  // chunk-major counts
    pool.parallel_for(n, grain, [&](size_t b, size_t e) {
        size_t* h = &hist[(b / grain) * buckets];
        for (size_t i = b; i < e; ++i) {
            bucket[i] = static_cast<uint32_t>(bucket_of(items[i]));
            ++h[bucket[i]];
        }
    });
    // Offsets in (bucket, chunk) order keep the sort stable
    std::vector<size_t> start(buckets + 1);
    size_t run = 0;
    for (size_t bk = 0; bk < buckets; ++bk) {
        start[bk] = run;
        for (size_t c = 0; c < chunks; ++c) {
            size_t count = hist[c * buckets + bk];
            hist[c * buckets + bk] = run;
            run += count;
        }
    }
    start[buckets] = run;
    std::vector<T> out(n);
    pool.parallel_for(n, grain, [&](size_t b, size_t e) {
        size_t* h = &hist[(b / grain) * buckets];
        for (size_t i = b; i < e; ++i) out[h[bucket[i]]++] = std::move(items[i]);
    });
    items.swap(out);
    return start;
}

}  // namespace

Simulation::Simulation(uint32_t width, uint32_t height, uint64_t seed)
    : thread_count_(std::max(1u, std::thread::hardware_concurrency()))
    , pool_(std::make_unique<ThreadPool>(thread_count_))
    , world_(width, height, seed, pool_.get())
{
}

void Simulation::set_thread_count(unsigned int threads) {
    threads = std::max(1u, threads);
    if (threads == thread_count_) return;
    thread_count_ = threads;
    pool_ = std::make_unique<ThreadPool>(thread_count_);
}

size_t Simulation::index_of(uint64_t id) const {
    auto it = std::lower_bound(plants_.begin(), plants_.end(), id,
        [](const Plant& p, uint64_t v) { return p.id() < v; });
    return (it != plants_.end() && it->id() == id)
        ? static_cast<size_t>(it - plants_.begin()) : plants_.size();
}

Plant* Simulation::find_plant(uint64_t id) {
    size_t i = index_of(id);
    return i < plants_.size() ? &plants_[i] : nullptr;
}

const Plant* Simulation::find_plant(uint64_t id) const {
    size_t i = index_of(id);
    return i < plants_.size() ? &plants_[i] : nullptr;
}

Plant* Simulation::add_plant(const GridCoord& pos, const std::vector<uint8_t>& genome,
                             const std::vector<uint8_t>& inactive_genome) {
    if (!world_.in_bounds(pos)) {
        return nullptr;
    }

    if (world_.cell_at(pos).is_occupied()) {
        return nullptr;
    }

    plants_.emplace_back(next_plant_id_++, pos, genome, inactive_genome);
    Plant& plant = plants_.back();

    // Register primary cell with world
    world_.set_occupant(pos, plant.id(), CellType::Primary);

    if (on_plant_birth_) {
        on_plant_birth_(plant);
    }

    return &plant;
}

void Simulation::deposit_remains(const Plant& plant) {
    const Resources& r = plant.resources();
    const bool water = r.water > 0.0f;
    const bool nutrients = r.nutrients > 0.0f;
    if (!water && !nutrients) return;
    float* soil_water = world_.water_levels();
    float* soil_nutrients = world_.nutrient_levels();
    auto deposit = [&](const GridCoord& p, float w, float n) {
        if (!world_.in_bounds(p)) return;  // this share is lost
        const size_t i = world_.index(p.x, p.y);
        if (water) soil_water[i] += w;
        if (nutrients) soil_nutrients[i] += n;
    };
    const auto& cells = plant.cells();
    if (cells.empty()) {
        deposit(plant.primary_position(), r.water, r.nutrients);
        return;
    }
    const float count = static_cast<float>(cells.size());
    const float w = r.water / count;
    const float n = r.nutrients / count;
    for (const auto& cell : cells) deposit(cell.position, w, n);
}

void Simulation::remove_dead_plants() {
    std::vector<uint32_t> dead;
    for (size_t i = 0; i < plants_.size(); ++i) {
        if (!plants_[i].is_alive()) dead.push_back(static_cast<uint32_t>(i));
    }
    if (dead.empty()) return;

    // Clear the tiles the dead plants still own, in parallel (a tile has one
    // owner, so plants clear disjoint tiles; the shade map takes atomic adds)...
    pool_->for_each_index(dead.size(), 16, [&](size_t k) {
        const Plant& plant = plants_[dead[k]];
        for (const auto& cell : plant.cells()) {
            if (!world_.in_bounds(cell.position)) continue;
            WorldCell& wc = world_.cell_at(cell.position);
            if (wc.plant_id == plant.id()) {
                world_.clear_occupant(cell.position);
                wc.fire_ticks = 0;
            }
        }
    });

    // ...then return their water and nutrients to the soil and report them,
    // in id order, while plants_ is intact (a death callback may look at the
    // simulation)...
    for (uint32_t i : dead) {
        deposit_remains(plants_[i]);
        if (on_plant_death_) on_plant_death_(plants_[i]);
    }

    // ...then compact the living ones forward, keeping id order.
    plants_.erase(
        std::remove_if(plants_.begin(), plants_.end(),
            [](const Plant& p) { return !p.is_alive(); }),
        plants_.end());
}

void Simulation::add_seed(Seed seed) {
    seeds_.push_back(std::move(seed));

    if (on_seed_launch_) {
        on_seed_launch_(seeds_.back());
    }
}

void Simulation::update_seeds() {
    pool_->for_each_index(seeds_.size(), kSeedGrain, [&](size_t i) {
        ReproductionSystem::update_seed_flight(seeds_[i]);
    });
}

void Simulation::germinate_seeds() {
    // Landed seeds germinate in seed order (launch order): the first seed to
    // land on a free tile that is not burning takes it; the others are
    // destroyed. Claiming tiles is a cheap sequential pass; building the new
    // plants (copying genomes) runs in parallel.
    struct Birth {
        size_t seed;
        uint64_t id;
    };
    std::vector<Birth> births;
    for (size_t i = 0; i < seeds_.size(); ++i) {
        const Seed& s = seeds_[i];
        if (s.in_flight || !world_.in_bounds(s.position)) continue;
        WorldCell& wc = world_.cell_at(s.position);
        if (wc.is_occupied() || wc.is_on_fire()) continue;
        const uint64_t id = next_plant_id_++;
        world_.set_occupant(s.position, id, CellType::Primary);
        births.push_back({i, id});
    }

    std::vector<std::optional<Plant>> born(births.size());
    pool_->for_each_index(births.size(), 64, [&](size_t j) {
        const Seed& s = seeds_[births[j].seed];
        born[j].emplace(births[j].id, s.position, s.genome, s.inactive_genome);
        born[j]->resources() = Resources{s.energy, s.water, s.nutrients};
    });

    // Ids were handed out in increasing order, so plants_ stays sorted.
    // (push_back grows geometrically; reserving the exact size here would
    // reallocate every tick.)
    for (auto& p : born) {
        plants_.push_back(std::move(*p));
        if (on_plant_birth_) on_plant_birth_(plants_.back());
    }

    // Keep only seeds still in flight, in order
    size_t w = 0;
    for (size_t i = 0; i < seeds_.size(); ++i) {
        if (!seeds_[i].in_flight) continue;
        if (w != i) seeds_[w] = std::move(seeds_[i]);
        ++w;
    }
    seeds_.erase(seeds_.begin() + static_cast<std::ptrdiff_t>(w), seeds_.end());
}

void Simulation::copy_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                           uint64_t* plant_id, uint8_t* cell_type, uint16_t* fire_ticks,
                           float* water, float* nutrients) const {
    stride = std::max(1, stride);
    const size_t cols = static_cast<size_t>(std::max(0, (x1 - x0 + stride - 1) / stride));
    const size_t rows = static_cast<size_t>(std::max(0, (y1 - y0 + stride - 1) / stride));
    const WorldCell* cells = world_.cells_data();
    const float* wl = world_.water_levels();
    const float* nl = world_.nutrient_levels();
    const size_t step = static_cast<size_t>(stride);
    pool_->for_each_index(rows, 16, [&](size_t r) {
        const size_t src = world_.index(x0, y0 + static_cast<int32_t>(r) * stride);
        const size_t dst = r * cols;
        for (size_t c = 0; c < cols; ++c) {
            const WorldCell& cell = cells[src + c * step];
            plant_id[dst + c] = cell.plant_id;
            cell_type[dst + c] = cell.is_occupied() ? static_cast<uint8_t>(cell.cell_type) : 0;
            fire_ticks[dst + c] = cell.fire_ticks;
        }
        if (water) {
            for (size_t c = 0; c < cols; ++c) water[dst + c] = wl[src + c * step];
        }
        if (nutrients) {
            for (size_t c = 0; c < cols; ++c) nutrients[dst + c] = nl[src + c * step];
        }
    });
}

void Simulation::copy_shade_view(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int32_t stride,
                                 uint16_t* shade, float* light) const {
    world_.copy_shade_view(x0, y0, x1, y1, stride, shade, light, pool_.get());
}

// ─── Tick phases ─────────────────────────────────────────────────────────────

void Simulation::process_fire_damage() {
    // Only destroy cells where fire just burned out this tick (fire_ticks hit 0)
    std::vector<Plant*> damaged;
    for (const GridCoord& pos : world_.burned_out_positions()) {
        const WorldCell& wc = world_.cell_at(pos);
        if (!wc.is_occupied() || wc.is_fireproof()) continue;
        Plant* plant = find_plant(wc.plant_id);
        if (!plant || !plant->is_alive()) continue;

        if (pos == plant->primary_position()) {
            plant->kill();
        } else {
            plant->remove_cell(pos, world_);
            damaged.push_back(plant);
        }
    }
    // Cells the fire cut off from their primary die with it.
    std::sort(damaged.begin(), damaged.end());
    damaged.erase(std::unique(damaged.begin(), damaged.end()), damaged.end());
    for (Plant* plant : damaged) {
        if (plant->is_alive()) plant->prune_detached_cells(world_);
    }
}

void Simulation::process_upkeep() {
    // Each plant touches only its own state and the soil of its own tiles (a
    // tile holds at most one plant cell, so plants write disjoint tiles). The
    // exposure refresh reads other plants' tiles' plant_id, and leaf income
    // reads the shade map; nothing writes either during upkeep.
    // Periodic exposure refresh: every plant in the same tick, when the
    // world tick (already advanced this tick, as the soil step sees it) is a
    // multiple of env_refresh_interval; a plant whose cell list changed is
    // refreshed regardless.
    const uint64_t interval = std::max<uint32_t>(1, get_config().env_refresh_interval);
    const bool refresh_due = world_.tick() % interval == 0;
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        Plant& plant = plants_[i];
        if (!plant.is_alive()) return;

        // Primary cell must still exist
        if (!plant.find_cell(plant.primary_position())) {
            plant.kill();
            return;
        }

        ResourceSystem::process_tick(plant, world_, refresh_due);

        // Kill plants that have exhausted any resource
        const Resources& r = plant.resources();
        if (r.energy < 0.0f || r.water < 0.0f || r.nutrients < 0.0f) {
            plant.kill();
        }
    });
}

void Simulation::run_brains() {
    const size_t n = plants_.size();
    plant_actions_.resize(n);
    const uint64_t seed = world_.seed();
    pool_->for_each_index(n, 16, [&](size_t i) {
        auto& plant = plants_[i];
        plant_actions_[i].clear();
        if (!plant.is_alive()) return;
        Rng rng(rng_key(seed, tick_, RngPurpose::Brain, plant.id()));
        plant_actions_[i] = plant.brain().execute_tick(plant, world_, rng);
    });
}

void Simulation::select_mates() {
    // Only plants that queued a LAUNCH_SEED need a mate. Anther state cannot
    // change during this phase, so one index serves every search.
    // Skip plants none of whose launches can make a viable seed: a launch's
    // seed energy is at most what it would get from the mother's current
    // energy (earlier launches only lower it), so the mate would go unused.
    const float min_energy = ReproductionSystem::min_viable_seed_energy();
    std::vector<uint32_t> launchers;
    for (size_t i = 0; i < plants_.size(); ++i) {
        if (!plants_[i].is_alive()) continue;
        const float energy = plants_[i].resources().energy;
        for (const auto& a : plant_actions_[i]) {
            if (a.type == ActionType::LaunchSeed && a.seed_params &&
                ReproductionSystem::seed_energy_for(*a.seed_params, energy) >= min_energy) {
                launchers.push_back(static_cast<uint32_t>(i));
                break;
            }
        }
    }
    if (launchers.empty()) return;

    mate_index_.build(plants_, world_.width(), world_.height());
    const uint64_t seed = world_.seed();
    pool_->for_each_index(launchers.size(), 16, [&](size_t k) {
        Plant& plant = plants_[launchers[k]];
        auto& search = plant.brain().mate_search();
        search.selected_mate_id = ReproductionSystem::select_mate_indexed(
            plant, plants_, mate_index_, search,
            rng_key(seed, tick_, RngPurpose::MateNoise, plant.id()));
    });
}

size_t Simulation::create_seeds(size_t& discarded) {
    const size_t n = plants_.size();
    plant_seeds_.resize(n);
    plant_discarded_.assign(n, 0);

    // Each plant applies its own toggles and creates its own seeds; fathers'
    // genomes are only read.
    const uint64_t seed = world_.seed();
    const bool log_toggles = cell_action_log_enabled_;
    if (log_toggles) plant_toggle_log_.resize(n);
    pool_->for_each_index(n, 8, [&](size_t i) {
        Plant& plant = plants_[i];
        plant_seeds_[i].clear();
        if (!plant.is_alive()) return;

        uint64_t launch_index = 0;

        for (auto& action : plant_actions_[i]) {
            if (action.type == ActionType::ToggleCell) {
                if (log_toggles) {
                    const PlantCell* c = plant.find_cell(action.position);
                    const GridCoord rel = action.position - plant.primary_position();
                    plant_toggle_log_[i].push_back(
                        {tick_, plant.id(), CellActionRecord::Toggle, static_cast<int8_t>(rel.x),
                         static_cast<int8_t>(rel.y), c ? c->type : CellType::Empty,
                         !c ? CellActionRecord::NoCell
                            : c->enabled == action.toggle_state ? CellActionRecord::AlreadySet
                                                                : CellActionRecord::Switched,
                         false, action.toggle_state});
                }
                plant.toggle_cell(action.position, action.toggle_state);
            } else if (action.type == ActionType::LaunchSeed && action.seed_params) {
                Rng rng(rng_key(seed, tick_, RngPurpose::Seed, plant.id(), launch_index++));
                const uint64_t mate_id = plant.brain().mate_search().selected_mate_id;
                const Plant* father = mate_id != 0 ? find_plant(mate_id) : nullptr;
                // Sexual with the selected mate; asexual when no anther-bearing
                // plant is within mate range
                auto s = ReproductionSystem::create_seed(plant, father ? *father : plant,
                                                         *action.seed_params, rng);
                if (s) {
                    plant_seeds_[i].push_back(std::move(*s));
                } else {
                    ++plant_discarded_[i];
                }
            }
        }

        plant.advance_age();
        plant.advance_cell_ages();
    });

    if (log_toggles) {
        for (auto& list : plant_toggle_log_) {
            cell_action_log_.insert(cell_action_log_.end(), list.begin(), list.end());
            list.clear();
        }
    }

    discarded = 0;
    for (uint32_t d : plant_discarded_) discarded += d;
    size_t launched = 0;
    for (auto& list : plant_seeds_) {
        for (auto& s : list) {
            add_seed(std::move(s));
            ++launched;
        }
        list.clear();
    }
    return launched;
}

void Simulation::check_old_age() {
    const auto& cfg = get_config();
    // A plant only removes its own cells, and no two living plants share a
    // tile, so plants can be processed in parallel.
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        Plant& plant = plants_[i];
        if (!plant.is_alive()) return;

        // Plant-level age limit
        if (cfg.max_plant_age > 0 && plant.age() >= cfg.max_plant_age) {
            plant.kill();
            return;
        }

        // Cell-level age limit (primary cell is exempt)
        if (cfg.max_cell_age > 0) {
            if (plant.cull_old_cells(cfg.max_cell_age, world_) > 0) {
                plant.prune_detached_cells(world_);
            }
        }
    });
}

namespace {

// One queued place/remove action, located by its target tile.
struct ActionRef {
    uint64_t key;      // pos_key of the target
    uint32_t plant;    // index into plants_
    uint32_t ordinal;  // index into that plant's action list
    bool operator<(const ActionRef& o) const {
        if (key != o.key) return key < o.key;
        if (plant != o.plant) return plant < o.plant;
        return ordinal < o.ordinal;
    }
};

// A write to one grid tile. At most one per tile per tick.
struct GridWrite {
    GridCoord pos;
    uint64_t owner;      // 0 clears the tile
    CellType type;
    bool clear_fire;
};

// A change to one plant's own state.
struct PlantEffect {
    // Charge: full build cost. Penalty: own_cell_replace_cost of it and the
    // plant's cell there is renewed. Rejected: own_cell_replace_cost of it.
    enum Kind : uint8_t { Charge, Penalty, AddCell, RemoveCell, Kill, Rejected };
    uint32_t plant;
    uint64_t key;        // pos_key of the tile it came from
    Kind kind;
    CellType type;
    GridCoord pos;
    bool operator<(const PlantEffect& o) const {
        if (plant != o.plant) return plant < o.plant;
        if (key != o.key) return key < o.key;
        return kind < o.kind;
    }
};

struct ActionOutput {
    std::vector<GridWrite> grid;
    std::vector<PlantEffect> effects;
    std::vector<GridCoord> ignitions;
    std::vector<CellActionRecord> records;  // only with the cell action log on
    size_t placed = 0;
    size_t removed = 0;
    size_t cancelled = 0;
};

}  // namespace

TickStats Simulation::apply_actions() {
    // Placements and removals are judged against the state at the start of
    // this phase, so the outcome does not depend on the order tiles are
    // visited in. In particular a plant cannot build onto a cell it placed in
    // the same tick.
    //
    // 1. Gather place/remove actions and sort them by target tile.
    // 2. Decide each tile independently (parallel, read-only), emitting at
    //    most one grid write per tile plus effects on plants.
    // 3. Commit grid writes (parallel; tiles are distinct), then plant effects
    //    grouped by plant in a fixed order (parallel over plants).
    TickStats stats;
    stats.tick = tick_;

    // Gather in (plant, ordinal) order, bucket by row (stable), then sort
    // each row; the result is fully sorted by (tile, plant, ordinal).
    std::vector<ActionRef> refs = concat(parallel_chunks<std::vector<ActionRef>>(
        *pool_, plants_.size(), 1024, [&](size_t b, size_t e, std::vector<ActionRef>& out) {
        for (size_t i = b; i < e; ++i) {
            const auto& actions = plant_actions_[i];
            for (size_t k = 0; k < actions.size(); ++k) {
                if (actions[k].type == ActionType::PlaceCell ||
                    actions[k].type == ActionType::RemoveCell) {
                    out.push_back({pos_key(actions[k].position), static_cast<uint32_t>(i),
                                   static_cast<uint32_t>(k)});
                }
            }
        }
    }));
    if (refs.empty()) return stats;
    {
        // Buckets: rows above the world, each row, rows below it. pos_key
        // orders y first, so bucket order matches key order.
        const int32_t height = static_cast<int32_t>(world_.height());
        auto row_bucket = [&](const ActionRef& r) -> size_t {
            const int32_t y = static_cast<int32_t>(static_cast<uint32_t>(r.key >> 32) ^ 0x80000000u);
            if (y < 0) return 0;
            if (y >= height) return static_cast<size_t>(height) + 1;
            return static_cast<size_t>(y) + 1;
        };
        const size_t rows = static_cast<size_t>(height) + 2;
        auto row_start = bucket_sort(*pool_, refs, rows, row_bucket);
        pool_->for_each_index(rows, 16, [&](size_t r) {
            std::sort(refs.begin() + static_cast<std::ptrdiff_t>(row_start[r]),
                      refs.begin() + static_cast<std::ptrdiff_t>(row_start[r + 1]));
        });
    }

    std::vector<size_t> group_start;
    for (size_t r = 0; r < refs.size(); ++r) {
        if (r == 0 || refs[r].key != refs[r - 1].key) group_start.push_back(r);
    }
    group_start.push_back(refs.size());
    const size_t groups = group_start.size() - 1;

    const bool log_actions = cell_action_log_enabled_;
    auto log_action = [&](ActionOutput& out, const Plant& plant, const QueuedAction& a,
                          CellActionRecord::Outcome outcome) {
        if (!log_actions) return;
        const GridCoord rel = a.position - plant.primary_position();
        const bool place = a.type == ActionType::PlaceCell;
        CellType type = a.cell_type;
        if (!place) {
            const PlantCell* c = plant.find_cell(a.position);
            type = c ? c->type : CellType::Empty;
        }
        const bool adjacent = place && world_.in_bounds(a.position) &&
                              plant.is_adjacent_to_plant(a.position, world_);
        out.records.push_back({tick_, plant.id(),
                               place ? CellActionRecord::Place : CellActionRecord::Remove,
                               static_cast<int8_t>(rel.x), static_cast<int8_t>(rel.y), type,
                               outcome, adjacent, false});
    };

    auto outputs = parallel_chunks<ActionOutput>(*pool_, groups, kGroupGrain,
        [&](size_t gb, size_t ge, ActionOutput& out) {
        for (size_t g = gb; g < ge; ++g) {
            const size_t b = group_start[g], e = group_start[g + 1];
            const uint64_t key = refs[b].key;

            bool multi_plant = false;
            for (size_t r = b + 1; r < e; ++r) {
                if (refs[r].plant != refs[b].plant) { multi_plant = true; break; }
            }

            if (multi_plant) {
                // Conflicting actions from different plants cancel. Each plant
                // that tried to place here pays for its first placement.
                out.cancelled += e - b;
                for (size_t r = b; r < e; ++r) {
                    if (r > b && refs[r].plant == refs[r - 1].plant) continue;
                    const Plant& p = plants_[refs[r].plant];
                    if (!p.is_alive()) continue;
                    log_action(out, p, plant_actions_[refs[r].plant][refs[r].ordinal],
                               CellActionRecord::Conflict);
                    for (size_t q = r; q < e && refs[q].plant == refs[r].plant; ++q) {
                        const QueuedAction& a = plant_actions_[refs[q].plant][refs[q].ordinal];
                        if (a.type == ActionType::PlaceCell) {
                            out.effects.push_back({refs[r].plant, key, PlantEffect::Charge,
                                                   a.cell_type, a.position});
                            break;
                        }
                    }
                }
                continue;
            }

            // One plant acted here; if it queued several actions for this
            // tile, only the first counts.
            const uint32_t pi = refs[b].plant;
            const Plant& plant = plants_[pi];
            if (!plant.is_alive()) continue;
            const QueuedAction& action = plant_actions_[pi][refs[b].ordinal];
            const GridCoord pos = action.position;

            if (action.type == ActionType::RemoveCell) {
                if (pos != plant.primary_position() && plant.find_cell(pos)) {
                    log_action(out, plant, action, CellActionRecord::Removed);
                    if (world_.in_bounds(pos)) out.grid.push_back({pos, 0, CellType::Empty, true});
                    out.effects.push_back({pi, key, PlantEffect::RemoveCell, CellType::Empty, pos});
                    ++out.removed;
                } else {
                    log_action(out, plant, action, CellActionRecord::NoCell);
                }
                continue;
            }

            // PlaceCell
            if (!world_.in_bounds(pos)) {
                // Off the map: rejected, charged like a placement on an own cell
                out.effects.push_back({pi, key, PlantEffect::Rejected, action.cell_type, pos});
                log_action(out, plant, action, CellActionRecord::OutOfBounds);
                continue;
            }
            const WorldCell& wc = world_.cell_at(pos);
            if (wc.is_occupied() && wc.plant_id == plant.id()) {
                // Placing on own existing cell renews it (age back to 0) for
                // a fraction of the build cost
                out.effects.push_back({pi, key, PlantEffect::Penalty, action.cell_type, pos});
                log_action(out, plant, action, CellActionRecord::OwnCell);
                continue;
            }

            // A valid placement (adjacent to the placer's body, not blocked by
            // a thorn) pays the full cost and displaces another plant's cell
            // on the tile. A rejected one leaves it alone and pays
            // own_cell_replace_cost of the build cost, like a placement on
            // an own cell.
            const bool occupied = wc.is_occupied();
            if (!plant.placement_shape_ok(action.cell_type, pos, world_, occupied)) {
                out.effects.push_back({pi, key, PlantEffect::Rejected, action.cell_type, pos});
                log_action(out, plant, action, CellActionRecord::Rejected);
                continue;
            }
            out.effects.push_back({pi, key, PlantEffect::Charge, action.cell_type, pos});
            if (occupied) {
                size_t oi = index_of(wc.plant_id);
                if (oi < plants_.size() && plants_[oi].is_alive()) {
                    const Plant& other = plants_[oi];
                    if (pos == other.primary_position()) {
                        out.effects.push_back({static_cast<uint32_t>(oi), key, PlantEffect::Kill,
                                               CellType::Empty, pos});
                    } else if (other.find_cell(pos)) {
                        out.effects.push_back({static_cast<uint32_t>(oi), key,
                                               PlantEffect::RemoveCell, CellType::Empty, pos});
                    }
                }
            }
            out.grid.push_back({pos, plant.id(), action.cell_type, occupied});
            out.effects.push_back({pi, key, PlantEffect::AddCell, action.cell_type, pos});
            if (action.cell_type == CellType::FireStarter) out.ignitions.push_back(pos);
            ++out.placed;
            log_action(out, plant, action, CellActionRecord::Placed);
        }
    });

    std::vector<GridWrite> grid;
    std::vector<PlantEffect> effects;
    std::vector<GridCoord> ignitions;
    {
        std::vector<std::vector<GridWrite>> g;
        std::vector<std::vector<PlantEffect>> e;
        std::vector<std::vector<GridCoord>> f;
        for (auto& o : outputs) {
            cell_action_log_.insert(cell_action_log_.end(), o.records.begin(), o.records.end());
            stats.cells_placed += o.placed;
            stats.cells_removed += o.removed;
            stats.placements_cancelled += o.cancelled;
            g.push_back(std::move(o.grid));
            e.push_back(std::move(o.effects));
            f.push_back(std::move(o.ignitions));
        }
        grid = concat(std::move(g));
        effects = concat(std::move(e));
        ignitions = concat(std::move(f));
    }

    // Commit grid writes; every write targets a different tile (the shade
    // map takes atomic adds).
    pool_->for_each_index(grid.size(), 1024, [&](size_t i) {
        const GridWrite& w = grid[i];
        if (w.clear_fire) world_.cell_at(w.pos).fire_ticks = 0;
        world_.set_occupant(w.pos, w.owner, w.type);
    });

    // Commit plant effects, grouped by plant, in (tile, kind) order. Effects
    // were emitted in tile order, and within a tile a plant's effects in kind
    // order, so a stable bucket sort by plant gives exactly that order.
    auto plant_start = bucket_sort(*pool_, effects, plants_.size(),
                                   [](const PlantEffect& e) { return e.plant; });
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t pi) {
        if (plant_start[pi] == plant_start[pi + 1]) return;
        Plant& plant = plants_[pi];
        bool lost_cell = false;
        for (size_t i = plant_start[pi]; i < plant_start[pi + 1]; ++i) {
            const PlantEffect& ef = effects[i];
            switch (ef.kind) {
                case PlantEffect::Charge:
                    plant.force_deduct_placement_cost(ef.type);
                    break;
                case PlantEffect::Penalty:
                case PlantEffect::Rejected: {
                    const CellCosts& cost = get_cell_costs(ef.type);
                    const float f = get_config().own_cell_replace_cost;
                    plant.resources().energy    -= cost.build_energy    * f;
                    plant.resources().water     -= cost.build_water     * f;
                    plant.resources().nutrients -= cost.build_nutrients * f;
                    if (ef.kind == PlantEffect::Penalty) {
                        if (PlantCell* c = plant.find_cell(ef.pos)) c->age_ticks = 0;
                    }
                    break;
                }
                case PlantEffect::AddCell:
                    plant.add_cell_entry(ef.type, ef.pos);
                    break;
                case PlantEffect::RemoveCell:
                    lost_cell |= plant.remove_cell_entry(ef.pos);
                    break;
                case PlantEffect::Kill:
                    plant.kill();
                    break;
            }
        }
        // Removals and displacements can cut cells off from the primary,
        // including cells placed this tick next to a cell removed this tick.
        // The plant only clears its own tiles, so this is safe in parallel.
        if (lost_cell && plant.is_alive()) plant.prune_detached_cells(world_);
    });

    // Fire starters ignite their neighbours once all placements are in.
    for (const GridCoord& pos : ignitions) {
        for (const auto& off : kNeighbours) world_.ignite(pos + off);
    }

    return stats;
}

void Simulation::check_starvation() {
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        Plant& plant = plants_[i];
        if (!plant.is_alive()) return;
        const Resources& r = plant.resources();
        if (r.energy < 0.0f || r.water < 0.0f || r.nutrients < 0.0f) {
            plant.kill();
        }
    });
}

void Simulation::process_thorn_damage() {
    // Find every thorn hit from the current state (parallel over attackers),
    // then apply them grouped by victim. A victim only loses its own cells.
    struct Hit {
        uint32_t victim;
        GridCoord pos;
        bool is_primary;
    };
    const size_t n = plants_.size();
    auto parts = parallel_chunks<std::vector<Hit>>(*pool_, n, kPlantGrain,
        [&](size_t b, size_t e, std::vector<Hit>& out) {
        for (size_t i = b; i < e; ++i) {
            const Plant& attacker = plants_[i];
            if (!attacker.is_alive()) continue;
            for (const auto& cell : attacker.cells()) {
                if (cell.type != CellType::Thorn) continue;
                for (const auto& off : kNeighbours) {
                    GridCoord nb = cell.position + off;
                    if (!world_.in_bounds(nb)) continue;
                    const WorldCell& wc = world_.cell_at(nb);
                    if (!wc.is_occupied() || wc.plant_id == attacker.id()) continue;
                    size_t vi = index_of(wc.plant_id);
                    if (vi >= n || !plants_[vi].is_alive()) continue;
                    out.push_back({static_cast<uint32_t>(vi), nb,
                                   nb == plants_[vi].primary_position()});
                }
            }
        }
    });
    std::vector<Hit> hits = concat(std::move(parts));
    if (hits.empty()) return;
    std::stable_sort(hits.begin(), hits.end(),
        [](const Hit& a, const Hit& b) { return a.victim < b.victim; });

    std::vector<size_t> run_start;
    for (size_t i = 0; i < hits.size(); ++i) {
        if (i == 0 || hits[i].victim != hits[i - 1].victim) run_start.push_back(i);
    }
    run_start.push_back(hits.size());
    pool_->for_each_index(run_start.size() - 1, kPlantGrain, [&](size_t r) {
        Plant& victim = plants_[hits[run_start[r]].victim];
        for (size_t i = run_start[r]; i < run_start[r + 1]; ++i) {
            if (!victim.is_alive()) break;
            if (hits[i].is_primary) {
                victim.kill();
            } else {
                victim.remove_cell(hits[i].pos, world_);
            }
        }
        if (victim.is_alive()) victim.prune_detached_cells(world_);
    });
}

void Simulation::process_haustorium() {
    // Each haustorium takes up to steal_rate of each resource from every
    // adjacent enemy cell's plant. A victim pays its thieves in thief-id
    // order from what it had at the start of the phase; thieves then receive
    // their takings. Both passes are grouped by plant and run in parallel.
    const auto& cfg = get_config();
    struct Steal {
        uint32_t thief;
        uint32_t victim;
        Resources amount;
    };
    const size_t n = plants_.size();
    auto parts = parallel_chunks<std::vector<Steal>>(*pool_, n, kPlantGrain,
        [&](size_t b, size_t e, std::vector<Steal>& out) {
        for (size_t i = b; i < e; ++i) {
            const Plant& thief = plants_[i];
            if (!thief.is_alive()) continue;
            for (const auto& cell : thief.cells()) {
                if (cell.type != CellType::Haustorium) continue;
                for (const auto& off : kNeighbours) {
                    GridCoord nb = cell.position + off;
                    if (!world_.in_bounds(nb)) continue;
                    const WorldCell& wc = world_.cell_at(nb);
                    if (!wc.is_occupied() || wc.plant_id == thief.id()) continue;
                    size_t vi = index_of(wc.plant_id);
                    if (vi >= n || !plants_[vi].is_alive()) continue;
                    out.push_back({static_cast<uint32_t>(i), static_cast<uint32_t>(vi), {}});
                }
            }
        }
    });
    std::vector<Steal> steals = concat(std::move(parts));
    if (steals.empty()) return;

    auto runs = [](const std::vector<Steal>& v, auto key) {
        std::vector<size_t> start;
        for (size_t i = 0; i < v.size(); ++i) {
            if (i == 0 || key(v[i]) != key(v[i - 1])) start.push_back(i);
        }
        start.push_back(v.size());
        return start;
    };

    // Victims pay, in thief order (stable: a thief's events keep their order)
    std::stable_sort(steals.begin(), steals.end(), [](const Steal& a, const Steal& b) {
        return a.victim != b.victim ? a.victim < b.victim : a.thief < b.thief;
    });
    auto by_victim = runs(steals, [](const Steal& s) { return s.victim; });
    pool_->for_each_index(by_victim.size() - 1, kPlantGrain, [&](size_t r) {
        Plant& victim = plants_[steals[by_victim[r]].victim];
        for (size_t i = by_victim[r]; i < by_victim[r + 1]; ++i) {
            Resources& v = victim.resources();
            Resources take{std::min(cfg.haustorium_steal_rate, v.energy),
                           std::min(cfg.haustorium_steal_rate, v.water),
                           std::min(cfg.haustorium_steal_rate, v.nutrients)};
            v -= take;
            steals[i].amount = take;
        }
    });

    // Thieves receive, in victim order
    std::stable_sort(steals.begin(), steals.end(), [](const Steal& a, const Steal& b) {
        return a.thief != b.thief ? a.thief < b.thief : a.victim < b.victim;
    });
    auto by_thief = runs(steals, [](const Steal& s) { return s.thief; });
    pool_->for_each_index(by_thief.size() - 1, kPlantGrain, [&](size_t r) {
        Plant& thief = plants_[steals[by_thief[r]].thief];
        for (size_t i = by_thief[r]; i < by_thief[r + 1]; ++i) {
            thief.resources() += steals[i].amount;
        }
    });
}

TickStats Simulation::advance_tick() {
    TickStats stats;
    stats.tick = tick_;

    // 1. Update world (seasons, fire spread)
    {
        ScopedPhaseTimer t(timings_, TickPhase::WorldUpdate);
        // The shade map follows the shade settings (plants recompute their
        // own share when they see the new kernel)
        if (world_.shade_kernel() != shade_kernel()) world_.rebuild_shade(pool_.get());
        world_.advance_tick();
    }

    // 1.5 Soil inflow and diffusion, every soil_update_interval ticks
    {
        ScopedPhaseTimer t(timings_, TickPhase::Soil);
        if (world_.soil_step_due()) world_.step_soil(pool_.get());
    }

    // 2. Process fire damage to plants
    {
        ScopedPhaseTimer t(timings_, TickPhase::FireDamage);
        process_fire_damage();
    }

    // 3-5. Primary check, resources, starvation
    {
        ScopedPhaseTimer t(timings_, TickPhase::Upkeep);
        process_upkeep();
    }

    // 6. Execute all brains (parallel); actions are queued, not applied
    {
        ScopedPhaseTimer t(timings_, TickPhase::Brains);
        run_brains();
    }

    // 6.1 Mate selection for plants launching a seed
    {
        ScopedPhaseTimer t(timings_, TickPhase::MateSelection);
        select_mates();
    }

    // 6.2 Seeds, toggles, ageing
    {
        ScopedPhaseTimer t(timings_, TickPhase::SeedCreation);
        stats.seeds_launched = create_seeds(stats.seeds_discarded);
    }

    // 6.5 Kill plants/cells that have reached their maximum age
    {
        ScopedPhaseTimer t(timings_, TickPhase::OldAge);
        check_old_age();
    }

    // 7. Apply placements and removals
    {
        ScopedPhaseTimer t(timings_, TickPhase::ApplyActions);
        TickStats action_stats = apply_actions();
        stats.cells_placed = action_stats.cells_placed;
        stats.cells_removed = action_stats.cells_removed;
        stats.placements_cancelled = action_stats.placements_cancelled;

        // 7.5 Kill plants that went negative from placement costs or penalties
        check_starvation();
    }

    // 8. Thorns damage adjacent enemy cells
    {
        ScopedPhaseTimer t(timings_, TickPhase::Thorns);
        process_thorn_damage();
    }

    // 8.5 Haustoria steal resources from adjacent enemies
    {
        ScopedPhaseTimer t(timings_, TickPhase::Haustoria);
        process_haustorium();
    }

    {
        ScopedPhaseTimer t(timings_, TickPhase::Seeds);
        // 9. Update seeds in flight
        update_seeds();

        // 9.5 Clear ghost cells from plants that died this tick so seeds can
        // germinate on tiles that were freed (e.g. primary displaced, starvation).
        remove_dead_plants();

        // 10. Germinate landed seeds
        size_t seeds_before = seeds_.size();
        germinate_seeds();
        stats.seeds_germinated = seeds_before - seeds_.size();
    }

    {
        ScopedPhaseTimer t(timings_, TickPhase::Bookkeeping);
        // 11. Remove dead plants (catches any killed by thorn damage in step 8)
        size_t plants_before = plants_.size();
        remove_dead_plants();
        stats.plants_died = plants_before - plants_.size();

        // 12. Auto-spawn if enabled and population is low
        check_auto_spawn();
    }
    ++timings_.ticks;

    // Update stats
    stats.plant_count = plants_.size();
    stats.seed_count = seeds_.size();

    ++tick_;

    return stats;
}

void Simulation::run(uint64_t num_ticks) {
    for (uint64_t i = 0; i < num_ticks; ++i) {
        advance_tick();
    }
}

void Simulation::enable_auto_spawn(bool enable, size_t min_population,
                                    float energy, float water, float nutrients)
{
    auto_spawn_enabled_ = enable;
    auto_spawn_min_population_ = min_population;
    auto_spawn_energy_ = energy;
    auto_spawn_water_ = water;
    auto_spawn_nutrients_ = nutrients;
}

Plant* Simulation::spawn_random_plant(uint64_t attempt_key) {
    const auto& cfg = get_config();
    Rng rng(attempt_key);

    for (int attempt = 0; attempt < 100; ++attempt) {
        GridCoord pos{static_cast<int32_t>(rng.below(world_.width())),
                      static_cast<int32_t>(rng.below(world_.height()))};

        if (!world_.in_bounds(pos)) continue;
        if (world_.cell_at(pos).is_occupied()) continue;
        if (world_.cell_at(pos).is_on_fire()) continue;

        std::vector<uint8_t> genome(cfg.brain_size);
        uint64_t bits = 0;
        for (size_t i = 0; i < genome.size(); ++i) {
            if (i % 8 == 0) bits = rng();
            genome[i] = static_cast<uint8_t>(bits >> (8 * (i % 8)));
        }

        Plant* plant = add_plant(pos, genome, genome);
        if (plant) {
            plant->resources().energy = auto_spawn_energy_;
            plant->resources().water = auto_spawn_water_;
            plant->resources().nutrients = auto_spawn_nutrients_;
            return plant;
        }
    }
    return nullptr;
}

void Simulation::check_auto_spawn() {
    if (!auto_spawn_enabled_) return;

    size_t living = 0;
    for (const auto& plant : plants_) {
        if (plant.is_alive()) ++living;
    }

    uint64_t spawn_index = 0;
    while (living < auto_spawn_min_population_) {
        uint64_t key = rng_key(world_.seed(), tick_, RngPurpose::Spawn, spawn_index++);
        if (!spawn_random_plant(key)) break;
        ++living;
    }
}

namespace {

// FNV-1a over bytes; slow but simple, and only used for verification.
class StateHasher {
public:
    void bytes(const void* data, size_t len) {
        const auto* p = static_cast<const uint8_t*>(data);
        for (size_t i = 0; i < len; ++i) {
            h_ ^= p[i];
            h_ *= 1099511628211ull;
        }
    }
    template <typename T>
    void value(const T& v) { bytes(&v, sizeof(v)); }
    void vec(const std::vector<uint8_t>& v) {
        value(static_cast<uint64_t>(v.size()));
        bytes(v.data(), v.size());
    }
    // Faster mixing for bulk data (the soil maps): one multiply per 32-bit
    // word instead of per byte
    void words(const float* v, size_t n) {
        uint64_t h = h_;
        for (size_t i = 0; i < n; ++i) {
            uint32_t bits;
            std::memcpy(&bits, &v[i], sizeof(bits));
            h ^= bits;
            h *= 1099511628211ull;
        }
        h_ = h;
    }
    uint64_t result() const { return h_; }

private:
    uint64_t h_ = 1469598103934665603ull;
};

}  // namespace

namespace {

// Fixed chunk sizes of the parallel state hash. They are constants (not a
// function of the thread count), and chunk hashes are combined in chunk
// order, so the hash is the same for any thread count.
constexpr size_t kHashPlantChunk = 1024;
constexpr size_t kHashSeedChunk = 4096;
constexpr size_t kHashRows = 16;

}  // namespace

uint64_t Simulation::state_hash() const {
    ThreadPool& pool = *pool_;
    StateHasher h;
    h.value(tick_);
    h.value(next_plant_id_);

    // Hashes fn(begin, end, hasher) over fixed chunks of [0, n) in parallel
    // and mixes the chunk hashes into h in order
    auto chunked = [&](size_t n, size_t grain, auto&& fn) {
        const size_t chunks = (n + grain - 1) / grain;
        std::vector<uint64_t> parts(chunks);
        pool.parallel_for(n, grain, [&](size_t b, size_t e) {
            StateHasher part;
            fn(b, e, part);
            parts[b / grain] = part.result();
        });
        for (uint64_t p : parts) h.value(p);
    };

    h.value(static_cast<uint64_t>(plants_.size()));
    chunked(plants_.size(), kHashPlantChunk, [&](size_t b, size_t e, StateHasher& ph) {
        for (size_t i = b; i < e; ++i) {
            const Plant& plant = plants_[i];
            ph.value(plant.id());
            ph.value(plant.primary_position().x);
            ph.value(plant.primary_position().y);
            ph.value(plant.is_alive());
            ph.value(plant.age());
            ph.value(plant.resources().energy);
            ph.value(plant.resources().water);
            ph.value(plant.resources().nutrients);
            ph.value(static_cast<uint64_t>(plant.cells().size()));
            for (const auto& cell : plant.cells()) {
                ph.value(cell.type);
                ph.value(cell.position.x);
                ph.value(cell.position.y);
                ph.value(cell.enabled);
                ph.value(cell.age_ticks);
                ph.value(cell.shade);
                ph.value(cell.exposed_sides);
            }
            ph.value(plant.env_dirty());
            ph.vec(plant.brain().memory());
            ph.vec(plant.brain().inactive_memory());
        }
    });

    h.value(static_cast<uint64_t>(seeds_.size()));
    chunked(seeds_.size(), kHashSeedChunk, [&](size_t b, size_t e, StateHasher& sh) {
        for (size_t i = b; i < e; ++i) {
            const Seed& seed = seeds_[i];
            sh.vec(seed.genome);
            sh.vec(seed.inactive_genome);
            sh.value(seed.energy);
            sh.value(seed.water);
            sh.value(seed.nutrients);
            sh.value(seed.position.x);
            sh.value(seed.position.y);
            sh.value(seed.velocity.x);
            sh.value(seed.velocity.y);
            sh.value(seed.mother_id);
            sh.value(seed.father_id);
            sh.value(seed.in_flight);
            sh.value(seed.flight_ticks_remaining);
        }
    });

    // Grid, in fixed chunks of kHashRows rows: the parts that change during a
    // run (terrain is a function of the seed), i.e. every non-empty tile with
    // its position, then the soil stock of every tile.
    const size_t w = world_.width();
    const size_t hgt = world_.height();
    const WorldCell* cells = world_.cells_data();
    const float* water = world_.water_levels();
    const float* nutrients = world_.nutrient_levels();
    chunked(hgt, kHashRows, [&](size_t b, size_t e, StateHasher& gh) {
        for (size_t y = b; y < e; ++y) {
            for (size_t x = 0; x < w; ++x) {
                const WorldCell& wc = cells[y * w + x];
                if (wc.plant_id == 0 && wc.fire_ticks == 0) continue;
                gh.value(static_cast<int32_t>(x));
                gh.value(static_cast<int32_t>(y));
                gh.value(wc.plant_id);
                gh.value(wc.cell_type);
                gh.value(wc.fire_ticks);
            }
        }
        gh.words(water + b * w, (e - b) * w);
        gh.words(nutrients + b * w, (e - b) * w);
    });
    return h.result();
}

// ─── Save / load ─────────────────────────────────────────────────────────────
//
// Format version 4 holds the complete state, so a loaded simulation continues
// exactly as the original would have (all randomness is keyed by seed and
// tick). Little-endian, no padding:
//
//   u32 magic "PBGS" (0x50424753), u32 version = 4
//   u64 tick, u64 next_plant_id, u32 width, u32 height, u64 seed
//     (same header layout as version 1, which tools read directly)
//   u64 world tick
//   u64 burning tile count, then per tile: i32 x, i32 y, u16 fire_ticks, u8 cell_type
//   u64 plant count, then per plant:
//     u64 id, i32 x, i32 y, u8 alive, u64 age, f32 energy, f32 water, f32 nutrients
//     u32 cell count, then per cell: u8 type, i32 x, i32 y, u8 enabled, u64 age_ticks,
//       u16 shade, u8 exposed_sides (version 4; version 3: u8 shade_distance,
//       u8 exposed_sides)
//     u64 size + active genome, u64 size + inactive genome, u16 ip, u8 last_register,
//     u8 env_dirty (versions 3, 4)
//   u64 seed count, then per seed:
//     u64 size + genome, u64 size + inactive genome, f32 energy, f32 water,
//     f32 nutrients, i32 x, i32 y, f32 vx, f32 vy, u64 mother_id, u64 father_id,
//     u8 in_flight, u16 flight_ticks_remaining
//   soil (versions 3, 4): u64 tile count (= width * height), then the water
//     stock of every tile in row-major order (f32 each), then the nutrient
//     stock of every tile in the same order
//
// Version 3 (nearest-leaf shading) has a u8 shade_distance per cell instead
// of the u16 shade: it is ignored, exposed_sides kept, and every plant is
// loaded dirty so its caches are recomputed before first use. Version 2 is
// version 3 without the soil section and the environment cache (per-cell
// shade / exposed_sides, per-plant env_dirty); version 1 files (primary
// cells, resources and genomes only) still load. Both start with the
// soil at a new world's starting stock and every plant dirty. The shade map
// and each plant's own-shade cache are derived state: rebuilt on load (the
// map from the grid, in parallel), never saved.

namespace {

constexpr uint32_t kSaveMagic = 0x50424753;  // "PBGS"
constexpr uint32_t kSaveVersion = 4;

class Writer {
public:
    explicit Writer(std::ofstream& f) : f_(f) {}
    template <typename T>
    void put(const T& v) { f_.write(reinterpret_cast<const char*>(&v), sizeof(T)); }
    template <typename T>
    void array(const T* v, size_t n) {
        f_.write(reinterpret_cast<const char*>(v), static_cast<std::streamsize>(n * sizeof(T)));
    }
    void bytes(const std::vector<uint8_t>& v) {
        put(static_cast<uint64_t>(v.size()));
        f_.write(reinterpret_cast<const char*>(v.data()), static_cast<std::streamsize>(v.size()));
    }
private:
    std::ofstream& f_;
};

// Same interface as Writer, appending to a memory buffer (to serialise
// chunks of plants in parallel)
class BufferWriter {
public:
    explicit BufferWriter(std::string& out) : out_(out) {}
    template <typename T>
    void put(const T& v) { out_.append(reinterpret_cast<const char*>(&v), sizeof(T)); }
    void bytes(const std::vector<uint8_t>& v) {
        put(static_cast<uint64_t>(v.size()));
        out_.append(reinterpret_cast<const char*>(v.data()), v.size());
    }
private:
    std::string& out_;
};

// Plants and seeds per chunk when serialising, and chunks per batch (one
// batch is held in memory at a time)
constexpr size_t kSavePlantChunk = 256;
constexpr size_t kSaveSeedChunk = 1024;
constexpr size_t kSaveBatchChunks = 64;

template <typename W>
void write_plant(W& w, const Plant& plant) {
    w.put(plant.id());
    w.put(plant.primary_position().x);
    w.put(plant.primary_position().y);
    w.put(static_cast<uint8_t>(plant.is_alive()));
    w.put(plant.age());
    w.put(plant.resources().energy);
    w.put(plant.resources().water);
    w.put(plant.resources().nutrients);
    w.put(static_cast<uint32_t>(plant.cells().size()));
    for (const auto& cell : plant.cells()) {
        w.put(static_cast<uint8_t>(cell.type));
        w.put(cell.position.x);
        w.put(cell.position.y);
        w.put(static_cast<uint8_t>(cell.enabled));
        w.put(cell.age_ticks);
        w.put(cell.shade);
        w.put(cell.exposed_sides);
    }
    w.bytes(plant.brain().memory());
    w.bytes(plant.brain().inactive_memory());
    w.put(plant.brain().ip());
    w.put(plant.brain().last_register());
    w.put(static_cast<uint8_t>(plant.env_dirty()));
}

template <typename W>
void write_seed(W& w, const Seed& seed) {
    w.bytes(seed.genome);
    w.bytes(seed.inactive_genome);
    w.put(seed.energy);
    w.put(seed.water);
    w.put(seed.nutrients);
    w.put(seed.position.x);
    w.put(seed.position.y);
    w.put(seed.velocity.x);
    w.put(seed.velocity.y);
    w.put(seed.mother_id);
    w.put(seed.father_id);
    w.put(static_cast<uint8_t>(seed.in_flight));
    w.put(seed.flight_ticks_remaining);
}

// Serialises items [0, n) with write(writer, i), kSaveBatchChunks chunks
// of `grain` at a time in parallel, and writes the buffers to f in order
template <typename WriteFn>
void write_chunked(ThreadPool& pool, std::ofstream& f, size_t n, size_t grain, WriteFn&& write) {
    std::vector<std::string> bufs(kSaveBatchChunks);
    const size_t batch = grain * kSaveBatchChunks;
    for (size_t start = 0; start < n; start += batch) {
        const size_t count = std::min(batch, n - start);
        pool.parallel_for(count, grain, [&](size_t b, size_t e) {
            std::string& buf = bufs[b / grain];
            buf.clear();
            BufferWriter w(buf);
            for (size_t i = start + b; i < start + e; ++i) write(w, i);
        });
        for (size_t c = 0; c * grain < count; ++c) {
            f.write(bufs[c].data(), static_cast<std::streamsize>(bufs[c].size()));
        }
    }
}

class Reader {
public:
    explicit Reader(std::ifstream& f) : f_(f) {}
    template <typename T>
    T get() {
        T v{};
        f_.read(reinterpret_cast<char*>(&v), sizeof(T));
        return v;
    }
    std::vector<uint8_t> bytes() {
        const uint64_t n = get<uint64_t>();
        if (!f_ || n > (uint64_t{1} << 32)) { f_.setstate(std::ios::failbit); return {}; }
        std::vector<uint8_t> v(n);
        f_.read(reinterpret_cast<char*>(v.data()), static_cast<std::streamsize>(n));
        return v;
    }
    template <typename T>
    void array(T* v, size_t n) {
        f_.read(reinterpret_cast<char*>(v), static_cast<std::streamsize>(n * sizeof(T)));
    }
    bool ok() const { return static_cast<bool>(f_); }
private:
    std::ifstream& f_;
};

}  // namespace

bool Simulation::save_state(const std::string& filename) const {
    // Write to a hidden temp file and rename it into place, so a full disk or
    // a crash never leaves a truncated save where the newest checkpoint goes.
    const std::filesystem::path target(filename);
    const std::filesystem::path tmp =
        target.parent_path() / ("." + target.filename().string() + ".tmp");
    std::ofstream file(tmp, std::ios::binary);
    if (!file) return false;
    Writer w(file);

    w.put(kSaveMagic);
    w.put(kSaveVersion);
    w.put(tick_);
    w.put(next_plant_id_);
    w.put(world_.width());
    w.put(world_.height());
    w.put(world_.seed());
    w.put(world_.tick());

    // Burning tiles (occupancy comes from the plants' cells), from the
    // world's burning list rather than a scan of the grid
    const std::vector<size_t> burning = world_.burning_tiles();
    const size_t width = world_.width();
    w.put(static_cast<uint64_t>(burning.size()));
    for (size_t idx : burning) {
        const WorldCell& wc = world_.cells_data()[idx];
        w.put(static_cast<int32_t>(idx % width));
        w.put(static_cast<int32_t>(idx / width));
        w.put(wc.fire_ticks);
        w.put(static_cast<uint8_t>(wc.cell_type));
    }

    w.put(static_cast<uint64_t>(plants_.size()));
    write_chunked(*pool_, file, plants_.size(), kSavePlantChunk,
                  [&](BufferWriter& bw, size_t i) { write_plant(bw, plants_[i]); });

    w.put(static_cast<uint64_t>(seeds_.size()));
    write_chunked(*pool_, file, seeds_.size(), kSaveSeedChunk,
                  [&](BufferWriter& bw, size_t i) { write_seed(bw, seeds_[i]); });

    // Soil: the two stock arrays as they are in memory
    w.put(static_cast<uint64_t>(world_.tile_count()));
    w.array(world_.water_levels(), world_.tile_count());
    w.array(world_.nutrient_levels(), world_.tile_count());

    file.close();
    std::error_code ec;
    if (!file) {
        std::filesystem::remove(tmp, ec);
        return false;
    }
    std::filesystem::rename(tmp, target, ec);
    if (ec) std::filesystem::remove(tmp, ec);
    return !ec;
}

void Simulation::load_state(const std::string& filename) {
    std::ifstream file(filename, std::ios::binary);
    if (!file) return;
    Reader r(file);

    const uint32_t magic = r.get<uint32_t>();
    const uint32_t version = r.get<uint32_t>();
    if (!r.ok() || magic != kSaveMagic || version < 1 || version > kSaveVersion) {
        return;  // Invalid file
    }

    const uint64_t tick = r.get<uint64_t>();
    const uint64_t next_id = r.get<uint64_t>();
    const uint32_t w = r.get<uint32_t>();
    const uint32_t h = r.get<uint32_t>();
    const uint64_t seed = r.get<uint64_t>();
    if (!r.ok()) return;

    // Start from a fresh world with the saved dimensions and seed (terrain is
    // a function of the seed)
    world_ = World(w, h, seed, pool_.get());
    world_.set_tick(tick);
    plants_.clear();
    seeds_.clear();
    tick_ = tick;
    next_plant_id_ = next_id;

    if (version == 1) {
        // Primary cell, resources and genomes only
        const uint64_t plant_count = r.get<uint64_t>();
        for (uint64_t i = 0; r.ok() && i < plant_count; ++i) {
            const uint64_t id = r.get<uint64_t>();
            const int32_t px = r.get<int32_t>();
            const int32_t py = r.get<int32_t>();
            const bool alive = r.get<bool>();
            r.get<uint64_t>();  // age (not restored by version 1)
            const float energy = r.get<float>();
            const float water = r.get<float>();
            const float nutrients = r.get<float>();
            std::vector<uint8_t> genome = r.bytes();
            std::vector<uint8_t> inactive = r.bytes();
            if (!r.ok()) break;
            plants_.emplace_back(id, GridCoord{px, py}, genome, inactive);
            Plant& plant = plants_.back();
            plant.resources() = Resources{energy, water, nutrients};
            if (!alive) plant.kill();
        }
    } else {
        world_.set_tick(r.get<uint64_t>());

        struct Fire { GridCoord pos; uint16_t ticks; CellType type; };
        std::vector<Fire> fires(r.get<uint64_t>());
        for (auto& f : fires) {
            f.pos.x = r.get<int32_t>();
            f.pos.y = r.get<int32_t>();
            f.ticks = r.get<uint16_t>();
            f.type = static_cast<CellType>(r.get<uint8_t>());
        }

        const uint64_t plant_count = r.get<uint64_t>();
        for (uint64_t i = 0; r.ok() && i < plant_count; ++i) {
            const uint64_t id = r.get<uint64_t>();
            const int32_t px = r.get<int32_t>();
            const int32_t py = r.get<int32_t>();
            const bool alive = r.get<uint8_t>() != 0;
            const uint64_t age = r.get<uint64_t>();
            const Resources res{r.get<float>(), r.get<float>(), r.get<float>()};
            std::vector<PlantCell> cells(r.get<uint32_t>());
            for (auto& c : cells) {
                c.type = static_cast<CellType>(r.get<uint8_t>());
                c.position.x = r.get<int32_t>();
                c.position.y = r.get<int32_t>();
                c.enabled = r.get<uint8_t>() != 0;
                c.age_ticks = r.get<uint64_t>();
                if (version >= 4) {
                    c.shade = r.get<uint16_t>();
                    c.exposed_sides = r.get<uint8_t>();
                } else if (version == 3) {
                    r.get<uint8_t>();  // shade_distance of the old rule
                    c.exposed_sides = r.get<uint8_t>();
                }
            }
            std::vector<uint8_t> genome = r.bytes();
            std::vector<uint8_t> inactive = r.bytes();
            const uint16_t ip = r.get<uint16_t>();
            const uint8_t last_register = r.get<uint8_t>();
            // Older saves have no (version 3: an outdated) environment
            // cache: refresh before first use
            const bool saved_dirty = version >= 3 ? r.get<uint8_t>() != 0 : true;
            const bool env_dirty = version >= 4 ? saved_dirty : true;
            if (!r.ok()) break;

            plants_.emplace_back(id, GridCoord{px, py}, genome, inactive);
            Plant& plant = plants_.back();
            plant.resources() = res;
            plant.set_age(age);
            plant.restore_cells(std::move(cells));
            plant.set_env_dirty(env_dirty);
            plant.brain().set_ip(ip);
            plant.brain().set_last_register(last_register);
            if (!alive) plant.kill();
        }

        const uint64_t seed_count = r.get<uint64_t>();
        for (uint64_t i = 0; r.ok() && i < seed_count; ++i) {
            Seed s;
            s.genome = r.bytes();
            s.inactive_genome = r.bytes();
            s.energy = r.get<float>();
            s.water = r.get<float>();
            s.nutrients = r.get<float>();
            s.position.x = r.get<int32_t>();
            s.position.y = r.get<int32_t>();
            s.velocity.x = r.get<float>();
            s.velocity.y = r.get<float>();
            s.mother_id = r.get<uint64_t>();
            s.father_id = r.get<uint64_t>();
            s.in_flight = r.get<uint8_t>() != 0;
            s.flight_ticks_remaining = r.get<uint16_t>();
            if (!r.ok()) break;
            seeds_.push_back(std::move(s));
        }

        if (version >= 3) {
            const uint64_t tiles = r.get<uint64_t>();
            if (r.ok() && tiles == world_.tile_count()) {
                r.array(world_.water_levels(), world_.tile_count());
                r.array(world_.nutrient_levels(), world_.tile_count());
                if (!r.ok()) {
                    // Truncated: back to the starting stock rather than half a map
                    world_.reset_soil(&*pool_);
                }
            }
        }

        // Burning tiles; cell_type matters for tiles no plant occupies
        for (const auto& f : fires) {
            if (!world_.in_bounds(f.pos)) continue;
            world_.cell_at(f.pos).cell_type = f.type;
            world_.set_fire_ticks(f.pos, f.ticks);
        }
    }

    // Plants are kept in id order; files written by save_state already are.
    auto by_id = [](const Plant& a, const Plant& b) { return a.id() < b.id(); };
    if (!std::is_sorted(plants_.begin(), plants_.end(), by_id)) {
        std::stable_sort(plants_.begin(), plants_.end(), by_id);
    }

    // Rebuild grid occupancy from the plants' cells, in parallel over plants
    // (no two plants' cells share a tile in a valid state), then the shade
    // map from the grid (parallel over row chunks)
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        const Plant& plant = plants_[i];
        for (const auto& cell : plant.cells()) {
            if (!world_.in_bounds(cell.position)) continue;
            WorldCell& wc = world_.cells_data()[world_.index(cell.position.x, cell.position.y)];
            wc.plant_id = plant.id();
            wc.cell_type = cell.type;
        }
    });
    world_.rebuild_shade(pool_.get());

    // Saves from before detached cells were pruned can hold cells cut off
    // from their primary; drop them so the loaded state is valid. A plant
    // only clears its own tiles.
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        if (plants_[i].is_alive()) plants_[i].prune_detached_cells(world_);
    });
}

}  // namespace pbg
