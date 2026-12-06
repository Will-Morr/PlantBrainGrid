#pragma once

#include "core/types.hpp"
#include <vector>
#include <cstdint>
#include <optional>
#include "core/rng.hpp"

namespace pbg {

// Forward declarations
class Plant;
class World;

// Action types that brains can queue
enum class ActionType : uint8_t {
    PlaceCell,
    RemoveCell,
    ToggleCell,
    LaunchSeed
};

struct QueuedAction {
    ActionType type;
    GridCoord position;
    CellType cell_type = CellType::Empty;
    bool toggle_state = true;

    // For seed launching
    struct SeedParams {
        RecombinationMethod recomb_method;
        uint8_t energy;
        uint8_t water;
        uint8_t nutrients;
        uint8_t launch_power;
        int8_t dx;
        int8_t dy;
        SeedPlacementMode placement_mode;
    };
    std::optional<SeedParams> seed_params;
};

// Execution trace for debugging, visualization and reverse engineering.
// Recorded only while tracing is enabled; addresses are after register
// resolution (0-7 are the registers; >= memory size is out of bounds).
struct MemRead {
    uint16_t addr;
    uint8_t value;
};

struct MemWrite {
    uint16_t addr;
    uint8_t old_value;
    uint8_t new_value;
};

struct ExecutionStep {
    uint16_t ip;
    uint8_t opcode;               // decoded (raw byte % NUM_OPCODES)
    uint16_t next_ip = 0;         // ip after the instruction (jump target if taken)
    std::vector<uint8_t> args;    // argument bytes as read when executed
    std::vector<MemRead> reads;   // data reads (operand fetches excluded)
    std::vector<MemWrite> writes; // data writes, including unchanged values
    int32_t action = -1;          // index into ExecutionTrace::actions, or -1
    uint16_t oob = 0;             // out-of-bounds accesses by this step
};

struct ExecutionTrace {
    std::vector<ExecutionStep> steps;
    std::vector<QueuedAction> actions;  // everything the tick queued, in order
    uint16_t start_ip = 0;
    uint16_t end_ip = 0;
    bool halted = false;
    bool hit_instruction_limit = false;
    bool hit_oob_memory = false;
    uint32_t oob_count = 0;
};

// A single weighted criterion for mate selection
struct MateCriterion {
    uint8_t type;           // MATE_CRIT_* constant
    uint8_t magnitude;      // importance weight (0-255)
    uint8_t param1 = 0;     // CELL_COUNT: cell type index
    uint8_t param2 = 0;     // CELL_COUNT: target count
};

// Mate selection state — cleared at the start of each brain tick
struct MateSearchState {
    float max_distance = 0.0f;
    std::vector<MateCriterion> criteria;
    uint64_t selected_mate_id = 0;
};

// First NUM_REGISTERS bytes of memory act as registers.
// Program execution starts at address NUM_REGISTERS, and whenever the
// instruction pointer wraps (running off the end of memory, a relative jump
// past the end, or RET with an empty stack) it resumes there, never in the
// registers. Only an explicit jump or call to 0-7 executes register bytes.
static constexpr uint8_t NUM_REGISTERS = 8;

class Brain {
public:
    explicit Brain(const std::vector<uint8_t>& genome,
                   const std::vector<uint8_t>& inactive_genome = {});
    Brain(size_t size = 1024);

    // Memory access (active brain)
    uint8_t read(uint16_t addr) const;
    void write(uint16_t addr, uint8_t value);
    void randomize_range(uint16_t start, uint16_t length, Rng& rng);

    // Active memory inspection
    const std::vector<uint8_t>& memory() const { return memory_; }
    std::vector<uint8_t>& memory() { return memory_; }
    size_t size() const { return memory_.size(); }

    // Inactive memory (carried for reproduction, never executed)
    const std::vector<uint8_t>& inactive_memory() const { return inactive_memory_; }
    std::vector<uint8_t>& inactive_memory() { return inactive_memory_; }

    // Instruction pointer
    uint16_t ip() const { return ip_; }
    void set_ip(uint16_t ip) { ip_ = ip; }

    // Register picked by the last register-addressed operand; carries over
    // between ticks (saved with the simulation)
    uint8_t last_register() const { return last_register_; }
    void set_last_register(uint8_t reg) { last_register_ = reg % NUM_REGISTERS; }

