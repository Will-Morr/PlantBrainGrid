#include "core/sim_runner.hpp"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <filesystem>
#include <vector>

namespace pbg {

namespace {
using Clock = std::chrono::steady_clock;
constexpr size_t kTraceHistory = 200;
}  // namespace

size_t prune_checkpoints(const std::string& directory, size_t keep_recent, uint64_t keep_every) {
    namespace fs = std::filesystem;
    std::error_code ec;
    std::vector<std::pair<uint64_t, fs::path>> saves;
    size_t removed = 0;
    for (const auto& entry : fs::directory_iterator(directory, ec)) {
        if (!entry.is_regular_file(ec)) continue;
        const std::string name = entry.path().filename().string();
        if (name.empty() || name.front() == '.') {
            // A temp file from an interrupted save; a live one is younger than a minute
            const bool stale = name.size() > 4 && name.compare(name.size() - 4, 4, ".tmp") == 0 &&
                fs::file_time_type::clock::now() - entry.last_write_time(ec) > std::chrono::minutes(1);
            if (stale && fs::remove(entry.path(), ec)) ++removed;
            continue;
        }
        if (name.find_first_not_of("0123456789") != std::string::npos) continue;
        if (entry.file_size(ec) == 0) {
            if (fs::remove(entry.path(), ec)) ++removed;
            continue;
        }
        saves.emplace_back(std::stoull(name), entry.path());
    }
    if (saves.size() <= keep_recent) return removed;
    std::sort(saves.begin(), saves.end());
    for (size_t i = 0; i + keep_recent < saves.size(); ++i) {
        if (keep_every > 0 && saves[i].first % keep_every == 0) continue;
        if (fs::remove(saves[i].second, ec)) ++removed;
    }
    return removed;
}

SimRunner::SimRunner(Simulation& sim) : sim_(sim), tick_(sim.tick()) {}

SimRunner::~SimRunner() { stop(); }

void SimRunner::start() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (thread_.joinable()) return;
    control_.stop = false;
    control_.dirty = true;
    error_.clear();
    thread_ = std::thread([this] { loop(); });
}

void SimRunner::stop() {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!thread_.joinable()) return;
        control_.stop = true;
    }
    cv_.notify_all();
    thread_.join();
    // Leave the plant we traced as we found it
    if (traced_id_ != 0) {
        if (Plant* p = sim_.find_plant(traced_id_)) p->brain().enable_tracing(false);
        traced_id_ = 0;
    }
}

bool SimRunner::running() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return thread_.joinable() && !control_.stop;
}

void SimRunner::set_paused(bool paused) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        control_.paused = paused;
        control_.dirty = true;
    }
    cv_.notify_all();
}

bool SimRunner::paused() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return control_.paused;
}

void SimRunner::step(uint64_t ticks) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        control_.steps += ticks;
    }
    cv_.notify_all();
}

void SimRunner::set_max_ticks_per_second(double tps) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        control_.max_tps = std::max(0.0, tps);
    }
    cv_.notify_all();
}

void SimRunner::set_frame_interval(double seconds) {
    std::lock_guard<std::mutex> lock(mutex_);
    control_.frame_interval = std::max(0.0, seconds);
}

void SimRunner::set_viewport(int32_t x, int32_t y, int32_t width, int32_t height, int32_t stride) {
    stride = std::max(1, stride);
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (x == control_.vx && y == control_.vy && width == control_.vw &&
            height == control_.vh && stride == control_.vstride) return;
        control_.vx = x;
        control_.vy = y;
        control_.vw = width;
        control_.vh = height;
        control_.vstride = stride;
        control_.dirty = true;
    }
    cv_.notify_all();
}

void SimRunner::set_selected(uint64_t plant_id) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (plant_id == control_.selected) return;
        control_.selected = plant_id;
        control_.dirty = true;
    }
    cv_.notify_all();
}

void SimRunner::set_autosave(uint64_t every, const std::string& directory) {
    std::lock_guard<std::mutex> lock(mutex_);
    control_.autosave_every = every;
    control_.autosave_dir = directory;
}

