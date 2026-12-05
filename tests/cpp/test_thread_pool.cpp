#include <catch2/catch_test_macros.hpp>
#include "core/thread_pool.hpp"

#include <atomic>
#include <stdexcept>
#include <vector>

using namespace pbg;

TEST_CASE("parallel_for visits every index exactly once", "[thread_pool]") {
    for (unsigned threads : {1u, 2u, 7u}) {
        ThreadPool pool(threads);
        REQUIRE(pool.size() == threads);
        for (size_t n : {size_t{0}, size_t{1}, size_t{5}, size_t{1000}, size_t{12345}}) {
            for (size_t grain : {size_t{1}, size_t{3}, size_t{64}}) {
                // Catch2 assertions are not thread-safe; record and check after
                std::vector<std::atomic<int>> hits(n);
                std::atomic<bool> oversized{false};
                pool.parallel_for(n, grain, [&](size_t b, size_t e) {
                    if (e - b > grain) oversized = true;
                    for (size_t i = b; i < e; ++i) hits[i].fetch_add(1);
                });
                REQUIRE_FALSE(oversized.load());
                for (size_t i = 0; i < n; ++i) REQUIRE(hits[i].load() == 1);
            }
        }
    }
}

TEST_CASE("parallel_for can run many loops back to back", "[thread_pool]") {
    ThreadPool pool(4);
    std::atomic<size_t> total{0};
    for (int round = 0; round < 2000; ++round) {
        pool.for_each_index(37, 2, [&](size_t i) { total.fetch_add(i); });
    }
    REQUIRE(total.load() == 2000u * (36u * 37u / 2u));
}

TEST_CASE("parallel_for rethrows the body's exception", "[thread_pool]") {
    ThreadPool pool(4);
    REQUIRE_THROWS_AS(
        pool.for_each_index(1000, 1, [](size_t i) {
            if (i == 500) throw std::runtime_error("boom");
        }),
        std::runtime_error);
    // The pool is still usable afterwards
    std::atomic<int> count{0};
    pool.for_each_index(100, 1, [&](size_t) { count.fetch_add(1); });
    REQUIRE(count.load() == 100);
}

TEST_CASE("Nested parallel_for runs inline", "[thread_pool]") {
    ThreadPool pool(4);
    std::vector<std::atomic<int>> hits(50 * 50);
    pool.for_each_index(50, 1, [&](size_t i) {
        pool.for_each_index(50, 1, [&](size_t j) { hits[i * 50 + j].fetch_add(1); });
    });
    for (auto& h : hits) REQUIRE(h.load() == 1);
}
