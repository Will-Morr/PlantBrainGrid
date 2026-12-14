#include "core/brain.hpp"
#include "core/brain_ops.hpp"
#include "core/plant.hpp"
#include "core/world.hpp"
#include "core/config.hpp"
#include <algorithm>
#include <cmath>

namespace pbg {

Brain::Brain(const std::vector<uint8_t>& genome, const std::vector<uint8_t>& inactive_genome)
    : memory_(genome)
    , inactive_memory_(inactive_genome.empty() ? genome : inactive_genome)
{
    const auto& cfg = get_config();
    if (memory_.size() < cfg.brain_size) {
        memory_.resize(cfg.brain_size, 0);
    }
    // Ensure inactive memory matches active size
    inactive_memory_.resize(memory_.size(), 0);
}

Brain::Brain(size_t size)
    : memory_(size, 0)
    , inactive_memory_(size, 0)
{
}

uint8_t Brain::read(uint16_t addr) const {
    if (addr >= memory_.size()) {
        return 0;  // raw reads past memory return 0
    }
    return memory_[addr];
}

void Brain::write(uint16_t addr, uint8_t value) {
    if (addr < memory_.size()) {
        memory_[addr] = value;
    }
    // raw writes past memory are ignored
}

void Brain::randomize_range(uint16_t start, uint16_t length, Rng& rng) {
    ++effects_;  // consumes random draws
    uint64_t bits = 0;
    // The start resolves like any data address (registers included); the
    // bytes then run on through memory, wrapping at the end.
    const size_t base = resolve_address(start);
    for (uint16_t i = 0; i < length; ++i) {
        if (i % 8 == 0) bits = rng();
        const auto value = static_cast<uint8_t>(bits >> (8 * (i % 8)));
        const auto addr = static_cast<uint16_t>((base + i) % memory_.size());
        if (trace_step_) {
            trace_step_->writes.push_back({addr, memory_[addr], value});
        }
        memory_[addr] = value;
    }
}

uint16_t Brain::resolve_address(uint16_t addr) {
    constexpr uint16_t MSB_MASK = 0x8000;        // bit 15
    constexpr uint16_t SECOND_BIT_MASK = 0x4000;  // bit 14

    if (!(addr & MSB_MASK)) {
        // MSB not set — a memory address, wrapped to the brain's size so every
        // address reaches a real byte
        return static_cast<uint16_t>(addr % memory_.size());
    }

    if (!(addr & SECOND_BIT_MASK)) {
        // MSB set, second bit clear — modulo with 8 to pick a register
        uint8_t reg_idx = static_cast<uint8_t>(addr % NUM_REGISTERS);
        if (last_register_ != reg_idx) {
            last_register_ = reg_idx;
            ++effects_;
        }
        return reg_idx;
    } else {
        // MSB set, second bit set — use the most recently referenced register
        return last_register_;
    }
}

void Brain::push_stack(uint16_t addr) {
    ++effects_;
    call_stack_.push_back(addr);
}

uint16_t Brain::wrap_ip(uint32_t ip) const {
    const uint32_t size = static_cast<uint32_t>(memory_.size());
    if (ip < size) return static_cast<uint16_t>(ip);
    const uint32_t code = size > NUM_REGISTERS ? size - NUM_REGISTERS : size;
    const uint32_t base = size > NUM_REGISTERS ? NUM_REGISTERS : 0;
    return static_cast<uint16_t>(base + (ip - size) % code);
}

uint16_t Brain::pop_stack() {
    if (call_stack_.empty()) {
        return NUM_REGISTERS;  // back to the start of the code, not the registers
    }
    ++effects_;
    uint16_t addr = call_stack_.back();
    call_stack_.pop_back();
    return addr;
}

template <bool Trace>
uint8_t Brain::read_arg() {
    if (!coverage_.empty() && ip_ < coverage_.size()) ++coverage_[ip_];
    uint8_t val = read(ip_);
    if constexpr (Trace) trace_step_->args.push_back(val);
    ip_ = wrap_ip(static_cast<uint32_t>(ip_) + 1);
    return val;
}

template <bool Trace>
uint16_t Brain::read_arg16() {
    uint8_t low = read_arg<Trace>();
    uint8_t high = read_arg<Trace>();
    return static_cast<uint16_t>(low) | (static_cast<uint16_t>(high) << 8);
}

template <bool Trace>
int8_t Brain::read_arg_signed() {
    return static_cast<int8_t>(read_arg<Trace>());
}

template <bool Trace>
void Brain::read_offset_pair(int8_t& dx, int8_t& dy) {
    // Two operand bytes b0, b1. If b1, signed, is within -64..63 (bits 7 and
    // 6 equal) they are the offsets themselves (dx, dy). Otherwise (half of
    // all byte values) dx, dy are two bytes read from where b1 points:
    //   0x40..0x7F  memory at b0 | (b1 & 3) << 8 (0..1023), then the next byte
    //   0x80..0x9F  register b0 % 8, then the next register
    //   0xA0..0xBF  the last register used, then the next register
    // The first location resolves like any data address (a register access
    // becomes the last register used). Offsets are clamped to -31..31.
    const uint8_t b0 = read_arg<Trace>();
    const uint8_t b1 = read_arg<Trace>();
    auto clamp = [](uint8_t raw) {
        return std::clamp(static_cast<int8_t>(raw), static_cast<int8_t>(-31), static_cast<int8_t>(31));
    };
    const int8_t v = static_cast<int8_t>(b1);
    if (v >= -64 && v <= 63) {
        dx = clamp(b0);
        dy = clamp(b1);
        return;
    }
    uint16_t a0, a1;
    if (b1 & 0x40) {
        a0 = resolve_address(static_cast<uint16_t>(b0 | ((b1 & 0x03) << 8)));
        a1 = static_cast<uint16_t>((a0 + 1) % memory_.size());
    } else {
        a0 = resolve_address(static_cast<uint16_t>((b1 & 0x20) ? 0xC000 : (0x8000 | b0)));
        a1 = static_cast<uint16_t>((a0 + 1) % NUM_REGISTERS);
    }
    const uint8_t x = memory_[a0];
    const uint8_t y = memory_[a1];
    if constexpr (Trace) {
        trace_step_->reads.push_back({a0, x});
        trace_step_->reads.push_back({a1, y});
    }
    dx = clamp(x);
    dy = clamp(y);
}

template <bool Trace>
uint32_t Brain::run_instructions(Plant& plant, const World& world, Rng& rng,
                                 std::vector<QueuedAction>& actions) {
    const auto& cfg = get_config();
    uint32_t instruction_count = 0;
    const uint32_t limit = cfg.max_instructions_per_tick;
    last_skipped_ = 0;

    // Loop detection: for each instruction address, the instruction count and
    // effects_ value at its last visit this tick. A generation number marks
    // entries from this call, so the table never needs clearing.
    struct Visit {
        uint32_t generation;
        uint32_t count;
        uint64_t effects;
    };
    thread_local std::vector<Visit> visits;
    thread_local uint32_t generation = 0;
    if (visits.size() < memory_.size()) visits.assign(memory_.size(), Visit{0, 0, 0});
    if (++generation == 0) {
        std::fill(visits.begin(), visits.end(), Visit{0, 0, 0});
        generation = 1;
    }
    // Tracing records every step, so it runs without skipping
    bool may_skip = !Trace;

    while (!halted_ && instruction_count < limit) {
        if (may_skip && ip_ < visits.size()) {
            Visit& v = visits[ip_];
            if (v.generation == generation && v.effects == effects_) {
                // Same instruction, nothing changed since: the state is the
                // same as it was then, so execution repeats with this period
                // until the limit. Skip whole periods; run the rest normally.
                const uint32_t period = instruction_count - v.count;
                const uint32_t skip = (limit - instruction_count) / period * period;
                instruction_count += skip;
                last_skipped_ = skip;
                may_skip = false;
                if (instruction_count >= limit) break;
            } else {
                v = Visit{generation, instruction_count, effects_};
            }
        }

        const size_t actions_before = actions.size();
        const size_t criteria_before = mate_search_.criteria.size();
        const bool more = execute_instruction<Trace>(plant, world, rng, actions);
        if constexpr (Trace) {
            trace_step_->next_ip = ip_;
            if (actions.size() != actions_before) {
                trace_step_->action = static_cast<int32_t>(actions_before);
            }
            trace_step_ = nullptr;
        }
        if (!more) {
            break;
        }
        if (actions.size() != actions_before || mate_search_.criteria.size() != criteria_before) {
            ++effects_;
        }
        ++instruction_count;
    }
    return instruction_count;
}

std::vector<QueuedAction> Brain::execute_tick(Plant& plant, const World& world, Rng& rng) {
    const auto& cfg = get_config();
    std::vector<QueuedAction> actions;

    // Clear mate search state from previous tick
    mate_search_.criteria.clear();
    mate_search_.max_distance = 0.0f;
    mate_search_.selected_mate_id = 0;

    call_stack_.clear();
    halted_ = false;

    if (trace_enabled_) {
        last_trace_ = ExecutionTrace{};
        last_trace_->start_ip = ip_;
    } else {
        last_trace_.reset();  // a trace from before tracing was switched off
    }

    const uint32_t instruction_count = trace_enabled_
        ? run_instructions<true>(plant, world, rng, actions)
        : run_instructions<false>(plant, world, rng, actions);

    if (trace_enabled_ && last_trace_) {
        last_trace_->end_ip = ip_;
        last_trace_->halted = halted_;
        last_trace_->actions = actions;
    }

    // Apply penalties
    if (instruction_count >= cfg.max_instructions_per_tick) {
        plant.resources().energy -= cfg.instruction_limit_penalty;
        plant.resources().clamp_non_negative();
        if (trace_enabled_ && last_trace_) {
            last_trace_->hit_instruction_limit = true;
        }
    }

    return actions;
}

template <bool Trace>
bool Brain::execute_instruction(Plant& plant, const World& world, Rng& rng, std::vector<QueuedAction>& actions) {
    const auto& cfg = get_config();

    // Fetch and decode
    uint16_t start_ip = ip_;
    uint8_t raw_opcode = read_arg();  // before the step exists
    uint8_t opcode = raw_opcode % NUM_OPCODES;

    if constexpr (Trace) {
        ExecutionStep step;
        step.ip = start_ip;
        step.opcode = opcode;
        last_trace_->steps.push_back(std::move(step));
        trace_step_ = &last_trace_->steps.back();
    }

    // Data access. resolve_address maps every address to a byte of memory
    // (a register, or a memory address modulo the brain's size).
    auto safe_read = [this](uint16_t addr) -> uint8_t {
        addr = resolve_address(addr);
        const uint8_t value = memory_[addr];
        if constexpr (Trace) trace_step_->reads.push_back({addr, value});
        return value;
    };

    auto safe_write = [this](uint16_t addr, uint8_t val) {
        addr = resolve_address(addr);
        if constexpr (Trace) trace_step_->writes.push_back({addr, memory_[addr], val});
        if (memory_[addr] != val) {
            memory_[addr] = val;
            ++effects_;
        }
    };

    switch (opcode) {
        // Control Flow
        case OP_NOP:
            break;

        case OP_HALT:
            halted_ = true;
            return false;

        case OP_JUMP: {
            uint16_t addr = read_arg16<Trace>();
            ip_ = addr % memory_.size();
            break;
        }

        case OP_JUMP_REL: {
            int8_t offset = read_arg_signed<Trace>();
            int32_t new_ip = static_cast<int32_t>(ip_) + offset;
            while (new_ip < 0) new_ip += memory_.size();
            // Past the end continues at the start of the code, like running off it
            ip_ = wrap_ip(static_cast<uint32_t>(new_ip));
            break;
        }

        case OP_JUMP_IF_ZERO: {
            uint16_t test_addr = read_arg16<Trace>();
            uint16_t jump_addr = read_arg16<Trace>();
            if (safe_read(test_addr) == 0) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_IF_NEQ: {
            uint16_t test_addr = read_arg16<Trace>();
            uint8_t compare_val = read_arg<Trace>();
            uint16_t jump_addr = read_arg16<Trace>();
            if (safe_read(test_addr) != compare_val) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_CALL: {
            uint16_t addr = read_arg16<Trace>();
            push_stack(ip_);
            ip_ = addr % memory_.size();
            break;
        }

        case OP_RET: {
            ip_ = pop_stack();
            break;
        }

        case OP_JUMP_GT: {
            uint16_t a_addr = read_arg16<Trace>();
            uint16_t b_addr = read_arg16<Trace>();
            uint16_t jump_addr = read_arg16<Trace>();
            if (safe_read(a_addr) > safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_EQ: {
            uint16_t a_addr = read_arg16<Trace>();
            uint16_t b_addr = read_arg16<Trace>();
            uint16_t jump_addr = read_arg16<Trace>();
            if (safe_read(a_addr) == safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_LT: {
            uint16_t a_addr = read_arg16<Trace>();
            uint16_t b_addr = read_arg16<Trace>();
            uint16_t jump_addr = read_arg16<Trace>();
            if (safe_read(a_addr) < safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        // Memory Operations
        case OP_LOAD_IMM: {
            uint16_t addr = read_arg16<Trace>();
            uint8_t val = read_arg<Trace>();
            safe_write(addr, val);
            break;
        }

        case OP_COPY: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t src = read_arg16<Trace>();
            safe_write(dest, safe_read(src));
            break;
        }

        case OP_ADD: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) + safe_read(b));
            break;
        }

        case OP_SUB: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) - safe_read(b));
            break;
        }

        case OP_MUL: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) * safe_read(b));
            break;
        }

