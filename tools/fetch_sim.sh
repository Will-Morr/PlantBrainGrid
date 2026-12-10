#!/usr/bin/env bash
# fetch_sim.sh — copy the newest checkpoint of a sim on the sim box and resume it
# here with the viewer.
#
# Usage (from your checkout, e.g. on the laptop):
#   tools/fetch_sim.sh                       # the run whose sim.log was written last
#   tools/fetch_sim.sh 20261209_223538_350_s64
#   tools/fetch_sim.sh --no-run              # copy only
#   tools/fetch_sim.sh -- --headless         # anything after -- goes to big_sim.sh
#
# Environment:
#   PBG_HOST  ssh host of the sim box (default will@willm-legion)
#   PBG_SRC   the repo there: "host:path", or a local path to copy from a
#             checkout on this machine (default $PBG_HOST:PlantBrainGrid)
#
# The local copy holds just the newest remote checkpoint (other local
# checkpoints of that run, including ones a previous local resume wrote, are
# removed), so every fetch starts from the live sim's state. The remote run is
# only read. The code is pulled first (git pull --ff-only); the script warns if
# the local commit differs from the sim box's, because a save resumed with other
# rules continues differently.
set -euo pipefail

HOST=${PBG_HOST:-will@willm-legion}
SRC=${PBG_SRC:-$HOST:PlantBrainGrid}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
RUN="" RUN_SIM=1 EXTRA=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --no-run) RUN_SIM=0 ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        --) shift; EXTRA=("$@"); break ;;
        -*) echo "unknown option $1 (big_sim.sh flags go after --)" >&2; exit 2 ;;
        *) RUN=$1 ;;
    esac
    shift
done

# Run a shell command in the source repo: over ssh, or locally for a local path
if [[ $SRC == *:* ]]; then
    remote() { ssh "${SRC%%:*}" "cd ${SRC#*:} && $1"; }
else
    remote() { (cd "$SRC" && bash -c "$1"); }
fi

cd "$ROOT"
git pull --ff-only -q 2> /dev/null || echo "warning: git pull failed; using the code as it is" >&2

if [[ -z $RUN ]]; then
    RUN=$(remote 'ls -t runs/*/sim.log 2>/dev/null | head -1') || true
    RUN=${RUN%/sim.log}; RUN=${RUN#runs/}
    [[ -n $RUN ]] || { echo "no runs found in $SRC/runs" >&2; exit 1; }
fi
RUN=${RUN#runs/}; RUN=${RUN%/}
LATEST=$(remote "ls runs/$RUN/sim_backup | grep -v '^\.' | tail -1")
[[ -n $LATEST ]] || { echo "no checkpoints in $SRC/runs/$RUN/sim_backup" >&2; exit 1; }

there=$(remote 'git rev-parse --short HEAD')
here=$(git rev-parse --short HEAD)
[[ $there == "$here" ]] || echo "warning: sim box is on $there, this checkout on $here" >&2

echo "Copying $RUN checkpoint $LATEST from $SRC"
mkdir -p "runs/$RUN/sim_backup"
rsync -a "$SRC/runs/$RUN/sim.log" "runs/$RUN/"
rsync -a --delete-excluded --include="$LATEST" --exclude='*' "$SRC/runs/$RUN/sim_backup/" "runs/$RUN/sim_backup/"

if [[ $RUN_SIM == 1 ]]; then
    exec ./big_sim.sh --resume "runs/$RUN" ${EXTRA[@]+"${EXTRA[@]}"}
fi
echo "Copied to runs/$RUN; run it with: ./big_sim.sh --resume runs/$RUN"
