#!/usr/bin/env bash
# Run the reference benchmark suite and print ms/tick per scenario.
#
#   bench/run_suite.sh [path/to/plantbraingrid_bench] [--large] [extra bench args...]
#
# --large adds reproducer-4k-250k (about 775k plants; a few minutes).
#
# Build a Release binary first, for example:
#   cmake -S . -B build-release -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=OFF
#   make -C build-release -j plantbraingrid_bench
set -euo pipefail
BENCH="${1:-build-release/plantbraingrid_bench}"
shift || true

run() {
    local name="$1"; shift
    echo "### $name"
    "$BENCH" "$@" "${EXTRA[@]}"
    echo
}
LARGE=0
if [[ "${1:-}" == "--large" ]]; then LARGE=1; shift; fi
EXTRA=("$@")

run "random-1k-8k"        --scenario random     --world 1024 --plants 8000
run "random-4k-1k"        --scenario random     --world 4096 --plants 1000
run "reproducer-512-4k"   --scenario reproducer --world 512  --plants 4000  --warmup 300
run "reproducer-2k-64k"   --scenario reproducer --world 2048 --plants 64000 --warmup 100 --ticks 10
if [[ $LARGE == 1 ]]; then
run "reproducer-4k-250k"  --scenario reproducer --world 4096 --plants 250000 --warmup 300 --ticks 10
fi