        case OP_DIV: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            uint8_t divisor = safe_read(b);
            safe_write(dest, divisor == 0 ? 0 : safe_read(a) / divisor);
            break;
        }

        case OP_MOD: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            uint8_t divisor = safe_read(b);
            safe_write(dest, divisor == 0 ? 0 : safe_read(a) % divisor);
            break;
        }

        case OP_AND: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) & safe_read(b));
            break;
        }

        case OP_OR: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) | safe_read(b));
            break;
        }

        case OP_XOR: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) ^ safe_read(b));
            break;
        }

        case OP_NOT: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t src = read_arg16<Trace>();
            safe_write(dest, ~safe_read(src));
            break;
        }

        case OP_SHL: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t src = read_arg16<Trace>();
            uint8_t amount = read_arg<Trace>();
            safe_write(dest, safe_read(src) << (amount & 7));
            break;
        }

        case OP_SHR: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t src = read_arg16<Trace>();
            uint8_t amount = read_arg<Trace>();
            safe_write(dest, safe_read(src) >> (amount & 7));
            break;
        }

        case OP_CMP_LT: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) < safe_read(b) ? 1 : 0);
            break;
        }

        case OP_CMP_EQ: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t a = read_arg16<Trace>();
            uint16_t b = read_arg16<Trace>();
            safe_write(dest, safe_read(a) == safe_read(b) ? 1 : 0);
            break;
        }

        case OP_LOAD_IND: {
            uint16_t dest = read_arg16<Trace>();
            uint16_t addr_ptr = read_arg16<Trace>();
            uint16_t indirect_addr = safe_read(addr_ptr) |
                                     (static_cast<uint16_t>(safe_read(addr_ptr + 1)) << 8);
            safe_write(dest, safe_read(indirect_addr));
            break;
        }

        case OP_STORE_IND: {
            uint16_t addr_ptr = read_arg16<Trace>();
            uint16_t src = read_arg16<Trace>();
            uint16_t indirect_addr = safe_read(addr_ptr) |
                                     (static_cast<uint16_t>(safe_read(addr_ptr + 1)) << 8);
            safe_write(indirect_addr, safe_read(src));
            break;
        }

        case OP_RANDOMIZE: {
            uint16_t start = read_arg16<Trace>();
            uint8_t length = read_arg<Trace>();
            randomize_range(start, length, rng);
            break;
        }

        // World Sensing
        case OP_SENSE_WATER: {
            uint16_t dest = read_arg16<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = static_cast<uint8_t>(std::min(255.0f,
                    world.water_level(pos) * cfg.resource_sense_scale));
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_NUTRIENTS: {
            uint16_t dest = read_arg16<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = static_cast<uint8_t>(std::min(255.0f,
                    world.nutrient_level(pos) * cfg.resource_sense_scale));
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_LIGHT: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(world.current_light_multiplier() * 255);
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_CELL: {
            uint16_t dest = read_arg16<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = static_cast<uint8_t>(CellType::Empty);
            if (world.in_bounds(pos)) {
                const WorldCell& wc = world.cell_at(pos);
                if (wc.is_occupied()) {
                    value = static_cast<uint8_t>(wc.cell_type);
                }
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_FIRE: {
            uint16_t dest = read_arg16<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = world.cell_at(pos).is_on_fire() ? 255 : 0;
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_OWNED: {
            uint16_t dest = read_arg16<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (plant.find_cell(pos) != nullptr) {
                value = 1;
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_ENERGY: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().energy * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_WATER: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().water * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_NUTRIENTS: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().nutrients * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_CELL_COUNT: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(std::min(255UL, plant.cell_count()));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_AGE: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(std::min(255UL, plant.age() / 100));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SEASON: {
            uint16_t dest = read_arg16<Trace>();
            uint8_t value = static_cast<uint8_t>(world.current_season_index());
            safe_write(dest, value);
            break;
        }

        // Plant Actions
        case OP_PLACE_CELL: {
            uint8_t type_byte = read_arg<Trace>();
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);

            CellType type = static_cast<CellType>(type_byte % kNumCellTypes);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::PlaceCell;
            action.position = pos;
            action.cell_type = type;
            actions.push_back(action);
            break;
        }

        case OP_ROTATE_CELL: {
            // Orientation removed: reads its dx, dy pair and rotation, does nothing
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            read_arg<Trace>();
            break;
        }

        case OP_TOGGLE_CELL: {
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);
            uint8_t enabled = read_arg<Trace>();

            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::ToggleCell;
            action.position = pos;
            action.toggle_state = enabled != 0;
            actions.push_back(action);
            break;
        }

        case OP_REMOVE_CELL: {
            int8_t dx, dy;
            read_offset_pair<Trace>(dx, dy);

            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::RemoveCell;
            action.position = pos;
            actions.push_back(action);
            break;
        }

        // Reproduction — each MATE_BY_* opcode adds one criterion and updates max_distance
        case OP_MATE_BY_SIZE: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_SIZE, magnitude});
            break;
        }

        case OP_MATE_BY_AGE: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_AGE, magnitude});
            break;
        }

        case OP_MATE_BY_ENERGY: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_ENERGY, magnitude});
            break;
        }

        case OP_MATE_BY_WATER: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_WATER, magnitude});
            break;
        }

        case OP_MATE_BY_NUTRIENTS: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_NUTRIENTS, magnitude});
            break;
        }

        case OP_MATE_BY_DISTANCE: {
            uint8_t max_dist = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_DISTANCE, magnitude});
            break;
        }

        case OP_MATE_BY_CELL_COUNT: {
            uint8_t max_dist  = read_arg<Trace>();
            uint8_t cell_type = read_arg<Trace>();
            uint8_t target    = read_arg<Trace>();
            uint8_t magnitude = read_arg<Trace>();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_CELL_COUNT, magnitude, cell_type, target});
            break;
        }

        case OP_LAUNCH_SEED: {
            // Read fixed 8-byte parameter block
            uint8_t recomb = read_arg<Trace>();
            uint8_t energy = read_arg<Trace>();
            uint8_t water = read_arg<Trace>();
            uint8_t nutrients = read_arg<Trace>();
            uint8_t power = read_arg<Trace>();
            int8_t dx, dy;  // a direction; the distance comes from power
            read_offset_pair<Trace>(dx, dy);
            uint8_t placement = read_arg<Trace>();

            QueuedAction action;
            action.type = ActionType::LaunchSeed;
            action.seed_params = QueuedAction::SeedParams{
                static_cast<RecombinationMethod>(recomb % 4),
                energy,
                water,
                nutrients,
                power,
                dx,
                dy,
                static_cast<SeedPlacementMode>(placement & 1)
            };
            actions.push_back(action);
            break;
        }

        default:
            // Unknown opcode - treat as NOP
            break;
    }

    return true;
}

}  // namespace pbg
