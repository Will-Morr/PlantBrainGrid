#!/usr/bin/env bash
# Large sim from this checkout; rebuilds any C++ edits first. Output persists in runs/<timestamp>_<size>_s<seed>/.
# Resumes the run with the most recently written checkpoint for this size and seed;
# --restart starts a fresh one, --resume <run dir> resumes that run (size and seed come from its name).
# --genome <name> starts plants from examples/<name>.asm instead of reproducer.asm; those runs are
# kept apart as runs/<timestamp>_<size>_s<seed>_<name>/ (pass the same --genome to resume them).
# --genome <dir>/<name> (or just <name> if unique) picks one founder from a subfolder of examples/.
# --genome a,b starts 20 founders of each (mixed founders), in runs/..._s<seed>_a+b/.
# --genome <dir> (examples/<dir>/*.asm) starts 20 founders of every genome in it, in runs/..._s<seed>_<dir>/.
# Usage: ./big_sim.sh [size] [seed] [--restart | --resume <run dir>] [--genome <name>] [extra flags]
#        (defaults: 1024, 64, reproducer)
#   e.g. ./big_sim.sh 2048 64 --headless            (runs until stopped; output also goes to the run's sim.log)
#        ./big_sim.sh 350 --headless                (seed defaults to 64)
#        ./big_sim.sh --resume runs/20261206_003431_350_s64
#        ./big_sim.sh 350 --genome bigleaf_reproducer --headless --spread   (founders scattered over the map)
#        ./big_sim.sh 350 --genome reproducer,bigleaf_reproducer --headless --spread   (both founders)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"

