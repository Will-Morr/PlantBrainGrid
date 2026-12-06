#!/usr/bin/env bash
# Large sim from this checkout; rebuilds any C++ edits first. Output persists in runs/<timestamp>_<size>_s<seed>/.
# Resumes the latest run with the same size and seed; --restart starts a fresh one.
# Usage: ./big_sim.sh [size] [seed] [--restart] [extra flags]   (defaults: 1024, 64)
#   e.g. ./big_sim.sh 2048 64 --headless            (runs until stopped; output also goes to the run's sim.log)
#        ./big_sim.sh 350 --headless                (seed defaults to 64)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"

# Leading plain arguments are size and seed; everything from the first flag
# on is passed to the sim (so a flag's value, e.g. --ticks 200000, is never
# taken for the seed). --restart may appear anywhere.
RESTART=0
POSITIONAL=()
EXTRA=()
for a in "$@"; do
    if [[ $a == --restart ]]; then
        RESTART=1
    elif [[ ${#EXTRA[@]} -eq 0 && $a != -* && ${#POSITIONAL[@]} -lt 2 ]]; then
        POSITIONAL+=("$a")
    else
        EXTRA+=("$a")
    fi
done
SIZE=${POSITIONAL[0]:-1024}
SEED=${POSITIONAL[1]:-64}
for v in "$SIZE" "$SEED"; do
    [[ $v =~ ^[0-9]+$ ]] || { echo "size and seed must be numbers (got '$v')" >&2; exit 2; }
done

# Newest run with this size and seed that has saved a checkpoint
LATEST=$(ls -d "$ROOT"/runs/*_"${SIZE}"_s"${SEED}"/sim_backup 2> /dev/null | sort | tail -1 || true)
LATEST=${LATEST%/sim_backup}
if [[ $RESTART == 0 && -n $LATEST ]]; then
    RUN=$LATEST
    echo "Resuming $RUN (pass --restart for a fresh run)"
else
    RUN="$ROOT/runs/$(date +%Y%m%d_%H%M%S)_${SIZE}_s${SEED}"
    mkdir -p "$RUN"
fi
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
cd "$RUN"   # the sim loads the newest save in ./sim_backup/, if any
python3 -u "$ROOT/examples/single_reproducer.py" --seed "$SEED" --width "$SIZE" --height "$SIZE" \
  --ticks-per-frame 500 --backup-every-nth 10000 ${EXTRA[@]+"${EXTRA[@]}"} 2>&1 | tee -a sim.log
