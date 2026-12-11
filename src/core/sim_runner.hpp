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

// Optional per-tile layers a viewer can ask a SimRunner to put in its frames
// (SimRunner::set_layers). Each costs one parallel copy per published frame
// while requested and nothing otherwise.
enum FrameLayer : uint32_t {
    kFrameWater = 1u << 0,      // soil water stock
    kFrameNutrients = 1u << 1,  // soil nutrient stock
    kFrameLight = 1u << 2,      // shade map: raw points and light 0..1 (World::copy_shade_view)
};

// The soil and shade of one tile, read at the frame's tick (SimRunner::set_probe)
struct TileProbe {
    bool valid = false;  // false: no probe requested, or off the map
    int32_t x = 0, y = 0;
    uint64_t plant_id = 0;
    uint8_t cell_type = 0;  // 0 (Empty) on unoccupied tiles
    float water = 0.0f, nutrients = 0.0f;              // stock
    float water_supply = 0.0f, nutrient_supply = 0.0f;  // per tick, before the season
    uint16_t shade = 0;          // shade points on the tile (every leaf's, own included)
    float light = 0.0f;          // SmallLeaf efficiency at that shade, 0..1, before the season
    float big_leaf_light = 0.0f; // BigLeaf efficiency at that shade
};

// An immutable picture of the simulation, published by SimRunner. Holds the
// grid inside the requested viewport (row-major, width x height), the
// requested layers and summary statistics. Viewers read frames only, never
// the simulation itself.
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
    TileArray<uint64_t> plant_id;
    TileArray<uint8_t> cell_type;                 // 0 (Empty) on unoccupied tiles
    TileArray<uint16_t> fire_ticks;
    // Requested layers (FrameLayer bits); each array has rows x cols
    // elements when its bit is set and is empty otherwise
    uint32_t layers = 0;
    TileArray<float> water;       // soil stock
    TileArray<float> nutrients;
    // kFrameLight: shade points per tile, and light = what a new SmallLeaf of
    // a new plant would get there (0..1, before the season multiplier)
    TileArray<uint16_t> shade;
    TileArray<float> light;
    TileProbe probe;

    std::optional<PlantSnapshot> selected;
    std::string error;           // set if a tick threw; the runner then pauses
};

// Checkpoint retention for a directory of <tick, 16 digits> saves: keeps the
// newest `keep_recent` and every checkpoint whose tick is a multiple of
// `keep_every` (0 = none), deletes the rest. Also deletes empty files and
// stale hidden .tmp files left by interrupted saves. Returns the number deleted.
inline constexpr size_t kCheckpointKeepRecent = 20;
// Every 250k ticks (owner's decision, was 500k), the interval big_sim.sh
// saves at, so a big_sim run keeps every checkpoint (one per 250k ticks,
// each at the end of winter): about 40 MB per million ticks on 350 x 350
inline constexpr uint64_t kCheckpointKeepEvery = 250000;
size_t prune_checkpoints(const std::string& directory,
                         size_t keep_recent = kCheckpointKeepRecent,
                         uint64_t keep_every = kCheckpointKeepEvery);

// Runs a Simulation on its own thread, decoupled from any viewer.
//
// The runner thread is the only thread that touches the simulation while the
// runner is started. Everything else talks to it through thread-safe setters
// (pause, step, speed, viewport, selection, autosave) and reads the latest
// Frame, which is swapped in atomically. Publishing a frame costs the sim
// thread one parallel copy of the viewport (and of each requested layer),
// and happens at most once per frame interval and only after the previous
// frame has been fetched, so a slow or absent viewer never slows the
// simulation down, and the simulation never makes the viewer wait.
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
    // FrameLayer bits to add to every frame (default 0: none)
    void set_layers(uint32_t layers);
    // Report the soil and light of tile (x, y) in every frame (Frame::probe);
    // x or y < 0 = off
    void set_probe(int32_t x, int32_t y);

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
        uint32_t layers = 0;
        int32_t probe_x = -1, probe_y = -1;
        uint64_t autosave_every = 0;
        std::string autosave_dir;
        bool dirty = true;  // viewer-visible settings changed; publish
    };

    // Frames are recycled: one whose last reference is dropped (by the
    // viewer or the runner) goes back to this pool, so steady-state frames
    // allocate no tile arrays. Shared with the frames' deleters, which may
    // outlive the runner.
    struct FramePool {
        std::mutex mutex;
        std::vector<std::unique_ptr<Frame>> free;
    };
    std::shared_ptr<Frame> acquire_frame();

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

    std::shared_ptr<FramePool> frame_pool_ = std::make_shared<FramePool>();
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