std::shared_ptr<const Frame> SimRunner::latest_frame() {
    std::shared_ptr<const Frame> f;
    {
        std::lock_guard<std::mutex> lock(frame_mutex_);
        f = frame_;
        frame_consumed_ = true;
    }
    // A paused runner waits for this to publish again
    cv_.notify_all();
    return f;
}

bool SimRunner::wait_for_tick(uint64_t tick, double timeout_seconds) {
    std::unique_lock<std::mutex> lock(mutex_);
    return cv_.wait_for(lock, std::chrono::duration<double>(timeout_seconds),
                        [&] { return tick_ >= tick || !error_.empty(); }) && tick_ >= tick;
}

void SimRunner::follow_selection(uint64_t selected) {
    if (selected == traced_id_) return;
    if (traced_id_ != 0) {
        if (Plant* p = sim_.find_plant(traced_id_)) p->brain().enable_tracing(false);
    }
    trace_.clear();
    traced_id_ = selected;
    if (traced_id_ != 0) {
        if (Plant* p = sim_.find_plant(traced_id_)) p->brain().enable_tracing(true);
    }
}

void SimRunner::record_trace() {
    if (traced_id_ == 0) return;
    const Plant* p = sim_.find_plant(traced_id_);
    if (!p || !p->brain().last_trace()) return;
    for (const auto& step : p->brain().last_trace()->steps) {
        trace_.emplace_back(step.ip, step.opcode);
    }
    if (trace_.size() > kTraceHistory) {
        trace_.erase(trace_.begin(), trace_.end() - static_cast<std::ptrdiff_t>(kTraceHistory));
    }
}

void SimRunner::publish(const Control& c, const TickStats& last, double tps) {
    auto f = std::make_shared<Frame>();
    f->sequence = ++sequence_;
    f->tick = sim_.tick();
    f->plant_count = sim_.plants().size();
    f->seed_count = sim_.seeds().size();
    f->season_index = sim_.world().current_season_index();
    f->last_stats = last;
    f->ticks_per_second = tps;
    f->paused = c.paused && c.steps == 0;
    f->error = error_;

    const int32_t w = static_cast<int32_t>(sim_.world().width());
    const int32_t h = static_cast<int32_t>(sim_.world().height());
    const int32_t x0 = std::clamp(c.vx, 0, w), y0 = std::clamp(c.vy, 0, h);
    const int32_t x1 = std::clamp(c.vx + std::max(c.vw, 0), x0, w);
    const int32_t y1 = std::clamp(c.vy + std::max(c.vh, 0), y0, h);
    f->x = x0;
    f->y = y0;
    f->width = x1 - x0;
    f->height = y1 - y0;
    f->stride = c.vstride;
    f->cols = (f->width + f->stride - 1) / f->stride;
    f->rows = (f->height + f->stride - 1) / f->stride;
    const size_t n = static_cast<size_t>(f->rows) * static_cast<size_t>(f->cols);
    f->plant_id.resize(n);
    f->cell_type.resize(n);
    f->fire_ticks.resize(n);
    sim_.copy_view(x0, y0, x1, y1, f->stride,
                   f->plant_id.data(), f->cell_type.data(), f->fire_ticks.data());

    if (traced_id_ != 0) {
        PlantSnapshot s;
        s.id = traced_id_;
        if (const Plant* p = sim_.find_plant(traced_id_)) {
            s.alive = p->is_alive();
            s.primary = p->primary_position();
            s.age = p->age();
            s.resources = p->resources();
            s.cells = p->cells();
            s.memory = p->brain().memory();
            s.ip = p->brain().ip();
            s.halted = p->brain().is_halted();
        }
        s.trace = trace_;
        f->selected = std::move(s);
    }

    std::lock_guard<std::mutex> lock(frame_mutex_);
    frame_ = std::move(f);
    frame_consumed_ = false;
}

