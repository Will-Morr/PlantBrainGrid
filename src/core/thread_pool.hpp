#pragma once

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <exception>
#include <functional>
#include <mutex>
#include <thread>
#include <vector>

namespace pbg {

// A fixed set of worker threads that run parallel_for loops.
//
// The calling thread takes part in every loop, so a pool of size N uses N-1
// background threads. Work is handed out in chunks from a shared counter, so
// which thread runs which index is not deterministic: callers must make each
// index write only its own outputs, and merge results in index order.
class ThreadPool {
public:
    // threads: total threads including the caller; 0 or 1 runs everything inline.
    explicit ThreadPool(unsigned int threads);
    ~ThreadPool();

    ThreadPool(const ThreadPool&) = delete;
    ThreadPool& operator=(const ThreadPool&) = delete;

    unsigned int size() const { return size_; }

    // Calls fn(begin, end) for consecutive ranges covering [0, n), each at
    // most `grain` long, and returns when all have finished. Runs inline when
    // the pool has one thread, the loop is a single chunk, or it is called
    // from inside another parallel_for. The first exception thrown by fn is
    // rethrown here after the loop stops.
    void parallel_for(size_t n, size_t grain, const std::function<void(size_t, size_t)>& fn);

    // Convenience: fn(i) for each i in [0, n).
    template <typename Fn>
    void for_each_index(size_t n, size_t grain, Fn&& fn) {
        parallel_for(n, grain, [&fn](size_t begin, size_t end) {
            for (size_t i = begin; i < end; ++i) fn(i);
        });
    }

private:
    struct Job {
        const std::function<void(size_t, size_t)>* fn = nullptr;
        size_t n = 0;
        size_t grain = 1;
        std::atomic<size_t> next{0};
        std::atomic<bool> failed{false};
        std::exception_ptr error;
        std::mutex error_mutex;
    };

    void worker_loop();
    void run_chunks(Job& job);

    unsigned int size_;
    std::vector<std::thread> workers_;

    std::mutex mutex_;
    std::condition_variable start_cv_;
    std::condition_variable done_cv_;
    Job* job_ = nullptr;
    uint64_t generation_ = 0;
    unsigned int busy_workers_ = 0;
    bool stopping_ = false;
};

}  // namespace pbg
