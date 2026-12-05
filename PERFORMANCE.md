# Performance

How fast the simulation runs, how to measure it, and the history of changes
that moved the numbers. The design behind the large-map work is in
`PARALLEL_SIM_PROPOSAL.md`.

## Measuring

```bash
cmake -S . -B build-release -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=OFF -DBUILD_TESTS=OFF
make -C build-release -j plantbraingrid_bench
bench/run_suite.sh build-release/plantbraingrid_bench          # reference suite
build-release/plantbraingrid_bench --scenario reproducer --world 512 --plants 4000 --warmup 300
```

`plantbraingrid_bench` prints ms/tick in total and per tick phase. `--hash`
also prints a hash of the full state after every timed tick, combined into
one value: two builds simulate identically exactly when the hashes match.
`--threads N` sets the worker count (results must not depend on it).

`bench/verify_hashes.sh` prints hashes for a fixed set of runs, with and
without fire. Run it before and after a change that must not alter results.
`bench/run_tsan.sh` builds the tests with ThreadSanitizer and runs the
multi-threaded ones.

Scenarios:

| Name | What it is |
|---|---|
| `random` | Random genomes, population held at `--plants` by auto-spawn. Mostly single-cell plants launching many asexual seeds. Stresses seed creation. |
| `reproducer` | `--plants` founders running `examples/reproducer.asm` on a lattice. They grow leaves, roots and anthers and reproduce sexually, so the population grows and fills the map. Stresses mate selection and cell placement. Closer to an evolved population. |

Reference suite (`bench/run_suite.sh`):

| Run | Arguments |
|---|---|
| random-1k-8k | `--scenario random --world 1024 --plants 8000` |
| random-4k-1k | `--scenario random --world 4096 --plants 1000` |
| reproducer-512-4k | `--scenario reproducer --world 512 --plants 4000 --warmup 300` |
| reproducer-2k-64k | `--scenario reproducer --world 2048 --plants 64000 --warmup 100 --ticks 10` |

## Results

Machine: Intel i7-9750H, 6 cores / 12 threads, Release build, 12 threads.
Times are ms per tick (lower is better). Population is the mean live plant
count during the timed ticks.

| Commit | Change | random-1k-8k | random-4k-1k | reproducer-512-4k | reproducer-2k-64k |
|---|---|---|---|---|---|
| `7ae945c` | Starting point | 784 | 125 | — | — |
| `b7af6b7` | Mate selection only for plants launching a seed | 393 | 124 | — | — |
| `4d37304` | No full-grid scans in `World::advance_tick` | 388 | 24 | 265 (13.5k plants) | 15,943 (86k plants) |
| Phase 1a | O(1) plant lookup, anther counters, spatial mate index, persistent thread pool | 192 | 21 | 136 | 882 |

The first two rows were measured with a scratch harness equivalent to the
`random` scenario, before `plantbraingrid_bench` existed. Phase 1a changes no
results: `bench/verify_hashes.sh` gives the same hashes before and after.

### Where the time goes after phase 1a

- random-1k-8k: seed creation 162 ms, nearly all of it recombination and
  mutation drawing from the one shared generator, one seed after another.
- reproducer-512-4k: mate selection 91 ms. Every search covers at least
  the configured 100-cell radius (about 2,000 candidates here), and every
  candidate draws score noise from the shared generator.
- reproducer-2k-64k: seed creation 424 ms and mate selection 345 ms, for
  the same two reasons. Both need per-entity random streams before they can
  run in parallel.

### Where the time went at `4d37304`

- random-1k-8k: seed creation 350 ms. About 2,500 seeds launch per tick and
  nearly all take the asexual path, whose `any_plant_has_anther` check scans
  every cell of every plant (about 165 ms). Recombination and mutation draw
  about 6,000 values from one shared generator per seed (about 170 ms).
- reproducer-512-4k: mate selection 157 ms. Each launching plant scans every
  plant, and checks each candidate's cells for an anther.
- reproducer-2k-64k: mate selection dominates; it is O(launchers x plants).
