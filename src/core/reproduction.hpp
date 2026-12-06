#pragma once

#include "core/types.hpp"
#include "core/plant.hpp"
#include "core/brain.hpp"
#include <vector>
#include "core/rng.hpp"
#include <optional>

namespace pbg {

class World;

struct Seed {
    std::vector<uint8_t> genome;           // Active brain genome
    std::vector<uint8_t> inactive_genome;  // Inactive brain genome (carried for reproduction)
    float energy = 0.0f;
    float water = 0.0f;
    float nutrients = 0.0f;
    GridCoord position{0, 0};
    Vec2 velocity{0.0f, 0.0f};
    uint64_t mother_id = 0;
    uint64_t father_id = 0;
    bool in_flight = false;
    uint16_t flight_ticks_remaining = 0;

    Seed() = default;
};

// What mate scoring needs to know about a candidate. MateIndex stores these,
// so a search reads the Plant itself only for criteria that need its cells or
// genome.
struct MateCandidate {
    uint64_t id = 0;
    GridCoord pos;
    uint32_t index = 0;       // index into the plants vector
    uint32_t cell_count = 0;
    uint64_t age = 0;
    Resources resources;

    static MateCandidate of(const Plant& plant, uint32_t index);
};

// Result of genome recombination: both active and inactive brains
struct RecombinationResult {
    std::vector<uint8_t> active;
    std::vector<uint8_t> inactive;
};

// Spatial index of the plants that can father seeds (alive, with an enabled
// Anther), bucketed by primary position. Built once per tick after brains run;
// mate searches then visit only buckets within range instead of every plant.
class MateIndex {
public:
    static constexpr int32_t kBucketSize = 32;

    void build(const std::vector<Plant>& plants, uint32_t world_width, uint32_t world_height);

    // Calls fn(const MateCandidate&) for every indexed plant whose primary
    // lies within `radius` cells of `center` on both axes (a superset of those
    // within Euclidean distance), in no particular order.
    template <typename Fn>
    void for_each_near(const GridCoord& center, float radius, Fn&& fn) const {
        if (entries_.empty()) return;
        int32_t bx0, bx1, by0, by1;
        bucket_range(center, radius, bx0, bx1, by0, by1);
        for (int32_t by = by0; by <= by1; ++by) {
            const size_t row = static_cast<size_t>(by) * buckets_x_;
            for (size_t i = bucket_start_[row + bx0]; i < bucket_start_[row + bx1 + 1]; ++i) {
                fn(entries_[i]);
            }
        }
    }

    // Sets `out` to the indices of the plants for_each_near would visit, in
    // ascending order.
    void candidates_near(const GridCoord& center, float radius, std::vector<uint32_t>& out) const;

    size_t size() const { return entries_.size(); }

private:
    int32_t buckets_x_ = 0;
    int32_t buckets_y_ = 0;
    std::vector<uint32_t> bucket_start_;  // CSR offsets, size buckets+1
    std::vector<MateCandidate> entries_;  // grouped by bucket, row-major

    void bucket_range(const GridCoord& center, float radius,
                      int32_t& bx0, int32_t& bx1, int32_t& by0, int32_t& by1) const;
};

class ReproductionSystem {
public:
    // Perform mate selection for a plant based on its brain's search state.
    // Returns the selected mate ID, or 0 if no candidate is in range (the
    // mother then reproduces asexually). Candidates must be alive, have an
    // enabled Anther and lie within the search radius. Each
    // candidate's score noise comes from a stream keyed by noise_key and the
    // candidate's id, so the result does not depend on the order candidates
    // are visited in. Equal scores go to the lower plant id.
    static uint64_t select_mate(
        const Plant& mother,
        const std::vector<Plant>& all_plants,
        const MateSearchState& search_state,
        uint64_t noise_key);

    // Same result as select_mate, scoring only the plants the index returns.
    static uint64_t select_mate_indexed(
        const Plant& mother,
        const std::vector<Plant>& all_plants,
        const MateIndex& index,
        const MateSearchState& search_state,
        uint64_t noise_key);

    // Create offspring genomes using recombination.
    // Each parent randomly sends from their active or inactive byte per position.
    // The recombination method picks which parent's byte goes to active;
    // the other parent's byte goes to inactive.
    static RecombinationResult recombine_genomes(
        const std::vector<uint8_t>& mother_active,
        const std::vector<uint8_t>& mother_inactive,
        const std::vector<uint8_t>& father_active,
        const std::vector<uint8_t>& father_inactive,
        RecombinationMethod method,
        Rng& rng);

    // Apply mutations to a genome
    static void apply_mutations(
        std::vector<uint8_t>& genome,
        float mutation_rate,
        Rng& rng);

    // Least energy a seed needs for its plant to survive the first upkeep:
    // the primary cell's energy maintenance, paid before the brain ever runs.
    static float min_viable_seed_energy();

    // Energy a launch would put in its seed, given the mother's energy before
    // the launch (the mother pays the launch power first).
    static float seed_energy_for(const QueuedAction::SeedParams& params, float mother_energy);

    // Create a seed from reproduction parameters (father required for sexual
    // reproduction). The mother always pays. If the seed would carry less than
    // min_viable_seed_energy() its plant could not survive a tick, so no seed
    // is made (no recombination or mutation) and nullopt is returned.
    static std::optional<Seed> create_seed(
        Plant& mother,
        const Plant& father,
        const QueuedAction::SeedParams& params,
        Rng& rng);

    // Calculate landing position for a seed
    static GridCoord calculate_landing_position(
        const GridCoord& launch_pos,
        const QueuedAction::SeedParams& params,
        Rng& rng);

    // Update seed position (for in-flight seeds)
    static void update_seed_flight(Seed& seed);

    // Try to germinate a seed at its current position
    // Returns new plant if successful, nullopt otherwise
    static std::optional<Plant> try_germinate(
        const Seed& seed,
        uint64_t new_plant_id,
        World& world);

private:
    // Calculate score for a potential mate
    // `plant` is the candidate's Plant; it is only read for criteria that
    // need cells or the genome.
    static float calculate_mate_score(
        const Plant& mother,
        const MateCandidate& candidate,
        const Plant& plant,
        const MateSearchState& search_state,
        uint64_t noise_key);

    // Get criterion value from a candidate
    static float get_criterion_value(
        const MateCandidate& candidate,
        const Plant& plant,
        const MateCriterion& criterion);
};

}  // namespace pbg
