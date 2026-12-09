#include <pybind11/pybind11.h>
#include <algorithm>
#include <pybind11/stl.h>
#include <pybind11/functional.h>
#include <pybind11/numpy.h>
#include "core/types.hpp"
#include "core/config.hpp"
#include "core/world.hpp"
#include "core/plant.hpp"
#include "core/brain.hpp"
#include "core/simulation.hpp"
#include "core/sim_runner.hpp"
#include "core/reproduction.hpp"
#include "core/resources.hpp"

namespace py = pybind11;
using namespace pbg;

namespace {

// Copy a rectangle of the grid into NumPy arrays, one per field, shaped
// (rows, columns). The rectangle is clipped to the world; "x" and "y" give
// the clipped origin. cell_type is 0 (Empty) on unoccupied tiles.
py::dict world_view(const World& world, int32_t x, int32_t y, int32_t w, int32_t h) {
    const int32_t x0 = std::clamp(x, 0, static_cast<int32_t>(world.width()));
    const int32_t y0 = std::clamp(y, 0, static_cast<int32_t>(world.height()));
    const int32_t x1 = std::clamp(x + std::max(w, 0), x0, static_cast<int32_t>(world.width()));
    const int32_t y1 = std::clamp(y + std::max(h, 0), y0, static_cast<int32_t>(world.height()));
    const py::ssize_t cols = x1 - x0, rows = y1 - y0;

    py::array_t<uint64_t> plant_id({rows, cols});
    py::array_t<uint8_t> cell_type({rows, cols});
    py::array_t<float> water({rows, cols});
    py::array_t<float> nutrients({rows, cols});
    py::array_t<uint16_t> fire({rows, cols});
    auto pid = plant_id.mutable_unchecked<2>();
    auto ct = cell_type.mutable_unchecked<2>();
    auto wa = water.mutable_unchecked<2>();
    auto nu = nutrients.mutable_unchecked<2>();
    auto fi = fire.mutable_unchecked<2>();
    {
        py::gil_scoped_release release;
        for (py::ssize_t r = 0; r < rows; ++r) {
            for (py::ssize_t c = 0; c < cols; ++c) {
                const WorldCell& cell = world.cell_at(x0 + static_cast<int32_t>(c),
                                                      y0 + static_cast<int32_t>(r));
                pid(r, c) = cell.plant_id;
                ct(r, c) = cell.is_occupied() ? static_cast<uint8_t>(cell.cell_type) : 0;
                wa(r, c) = cell.water_level;
                nu(r, c) = cell.nutrient_level;
                fi(r, c) = cell.fire_ticks;
            }
        }
    }
    py::dict out;
    out["x"] = x0;
    out["y"] = y0;
    out["plant_id"] = plant_id;
    out["cell_type"] = cell_type;
    out["water"] = water;
    out["nutrients"] = nutrients;
    out["fire_ticks"] = fire;
    return out;
}

// Water and nutrients in a rectangle (static terrain: safe to read while a
// SimRunner is ticking the simulation on another thread).
py::dict terrain_view(const World& world, int32_t x, int32_t y, int32_t w, int32_t h) {
    const int32_t x0 = std::clamp(x, 0, static_cast<int32_t>(world.width()));
    const int32_t y0 = std::clamp(y, 0, static_cast<int32_t>(world.height()));
    const int32_t x1 = std::clamp(x + std::max(w, 0), x0, static_cast<int32_t>(world.width()));
    const int32_t y1 = std::clamp(y + std::max(h, 0), y0, static_cast<int32_t>(world.height()));
    const py::ssize_t cols = x1 - x0, rows = y1 - y0;
    py::array_t<float> water({rows, cols});
    py::array_t<float> nutrients({rows, cols});
    auto wa = water.mutable_unchecked<2>();
    auto nu = nutrients.mutable_unchecked<2>();
    {
        py::gil_scoped_release release;
        for (py::ssize_t r = 0; r < rows; ++r) {
            for (py::ssize_t c = 0; c < cols; ++c) {
                const WorldCell& cell = world.cell_at(x0 + static_cast<int32_t>(c),
                                                      y0 + static_cast<int32_t>(r));
                wa(r, c) = cell.water_level;
                nu(r, c) = cell.nutrient_level;
            }
        }
    }
    py::dict out;
    out["x"] = x0;
    out["y"] = y0;
    out["water"] = water;
    out["nutrients"] = nutrients;
    return out;
}

// A read-only (rows, cols) NumPy view of one of a frame's arrays; the array
// keeps the frame alive, so no copy is made.
template <typename T>
py::array frame_array(const std::shared_ptr<const Frame>& f, const std::vector<T>& v) {
    auto* keep = new std::shared_ptr<const Frame>(f);
    py::capsule owner(keep, [](void* p) { delete static_cast<std::shared_ptr<const Frame>*>(p); });
    py::array_t<T> arr({static_cast<py::ssize_t>(f->rows), static_cast<py::ssize_t>(f->cols)},
                       v.data(), owner);
    arr.attr("setflags")(py::arg("write") = false);
    return std::move(arr);
}

py::dict action_dict(const QueuedAction& a) {
    static const char* kTypes[] = {"PlaceCell", "RemoveCell", "ToggleCell", "LaunchSeed"};
    py::dict d;
    d["type"] = kTypes[static_cast<int>(a.type)];
    if (a.type == ActionType::LaunchSeed && a.seed_params) {
        const auto& sp = *a.seed_params;
        d["recomb_method"] = static_cast<int>(sp.recomb_method);
        d["energy"] = sp.energy;
        d["water"] = sp.water;
        d["nutrients"] = sp.nutrients;
        d["launch_power"] = sp.launch_power;
        d["dx"] = sp.dx;
        d["dy"] = sp.dy;
        d["placement_mode"] = static_cast<int>(sp.placement_mode);
    } else {
        d["position"] = py::make_tuple(a.position.x, a.position.y);
        if (a.type == ActionType::PlaceCell) d["cell_type"] = static_cast<int>(a.cell_type);
        if (a.type == ActionType::ToggleCell) d["enabled"] = a.toggle_state;
    }
    return d;
}

py::dict trace_dict(const ExecutionTrace& t) {
    py::dict d;
    d["start_ip"] = t.start_ip;
    d["end_ip"] = t.end_ip;
    d["halted"] = t.halted;
    d["hit_instruction_limit"] = t.hit_instruction_limit;
    d["hit_oob_memory"] = t.hit_oob_memory;
    d["oob_count"] = t.oob_count;
    py::list actions;
    for (const auto& a : t.actions) actions.append(action_dict(a));
    d["actions"] = actions;
    py::list steps;
    for (const auto& step : t.steps) {
        py::dict s;
        s["ip"] = step.ip;
        s["opcode"] = step.opcode;
        s["next_ip"] = step.next_ip;
        s["args"] = py::bytes(reinterpret_cast<const char*>(step.args.data()), step.args.size());
        py::list reads;
        for (const auto& r : step.reads) reads.append(py::make_tuple(r.addr, r.value));
        s["reads"] = reads;
        py::list writes;
        for (const auto& w : step.writes) writes.append(py::make_tuple(w.addr, w.old_value, w.new_value));
        s["writes"] = writes;
        s["action"] = step.action < 0 ? py::object(py::none()) : py::object(py::int_(step.action));
        s["oob"] = step.oob;
        steps.append(s);
    }
    d["steps"] = steps;
    return d;
}

py::object plant_snapshot(const PlantSnapshot& s) {
    py::dict d;
    d["id"] = s.id;
    d["alive"] = s.alive;
    d["primary"] = py::make_tuple(s.primary.x, s.primary.y);
    d["age"] = s.age;
    d["energy"] = s.resources.energy;
    d["water"] = s.resources.water;
    d["nutrients"] = s.resources.nutrients;
    py::list cells;
    for (const auto& c : s.cells) {
        cells.append(py::make_tuple(static_cast<int>(c.type), c.position.x, c.position.y, c.enabled));
    }
    d["cells"] = cells;
    d["memory"] = py::bytes(reinterpret_cast<const char*>(s.memory.data()), s.memory.size());
    d["ip"] = s.ip;
    d["halted"] = s.halted;
    py::list trace;
    for (const auto& [ip, op] : s.trace) trace.append(py::make_tuple(ip, op));
    d["trace"] = trace;
    return std::move(d);
}

}  // namespace

