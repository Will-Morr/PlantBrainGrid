#pragma once

#include "core/simulation.hpp"

#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <vector>

namespace pbg {

// What a viewer needs about the selected plant, copied out of the simulation.
struct PlantSnapshot {
    uint64_t id = 0;
    bool alive = false;
    GridCoord primary;
    uint64_t age = 0;
    Resources resources;
    std::vector<PlantCell> cells;
    std::vector<uint8_t> memory;
    uint16_t ip = 0;
    bool halted = false;
    // Recently executed instructions (ip, opcode), oldest first, across ticks
    std::vector<std::pair<uint16_t, uint8_t>> trace;
};

// An immutable picture of the simulation, published by SimRunner. Holds the
// grid inside the requested viewport (row-major, width x height) and summary
// statistics. Viewers read frames only, never the simulation itself.
struct Frame {
    uint64_t sequence = 0;       // increases with every published frame
    uint64_t tick = 0;
    size_t plant_count = 0;
    size_t seed_count = 0;
    size_t season_index = 0;
    TickStats last_stats;
    double ticks_per_second = 0.0;
    bool paused = false;

    int32_t x = 0, y = 0, width = 0, height = 0;  // viewport, clipped to the world
    // Every `stride`-th tile on each axis is copied, starting at (x, y); the
    // arrays are rows x cols = ceil(height/stride) x ceil(width/stride).
    int32_t stride = 1;
    int32_t rows = 0, cols = 0;
    std::vector<uint64_t> plant_id;
    std::vector<uint8_t> cell_type;               // 0 (Empty) on unoccupied tiles
    std::vector<uint16_t> fire_ticks;

    std::optional<PlantSnapshot> selected;
    std::string error;           // set if a tick threw; the runner then pauses
};

// Checkpoint retention for a directory of <tick, 16 digits> saves: keeps the
// newest `keep_recent` and every checkpoint whose tick is a multiple of
// `keep_every` (0 = none), deletes the rest. Also deletes empty files and
// stale hidden .tmp files left by interrupted saves. Returns the number deleted.
inline constexpr size_t kCheckpointKeepRecent = 20;
inline constexpr uint64_t kCheckpointKeepEvery = 500000;
size_t prune_checkpoints(const std::string& directory,
                         size_t keep_recent = kCheckpointKeepRecent,
                         uint64_t keep_every = kCheckpointKeepEvery);

// Runs a Simulation on its own thread, decoupled from any viewer.
//
// The runner thread is the only thread that touches the simulation while the
// runner is started. Everything else talks to it through thread-safe setters
// (pause, step, speed, viewport, selection, autosave) and reads the latest
// Frame, which is swapped in atomically. Publishing a frame costs the sim
// thread one parallel copy of the viewport, and happens at most once per
// frame interval and only after the previous frame has been fetched, so a
// slow or absent viewer never slows the simulation down, and the simulation
// never makes the viewer wait.
class SimRunner {
public:
    explicit SimRunner(Simulation& sim);
    ~SimRunner();

    SimRunner(const SimRunner&) = delete;
    SimRunner& operator=(const SimRunner&) = delete;

    void start();
    void stop();  // waits for the current tick to finish
    bool running() const;

    void set_paused(bool paused);
    bool paused() const;
    void step(uint64_t ticks = 1);  // run this many ticks while paused

    // 0 = as fast as possible
    void set_max_ticks_per_second(double tps);
    // Minimum time between published frames (default 1/120 s)
    void set_frame_interval(double seconds);

    // stride > 1 samples every stride-th tile, for views where a tile is
    // smaller than a screen pixel
    void set_viewport(int32_t x, int32_t y, int32_t width, int32_t height, int32_t stride = 1);
    void set_selected(uint64_t plant_id);  // 0 = none

    // Save every `every` ticks to directory/<tick, 16 digits> (0 = off), then
    // thin old saves with prune_checkpoints()
    void set_autosave(uint64_t every, const std::string& directory);

    // Latest frame (never null after start). Marks it as consumed, which lets
    // the runner publish the next one.
    std::shared_ptr<const Frame> latest_frame();

    // Blocks until the simulation reaches `tick` or the timeout passes.
    bool wait_for_tick(uint64_t tick, double timeout_seconds);

private:
    struct Control {
        bool stop = false;
        bool paused = false;
        uint64_t steps = 0;
        double max_tps = 0.0;
        double frame_interval = 1.0 / 120.0;
        int32_t vx = 0, vy = 0, vw = 0, vh = 0, vstride = 1;
        uint64_t selected = 0;
        uint64_t autosave_every = 0;
        std::string autosave_dir;
        bool dirty = true;  // viewer-visible settings changed; publish
    };

    void loop();
    void publish(const Control& c, const TickStats& last, double tps);
    void follow_selection(uint64_t selected);
    void record_trace();

    Simulation& sim_;
    std::thread thread_;

    mutable std::mutex mutex_;
    std::condition_variable cv_;
    Control control_;
    uint64_t tick_ = 0;  // mirrors sim_.tick() for wait_for_tick

    std::mutex frame_mutex_;
    std::shared_ptr<const Frame> frame_;
    bool frame_consumed_ = true;

    // Runner-thread state
    uint64_t traced_id_ = 0;
    std::vector<std::pair<uint16_t, uint8_t>> trace_;
    uint64_t sequence_ = 0;
    std::string error_;
};

}  // namespace pbg
