#!/usr/bin/env bash
# Print state hashes for a fixed set of runs. A change that must not alter
# simulation results has to reproduce these exactly; run before and after.
#
#   bench/verify_hashes.sh [path/to/plantbraingrid_bench] [--threads N]
set -euo pipefail
BENCH="${1:-build-release/plantbraingrid_bench}"
shift || true

run() {
    printf '%-28s ' "$1"; shift
    "$BENCH" --hash "$@" | sed -n 's/^hash=//p'
}

run "random-256-1k"            --scenario random     --world 256 --plants 1000 --warmup 20  --ticks 40 "$@"
run "random-256-1k-fire"       --scenario random     --world 256 --plants 1000 --warmup 20  --ticks 40 --ignite 20 "$@"
run "reproducer-256-1k"        --scenario reproducer --world 256 --plants 1000 --warmup 100 --ticks 40 "$@"
run "reproducer-256-1k-fire"   --scenario reproducer --world 256 --plants 1000 --warmup 100 --ticks 40 --ignite 20 "$@"
run "reproducer-512-4k"        --scenario reproducer --world 512 --plants 4000 --warmup 300 --ticks 10 "$@"