PYBIND11_MODULE(_plantbraingrid, m) {
    m.doc() = "PlantBrainGrid simulation core";

    // GridCoord
    py::class_<GridCoord>(m, "GridCoord")
        .def(py::init<>())
        .def(py::init<int32_t, int32_t>())
        .def_readwrite("x", &GridCoord::x)
        .def_readwrite("y", &GridCoord::y)
        .def("__eq__", &GridCoord::operator==)
        .def("__repr__", [](const GridCoord& c) {
            return "GridCoord(" + std::to_string(c.x) + ", " + std::to_string(c.y) + ")";
        });

    // CellType
    py::enum_<CellType>(m, "CellType")
        .value("Empty", CellType::Empty)
        .value("Primary", CellType::Primary)
        .value("SmallLeaf", CellType::SmallLeaf)
        .value("BigLeaf", CellType::BigLeaf)
        .value("FiberRoot", CellType::FiberRoot)
        .value("TapRoot", CellType::TapRoot)
        .value("Anther", CellType::Anther)
        .value("Bark", CellType::Bark)
        .value("Thorn", CellType::Thorn)
        .value("FireStarter", CellType::FireStarter)
        .value("StoreEnergy", CellType::StoreEnergy)
        .value("StoreWater", CellType::StoreWater)
        .value("StoreNutrients", CellType::StoreNutrients)
        .value("Haustorium", CellType::Haustorium);

    // RecombinationMethod
    py::enum_<RecombinationMethod>(m, "RecombinationMethod")
        .value("Mother75", RecombinationMethod::Mother75)
        .value("Father75", RecombinationMethod::Father75)
        .value("RandomMix", RecombinationMethod::RandomMix)
        .value("Alternating", RecombinationMethod::Alternating);

    // SeasonDef
    py::class_<SeasonDef>(m, "SeasonDef")
        .def(py::init<>())
        .def_readwrite("name", &SeasonDef::name)
        .def_readwrite("start_tick", &SeasonDef::start_tick)
        .def_readwrite("light_mult", &SeasonDef::light_mult)
        .def_readwrite("water_mult", &SeasonDef::water_mult)
        .def_readwrite("nutrient_mult", &SeasonDef::nutrient_mult);

    // CellCosts
    py::class_<CellCosts>(m, "CellCosts")
        .def(py::init<>())
        .def_readwrite("build_energy", &CellCosts::build_energy)
        .def_readwrite("build_water", &CellCosts::build_water)
        .def_readwrite("build_nutrients", &CellCosts::build_nutrients)
        .def_readwrite("maintain_energy", &CellCosts::maintain_energy)
        .def_readwrite("maintain_water", &CellCosts::maintain_water)
        .def_readwrite("maintain_nutrients", &CellCosts::maintain_nutrients);

    // Config
    py::class_<Config>(m, "Config")
        .def(py::init<>())
        .def_readwrite("world_width", &Config::world_width)
        .def_readwrite("world_height", &Config::world_height)
        .def_readwrite("water_perlin_scale", &Config::water_perlin_scale)
        .def_readwrite("nutrient_perlin_scale", &Config::nutrient_perlin_scale)
        .def_readwrite("water_base", &Config::water_base)
        .def_readwrite("water_amplitude", &Config::water_amplitude)
        .def_readwrite("water_min", &Config::water_min)
        .def_readwrite("nutrient_base", &Config::nutrient_base)
        .def_readwrite("nutrient_amplitude", &Config::nutrient_amplitude)
        .def_readwrite("small_leaf_energy_rate", &Config::small_leaf_energy_rate)
        .def_readwrite("fiber_root_water_rate", &Config::fiber_root_water_rate)
        .def_readwrite("fiber_root_nutrient_rate", &Config::fiber_root_nutrient_rate)
        .def_readwrite("tap_root_water_rate", &Config::tap_root_water_rate)
        .def_readwrite("tap_root_nutrient_rate", &Config::tap_root_nutrient_rate)
        .def_readwrite("primary_water_rate", &Config::primary_water_rate)
        .def_readwrite("big_leaf_energy_rate", &Config::big_leaf_energy_rate)
        .def_readwrite("base_resource_cap", &Config::base_resource_cap)
        .def_readwrite("brain_size", &Config::brain_size)
        .def_readwrite("vision_radius", &Config::vision_radius)
        .def_readwrite("max_instructions_per_tick", &Config::max_instructions_per_tick)
        .def_readwrite("oob_memory_penalty", &Config::oob_memory_penalty)
        .def_readwrite("instruction_limit_penalty", &Config::instruction_limit_penalty)
        .def_readwrite("mutation_rate", &Config::mutation_rate)
        .def_readwrite("mutation_block_min_size", &Config::mutation_block_min_size)
        .def_readwrite("mutation_block_max_size", &Config::mutation_block_max_size)
        .def_readwrite("season_cycle_length", &Config::season_cycle_length)
        .def_readwrite("seasons", &Config::seasons)
        .def_readwrite("fire_spread_ticks", &Config::fire_spread_ticks)
        .def_readwrite("fire_destroy_ticks", &Config::fire_destroy_ticks)
        .def_readwrite("primary_costs", &Config::primary_costs)
        .def_readwrite("small_leaf_costs", &Config::small_leaf_costs)
        .def_readwrite("big_leaf_costs", &Config::big_leaf_costs)
        .def_readwrite("fiber_root_costs", &Config::fiber_root_costs)
        .def_readwrite("tap_root_costs", &Config::tap_root_costs)
        .def_readwrite("anther_costs", &Config::anther_costs)
        .def_readwrite("bark_costs", &Config::bark_costs)
        .def_readwrite("thorn_costs", &Config::thorn_costs)
        .def_readwrite("fire_starter_costs", &Config::fire_starter_costs)
        .def_readwrite("store_energy_costs", &Config::store_energy_costs)
        .def_readwrite("store_water_costs", &Config::store_water_costs)
        .def_readwrite("store_nutrients_costs", &Config::store_nutrients_costs)
        .def_readwrite("haustorium_costs", &Config::haustorium_costs)
        .def_readwrite("base_resource_cap", &Config::base_resource_cap)
        .def_readwrite("store_capacity_bonus", &Config::store_capacity_bonus)
        .def_readwrite("haustorium_steal_rate", &Config::haustorium_steal_rate)
        .def_readwrite("max_mate_distance", &Config::max_mate_distance)
        .def_readwrite("max_mate_search_radius", &Config::max_mate_search_radius)
        .def_readwrite("mate_distance_bias", &Config::mate_distance_bias)
        .def_readwrite("mate_selection_noise", &Config::mate_selection_noise)
        .def_readwrite("max_cell_age", &Config::max_cell_age)
        .def_readwrite("max_plant_age", &Config::max_plant_age);

    m.def("get_config", &get_config, py::return_value_policy::reference);
    m.def("prune_checkpoints", &prune_checkpoints, py::arg("directory"),
          py::arg("keep_recent") = kCheckpointKeepRecent,
          py::arg("keep_every") = kCheckpointKeepEvery,
          "Thin a sim_backup/ directory: keep the newest keep_recent saves and every "
          "save whose tick is a multiple of keep_every; delete the rest.");

    // Brains place cells at most this many tiles from the primary on each axis
    m.attr("MAX_CELL_OFFSET") = 31;

    // WorldCell
    py::class_<WorldCell>(m, "WorldCell")
        .def_readwrite("water_level", &WorldCell::water_level)
        .def_readwrite("nutrient_level", &WorldCell::nutrient_level)
        .def_readonly("fire_ticks", &WorldCell::fire_ticks)
        .def_readonly("plant_id", &WorldCell::plant_id)
        .def_readonly("cell_type", &WorldCell::cell_type)
        .def("is_on_fire", &WorldCell::is_on_fire)
        .def("is_occupied", &WorldCell::is_occupied);

    // World
    py::class_<World>(m, "World")
        .def(py::init<uint32_t, uint32_t, uint64_t>())
        .def("width", &World::width)
        .def("height", &World::height)
        .def("seed", &World::seed)
        .def("tick", &World::tick)
        .def("in_bounds", py::overload_cast<int32_t, int32_t>(&World::in_bounds, py::const_))
        .def("in_bounds", py::overload_cast<const GridCoord&>(&World::in_bounds, py::const_))
        .def("cell_at", py::overload_cast<int32_t, int32_t>(&World::cell_at),
             py::return_value_policy::reference)
        .def("cell_at", py::overload_cast<const GridCoord&>(&World::cell_at),
             py::return_value_policy::reference)
        .def("view", &world_view, py::arg("x"), py::arg("y"), py::arg("w"), py::arg("h"),
             "Copy a rectangle of the grid into NumPy arrays (dict of plant_id, "
             "cell_type, water, nutrients, fire_ticks, plus the clipped origin x, y)")
        .def("terrain_view", &terrain_view, py::arg("x"), py::arg("y"), py::arg("w"), py::arg("h"),
             "Water and nutrients in a rectangle as NumPy arrays. Terrain never "
             "changes, so this is safe while a SimRunner is running.")
        .def("current_light_multiplier", &World::current_light_multiplier)
        .def("current_water_multiplier", &World::current_water_multiplier)
        .def("current_nutrient_multiplier", &World::current_nutrient_multiplier)
        .def("current_season_index", &World::current_season_index)
        .def("ignite", &World::ignite)
        .def("advance_tick", &World::advance_tick)
        .def("regenerate_terrain", &World::regenerate_terrain);

    // Resources
    py::class_<Resources>(m, "Resources")
        .def(py::init<>())
        .def(py::init<float, float, float>())
        .def_readwrite("energy", &Resources::energy)
        .def_readwrite("water", &Resources::water)
        .def_readwrite("nutrients", &Resources::nutrients);

    // PlantCell
    py::class_<PlantCell>(m, "PlantCell")
        .def_readonly("type", &PlantCell::type)
        .def_readonly("position", &PlantCell::position)
        .def_readonly("enabled", &PlantCell::enabled)
        .def_readonly("plant_id", &PlantCell::plant_id)
        .def("is_anther", &PlantCell::is_anther)
        .def("is_leaf", &PlantCell::is_leaf);

    // Brain (partial exposure for inspection)
    py::class_<Brain>(m, "Brain")
        .def("read", &Brain::read)
        .def("write", &Brain::write)
        .def("size", &Brain::size)
        .def("ip", &Brain::ip)
        .def("is_halted", &Brain::is_halted)
        .def("enable_tracing", &Brain::enable_tracing)
        .def("last_trace", [](const Brain& b) -> py::object {
            const auto& trace = b.last_trace();
            if (!trace.has_value()) return py::none();
            return trace_dict(*trace);
        }, "Dict describing the last execute_tick while tracing was enabled "
           "(steps with args, reads, writes, next_ip and queued action; "
           "start_ip, end_ip, halted, actions, limit and OOB flags), or None")
        .def("last_skipped_instructions", &Brain::last_skipped_instructions)
        .def("last_register", &Brain::last_register)
        .def("enable_coverage", &Brain::enable_coverage, py::arg("enable") = true,
             "Count code fetches per memory address (opcodes and their arguments) "
             "from now on. Observation only.")
        .def("coverage_enabled", &Brain::coverage_enabled)
        .def("coverage", [](const Brain& b) {
            const auto& c = b.coverage();
            py::array_t<uint32_t> out(py::array::ShapeContainer{static_cast<py::ssize_t>(c.size())});
            std::copy(c.begin(), c.end(), out.mutable_data());
            return out;
        }, "Code fetches per memory address since coverage was enabled (empty if off)")
        .def("memory", [](const Brain& b) {
            return py::bytes(reinterpret_cast<const char*>(b.memory().data()), b.memory().size());
        })
        .def("inactive_memory", [](const Brain& b) {
            return py::bytes(reinterpret_cast<const char*>(b.inactive_memory().data()), b.inactive_memory().size());
        });

    // Plant
    py::class_<Plant>(m, "Plant")
        .def(py::init<uint64_t, const GridCoord&, const std::vector<uint8_t>&>())
        .def("id", &Plant::id)
        .def("primary_position", &Plant::primary_position)
        .def("is_alive", &Plant::is_alive)
        .def("age", &Plant::age)
        .def("cell_count", &Plant::cell_count)
        .def("resources", py::overload_cast<>(&Plant::resources),
             py::return_value_policy::reference)
        .def("brain", py::overload_cast<>(&Plant::brain),
             py::return_value_policy::reference)
        .def("cells", &Plant::cells, py::return_value_policy::reference)
        .def("can_place_cell", &Plant::can_place_cell)
        .def("place_cell", &Plant::place_cell)
        .def("remove_cell", &Plant::remove_cell)
        .def("toggle_cell", &Plant::toggle_cell)
        .def("kill", &Plant::kill);

    // Seed
    py::class_<Seed>(m, "Seed")
        .def(py::init<>())
        .def_readwrite("genome", &Seed::genome)
        .def_readwrite("inactive_genome", &Seed::inactive_genome)
        .def_readwrite("energy", &Seed::energy)
        .def_readwrite("water", &Seed::water)
        .def_readwrite("nutrients", &Seed::nutrients)
        .def_readwrite("position", &Seed::position)
        .def_property("velocity",
            [](const Seed& s) { return std::make_pair(s.velocity.x, s.velocity.y); },
            [](Seed& s, std::pair<float,float> v) { s.velocity.x = v.first; s.velocity.y = v.second; }
        )
        .def_readwrite("in_flight", &Seed::in_flight)
        .def_readwrite("flight_ticks_remaining", &Seed::flight_ticks_remaining)
        .def_readwrite("mother_id", &Seed::mother_id)
        .def_readwrite("father_id", &Seed::father_id);

    // TickStats
    py::class_<TickStats>(m, "TickStats")
        .def(py::init<>())
        .def_readonly("tick", &TickStats::tick)
        .def_readonly("plant_count", &TickStats::plant_count)
        .def_readonly("seed_count", &TickStats::seed_count)
        .def_readonly("cells_placed", &TickStats::cells_placed)
        .def_readonly("cells_removed", &TickStats::cells_removed)
        .def_readonly("placements_cancelled", &TickStats::placements_cancelled)
        .def_readonly("seeds_launched", &TickStats::seeds_launched)
        .def_readonly("seeds_discarded", &TickStats::seeds_discarded)
        .def_readonly("seeds_germinated", &TickStats::seeds_germinated)
        .def_readonly("plants_died", &TickStats::plants_died);

    // Simulation
    py::class_<Simulation>(m, "Simulation")
        .def(py::init<uint32_t, uint32_t, uint64_t>())
        .def("world", py::overload_cast<>(&Simulation::world),
             py::return_value_policy::reference)
        .def("plants", &Simulation::plants, py::return_value_policy::reference)
        .def("seeds", &Simulation::seeds, py::return_value_policy::reference)
        .def("tick", &Simulation::tick)
        .def("add_plant", &Simulation::add_plant, py::return_value_policy::reference,
             py::arg("pos"), py::arg("genome"), py::arg("inactive_genome") = std::vector<uint8_t>())
        .def("find_plant", py::overload_cast<uint64_t>(&Simulation::find_plant),
             py::return_value_policy::reference)
        .def("remove_dead_plants", &Simulation::remove_dead_plants)
        .def("add_seed", &Simulation::add_seed)
        .def("update_seeds", &Simulation::update_seeds)
        .def("germinate_seeds", &Simulation::germinate_seeds)
        // The tick runs without the GIL; callbacks take it back to call Python.
        .def("advance_tick", &Simulation::advance_tick, py::call_guard<py::gil_scoped_release>())
        .def("run", &Simulation::run, py::call_guard<py::gil_scoped_release>())
        .def("plant_count", [](const Simulation& sim) { return sim.plants().size(); })
        .def("seed_count", [](const Simulation& sim) { return sim.seeds().size(); })
        .def("plants_in_rect",
             [](const Simulation& sim, int32_t x0, int32_t y0, int32_t x1, int32_t y1) {
                 py::list out;
                 for (const Plant& p : sim.plants()) {
                     const GridCoord& pos = p.primary_position();
                     if (pos.x >= x0 && pos.x < x1 && pos.y >= y0 && pos.y < y1) {
                         out.append(py::cast(&p, py::return_value_policy::reference));
                     }
                 }
                 return out;
             },
             py::arg("x0"), py::arg("y0"), py::arg("x1"), py::arg("y1"),
             "Plants whose primary cell lies in [x0, x1) x [y0, y1). A plant's "
             "cells lie within MAX_CELL_OFFSET of its primary.")
        .def("set_thread_count", &Simulation::set_thread_count)
        .def("thread_count", &Simulation::thread_count)
        .def("state_hash", &Simulation::state_hash)
        .def("enable_cell_action_log", &Simulation::enable_cell_action_log,
             py::arg("enable") = true,
             "Record every cell placement, removal and toggle brains attempt (see "
             "take_cell_action_log). Observation only: results are identical with it on or off.")
        .def("cell_action_log_enabled", &Simulation::cell_action_log_enabled)
        .def("take_cell_action_log", [](Simulation& sim) {
            const std::vector<CellActionRecord> log = sim.take_cell_action_log();
            const py::array::ShapeContainer shape{static_cast<py::ssize_t>(log.size())};
            py::array_t<uint64_t> tick(shape), plant_id(shape);
            py::array_t<uint8_t> kind(shape), type(shape), outcome(shape);
            py::array_t<int8_t> dx(shape), dy(shape);
            py::array_t<bool> adjacent(shape), state(shape);
            auto t = tick.mutable_unchecked<1>();
            auto id = plant_id.mutable_unchecked<1>();
            auto k = kind.mutable_unchecked<1>();
            auto x = dx.mutable_unchecked<1>();
            auto y = dy.mutable_unchecked<1>();
            auto ty = type.mutable_unchecked<1>();
            auto oc = outcome.mutable_unchecked<1>();
            auto adj = adjacent.mutable_unchecked<1>();
            auto stt = state.mutable_unchecked<1>();
            for (py::ssize_t i = 0; i < static_cast<py::ssize_t>(log.size()); ++i) {
                const CellActionRecord& r = log[static_cast<size_t>(i)];
                t(i) = r.tick;
                id(i) = r.plant_id;
                k(i) = static_cast<uint8_t>(r.kind);
                x(i) = r.dx;
                y(i) = r.dy;
                ty(i) = static_cast<uint8_t>(r.type);
                oc(i) = static_cast<uint8_t>(r.outcome);
                adj(i) = r.adjacent;
                stt(i) = r.state;
            }
            py::dict out;
            out["tick"] = tick;
            out["plant_id"] = plant_id;
            out["kind"] = kind;
            out["dx"] = dx;
            out["dy"] = dy;
            out["cell_type"] = type;
            out["outcome"] = outcome;
            out["adjacent"] = adjacent;
            out["state"] = state;
            return out;
        }, "Cell actions since the last call, as NumPy arrays: tick, plant_id, kind "
           "(0 place, 1 remove, 2 toggle), dx, dy (relative to the primary cell), "
           "cell_type (requested type for a place, the target cell's for remove/toggle), "
           "outcome (0 placed, 1 conflict, 2 own cell, 3 rejected, 4 out of bounds, "
           "5 removed, 6 no cell, 7 switched, 8 already set), adjacent (place target "
           "touched the body), state (toggle: requested enabled state).")
        .def("phase_timings", [](const Simulation& sim) {
            py::dict out;
            const PhaseTimings& t = sim.phase_timings();
            for (size_t i = 0; i < kNumTickPhases; ++i) {
                out[tick_phase_name(static_cast<TickPhase>(i))] = t.ms[i];
            }
            out["ticks"] = t.ticks;
            return out;
        }, "Milliseconds per tick phase accumulated since the last reset")
        .def("reset_phase_timings", &Simulation::reset_phase_timings)
        .def("save_state", &Simulation::save_state)
        .def("load_state", &Simulation::load_state)
        .def("enable_auto_spawn", &Simulation::enable_auto_spawn,
             py::arg("enable"),
             py::arg("min_population") = 10,
             py::arg("energy") = 100.0f,
             py::arg("water") = 50.0f,
             py::arg("nutrients") = 30.0f)
        .def_property_readonly("auto_spawn_enabled", &Simulation::auto_spawn_enabled)
        .def_property_readonly("auto_spawn_min_population", &Simulation::auto_spawn_min_population)
        .def("on_plant_death", [](Simulation& sim, py::function callback) {
            sim.on_plant_death([callback](const Plant& p) {
                py::gil_scoped_acquire gil;
                callback(&p);
            });
        })
        .def("on_plant_birth", [](Simulation& sim, py::function callback) {
            sim.on_plant_birth([callback](const Plant& p) {
                py::gil_scoped_acquire gil;
                callback(&p);
            });
        })
        .def("on_seed_launch", [](Simulation& sim, py::function callback) {
            sim.on_seed_launch([callback](const Seed& s) {
                py::gil_scoped_acquire gil;
                callback(&s);
            });
        });

    // Frame: an immutable picture published by SimRunner
    py::class_<Frame, std::shared_ptr<Frame>>(m, "Frame",
        "Immutable picture of a running simulation: the viewport's grid as "
        "read-only NumPy arrays, summary stats and the selected plant.")
        .def_readonly("sequence", &Frame::sequence)
        .def_readonly("tick", &Frame::tick)
        .def_readonly("plant_count", &Frame::plant_count)
        .def_readonly("seed_count", &Frame::seed_count)
        .def_readonly("season_index", &Frame::season_index)
        .def_readonly("last_stats", &Frame::last_stats)
        .def_readonly("ticks_per_second", &Frame::ticks_per_second)
        .def_readonly("paused", &Frame::paused)
        .def_readonly("x", &Frame::x)
        .def_readonly("y", &Frame::y)
        .def_readonly("width", &Frame::width)
        .def_readonly("height", &Frame::height)
        .def_readonly("stride", &Frame::stride)
        .def_readonly("error", &Frame::error)
        .def_property_readonly("plant_id", [](const std::shared_ptr<Frame>& f) {
            return frame_array<uint64_t>(f, f->plant_id); })
        .def_property_readonly("cell_type", [](const std::shared_ptr<Frame>& f) {
            return frame_array<uint8_t>(f, f->cell_type); })
        .def_property_readonly("fire_ticks", [](const std::shared_ptr<Frame>& f) {
            return frame_array<uint16_t>(f, f->fire_ticks); })
        .def_property_readonly("selected", [](const Frame& f) -> py::object {
            return f.selected ? plant_snapshot(*f.selected) : py::none(); },
            "Dict describing the selected plant (id, alive, primary, age, energy, water, "
            "nutrients, cells [(type, x, y, enabled)], memory, ip, halted, trace "
            "[(ip, opcode)]), or None");

    // SimRunner: ticks a Simulation on its own C++ thread
    py::class_<SimRunner>(m, "SimRunner",
        "Runs a Simulation on its own thread, with no GIL. While it is started, "
        "read the simulation only through latest_frame() (and World.terrain_view).")
        .def(py::init<Simulation&>(), py::keep_alive<1, 2>())
        .def("start", &SimRunner::start)
        .def("stop", &SimRunner::stop, py::call_guard<py::gil_scoped_release>())
        .def("running", &SimRunner::running)
        .def("set_paused", &SimRunner::set_paused)
        .def("paused", &SimRunner::paused)
        .def("step", &SimRunner::step, py::arg("ticks") = 1)
        .def("set_max_ticks_per_second", &SimRunner::set_max_ticks_per_second)
        .def("set_frame_interval", &SimRunner::set_frame_interval)
        .def("set_viewport", &SimRunner::set_viewport, py::arg("x"), py::arg("y"),
             py::arg("width"), py::arg("height"), py::arg("stride") = 1)
        .def("set_selected", &SimRunner::set_selected)
        .def("set_autosave", &SimRunner::set_autosave)
        .def("latest_frame", [](SimRunner& r) {
            return std::const_pointer_cast<Frame>(r.latest_frame()); })
        .def("wait_for_tick", &SimRunner::wait_for_tick, py::arg("tick"), py::arg("timeout"),
             py::call_guard<py::gil_scoped_release>());

    // ResourceSystem (static methods)
    py::class_<ResourceSystem>(m, "ResourceSystem")
        .def_static("process_tick", &ResourceSystem::process_tick)
        .def_static("calculate_leaf_energy", &ResourceSystem::calculate_leaf_energy)
        .def_static("calculate_root_water", &ResourceSystem::calculate_root_water)
        .def_static("calculate_root_nutrients", &ResourceSystem::calculate_root_nutrients)
        .def_static("calculate_maintenance", &ResourceSystem::calculate_maintenance);

    // ResourceTickResult
    py::class_<ResourceTickResult>(m, "ResourceTickResult")
        .def(py::init<>())
        .def_readonly("energy_generated", &ResourceTickResult::energy_generated)
        .def_readonly("water_extracted", &ResourceTickResult::water_extracted)
        .def_readonly("nutrients_extracted", &ResourceTickResult::nutrients_extracted)
        .def_readonly("energy_maintenance", &ResourceTickResult::energy_maintenance)
        .def_readonly("water_maintenance", &ResourceTickResult::water_maintenance)
        .def_readonly("nutrients_maintenance", &ResourceTickResult::nutrients_maintenance)
        .def_readonly("net_energy", &ResourceTickResult::net_energy)
        .def_readonly("net_water", &ResourceTickResult::net_water)
        .def_readonly("net_nutrients", &ResourceTickResult::net_nutrients);
}