void SimRunner::loop() {
    TickStats last;
    last.tick = sim_.tick();
    double tps = 0.0;
    uint64_t ticks_in_window = 0;
    auto window_start = Clock::now();
    auto last_publish = Clock::time_point{};
    auto next_tick_at = Clock::now();
    bool pending = true;  // something the viewer has not seen yet

    auto frame_wanted = [&] {
        std::lock_guard<std::mutex> fl(frame_mutex_);
        return frame_consumed_ || !frame_;
    };

    while (true) {
        Control c;
        bool do_tick = false;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            // Sleep while paused with nothing to do or show
            auto idle = [&] {
                const bool can_tick = !control_.paused || control_.steps > 0;
                return !control_.stop && !can_tick &&
                       !((control_.dirty || pending) && frame_wanted());
            };
            while (idle()) cv_.wait_for(lock, std::chrono::milliseconds(50));
            if (control_.stop) break;

            // With a speed cap, wait for the next tick slot (a settings
            // change wakes us early so it can be shown)
            const bool can_tick = !control_.paused || control_.steps > 0;
            if (can_tick && control_.max_tps > 0.0) {
                cv_.wait_until(lock, next_tick_at, [&] { return control_.stop || control_.dirty; });
                if (control_.stop) break;
            }
            do_tick = (!control_.paused || control_.steps > 0) &&
                      (control_.max_tps <= 0.0 || Clock::now() >= next_tick_at);
            if (do_tick && control_.paused) --control_.steps;
            if (control_.dirty) pending = true;
            control_.dirty = false;
            c = control_;
        }

        follow_selection(c.selected);

        if (do_tick && error_.empty()) {
            try {
                last = sim_.advance_tick();
            } catch (const std::exception& e) {
                error_ = e.what();
            } catch (...) {
                error_ = "unknown error in advance_tick";
            }
            if (!error_.empty()) {
                std::lock_guard<std::mutex> lock(mutex_);
                control_.paused = true;
                control_.steps = 0;
                c.paused = true;
                c.steps = 0;
            }
            record_trace();
            {
                std::lock_guard<std::mutex> lock(mutex_);
                tick_ = sim_.tick();
            }
            cv_.notify_all();
            pending = true;

            if (c.autosave_every > 0 && sim_.tick() % c.autosave_every == 0) {
                std::error_code ec;
                std::filesystem::create_directories(c.autosave_dir, ec);
                char name[32];
                std::snprintf(name, sizeof(name), "%016llu",
                              static_cast<unsigned long long>(sim_.tick()));
                if (sim_.save_state((std::filesystem::path(c.autosave_dir) / name).string())) {
                    prune_checkpoints(c.autosave_dir);
                }
            }

            ++ticks_in_window;
            const auto now = Clock::now();
            const double elapsed = std::chrono::duration<double>(now - window_start).count();
            if (elapsed >= 0.5) {
                tps = ticks_in_window / elapsed;
                ticks_in_window = 0;
                window_start = now;
            }
            if (c.max_tps > 0.0) {
                next_tick_at = std::max(next_tick_at + std::chrono::duration_cast<Clock::duration>(
                                            std::chrono::duration<double>(1.0 / c.max_tps)),
                                        now - std::chrono::milliseconds(100));
            }
        } else if (do_tick) {
            // A previous tick failed; stay paused
            do_tick = false;
        }

        const bool stopped_now = c.paused && c.steps == 0;
        if (stopped_now) {
            tps = 0.0;
            ticks_in_window = 0;
            window_start = Clock::now();
        }

        // Publish once the viewer has taken the last frame: while running, at
        // most once per frame interval; while paused, as soon as there is
        // something new.
        const auto now = Clock::now();
        const bool interval_passed =
            std::chrono::duration<double>(now - last_publish).count() >= c.frame_interval;
        if (pending && frame_wanted() && (interval_passed || stopped_now)) {
            publish(c, last, tps);
            last_publish = now;
            pending = false;
        }
    }
}

}  // namespace pbg
