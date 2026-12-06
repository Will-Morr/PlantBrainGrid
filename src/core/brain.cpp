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
        return 0;  // OOB reads return 0
    }
    return memory_[addr];
}

void Brain::write(uint16_t addr, uint8_t value) {
    if (addr < memory_.size()) {
        memory_[addr] = value;
    }
    // OOB writes are silently ignored
}

void Brain::randomize_range(uint16_t start, uint16_t length, Rng& rng) {
    ++effects_;  // consumes random draws
    uint64_t bits = 0;
    for (uint16_t i = 0; i < length && (start + i) < memory_.size(); ++i) {
        if (i % 8 == 0) bits = rng();
        memory_[start + i] = static_cast<uint8_t>(bits >> (8 * (i % 8)));
    }
}

uint16_t Brain::resolve_address(uint16_t addr) {
    constexpr uint16_t MSB_MASK = 0x8000;        // bit 15
    constexpr uint16_t SECOND_BIT_MASK = 0x4000;  // bit 14

    if (!(addr & MSB_MASK)) {
        // MSB not set — treat as normal address
        return addr;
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

uint16_t Brain::pop_stack() {
    if (call_stack_.empty()) {
        return 0;
    }
    ++effects_;
    uint16_t addr = call_stack_.back();
    call_stack_.pop_back();
    return addr;
}

uint8_t Brain::read_arg() {
    uint8_t val = read(ip_);
    ++ip_;
    if (ip_ >= memory_.size()) {
        ip_ = 0;  // Wrap around
    }
    return val;
}

uint16_t Brain::read_arg16() {
    uint8_t low = read_arg();
    uint8_t high = read_arg();
    return static_cast<uint16_t>(low) | (static_cast<uint16_t>(high) << 8);
}

int8_t Brain::read_arg_signed() {
    return static_cast<int8_t>(read_arg());
}

int8_t Brain::read_offset_arg() {
    int8_t val = static_cast<int8_t>(read_arg());
    return std::clamp(val, static_cast<int8_t>(-31), static_cast<int8_t>(31));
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
    oob_count_ = 0;

    if (trace_enabled_) {
        last_trace_ = ExecutionTrace{};
    }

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
    bool may_skip = !trace_enabled_;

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
        const uint32_t oob_before = oob_count_;
        if (!execute_instruction(plant, world, rng, actions)) {
            break;
        }
        if (actions.size() != actions_before || mate_search_.criteria.size() != criteria_before ||
            oob_count_ != oob_before) {
            ++effects_;
        }
        ++instruction_count;
    }

    // Apply penalties
    if (instruction_count >= cfg.max_instructions_per_tick) {
        plant.resources().energy -= cfg.instruction_limit_penalty;
        plant.resources().clamp_non_negative();
        if (trace_enabled_ && last_trace_) {
            last_trace_->hit_instruction_limit = true;
        }
    }

    if (oob_count_ > 0) {
        plant.resources().energy -= cfg.oob_memory_penalty * oob_count_;
        plant.resources().clamp_non_negative();
        if (trace_enabled_ && last_trace_) {
            last_trace_->hit_oob_memory = true;
            last_trace_->oob_count = oob_count_;
        }
    }

    return actions;
}

bool Brain::execute_instruction(Plant& plant, const World& world, Rng& rng, std::vector<QueuedAction>& actions) {
    const auto& cfg = get_config();

    // Fetch and decode
    uint16_t start_ip = ip_;
    uint8_t raw_opcode = read_arg();
    uint8_t opcode = raw_opcode % NUM_OPCODES;

    if (trace_enabled_ && last_trace_) {
        ExecutionStep step;
        step.ip = start_ip;
        step.opcode = opcode;
        last_trace_->steps.push_back(step);
    }

    // Helper to check memory bounds and track OOB
    // Resolves register addressing before access.
    auto safe_read = [this](uint16_t addr) -> uint8_t {
        addr = resolve_address(addr);
        if (addr >= memory_.size()) {
            ++oob_count_;
            return 0;
        }
        return memory_[addr];
    };

    auto safe_write = [this](uint16_t addr, uint8_t val) {
        addr = resolve_address(addr);
        if (addr >= memory_.size()) {
            ++oob_count_;
            return;
        }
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
            uint16_t addr = read_arg16();
            ip_ = addr % memory_.size();
            break;
        }

        case OP_JUMP_REL: {
            int8_t offset = read_arg_signed();
            int32_t new_ip = static_cast<int32_t>(ip_) + offset;
            while (new_ip < 0) new_ip += memory_.size();
            ip_ = static_cast<uint16_t>(new_ip % memory_.size());
            break;
        }

        case OP_JUMP_IF_ZERO: {
            uint16_t test_addr = read_arg16();
            uint16_t jump_addr = read_arg16();
            if (safe_read(test_addr) == 0) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_IF_NEQ: {
            uint16_t test_addr = read_arg16();
            uint8_t compare_val = read_arg();
            uint16_t jump_addr = read_arg16();
            if (safe_read(test_addr) != compare_val) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_CALL: {
            uint16_t addr = read_arg16();
            push_stack(ip_);
            ip_ = addr % memory_.size();
            break;
        }

        case OP_RET: {
            ip_ = pop_stack();
            break;
        }

        case OP_JUMP_GT: {
            uint16_t a_addr = read_arg16();
            uint16_t b_addr = read_arg16();
            uint16_t jump_addr = read_arg16();
            if (safe_read(a_addr) > safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_EQ: {
            uint16_t a_addr = read_arg16();
            uint16_t b_addr = read_arg16();
            uint16_t jump_addr = read_arg16();
            if (safe_read(a_addr) == safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        case OP_JUMP_LT: {
            uint16_t a_addr = read_arg16();
            uint16_t b_addr = read_arg16();
            uint16_t jump_addr = read_arg16();
            if (safe_read(a_addr) < safe_read(b_addr)) {
                ip_ = jump_addr % memory_.size();
            }
            break;
        }

        // Memory Operations
        case OP_LOAD_IMM: {
            uint16_t addr = read_arg16();
            uint8_t val = read_arg();
            safe_write(addr, val);
            break;
        }

        case OP_COPY: {
            uint16_t dest = read_arg16();
            uint16_t src = read_arg16();
            safe_write(dest, safe_read(src));
            break;
        }

        case OP_ADD: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) + safe_read(b));
            break;
        }

        case OP_SUB: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) - safe_read(b));
            break;
        }

        case OP_MUL: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) * safe_read(b));
            break;
        }

        case OP_DIV: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            uint8_t divisor = safe_read(b);
            safe_write(dest, divisor == 0 ? 0 : safe_read(a) / divisor);
            break;
        }

        case OP_MOD: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            uint8_t divisor = safe_read(b);
            safe_write(dest, divisor == 0 ? 0 : safe_read(a) % divisor);
            break;
        }

        case OP_AND: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) & safe_read(b));
            break;
        }

        case OP_OR: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) | safe_read(b));
            break;
        }

        case OP_XOR: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) ^ safe_read(b));
            break;
        }

        case OP_NOT: {
            uint16_t dest = read_arg16();
            uint16_t src = read_arg16();
            safe_write(dest, ~safe_read(src));
            break;
        }

        case OP_SHL: {
            uint16_t dest = read_arg16();
            uint16_t src = read_arg16();
            uint8_t amount = read_arg();
            safe_write(dest, safe_read(src) << (amount & 7));
            break;
        }

        case OP_SHR: {
            uint16_t dest = read_arg16();
            uint16_t src = read_arg16();
            uint8_t amount = read_arg();
            safe_write(dest, safe_read(src) >> (amount & 7));
            break;
        }

        case OP_CMP_LT: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) < safe_read(b) ? 1 : 0);
            break;
        }

        case OP_CMP_EQ: {
            uint16_t dest = read_arg16();
            uint16_t a = read_arg16();
            uint16_t b = read_arg16();
            safe_write(dest, safe_read(a) == safe_read(b) ? 1 : 0);
            break;
        }

        case OP_LOAD_IND: {
            uint16_t dest = read_arg16();
            uint16_t addr_ptr = read_arg16();
            uint16_t indirect_addr = safe_read(addr_ptr) |
                                     (static_cast<uint16_t>(safe_read(addr_ptr + 1)) << 8);
            safe_write(dest, safe_read(indirect_addr));
            break;
        }

        case OP_STORE_IND: {
            uint16_t addr_ptr = read_arg16();
            uint16_t src = read_arg16();
            uint16_t indirect_addr = safe_read(addr_ptr) |
                                     (static_cast<uint16_t>(safe_read(addr_ptr + 1)) << 8);
            safe_write(indirect_addr, safe_read(src));
            break;
        }

        case OP_RANDOMIZE: {
            uint16_t start = read_arg16();
            uint8_t length = read_arg();
            randomize_range(start, length, rng);
            break;
        }

        // World Sensing
        case OP_SENSE_WATER: {
            uint16_t dest = read_arg16();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = static_cast<uint8_t>(std::min(255.0f,
                    world.cell_at(pos).water_level * cfg.resource_sense_scale));
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_NUTRIENTS: {
            uint16_t dest = read_arg16();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = static_cast<uint8_t>(std::min(255.0f,
                    world.cell_at(pos).nutrient_level * cfg.resource_sense_scale));
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_LIGHT: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(world.current_light_multiplier() * 255);
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_CELL: {
            uint16_t dest = read_arg16();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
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
            uint16_t dest = read_arg16();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (world.in_bounds(pos)) {
                value = world.cell_at(pos).is_on_fire() ? 255 : 0;
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_OWNED: {
            uint16_t dest = read_arg16();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            uint8_t value = 0;
            if (plant.find_cell(pos) != nullptr) {
                value = 1;
            }
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_ENERGY: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().energy * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_WATER: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().water * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SELF_NUTRIENTS: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(std::min(255.0f,
                plant.resources().nutrients * cfg.resource_sense_scale));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_CELL_COUNT: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(std::min(255UL, plant.cell_count()));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_AGE: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(std::min(255UL, plant.age() / 100));
            safe_write(dest, value);
            break;
        }

        case OP_SENSE_SEASON: {
            uint16_t dest = read_arg16();
            uint8_t value = static_cast<uint8_t>(world.current_season_index());
            safe_write(dest, value);
            break;
        }

        // Plant Actions
        case OP_PLACE_CELL: {
            uint8_t type_byte = read_arg();
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();

            CellType type = static_cast<CellType>(type_byte % 14);
            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::PlaceCell;
            action.position = pos;
            action.cell_type = type;
            actions.push_back(action);
            break;
        }

        case OP_ROTATE_CELL: {
            // Orientation removed — read and discard 3 args (NOP)
            read_arg_signed();
            read_arg_signed();
            read_arg_signed();
            break;
        }

        case OP_TOGGLE_CELL: {
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();
            uint8_t enabled = read_arg();

            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::ToggleCell;
            action.position = pos;
            action.toggle_state = enabled != 0;
            actions.push_back(action);
            break;
        }

        case OP_REMOVE_CELL: {
            int8_t dx = read_offset_arg();
            int8_t dy = read_offset_arg();

            GridCoord pos = plant.primary_position() + GridCoord{dx, dy};

            QueuedAction action;
            action.type = ActionType::RemoveCell;
            action.position = pos;
            actions.push_back(action);
            break;
        }

        // Reproduction — each MATE_BY_* opcode adds one criterion and updates max_distance
        case OP_MATE_BY_SIZE: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_SIZE, magnitude});
            break;
        }

        case OP_MATE_BY_AGE: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_AGE, magnitude});
            break;
        }

        case OP_MATE_BY_ENERGY: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_ENERGY, magnitude});
            break;
        }

        case OP_MATE_BY_WATER: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_WATER, magnitude});
            break;
        }

        case OP_MATE_BY_NUTRIENTS: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_NUTRIENTS, magnitude});
            break;
        }

        case OP_MATE_BY_DISTANCE: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_DISTANCE, magnitude});
            break;
        }

        case OP_MATE_BY_SIMILARITY: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_SIMILARITY, magnitude});
            break;
        }

        case OP_MATE_BY_DIFFERENCE: {
            uint8_t max_dist = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_DIFFERENCE, magnitude});
            break;
        }

        case OP_MATE_BY_CELL_COUNT: {
            uint8_t max_dist  = read_arg();
            uint8_t cell_type = read_arg();
            uint8_t target    = read_arg();
            uint8_t magnitude = read_arg();
            mate_search_.max_distance = std::max(mate_search_.max_distance, static_cast<float>(max_dist));
            mate_search_.criteria.push_back({MATE_CRIT_CELL_COUNT, magnitude, cell_type, target});
            break;
        }

        case OP_LAUNCH_SEED: {
            // Read fixed 8-byte parameter block
            uint8_t recomb = read_arg();
            uint8_t energy = read_arg();
            uint8_t water = read_arg();
            uint8_t nutrients = read_arg();
            uint8_t power = read_arg();
            int8_t dx = read_arg_signed();
            int8_t dy = read_arg_signed();
            uint8_t placement = read_arg();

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
