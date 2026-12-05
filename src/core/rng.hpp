#pragma once

#include <cstdint>
#include <limits>

namespace pbg {

// Purposes that draw random numbers. Each gets independent streams.
enum class RngPurpose : uint64_t {
    Brain = 1,      // RANDOMIZE instruction: (tick, plant id)
    MateNoise = 2,  // mate score noise: (tick, mother id, candidate id)
    Seed = 3,       // recombination, mutation, landing: (tick, mother id, launch index)
    Spawn = 4,      // auto-spawn: (tick, attempt)
};

// SplitMix64 finaliser: a strong 64-bit mixing function.
constexpr uint64_t mix64(uint64_t z) {
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ull;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBull;
    return z ^ (z >> 31);
}

// Key for one random stream: a hash of the world seed, the tick, the purpose
// and up to two entity values. Different inputs give unrelated streams.
constexpr uint64_t rng_key(uint64_t world_seed, uint64_t tick, RngPurpose purpose,
                           uint64_t a = 0, uint64_t b = 0) {
    uint64_t k = mix64(world_seed ^ 0x6A09E667F3BCC909ull);
    k = mix64(k ^ (tick + 0x9E3779B97F4A7C15ull));
    k = mix64(k ^ (static_cast<uint64_t>(purpose) * 0xD1B54A32D192ED03ull));
    k = mix64(k ^ (a + 0x8CB92BA72F3D8DD7ull));
    k = mix64(k ^ (b + 0xABC98388FB8FAC03ull));
    return k;
}

// Random number stream (SplitMix64). Satisfies UniformRandomBitGenerator, so
// it works with the <random> distributions.
//
// The simulation never shares a stream between entities: every random draw
// comes from a stream keyed by what it is for (see rng_key), so results do not
// depend on the order entities are processed in, or on the thread count.
class Rng {
public:
    using result_type = uint64_t;

    explicit Rng(uint64_t key = 0) : state_(key) {}

    static constexpr result_type min() { return 0; }
    static constexpr result_type max() { return std::numeric_limits<uint64_t>::max(); }

    result_type operator()() {
        state_ += 0x9E3779B97F4A7C15ull;
        return mix64(state_);
    }

    // Uniform float in [0, 1)
    float uniform() {
        return static_cast<float>((*this)() >> 40) * (1.0f / 16777216.0f);
    }

    // Uniform integer in [0, n), n > 0 (Lemire's multiply-shift; the bias is
    // below 2^-32 for the small ranges used here)
    uint32_t below(uint32_t n) {
        return static_cast<uint32_t>(((*this)() >> 32) * static_cast<uint64_t>(n) >> 32);
    }

private:
    uint64_t state_;
};

}  // namespace pbg
