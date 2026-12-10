#pragma once

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>

namespace pbg {

// Phases of Simulation::advance_tick, timed for benchmarking. Timing costs two
// clock reads per phase per tick, which is negligible next to the phases.
enum class TickPhase : uint8_t {
    WorldUpdate,      // seasons and fire
    Soil,             // soil inflow and diffusion (every soil_update_interval ticks)
    FireDamage,
    Upkeep,           // death checks, resources, starvation
    Brains,
    MateSelection,
    SeedCreation,     // seed creation, toggles, ageing
    OldAge,
    ApplyActions,
    Thorns,
    Haustoria,
    Seeds,            // seed flight and germination
    Bookkeeping,      // dead-plant removal, auto-spawn
    Count
};

inline const char* tick_phase_name(TickPhase phase) {
    switch (phase) {
        case TickPhase::WorldUpdate:   return "world_update";
        case TickPhase::Soil:          return "soil";
        case TickPhase::FireDamage:    return "fire_damage";
        case TickPhase::Upkeep:        return "upkeep";
        case TickPhase::Brains:        return "brains";
        case TickPhase::MateSelection: return "mate_selection";
        case TickPhase::SeedCreation:  return "seed_creation";
        case TickPhase::OldAge:        return "old_age";
        case TickPhase::ApplyActions:  return "apply_actions";
        case TickPhase::Thorns:        return "thorns";
        case TickPhase::Haustoria:     return "haustoria";
        case TickPhase::Seeds:         return "seeds";
        case TickPhase::Bookkeeping:   return "bookkeeping";
        case TickPhase::Count:         break;
    }
    return "unknown";
}

constexpr size_t kNumTickPhases = static_cast<size_t>(TickPhase::Count);

// Accumulated wall-clock milliseconds per phase since the last reset.
struct PhaseTimings {
    std::array<double, kNumTickPhases> ms{};
    uint64_t ticks = 0;

    void reset() {
        ms.fill(0.0);
        ticks = 0;
    }
    double total_ms() const {
        double t = 0.0;
        for (double v : ms) t += v;
        return t;
    }
    double& operator[](TickPhase phase) { return ms[static_cast<size_t>(phase)]; }
    double operator[](TickPhase phase) const { return ms[static_cast<size_t>(phase)]; }
};

// Adds the scope's duration to one phase of a PhaseTimings.
class ScopedPhaseTimer {
public:
    ScopedPhaseTimer(PhaseTimings& timings, TickPhase phase)
        : timings_(timings), phase_(phase), start_(std::chrono::steady_clock::now()) {}
    ~ScopedPhaseTimer() {
        timings_[phase_] += std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - start_).count();
    }
    ScopedPhaseTimer(const ScopedPhaseTimer&) = delete;
    ScopedPhaseTimer& operator=(const ScopedPhaseTimer&) = delete;

private:
    PhaseTimings& timings_;
    TickPhase phase_;
    std::chrono::steady_clock::time_point start_;
};

}  // namespace pbg
