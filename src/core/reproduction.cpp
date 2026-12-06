#include "core/reproduction.hpp"
#include "core/world.hpp"
#include "core/config.hpp"
#include "core/brain_ops.hpp"
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <limits>

namespace pbg {

namespace {

// Search radius for a mother: the brain's radius, at least the configured
// floor and at most the configured cap.
float effective_mate_distance(const MateSearchState& search_state) {
    const auto& cfg = get_config();
    return std::min(cfg.max_mate_search_radius,
                    std::max(search_state.max_distance, cfg.max_mate_distance));
}

bool can_father(const Plant& p) {
    return p.is_alive() && p.has_enabled_anther();
}

}  // namespace

MateCandidate MateCandidate::of(const Plant& plant, uint32_t index) {
    MateCandidate c;
    c.id = plant.id();
    c.pos = plant.primary_position();
    c.index = index;
    c.cell_count = static_cast<uint32_t>(std::min<size_t>(plant.cell_count(), UINT32_MAX));
    c.age = plant.age();
    c.resources = plant.resources();
    return c;
}

void MateIndex::build(const std::vector<Plant>& plants, uint32_t world_width, uint32_t world_height) {
    buckets_x_ = std::max<int32_t>(1, (static_cast<int32_t>(world_width) + kBucketSize - 1) / kBucketSize);
    buckets_y_ = std::max<int32_t>(1, (static_cast<int32_t>(world_height) + kBucketSize - 1) / kBucketSize);
    const size_t nb = static_cast<size_t>(buckets_x_) * buckets_y_;

    auto bucket_of = [&](const GridCoord& p) -> size_t {
        int32_t bx = std::clamp(p.x / kBucketSize, 0, buckets_x_ - 1);
        int32_t by = std::clamp(p.y / kBucketSize, 0, buckets_y_ - 1);
        return static_cast<size_t>(by) * buckets_x_ + bx;
    };

    // Counting sort into CSR buckets
    bucket_start_.assign(nb + 1, 0);
    for (const auto& p : plants) {
        if (can_father(p)) ++bucket_start_[bucket_of(p.primary_position()) + 1];
    }
    for (size_t b = 0; b < nb; ++b) bucket_start_[b + 1] += bucket_start_[b];
    entries_.resize(bucket_start_[nb]);
    std::vector<uint32_t> fill(bucket_start_.begin(), bucket_start_.end() - 1);
    for (size_t i = 0; i < plants.size(); ++i) {
        if (can_father(plants[i])) {
            entries_[fill[bucket_of(plants[i].primary_position())]++] =
                MateCandidate::of(plants[i], static_cast<uint32_t>(i));
        }
    }
}

void MateIndex::bucket_range(const GridCoord& center, float radius,
                             int32_t& bx0, int32_t& bx1, int32_t& by0, int32_t& by1) const {
    const int32_t r = static_cast<int32_t>(std::ceil(radius));
    auto bucket = [](int32_t v) {  // floor division
        return v >= 0 ? v / kBucketSize : -((-v + kBucketSize - 1) / kBucketSize);
    };
    bx0 = std::clamp(bucket(center.x - r), 0, buckets_x_ - 1);
    bx1 = std::clamp(bucket(center.x + r), 0, buckets_x_ - 1);
    by0 = std::clamp(bucket(center.y - r), 0, buckets_y_ - 1);
    by1 = std::clamp(bucket(center.y + r), 0, buckets_y_ - 1);
}

void MateIndex::candidates_near(const GridCoord& center, float radius, std::vector<uint32_t>& out) const {
    out.clear();
    for_each_near(center, radius, [&](const MateCandidate& c) { out.push_back(c.index); });
    std::sort(out.begin(), out.end());
}

uint64_t ReproductionSystem::select_mate(
    const Plant& mother,
    const std::vector<Plant>& all_plants,
    const MateSearchState& search_state,
    uint64_t noise_key)
{
    // The configured floor lets the distance-bias criterion find nearby mates
    // even when no MATE_BY_* opcodes were executed.
    float effective_max_dist = effective_mate_distance(search_state);


    float best_score = -std::numeric_limits<float>::infinity();
    uint64_t best_mate_id = 0;

    for (size_t i = 0; i < all_plants.size(); ++i) {
        const Plant& candidate = all_plants[i];
        // Skip self, dead plants, and plants without an enabled Anther cell
        if (candidate.id() == mother.id() || !can_father(candidate)) {
            continue;
        }

        // Check distance
        float dx = static_cast<float>(candidate.primary_position().x - mother.primary_position().x);
        float dy = static_cast<float>(candidate.primary_position().y - mother.primary_position().y);
        float distance = std::sqrt(dx * dx + dy * dy);

        if (distance > effective_max_dist) {
            continue;
        }

        float score = calculate_mate_score(
            mother, MateCandidate::of(candidate, static_cast<uint32_t>(i)), candidate,
            search_state, noise_key);

        if (score > best_score || (score == best_score && candidate.id() < best_mate_id)) {
            best_score = score;
            best_mate_id = candidate.id();
        }
    }

    return best_mate_id;
}

uint64_t ReproductionSystem::select_mate_indexed(
    const Plant& mother,
    const std::vector<Plant>& all_plants,
    const MateIndex& index,
    const MateSearchState& search_state,
    uint64_t noise_key)
{
    float effective_max_dist = effective_mate_distance(search_state);


    float best_score = -std::numeric_limits<float>::infinity();
    uint64_t best_mate_id = 0;
    const GridCoord mpos = mother.primary_position();
    const uint64_t mother_id = mother.id();

    index.for_each_near(mpos, effective_max_dist, [&](const MateCandidate& c) {
        if (c.id == mother_id) return;

        float dx = static_cast<float>(c.pos.x - mpos.x);
        float dy = static_cast<float>(c.pos.y - mpos.y);
        float distance = std::sqrt(dx * dx + dy * dy);
        if (distance > effective_max_dist) return;

        float score = calculate_mate_score(mother, c, all_plants[c.index], search_state, noise_key);

        if (score > best_score || (score == best_score && c.id < best_mate_id)) {
            best_score = score;
            best_mate_id = c.id;
        }
    });

    return best_mate_id;
}

float ReproductionSystem::calculate_mate_score(
    const Plant& mother,
    const MateCandidate& candidate,
    const Plant& plant,
    const MateSearchState& search_state,
    uint64_t noise_key)
{
    const auto& cfg = get_config();
    float score = 0.0f;

    float dx = static_cast<float>(candidate.pos.x - mother.primary_position().x);
    float dy = static_cast<float>(candidate.pos.y - mother.primary_position().y);
    float distance = std::sqrt(dx * dx + dy * dy);

    for (const auto& criterion : search_state.criteria) {
        float value = 0.0f;

        if (criterion.type == MATE_CRIT_DISTANCE) {
            value = search_state.max_distance - distance;
        } else if (criterion.type == MATE_CRIT_SIMILARITY || criterion.type == MATE_CRIT_DIFFERENCE) {
            const auto& m_genome = mother.brain().memory();
            const auto& c_genome = plant.brain().memory();
            size_t min_size = std::min(m_genome.size(), c_genome.size());

            int matches = 0;
            for (size_t i = 0; i < min_size; ++i) {
                if (m_genome[i] == c_genome[i]) {
                    ++matches;
                }
            }

            float similarity = static_cast<float>(matches) / static_cast<float>(min_size);
            value = (criterion.type == MATE_CRIT_SIMILARITY) ? similarity : (1.0f - similarity);
            value *= 255.0f;  // Scale to match other criteria
        } else {
            value = get_criterion_value(candidate, plant, criterion);
        }

        score += value * static_cast<float>(criterion.magnitude);
    }

    // Always apply distance bias: closer candidates score higher
    score -= distance * cfg.mate_distance_bias;

    // Add small random noise to break ties and introduce selection stochasticity
    // Keyed by candidate, so the draw does not depend on visiting order.
    if (cfg.mate_selection_noise > 0.0f) {
        const uint64_t bits = mix64(noise_key ^ (candidate.id * 0x9E3779B97F4A7C15ull));
        const float u = static_cast<float>(bits >> 40) * (1.0f / 16777216.0f);
        score += cfg.mate_selection_noise * (2.0f * u - 1.0f);
    }

    return score;
}

float ReproductionSystem::get_criterion_value(const MateCandidate& candidate, const Plant& plant,
                                              const MateCriterion& criterion) {
    const auto& cfg = get_config();

    switch (criterion.type) {
        case MATE_CRIT_SIZE:
            return static_cast<float>(std::min(uint32_t{255}, candidate.cell_count));
        case MATE_CRIT_AGE:
            return static_cast<float>(std::min(uint64_t{255}, candidate.age / 100));
        case MATE_CRIT_ENERGY:
            return std::min(255.0f, candidate.resources.energy * cfg.resource_sense_scale);
        case MATE_CRIT_WATER:
            return std::min(255.0f, candidate.resources.water * cfg.resource_sense_scale);
        case MATE_CRIT_NUTRIENTS:
            return std::min(255.0f, candidate.resources.nutrients * cfg.resource_sense_scale);
        case MATE_CRIT_CELL_COUNT: {
            // Count cells of the requested type; score peaks when count == target
            CellType target_type = static_cast<CellType>(criterion.param1 % 10);
            size_t count = 0;
            for (const auto& cell : plant.cells()) {
                if (cell.type == target_type) ++count;
            }
            float deviation = std::abs(static_cast<float>(count)
                                       - static_cast<float>(criterion.param2));
            return std::max(0.0f, 255.0f - deviation);
        }
        default:
            return 0.0f;
    }
}

namespace {

// kByteMask[b] has byte j set to 0xFF where bit j of b is set: turns 8 coin
// flips into a mask that selects 8 genome bytes at once.
const std::array<uint64_t, 256> kByteMask = [] {
    std::array<uint64_t, 256> t{};
    for (unsigned b = 0; b < 256; ++b) {
        for (unsigned j = 0; j < 8; ++j) {
            if (b & (1u << j)) t[b] |= uint64_t{0xFF} << (8 * j);
        }
    }
    return t;
}();

constexpr bool kLittleEndian = __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__;

}  // namespace

RecombinationResult ReproductionSystem::recombine_genomes(
    const std::vector<uint8_t>& mother_active,
    const std::vector<uint8_t>& mother_inactive,
    const std::vector<uint8_t>& father_active,
    const std::vector<uint8_t>& father_inactive,
    RecombinationMethod method,
    Rng& rng)
{
    size_t size = std::max({mother_active.size(), mother_inactive.size(),
                           father_active.size(), father_inactive.size()});
    RecombinationResult result;
    result.active.resize(size, 0);
    result.inactive.resize(size, 0);

    auto safe_get = [](const std::vector<uint8_t>& v, size_t i) -> uint8_t {
        return (i < v.size()) ? v[i] : 0;
    };

    // Coin flips come 64 at a time from one draw each; bit i % 64 decides
    // byte i:
    //   m_src / f_src: which copy (active or inactive) each parent sends
    //   pick:          whether the mother's byte goes to the active genome
    // Mother75 picks the mother with probability 3/4 (a OR b), Father75 with
    // probability 1/4 (a AND b), RandomMix with 1/2.
    const bool two_pick_words = method == RecombinationMethod::Mother75 ||
                                method == RecombinationMethod::Father75;
    uint64_t m_src = 0, f_src = 0, pick_a = 0, pick_b = 0;
    auto draw = [&]() {
        m_src = rng();
        f_src = rng();
        pick_a = rng();
        pick_b = two_pick_words ? rng() : 0;
    };
    auto pick_bits = [&]() -> uint64_t {
        switch (method) {
            case RecombinationMethod::Mother75:    return pick_a | pick_b;
            case RecombinationMethod::Father75:    return pick_a & pick_b;
            case RecombinationMethod::RandomMix:   return pick_a;
            case RecombinationMethod::Alternating: return 0x5555555555555555ull;  // even bytes
        }
        return pick_a;
    };

    size_t i = 0;

    // Fast path: 8 bytes per step, selected with byte masks. Uses the same
    // bits as the byte loop below, so both give identical genomes.
    const bool same_sizes = mother_active.size() == size && mother_inactive.size() == size &&
                            father_active.size() == size && father_inactive.size() == size;
    if (kLittleEndian && same_sizes) {
        auto load = [](const std::vector<uint8_t>& v, size_t at) {
            uint64_t x;
            std::memcpy(&x, v.data() + at, 8);
            return x;
        };
        for (; i + 8 <= size; i += 8) {
            const unsigned bit = i % 64;
            if (bit == 0) draw();
            const uint64_t mm = kByteMask[(m_src >> bit) & 0xFF];
            const uint64_t fm = kByteMask[(f_src >> bit) & 0xFF];
            const uint64_t pm = kByteMask[(pick_bits() >> bit) & 0xFF];
            const uint64_t m = (load(mother_active, i) & mm) | (load(mother_inactive, i) & ~mm);
            const uint64_t f = (load(father_active, i) & fm) | (load(father_inactive, i) & ~fm);
            const uint64_t act = (m & pm) | (f & ~pm);
            const uint64_t inact = (f & pm) | (m & ~pm);
            std::memcpy(result.active.data() + i, &act, 8);
            std::memcpy(result.inactive.data() + i, &inact, 8);
        }
    }

    for (; i < size; ++i) {
        const unsigned bit = i % 64;
        if (bit == 0) draw();

        uint8_t m_byte = ((m_src >> bit) & 1)
            ? safe_get(mother_active, i) : safe_get(mother_inactive, i);
        uint8_t f_byte = ((f_src >> bit) & 1)
            ? safe_get(father_active, i) : safe_get(father_inactive, i);

        if ((pick_bits() >> bit) & 1) {
            result.active[i] = m_byte;
            result.inactive[i] = f_byte;
        } else {
            result.active[i] = f_byte;
            result.inactive[i] = m_byte;
        }
    }

    return result;
}

void ReproductionSystem::apply_mutations(
    std::vector<uint8_t>& genome,
    float mutation_rate,
    Rng& rng)
{
    if (genome.empty()) return;

    const auto& cfg = get_config();
    const size_t genome_size = genome.size();

    // Per-byte point mutations: each byte is replaced by a random byte with
    // probability mutation_rate. Rather than drawing once per byte, jump
    // straight to the next mutated byte; the gap is geometrically distributed.
    if (mutation_rate >= 1.0f) {
        for (auto& byte : genome) byte = static_cast<uint8_t>(rng());
    } else if (mutation_rate > 0.0f) {
        const double log_keep = std::log1p(-static_cast<double>(mutation_rate));
        auto gap = [&]() -> size_t {
            // u in (0, 1]
            const double u = (static_cast<double>(rng() >> 11) + 1.0) * (1.0 / 9007199254740992.0);
            const double g = std::floor(std::log(u) / log_keep);
            return g >= static_cast<double>(genome_size) ? genome_size : static_cast<size_t>(g);
        };
        for (size_t pos = gap(); pos < genome_size; pos += 1 + gap()) {
            genome[pos] = static_cast<uint8_t>(rng());
        }
    }

    // Block mutation: every seed gets one contiguous block either randomized
    // or copied from another location within the genome.
    size_t min_block = static_cast<size_t>(cfg.mutation_block_min_size);
    size_t max_block = std::min(static_cast<size_t>(cfg.mutation_block_max_size), genome_size);
    min_block = std::min(min_block, max_block);

    const size_t block_size = min_block + rng.below(static_cast<uint32_t>(max_block - min_block + 1));
    const uint32_t positions = static_cast<uint32_t>(genome_size - block_size + 1);
    const size_t dest = rng.below(positions);

    if (rng() & 1) {
        // Randomize the block
        for (size_t i = 0; i < block_size; ++i) {
            genome[dest + i] = static_cast<uint8_t>(rng());
        }
    } else {
        // Copy from another location (memmove handles overlap)
        const size_t src = rng.below(positions);
        std::memmove(genome.data() + dest, genome.data() + src, block_size);
    }
}

float ReproductionSystem::min_viable_seed_energy() {
    return get_cell_costs(CellType::Primary).maintain_energy;
}

float ReproductionSystem::seed_energy_for(const QueuedAction::SeedParams& params,
                                          float mother_energy) {
    const auto& cfg = get_config();
    const float requested = static_cast<float>(params.energy) / cfg.resource_sense_scale;
    const float after_launch = mother_energy - std::min(static_cast<float>(params.launch_power),
                                                        mother_energy);
    return std::min(requested, after_launch);
}

std::optional<Seed> ReproductionSystem::create_seed(
    Plant& mother,
    const Plant& father,
    const QueuedAction::SeedParams& params,
    Rng& rng)
{
    const auto& cfg = get_config();

    // Scale byte values to actual resource amounts
    float energy_cost = static_cast<float>(params.energy) / cfg.resource_sense_scale;
    float water_cost = static_cast<float>(params.water) / cfg.resource_sense_scale;
    float nutrient_cost = static_cast<float>(params.nutrients) / cfg.resource_sense_scale;
    float launch_cost = static_cast<float>(params.launch_power);

    // Reduce cost if mother can't afford full launch
    launch_cost = std::min(launch_cost, mother.resources().energy);
    mother.resources().energy -= launch_cost;

    // Reduce cost if mother can't afford full resource allocation
    energy_cost = std::min(energy_cost, mother.resources().energy);
    water_cost = std::min(water_cost, mother.resources().water);
    nutrient_cost = std::min(nutrient_cost, mother.resources().nutrients);

    // Deduct resources from mother
    mother.resources().energy -= energy_cost;
    mother.resources().water -= water_cost;
    mother.resources().nutrients -= nutrient_cost;

    // A seed that cannot pay its primary cell's first maintenance would die
    // on its first tick: skip building it.
    if (energy_cost < min_viable_seed_energy()) {
        return std::nullopt;
    }

    // Create offspring genomes via recombination (both active and inactive)
    RecombinationResult offspring = recombine_genomes(
        mother.brain().memory(),
        mother.brain().inactive_memory(),
        father.brain().memory(),
        father.brain().inactive_memory(),
        params.recomb_method,
        rng);

    // Apply mutations to both active and inactive genomes
    apply_mutations(offspring.active, cfg.mutation_rate, rng);
    apply_mutations(offspring.inactive, cfg.mutation_rate, rng);

    // Create seed
    Seed seed;
    seed.genome = std::move(offspring.active);
    seed.inactive_genome = std::move(offspring.inactive);
    seed.energy = energy_cost;
    seed.water = water_cost;
    seed.nutrients = nutrient_cost;
    seed.mother_id = mother.id();
    seed.father_id = father.id();
    seed.position = mother.primary_position();

    // Calculate landing position
    GridCoord landing = calculate_landing_position(mother.primary_position(), params, rng);

    // Set up flight
    float dx = static_cast<float>(landing.x - seed.position.x);
    float dy = static_cast<float>(landing.y - seed.position.y);
    float distance = std::sqrt(dx * dx + dy * dy);

    if (distance > 0.1f) {
        seed.in_flight = true;
        seed.flight_ticks_remaining = static_cast<uint16_t>(std::max(1.0f, distance / 2.0f));
        seed.velocity = Vec2{dx / seed.flight_ticks_remaining, dy / seed.flight_ticks_remaining};
    } else {
        seed.in_flight = false;
        seed.position = landing;
    }

    return seed;
}

GridCoord ReproductionSystem::calculate_landing_position(
    const GridCoord& launch_pos,
    const QueuedAction::SeedParams& params,
    Rng& rng)
{
    const auto& cfg = get_config();
    float max_distance = static_cast<float>(params.launch_power) * cfg.seed_launch_distance_per_energy;

    if (params.placement_mode == SeedPlacementMode::Random) {
        // Random position within radius
        float angle = rng.uniform() * (2.0f * 3.14159265f);
        float distance = rng.uniform() * max_distance;

        int dx = static_cast<int>(std::round(distance * std::cos(angle)));
        int dy = static_cast<int>(std::round(distance * std::sin(angle)));

        return {launch_pos.x + dx, launch_pos.y + dy};
    } else {
        // Exact direction
        float dx = static_cast<float>(params.dx);
        float dy = static_cast<float>(params.dy);
        float len = std::sqrt(dx * dx + dy * dy);

        if (len < 0.1f) {
            return launch_pos;
        }

        // Normalize and scale by max distance
        dx = (dx / len) * max_distance;
        dy = (dy / len) * max_distance;

        return {
            launch_pos.x + static_cast<int>(std::round(dx)),
            launch_pos.y + static_cast<int>(std::round(dy))
        };
    }
}

void ReproductionSystem::update_seed_flight(Seed& seed) {
    if (!seed.in_flight || seed.flight_ticks_remaining == 0) {
        seed.in_flight = false;
        return;
    }

    seed.position.x += static_cast<int>(std::round(seed.velocity.x));
    seed.position.y += static_cast<int>(std::round(seed.velocity.y));
    --seed.flight_ticks_remaining;

    if (seed.flight_ticks_remaining == 0) {
        seed.in_flight = false;
    }
}

std::optional<Plant> ReproductionSystem::try_germinate(
    const Seed& seed,
    uint64_t new_plant_id,
    World& world)
{
    // Check if position is valid and unoccupied
    if (!world.in_bounds(seed.position)) {
        return std::nullopt;
    }

    if (world.cell_at(seed.position).is_occupied()) {
        return std::nullopt;
    }

    if (world.cell_at(seed.position).is_on_fire()) {
        return std::nullopt;
    }

    // Create new plant with both active and inactive genomes
    Plant new_plant(new_plant_id, seed.position, seed.genome, seed.inactive_genome);
    new_plant.resources().energy = seed.energy;
    new_plant.resources().water = seed.water;
    new_plant.resources().nutrients = seed.nutrients;

    return new_plant;
}

}  // namespace pbg