    // Execution state
    bool is_halted() const { return halted_; }
    void halt() { halted_ = true; }
    void reset_halt() { halted_ = false; }

    // Instructions skipped by loop detection in the last execute_tick
    // (they would have repeated an unchanged state exactly)
    uint32_t last_skipped_instructions() const { return last_skipped_; }

    // Execute one tick of brain logic
    // Returns queued actions and modifies plant resources on errors.
    // rng is used for the RANDOMIZE instruction; the simulation passes a
    // stream keyed by (tick, plant id), so brains can run in parallel.
    std::vector<QueuedAction> execute_tick(Plant& plant, const World& world, Rng& rng);

    // Execution trace for debugging/visualization
    void enable_tracing(bool enable) { trace_enabled_ = enable; }
    const std::optional<ExecutionTrace>& last_trace() const { return last_trace_; }

    // Execution coverage, for analysis: while enabled, counts how many times
    // each memory address was fetched as code (an opcode or one of its
    // arguments). Observation only; enabling starts the counts from zero.
    void enable_coverage(bool enable) {
        coverage_.assign(enable ? memory_.size() : 0, 0);
    }
    bool coverage_enabled() const { return !coverage_.empty(); }
    const std::vector<uint32_t>& coverage() const { return coverage_; }

    // Mate selection
    MateSearchState& mate_search() { return mate_search_; }
    const MateSearchState& mate_search() const { return mate_search_; }

    // Call stack (for CALL/RET)
    void push_stack(uint16_t addr);
    // Pops a return address; with an empty stack, returns NUM_REGISTERS
    uint16_t pop_stack();
    bool stack_empty() const { return call_stack_.empty(); }

private:
    // An instruction pointer at or past the end of memory continues from
    // NUM_REGISTERS, as if the code region (NUM_REGISTERS..size) were a ring.
    uint16_t wrap_ip(uint32_t ip) const;

    std::vector<uint8_t> memory_;           // Active brain (executed)
    std::vector<uint8_t> inactive_memory_;  // Inactive brain (carried for reproduction)
    uint16_t ip_ = NUM_REGISTERS;
    bool halted_ = false;
    bool trace_enabled_ = false;
    std::optional<ExecutionTrace> last_trace_;
    std::vector<uint32_t> coverage_;        // per-address code fetches (empty = off)
    std::vector<uint16_t> call_stack_;
    MateSearchState mate_search_;

    // Out-of-bounds tracking for current tick
    uint32_t oob_count_ = 0;

    // Bumped on every change to state that execution can observe or that
    // outlives the tick (memory, register choice, call stack, OOB count, mate
    // criteria, queued actions, random draws). If execution returns to an
    // instruction with this unchanged since its last visit there, the brain is
    // in a loop that changes nothing, and execute_tick skips ahead.
    uint64_t effects_ = 0;
    uint32_t last_skipped_ = 0;

    // Last-referenced register index (for register addressing mode)
    uint8_t last_register_ = 0;

    // Step being recorded while tracing (null otherwise)
    ExecutionStep* trace_step_ = nullptr;

    // Resolve a 16-bit address: if MSB set, redirect to registers
    uint16_t resolve_address(uint16_t addr);

    // Run instructions until HALT or the limit; returns the count executed
    // (including skipped ones)
    template <bool Trace>
    uint32_t run_instructions(Plant& plant, const World& world, Rng& rng,
                              std::vector<QueuedAction>& actions);

    // Execute a single instruction, returns true if should continue. The
    // Trace instantiation records into trace_step_; the other has no tracing
    // code at all, so tracing costs nothing when off.
    template <bool Trace>
    bool execute_instruction(Plant& plant, const World& world, Rng& rng, std::vector<QueuedAction>& actions);

    // Read argument bytes from memory (advances ip)
    template <bool Trace = false> uint8_t read_arg();
    template <bool Trace = false> uint16_t read_arg16();
    template <bool Trace = false> int8_t read_arg_signed();
    // Read a spatial offset arg: two's complement byte clamped to -31..+31.
    template <bool Trace = false> int8_t read_offset_arg();
};

}  // namespace pbg
