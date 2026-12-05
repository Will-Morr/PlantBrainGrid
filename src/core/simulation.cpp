#include "core/simulation.hpp"
#include "core/resources.hpp"
#include "core/config.hpp"
#include "core/rng.hpp"
#include <algorithm>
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
    : world_(width, height, seed)
    , thread_count_(std::max(1u, std::thread::hardware_concurrency()))
    , pool_(std::make_unique<ThreadPool>(thread_count_))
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
    world_.cell_at(pos).plant_id = plant.id();
    world_.cell_at(pos).cell_type = CellType::Primary;

    if (on_plant_birth_) {
        on_plant_birth_(plant);
    }

    return &plant;
}

void Simulation::remove_dead_plants() {
    // Clear dead plants' tiles and report them while plants_ is intact (a
    // death callback may look at the simulation)...
    bool any_dead = false;
    for (auto& plant : plants_) {
        if (plant.is_alive()) continue;
        any_dead = true;
        for (const auto& cell : plant.cells()) {
            if (world_.in_bounds(cell.position)) {
                WorldCell& wc = world_.cell_at(cell.position);
                if (wc.plant_id == plant.id()) {
                    wc.plant_id = 0;
                    wc.fire_ticks = 0;
                }
            }
        }
        if (on_plant_death_) {
            on_plant_death_(plant);
        }
    }
    if (!any_dead) return;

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
        wc.plant_id = id;
        wc.cell_type = CellType::Primary;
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

// ─── Tick phases ─────────────────────────────────────────────────────────────

void Simulation::process_fire_damage() {
    // Only destroy cells where fire just burned out this tick (fire_ticks hit 0)
    for (const GridCoord& pos : world_.burned_out_positions()) {
        const WorldCell& wc = world_.cell_at(pos);
        if (!wc.is_occupied() || wc.is_fireproof()) continue;
        Plant* plant = find_plant(wc.plant_id);
        if (!plant || !plant->is_alive()) continue;

        if (pos == plant->primary_position()) {
            plant->kill();
        } else {
            plant->remove_cell(pos, world_);
        }
    }
}

void Simulation::process_upkeep() {
    // Each plant touches only its own state and reads the static terrain.
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t i) {
        Plant& plant = plants_[i];
        if (!plant.is_alive()) return;

        // Primary cell must still exist
        if (!plant.find_cell(plant.primary_position())) {
            plant.kill();
            return;
        }

        ResourceSystem::process_tick(plant, world_);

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
    std::vector<uint32_t> launchers;
    for (size_t i = 0; i < plants_.size(); ++i) {
        if (!plants_[i].is_alive()) continue;
        for (const auto& a : plant_actions_[i]) {
            if (a.type == ActionType::LaunchSeed) {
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

size_t Simulation::create_seeds() {
    const size_t n = plants_.size();
    plant_seeds_.resize(n);

    // Asexual fallback applies when no other plant anywhere has an enabled
    // Anther, judged on the state before this tick's toggles.
    size_t anther_plants = 0;
    for (const auto& p : plants_) {
        if (p.is_alive() && p.has_enabled_anther()) ++anther_plants;
    }

    // Each plant applies its own toggles and creates its own seeds; fathers'
    // genomes are only read.
    const uint64_t seed = world_.seed();
    pool_->for_each_index(n, 8, [&](size_t i) {
        Plant& plant = plants_[i];
        plant_seeds_[i].clear();
        if (!plant.is_alive()) return;

        const bool self_anther = plant.has_enabled_anther();
        const bool others_have_anther = anther_plants > (self_anther ? 1u : 0u);
        uint64_t launch_index = 0;

        for (auto& action : plant_actions_[i]) {
            if (action.type == ActionType::ToggleCell) {
                plant.toggle_cell(action.position, action.toggle_state);
            } else if (action.type == ActionType::LaunchSeed && action.seed_params) {
                Rng rng(rng_key(seed, tick_, RngPurpose::Seed, plant.id(), launch_index++));
                const uint64_t mate_id = plant.brain().mate_search().selected_mate_id;
                const Plant* father = mate_id != 0 ? find_plant(mate_id) : nullptr;
                if (father) {
                    // Sexual reproduction with selected mate
                    auto s = ReproductionSystem::create_seed(plant, *father, *action.seed_params, rng);
                    if (s) plant_seeds_[i].push_back(std::move(*s));
                } else if (!others_have_anther) {
                    // Asexual fallback: no other anther-bearing plants exist
                    auto s = ReproductionSystem::create_seed(plant, plant, *action.seed_params, rng);
                    if (s) plant_seeds_[i].push_back(std::move(*s));
                }
                // else: anther plants exist but none in range: no seed
            }
        }

        plant.advance_age();
        plant.advance_cell_ages();
    });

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
            plant.cull_old_cells(cfg.max_cell_age, world_);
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
    enum Kind : uint8_t { Charge, Penalty, AddCell, RemoveCell, Kill };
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
                    if (world_.in_bounds(pos)) out.grid.push_back({pos, 0, CellType::Empty, true});
                    out.effects.push_back({pi, key, PlantEffect::RemoveCell, CellType::Empty, pos});
                    ++out.removed;
                }
                continue;
            }

            // PlaceCell
            if (!world_.in_bounds(pos)) {
                // Out-of-bounds placement: charge full cost but don't place
                out.effects.push_back({pi, key, PlantEffect::Charge, action.cell_type, pos});
                continue;
            }
            const WorldCell& wc = world_.cell_at(pos);
            if (wc.is_occupied() && wc.plant_id == plant.id()) {
                // Placing on own existing cell: charge 10% of build cost
                out.effects.push_back({pi, key, PlantEffect::Penalty, action.cell_type, pos});
                continue;
            }

            // Displace any other plant's cell on this tile
            const bool displaced = wc.is_occupied();
            if (displaced) {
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

            // Charge full cost and attempt placement
            out.effects.push_back({pi, key, PlantEffect::Charge, action.cell_type, pos});
            if (plant.placement_shape_ok(action.cell_type, pos, world_, displaced)) {
                out.grid.push_back({pos, plant.id(), action.cell_type, displaced});
                out.effects.push_back({pi, key, PlantEffect::AddCell, action.cell_type, pos});
                if (action.cell_type == CellType::FireStarter) out.ignitions.push_back(pos);
                ++out.placed;
            } else if (displaced) {
                out.grid.push_back({pos, 0, CellType::Empty, true});
            }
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

    // Commit grid writes; every write targets a different tile.
    pool_->for_each_index(grid.size(), 1024, [&](size_t i) {
        const GridWrite& w = grid[i];
        WorldCell& wc = world_.cell_at(w.pos);
        if (w.clear_fire) wc.fire_ticks = 0;
        wc.plant_id = w.owner;
        if (w.owner != 0) wc.cell_type = w.type;
    });

    // Commit plant effects, grouped by plant, in (tile, kind) order. Effects
    // were emitted in tile order, and within a tile a plant's effects in kind
    // order, so a stable bucket sort by plant gives exactly that order.
    auto plant_start = bucket_sort(*pool_, effects, plants_.size(),
                                   [](const PlantEffect& e) { return e.plant; });
    pool_->for_each_index(plants_.size(), kPlantGrain, [&](size_t pi) {
        if (plant_start[pi] == plant_start[pi + 1]) return;
        Plant& plant = plants_[pi];
        for (size_t i = plant_start[pi]; i < plant_start[pi + 1]; ++i) {
            const PlantEffect& ef = effects[i];
            switch (ef.kind) {
                case PlantEffect::Charge:
                    plant.force_deduct_placement_cost(ef.type);
                    break;
                case PlantEffect::Penalty: {
                    const CellCosts& cost = get_cell_costs(ef.type);
                    plant.resources().energy    -= cost.build_energy    * 0.1f;
                    plant.resources().water     -= cost.build_water     * 0.1f;
                    plant.resources().nutrients -= cost.build_nutrients * 0.1f;
                    break;
                }
                case PlantEffect::AddCell:
                    plant.add_cell_entry(ef.type, ef.pos);
                    break;
                case PlantEffect::RemoveCell:
                    plant.remove_cell_entry(ef.pos);
                    break;
                case PlantEffect::Kill:
                    plant.kill();
                    break;
            }
        }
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
        world_.advance_tick();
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
        stats.seeds_launched = create_seeds();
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
    uint64_t result() const { return h_; }

private:
    uint64_t h_ = 1469598103934665603ull;
};

}  // namespace

uint64_t Simulation::state_hash() const {
    StateHasher h;
    h.value(tick_);
    h.value(next_plant_id_);

    h.value(static_cast<uint64_t>(plants_.size()));
    for (const auto& plant : plants_) {
        h.value(plant.id());
        h.value(plant.primary_position().x);
        h.value(plant.primary_position().y);
        h.value(plant.is_alive());
        h.value(plant.age());
        h.value(plant.resources().energy);
        h.value(plant.resources().water);
        h.value(plant.resources().nutrients);
        h.value(static_cast<uint64_t>(plant.cells().size()));
        for (const auto& cell : plant.cells()) {
            h.value(cell.type);
            h.value(cell.position.x);
            h.value(cell.position.y);
            h.value(cell.enabled);
            h.value(cell.age_ticks);
        }
        h.vec(plant.brain().memory());
        h.vec(plant.brain().inactive_memory());
    }

    h.value(static_cast<uint64_t>(seeds_.size()));
    for (const auto& seed : seeds_) {
        h.vec(seed.genome);
        h.vec(seed.inactive_genome);
        h.value(seed.energy);
        h.value(seed.water);
        h.value(seed.nutrients);
        h.value(seed.position.x);
        h.value(seed.position.y);
        h.value(seed.velocity.x);
        h.value(seed.velocity.y);
        h.value(seed.mother_id);
        h.value(seed.father_id);
        h.value(seed.in_flight);
        h.value(seed.flight_ticks_remaining);
    }

    // Grid: only the parts that change during a run (terrain is a function of
    // the seed). Hash every non-empty cell with its index.
    const int32_t w = static_cast<int32_t>(world_.width());
    const int32_t hgt = static_cast<int32_t>(world_.height());
    for (int32_t y = 0; y < hgt; ++y) {
        for (int32_t x = 0; x < w; ++x) {
            const WorldCell& wc = world_.cell_at(x, y);
            if (wc.plant_id == 0 && wc.fire_ticks == 0) continue;
            h.value(x);
            h.value(y);
            h.value(wc.plant_id);
            h.value(wc.cell_type);
            h.value(wc.fire_ticks);
        }
    }
    return h.result();
}

void Simulation::save_state(const std::string& filename) const {
    // Basic binary serialization
    std::ofstream file(filename, std::ios::binary);
    if (!file) return;

    // Write header
    uint32_t magic = 0x50424753;  // "PBGS"
    uint32_t version = 1;
    file.write(reinterpret_cast<const char*>(&magic), sizeof(magic));
    file.write(reinterpret_cast<const char*>(&version), sizeof(version));

    // Write tick
    file.write(reinterpret_cast<const char*>(&tick_), sizeof(tick_));
    file.write(reinterpret_cast<const char*>(&next_plant_id_), sizeof(next_plant_id_));

    // Write world dimensions and seed
    uint32_t w = world_.width();
    uint32_t h = world_.height();
    uint64_t seed = world_.seed();
    file.write(reinterpret_cast<const char*>(&w), sizeof(w));
    file.write(reinterpret_cast<const char*>(&h), sizeof(h));
    file.write(reinterpret_cast<const char*>(&seed), sizeof(seed));

    // Write plant count
    uint64_t plant_count = plants_.size();
    file.write(reinterpret_cast<const char*>(&plant_count), sizeof(plant_count));

    // Write each plant (simplified - would need full serialization for production)
    for (const auto& plant : plants_) {
        uint64_t id = plant.id();
        int32_t px = plant.primary_position().x;
        int32_t py = plant.primary_position().y;
        bool alive = plant.is_alive();
        uint64_t age = plant.age();
        float energy = plant.resources().energy;
        float water = plant.resources().water;
        float nutrients = plant.resources().nutrients;

        file.write(reinterpret_cast<const char*>(&id), sizeof(id));
        file.write(reinterpret_cast<const char*>(&px), sizeof(px));
        file.write(reinterpret_cast<const char*>(&py), sizeof(py));
        file.write(reinterpret_cast<const char*>(&alive), sizeof(alive));
        file.write(reinterpret_cast<const char*>(&age), sizeof(age));
        file.write(reinterpret_cast<const char*>(&energy), sizeof(energy));
        file.write(reinterpret_cast<const char*>(&water), sizeof(water));
        file.write(reinterpret_cast<const char*>(&nutrients), sizeof(nutrients));

        // Write active genome
        const auto& genome = plant.brain().memory();
        uint64_t genome_size = genome.size();
        file.write(reinterpret_cast<const char*>(&genome_size), sizeof(genome_size));
        file.write(reinterpret_cast<const char*>(genome.data()), genome_size);

        // Write inactive genome
        const auto& inactive = plant.brain().inactive_memory();
        uint64_t inactive_size = inactive.size();
        file.write(reinterpret_cast<const char*>(&inactive_size), sizeof(inactive_size));
        file.write(reinterpret_cast<const char*>(inactive.data()), inactive_size);
    }
}

void Simulation::load_state(const std::string& filename) {
    std::ifstream file(filename, std::ios::binary);
    if (!file) return;

    // Read and verify header
    uint32_t magic, version;
    file.read(reinterpret_cast<char*>(&magic), sizeof(magic));
    file.read(reinterpret_cast<char*>(&version), sizeof(version));

    if (magic != 0x50424753 || version != 1) {
        return;  // Invalid file
    }

    // Read tick
    file.read(reinterpret_cast<char*>(&tick_), sizeof(tick_));
    file.read(reinterpret_cast<char*>(&next_plant_id_), sizeof(next_plant_id_));

    // Read world info (we assume dimensions match)
    uint32_t w, h;
    uint64_t seed;
    file.read(reinterpret_cast<char*>(&w), sizeof(w));
    file.read(reinterpret_cast<char*>(&h), sizeof(h));
    file.read(reinterpret_cast<char*>(&seed), sizeof(seed));

    // Clear existing state
    plants_.clear();
    seeds_.clear();

    // Read plants
    uint64_t plant_count;
    file.read(reinterpret_cast<char*>(&plant_count), sizeof(plant_count));

    for (uint64_t i = 0; i < plant_count; ++i) {
        uint64_t id;
        int32_t px, py;
        bool alive;
        uint64_t age;
        float energy, water, nutrients;

        file.read(reinterpret_cast<char*>(&id), sizeof(id));
        file.read(reinterpret_cast<char*>(&px), sizeof(px));
        file.read(reinterpret_cast<char*>(&py), sizeof(py));
        file.read(reinterpret_cast<char*>(&alive), sizeof(alive));
        file.read(reinterpret_cast<char*>(&age), sizeof(age));
        file.read(reinterpret_cast<char*>(&energy), sizeof(energy));
        file.read(reinterpret_cast<char*>(&water), sizeof(water));
        file.read(reinterpret_cast<char*>(&nutrients), sizeof(nutrients));

        uint64_t genome_size;
        file.read(reinterpret_cast<char*>(&genome_size), sizeof(genome_size));

        std::vector<uint8_t> genome(genome_size);
        file.read(reinterpret_cast<char*>(genome.data()), genome_size);

        // Read inactive genome
        uint64_t inactive_size;
        file.read(reinterpret_cast<char*>(&inactive_size), sizeof(inactive_size));

        std::vector<uint8_t> inactive_genome(inactive_size);
        file.read(reinterpret_cast<char*>(inactive_genome.data()), inactive_size);

        // Recreate plant (simplified - doesn't restore cells)
        plants_.emplace_back(id, GridCoord{px, py}, genome, inactive_genome);
        Plant& plant = plants_.back();
        plant.resources() = Resources{energy, water, nutrients};
        if (!alive) plant.kill();

        // Register with world
        if (world_.in_bounds(plant.primary_position())) {
            world_.cell_at(plant.primary_position()).plant_id = plant.id();
            world_.cell_at(plant.primary_position()).cell_type = CellType::Primary;
        }
    }

    // Plants are kept in id order; files written by save_state already are.
    std::stable_sort(plants_.begin(), plants_.end(),
        [](const Plant& a, const Plant& b) { return a.id() < b.id(); });
}

}  // namespace pbg
