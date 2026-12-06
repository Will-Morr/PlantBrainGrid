#!/usr/bin/env bash
# Build the C++ tests with ThreadSanitizer and run the multi-threaded ones.
#
#   bench/run_tsan.sh [build-dir]   (default build-tsan)
#
# Address-space randomisation is disabled (setarch -R) for the build, whose
# test discovery runs the binary, and for the test run,
# because newer kernels' ASLR ranges make TSan abort at start-up.
set -euo pipefail
DIR="${1:-build-tsan}"
cmake -S . -B "$DIR" -DCMAKE_BUILD_TYPE=RelWithDebInfo -DBUILD_PYTHON_BINDINGS=OFF \
      -DBUILD_BENCH=OFF -DCMAKE_CXX_FLAGS="-fsanitize=thread" \
      -DCMAKE_EXE_LINKER_FLAGS="-fsanitize=thread" >/dev/null
setarch "$(uname -m)" -R make -C "$DIR" -j"$(nproc)" plantbraingrid_tests
setarch "$(uname -m)" -R "$DIR/plantbraingrid_tests" "[thread_pool],[threads],[determinism],[rules],[runner]"
