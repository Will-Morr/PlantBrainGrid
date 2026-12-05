#!/usr/bin/env bash
# Fresh large sim from this checkout; rebuilds any C++ edits first. Output persists in runs/<timestamp>/.
# Usage: ./big_sim.sh [size] [seed] [extra flags]   (defaults: 1024, 64)
#   e.g. ./big_sim.sh 2048 64 --headless --ticks 200000
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
RUN="$ROOT/runs/$(date +%Y%m%d_%H%M%S)_${1:-1024}_s${2:-64}"
mkdir -p "$RUN"
source "$ROOT/venv/bin/activate"

# Separate release build dir so setup.sh's Debug/Release switching never forces a full rebuild
if [[ ! -f "$ROOT/build-sim/CMakeCache.txt" ]]; then
    cmake -S "$ROOT" -B "$ROOT/build-sim" -DCMAKE_BUILD_TYPE=Release -DBUILD_PYTHON_BINDINGS=ON \
        -DBUILD_TESTS=OFF -DPython3_EXECUTABLE="$(command -v python3)" -Wno-dev > "$RUN/build.log" 2>&1
fi
make -C "$ROOT/build-sim" -j"$(nproc)" _plantbraingrid >> "$RUN/build.log" 2>&1 \
    || { echo "Build failed, see $RUN/build.log"; exit 1; }
# Replace via rename, never in place: overwriting the file crashes sims that already have it loaded
for so in "$ROOT"/build-sim/_plantbraingrid*.so; do
    dest="$ROOT/$(basename "$so")"
    cmp -s "$so" "$dest" || { cp "$so" "$dest.tmp$$" && mv -f "$dest.tmp$$" "$dest"; }
done

python3 "$ROOT/tools/brain_assembler.py" "$ROOT/examples/reproducer.asm"
echo "Output: $RUN"
cd "$RUN"   # fresh dir, so it never resumes an old sim_backup/
python3 "$ROOT/examples/single_reproducer.py" --seed "${2:-64}" --width "${1:-1024}" --height "${1:-1024}" \
  --ticks-per-frame 500 --backup-every-nth 10000 "${@:3}"
