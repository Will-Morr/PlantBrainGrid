#include "core/thread_pool.hpp"

#include <algorithm>

namespace pbg {

namespace {
// True on any thread currently running a parallel_for body, so nested loops
// run inline instead of deadlocking on the pool.
thread_local bool t_in_parallel_region = false;

struct RegionGuard {
    bool previous;
    RegionGuard() : previous(t_in_parallel_region) { t_in_parallel_region = true; }
    ~RegionGuard() { t_in_parallel_region = previous; }
};
}  // namespace

ThreadPool::ThreadPool(unsigned int threads)
    : size_(std::max(1u, threads))
{
    workers_.reserve(size_ - 1);
    for (unsigned int i = 1; i < size_; ++i) {
        workers_.emplace_back([this] { worker_loop(); });
    }
}

ThreadPool::~ThreadPool() {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        stopping_ = true;
    }
    start_cv_.notify_all();
    for (auto& t : workers_) t.join();
}

void ThreadPool::run_chunks(Job& job) {
    RegionGuard guard;
    while (!job.failed.load(std::memory_order_relaxed)) {
        size_t begin = job.next.fetch_add(job.grain, std::memory_order_relaxed);
        if (begin >= job.n) break;
        size_t end = std::min(job.n, begin + job.grain);
        try {
            (*job.fn)(begin, end);
        } catch (...) {
            std::lock_guard<std::mutex> lock(job.error_mutex);
            if (!job.error) job.error = std::current_exception();
            job.failed.store(true, std::memory_order_relaxed);
        }
    }
}

void ThreadPool::worker_loop() {
    uint64_t seen_generation = 0;
    while (true) {
        Job* job = nullptr;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            start_cv_.wait(lock, [&] { return stopping_ || generation_ != seen_generation; });
            if (stopping_) return;
            seen_generation = generation_;
            job = job_;
            // The caller may already have finished this job on its own and
            // cleared it; job_ and busy_workers_ change under this lock, so
            // either we join a live job or there is none.
            if (!job) continue;
            ++busy_workers_;
        }
        run_chunks(*job);
        {
            std::lock_guard<std::mutex> lock(mutex_);
            --busy_workers_;
        }
        done_cv_.notify_one();
    }
}

void ThreadPool::parallel_for(size_t n, size_t grain,
                              const std::function<void(size_t, size_t)>& fn) {
    if (n == 0) return;
    grain = std::max<size_t>(1, grain);

    if (size_ == 1 || n <= grain || t_in_parallel_region) {
        RegionGuard guard;
        for (size_t begin = 0; begin < n; begin += grain) {
            fn(begin, std::min(n, begin + grain));
        }
        return;
    }

    Job job;
    job.fn = &fn;
    job.n = n;
    job.grain = grain;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        job_ = &job;
        ++generation_;
    }
    start_cv_.notify_all();

    run_chunks(job);

    // Wait until no worker is still inside this job. Workers that wake late
    // find the counter exhausted and leave at once.
    {
        std::unique_lock<std::mutex> lock(mutex_);
        done_cv_.wait(lock, [&] { return busy_workers_ == 0; });
        job_ = nullptr;
    }

    if (job.error) std::rethrow_exception(job.error);
}

}  // namespace pbg