# Leading plain arguments are size and seed; everything from the first flag
# on is passed to the sim (so a flag's value, e.g. --ticks 200000, is never
# taken for the seed). --restart and --resume may appear anywhere.
RESTART=0
RESUME=""
GENOME=reproducer
POSITIONAL=()
EXTRA=()
ARGS=("$@")
for ((i = 0; i < ${#ARGS[@]}; i++)); do
    a=${ARGS[i]}
    if [[ $a == --restart ]]; then
        RESTART=1
    elif [[ $a == --resume ]]; then
        i=$((i + 1))
        RESUME=${ARGS[i]:-}
        [[ -n $RESUME ]] || { echo "--resume needs a run directory" >&2; exit 2; }
    elif [[ $a == --resume=* ]]; then
        RESUME=${a#--resume=}
    elif [[ $a == --genome ]]; then
        i=$((i + 1))
        GENOME=${ARGS[i]:-}
    elif [[ $a == --genome=* ]]; then
        GENOME=${a#--genome=}
    elif [[ ${#EXTRA[@]} -eq 0 && $a != -* && ${#POSITIONAL[@]} -lt 2 ]]; then
        POSITIONAL+=("$a")
    else
        EXTRA+=("$a")
    fi
done

if [[ -n $RESUME ]]; then
    [[ $RESTART == 0 ]] || { echo "--resume and --restart conflict" >&2; exit 2; }
    [[ -f $RESUME ]] && RESUME=$(dirname "$(dirname "$RESUME")")   # a checkpoint file: use its run
    [[ -d $RESUME/sim_backup ]] || { echo "No sim_backup/ checkpoints in $RESUME" >&2; exit 2; }
    RUN=$(cd "$RESUME" && pwd)
    if [[ $(basename "$RUN") =~ _([0-9]+)_s([0-9]+)(_([A-Za-z0-9_+]+))?$ ]]; then
        SIZE=${POSITIONAL[0]:-${BASH_REMATCH[1]}}
        SEED=${POSITIONAL[1]:-${BASH_REMATCH[2]}}
        GENOME=${BASH_REMATCH[4]:-$GENOME}
        GENOME=${GENOME//+/,}
    else
        SIZE=${POSITIONAL[0]:-1024}
        SEED=${POSITIONAL[1]:-64}
    fi
else
    SIZE=${POSITIONAL[0]:-1024}
    SEED=${POSITIONAL[1]:-64}
fi
for v in "$SIZE" "$SEED"; do
    [[ $v =~ ^[0-9]+$ ]] || { echo "size and seed must be numbers (got '$v')" >&2; exit 2; }
done
GENOMES=()
GENOME=${GENOME%/}
if [[ $GENOME != *,* && -d $ROOT/examples/${GENOME##*/} ]]; then
    GENOME=${GENOME##*/}
    for f in "$ROOT/examples/$GENOME"/*.asm; do
        [[ -f $f ]] && GENOMES+=("$GENOME/$(basename "${f%.asm}")")
    done
    [[ ${#GENOMES[@]} -gt 0 ]] || { echo "No .asm files in examples/$GENOME/" >&2; exit 2; }
else
    IFS=, read -ra _G <<< "$GENOME"
    for g in "${_G[@]}"; do
        g=${g%.asm}
        g=${g#examples/}
        if [[ ! -f $ROOT/examples/$g.asm ]]; then
            # A bare name (as a resumed run's directory gives it) may live in a subfolder
            _M=("$ROOT"/examples/*/"${g##*/}".asm)
            [[ ${#_M[@]} -eq 1 && -f ${_M[0]} ]] || { echo "No examples/$g.asm" >&2; exit 2; }
            g=${_M[0]#"$ROOT"/examples/}
            g=${g%.asm}
        fi
        GENOMES+=("$g")
    done
    GENOME=$(IFS=+; echo "${GENOMES[*]##*/}")
fi
SUFFIX=""
[[ $GENOME == reproducer ]] || SUFFIX="_$GENOME"

if [[ -n $RESUME ]]; then
    echo "Resuming $RUN"
else
    # Run with this size and seed whose newest checkpoint was written most recently
    # (so a checkpoint copied in from another machine counts as the latest)
    LATEST=$(ls -td "$ROOT"/runs/*_"${SIZE}"_s"${SEED}${SUFFIX}"/sim_backup/* 2> /dev/null | head -1 || true)
    LATEST=${LATEST%/sim_backup/*}
    if [[ $RESTART == 0 && -n $LATEST ]]; then
        RUN=$LATEST
        echo "Resuming $RUN (pass --restart for a fresh run, --resume <run dir> to pick one)"
    else
        RUN="$ROOT/runs/$(date +%Y%m%d_%H%M%S)_${SIZE}_s${SEED}${SUFFIX}"
        mkdir -p "$RUN"
        echo "Starting a fresh run in $RUN"
    fi
fi
source "$ROOT/venv/bin/activate"

# Own release build dir, so it never reconfigures setup.sh's build/ or build-python/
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

BINS=()
for g in "${GENOMES[@]}"; do
    python3 "$ROOT/tools/brain_assembler.py" "$ROOT/examples/$g.asm"
    BINS+=("$ROOT/examples/$g.bin")
    # Keep the founders with the run (the overview's tree starts from them);
    # never overwrite them on a resume, the examples may have changed since
    [[ -f "$RUN/$(basename "$g").asm" ]] || cp "$ROOT/examples/$g.asm" "$RUN/"
done
echo "Output: $RUN"
cd "$RUN"   # the sim loads the newest save in ./sim_backup/, if any
python3 -u "$ROOT/examples/single_reproducer.py" --seed "$SEED" --width "$SIZE" --height "$SIZE" \
  --ticks-per-frame 500 --backup-every-nth 250000 --genome "$(IFS=,; echo "${BINS[*]}")" \
  ${EXTRA[@]+"${EXTRA[@]}"} 2>&1 | tee -a sim.log
status=${PIPESTATUS[0]}
# A SIGKILL to the whole process group (e.g. an agent's session being torn down)
# never reaches this line; tools/generate_overview.py --run also flags a stale sim.log.
echo "SIM STOPPED $(date '+%F %T') exit status $status" | tee -a sim.log
exit "$status"
