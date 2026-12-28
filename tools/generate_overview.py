#!/usr/bin/env python3
"""
generate_overview.py — Generate a Markdown overview report from simulation logs.

Reads the Parquet logs produced by run_logged.py (or tree_of_life.py's replay)
and generates:
  - Summary: population, seeds, cells, species count and diversity, birth,
    death and seed rates, lifespans, cell mix
  - Population over the whole run (from big_sim.sh's sim.log) and the log window
  - Species (average-linkage clustering on genome byte differences): sizes,
    relatedness heatmap, species map, gallery of each species' commonest bodies
  - Resources: water and nutrient supply and current soil stock maps, stock
    histograms and totals (supply, inflow, rough root draw), leaf light map
  - Leaf and root type maps: each living plant's full saved footprint
  - Per species: spatial heatmap, lifespan histogram, body plans, opcode usage

With --snapshot (the save file the logs replay from) the analysed plants are
the ones alive in it, with their real bodies; without it, every plant born in
the log, with bodies decoded from PLACE_CELL bytes in the genome.

Usage:
    # Standard update for a big_sim.sh run: replays the newest checkpoint for
    # 1000 ticks (cached), writes runs/<run>/analysis/<tick>/fine/report/overview.md
    python tools/generate_overview.py --run runs/20261206_003431_350_s64
    python tools/generate_overview.py logs/
    python tools/generate_overview.py logs/ --snapshot save.bin --sim-log sim.log
    python tools/generate_overview.py logs/ --species-threshold 350 --output report/

Requirements:
    pip install pyarrow numpy matplotlib scipy
"""

import argparse
import hashlib
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import numpy as np

if __package__:
    from .run_history import history_checkpoints, local_checkpoints
    from .death_log import read_events, ensure_death_details, log_attribution, FORMAT as DEATH_FORMAT
    from .death_locations import DEATH_CAUSES, SHORTFALL_CAUSES, SEEDLING_AGE, death_causes, death_location_data
    from .species_colors import SETTLE, lineage_colors, rank_palette
    from .tree_layout import (TREE_FULL_POLICY, TREE_PRUNING_POLICY, checkpoint_routes,
                              checkpoint_x, single_checkpoint_offshoots)
else:
    from run_history import history_checkpoints, local_checkpoints
    from death_log import read_events, ensure_death_details, log_attribution, FORMAT as DEATH_FORMAT
    from death_locations import DEATH_CAUSES, SHORTFALL_CAUSES, SEEDLING_AGE, death_causes, death_location_data
    from species_colors import SETTLE, lineage_colors, rank_palette
    from tree_layout import (TREE_FULL_POLICY, TREE_PRUNING_POLICY, checkpoint_routes,
                             checkpoint_x, single_checkpoint_offshoots)

try:
    import pyarrow.parquet as pq
except ImportError:
    print("pyarrow required:  pip install pyarrow", file=sys.stderr)
    sys.exit(1)

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches
    from matplotlib.colors import LinearSegmentedColormap, ListedColormap, LogNorm
    plt.style.use("dark_background")
except ImportError:
    print("matplotlib required:  pip install matplotlib", file=sys.stderr)
    sys.exit(1)

try:
    import scipy  # noqa: F401 — species clustering
except ImportError:
    print("scipy required:  pip install scipy", file=sys.stderr)
    sys.exit(1)

# Add src/python so we can import brain_viewer
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_SRC_DIR = os.path.join(_SCRIPT_DIR, "..", "src", "python")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from plantbraingrid.brain_viewer import OPCODES, NUM_OPCODES, CELL_TYPE_NAMES  # noqa: E402
# Body drawing and costs (from the live config) are shared with brain_probe
from plantbraingrid.body_render import (  # noqa: E402
    CELL_NAME_TO_ID, cell_rgb, draw_body, frame, render_card)
from plantbraingrid.visualization import CELL_COLORS as CELL_COLORS_RGB  # noqa: E402

# ---------------------------------------------------------------------------
# Opcode table for arg counts
# ---------------------------------------------------------------------------

# Map opcode number -> (name, n_args)
OPCODE_TABLE = {}
for raw_op, (name, n_args) in OPCODES.items():
    OPCODE_TABLE[raw_op] = (name, n_args)

# Default arg count: 0 for unknown opcodes
def _op_info(opcode: int):
    return OPCODE_TABLE.get(opcode, (f"OP_0x{opcode:02X}", 0))


# ---------------------------------------------------------------------------
# Data loading helpers
# ---------------------------------------------------------------------------

def load_tick_stats(log_dir: str):
    path = os.path.join(log_dir, "tick_stats.parquet")
    if not os.path.exists(path):
        print(f"[ERR] {path} not found", file=sys.stderr)
        sys.exit(1)
    t = pq.read_table(path)
    return {col: t[col].to_pylist() for col in t.column_names}


def load_plant_events(log_dir: str):
    path = os.path.join(log_dir, "plant_events.parquet")
    if not os.path.exists(path):
        print(f"[ERR] {path} not found", file=sys.stderr)
        sys.exit(1)
    t = read_events(log_dir)
    return {col: t[col].to_pylist() for col in t.column_names}


def load_genomes(log_dir: str):
    path = os.path.join(log_dir, "genomes.parquet")
    if not os.path.exists(path):
        print(f"[ERR] {path} not found", file=sys.stderr)
        sys.exit(1)
    t = pq.read_table(path)
    return t


# ---------------------------------------------------------------------------
# Genome analysis: extract body plan and opcodes
# ---------------------------------------------------------------------------

def _extract_placed_cells(genome: bytes) -> list[tuple[str, int, int]]:
    """Walk genome and return adjacency-valid (cell_name, dx, dy) placements.

    Only cells placed adjacent to an already-occupied position are kept.
    The primary cell at (0, 0) is the starting occupied set.
    """
    _ADJ = [(0, 1), (0, -1), (1, 0), (-1, 0)]
    occupied: set[tuple[int, int]] = {(0, 0)}
    cells: list[tuple[str, int, int]] = []

    i = 0
    n = len(genome)
    while i < n:
        raw = genome[i]
        opcode = raw % NUM_OPCODES
        name, n_args = _op_info(opcode)

        if name == "PLACE_CELL" and i + 3 <= n:
            type_byte = genome[i + 1]
            dx_raw = genome[i + 2]
            dy_raw = genome[i + 3] if i + 3 < n else 0
            cell_id = type_byte % 14
            cell_name = CELL_TYPE_NAMES.get(cell_id, f"Type{cell_id}")
            dx = dx_raw if dx_raw < 128 else dx_raw - 256
            dy = dy_raw if dy_raw < 128 else dy_raw - 256
            if not -64 <= dy <= 63:
                # the pair is an address read at run time: unknown statically
                i += 1 + n_args
                continue
            dx, dy = max(-31, min(31, dx)), max(-31, min(31, dy))

            if cell_name not in ("Empty", "Primary"):
                pos = (dx, dy)
                # Only accept if adjacent to an existing cell
                if any((dx + ox, dy + oy) in occupied for ox, oy in _ADJ):
                    if pos not in occupied:
                        occupied.add(pos)
                        cells.append((cell_name, dx, dy))

        i += 1 + n_args
    return cells


def extract_body_plan(genome: bytes) -> dict[str, int]:
    """Walk genome opcodes and count PLACE_CELL types (adjacency-valid only)."""
    counts: dict[str, int] = {}
    for cell_name, _dx, _dy in _extract_placed_cells(genome):
        counts[cell_name] = counts.get(cell_name, 0) + 1
    return counts


def extract_body_layout(genome: bytes) -> list[tuple[str, int, int]]:
    """Walk genome and return adjacency-valid (cell_name, dx, dy) placements."""
    return _extract_placed_cells(genome)


def extract_opcodes(genome: bytes) -> list[str]:
    """Walk genome and return list of opcode names encountered.
    Unknown opcodes (OP_0x...) are grouped as 'UNK'."""
    ops = []
    i = 0
    n = len(genome)
    while i < n:
        raw = genome[i]
        opcode = raw % NUM_OPCODES
        name, n_args = _op_info(opcode)
        if name.startswith("OP_0x"):
            ops.append("UNK")
        else:
            ops.append(name)
        i += 1 + n_args
    return ops


def body_plan_key(plan: dict[str, int]) -> str:
    """Canonical string key for a body plan dict."""
    if not plan:
        return "(no cells)"
    parts = sorted(plan.items())
    return ", ".join(f"{count}x {name}" for name, count in parts)


# ---------------------------------------------------------------------------
# Hamming distance (reused from plot_species_map.py)
# ---------------------------------------------------------------------------

def hamming_matrix(genomes: np.ndarray) -> np.ndarray:
    try:
        from scipy.spatial.distance import cdist
        return (cdist(genomes.astype(np.float64),
                      genomes.astype(np.float64),
                      metric="hamming") * genomes.shape[1]).astype(np.int32)
    except ImportError:
        N = len(genomes)
        dist = np.empty((N, N), dtype=np.int32)
        for i in range(N):
            dist[i] = (genomes[i:i + 1] != genomes).sum(axis=1)
        return dist


# ---------------------------------------------------------------------------
# Colour palette (reused from plot_species_map.py)
# ---------------------------------------------------------------------------

def make_palette(n: int) -> list:
    return rank_palette(n)


# ---------------------------------------------------------------------------
# Plot helpers — each returns relative path to saved image
# ---------------------------------------------------------------------------

DEFAULT_SEASON_DEFS = [
    ("Spring",  1,   "#2e7d32"),  # green
    ("Summer", 251,  "#f9a825"),  # gold
    ("Fall",   501,  "#e65100"),  # orange
    ("Winter", 751,  "#5c6bc0"),  # indigo
]
DEFAULT_SEASON_CYCLE_LENGTH = 1000

SEASON_COLORS = {
    "Spring": "#2e7d32",
    "Summer": "#f9a825",
    "Fall":   "#e65100",
    "Winter": "#5c6bc0",
}


def _season_bands(ticks, ax, metadata=None):
    """Draw coloured vertical bands for each season behind the plot."""
    if not ticks:
        return

    # Use metadata seasons if available, otherwise defaults
    if metadata and "seasons" in metadata:
        season_defs = [
            (s["name"], s["start_tick"],
             SEASON_COLORS.get(s["name"], "#888888"))
            for s in metadata["seasons"]
        ]
        cycle_len = metadata.get("season_cycle_length", DEFAULT_SEASON_CYCLE_LENGTH)
    else:
        season_defs = DEFAULT_SEASON_DEFS
        cycle_len = DEFAULT_SEASON_CYCLE_LENGTH

    t_min, t_max = min(ticks), max(ticks)
    cycle_start = (t_min // cycle_len) * cycle_len
    while cycle_start <= t_max:
        for i, (name, offset, color) in enumerate(season_defs):
            band_lo = cycle_start + offset
            if i + 1 < len(season_defs):
                band_hi = cycle_start + season_defs[i + 1][1]
            else:
                band_hi = cycle_start + cycle_len
            lo = max(band_lo, t_min)
            hi = min(band_hi, t_max)
            if lo < hi:
                ax.axvspan(lo, hi, color=color, alpha=0.12, zorder=0)
        cycle_start += cycle_len

    from matplotlib.patches import Patch
    handles = [Patch(facecolor=c, alpha=0.3, label=n) for n, _, c in season_defs]
    ax.legend(handles=handles, loc="upper right", fontsize=7, framealpha=0.5)


def plot_population(tick_stats: dict, img_dir: str, metadata=None) -> str:
    ticks = tick_stats["tick"]
    pop = tick_stats["plant_count"]

    fig, ax = plt.subplots(figsize=(10, 4))
    _season_bands(ticks, ax, metadata=metadata)
    ax.plot(ticks, pop, linewidth=0.8, color="cyan", zorder=2)
    ax.set_xlabel("Tick")
    ax.set_ylabel("Plant Count")
    ax.set_title("Population Over Time")
    ax.grid(True, alpha=0.3)
    plt.tight_layout()

    path = os.path.join(img_dir, "population.png")
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/population.png"


def plot_cluster_heatmap(xs, ys, mask, cluster_id, color, img_dir, world_w, world_h) -> str:
    fig, ax = plt.subplots(figsize=(5, 5))
    cmap = LinearSegmentedColormap.from_list(f"c{cluster_id}", ["black", color])
    H, xedges, yedges = np.histogram2d(
        xs[mask], ys[mask], bins=64,
        range=[[0, world_w], [0, world_h]],
    )
    ax.imshow(H.T, origin="upper", aspect="equal", interpolation="bilinear",
              extent=[0, world_w, world_h, 0], cmap=cmap)
    ax.set_title(f"S{cluster_id + 1} Spatial Distribution (n={int(mask.sum())})")
    ax.set_xlabel("X")
    ax.set_ylabel("Y")
    plt.tight_layout()

    fname = f"cluster_{cluster_id}_heatmap.png"
    path = os.path.join(img_dir, fname)
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return f"images/{fname}"


def plot_lifespan_histogram(lifespans, cluster_id, color, img_dir) -> str:
    fig, ax = plt.subplots(figsize=(5, 3))
    ax.hist(lifespans, bins=min(50, max(10, len(lifespans) // 5)),
            color=color, alpha=0.85, edgecolor="white", linewidth=0.3)
    avg = np.mean(lifespans)
    ax.axvline(avg, color="yellow", linestyle="--", linewidth=1, label=f"mean={avg:.0f}")
    ax.set_xlabel("Lifespan (ticks)")
    ax.set_ylabel("Count")
    ax.set_title(f"S{cluster_id + 1} Lifespan Distribution")
    ax.legend(fontsize=8)
    plt.tight_layout()

    fname = f"cluster_{cluster_id}_lifespan.png"
    path = os.path.join(img_dir, fname)
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return f"images/{fname}"


def plot_body_plan(layout: list[tuple[str, int, int]], plan: dict[str, int],
                   plan_key: str, cluster_id: int, plan_idx: int,
                   img_dir: str, count: int = 0, pct: float = 0.0) -> str:
    """Body card (layout, cell counts, costs) via plantbraingrid.body_render."""
    fname = f"cluster_{cluster_id}_body_{plan_idx}.png"
    render_card(layout, os.path.join(img_dir, fname), title=plan_key,
                header=f"{count} plants ({pct:.1f}%)")
    return f"images/{fname}"


# ---------------------------------------------------------------------------
# Population: who is analysed (living plants from a snapshot, or logged births)
# ---------------------------------------------------------------------------

class Population:
    """Plants to analyse. layouts[i] is the plant's real body as
    [(cell_name, dx, dy), ...] relative to its primary cell, or None when only
    the genome is known (the body is then decoded from PLACE_CELL bytes)."""

    def __init__(self, ids, xs, ys, genomes, lifespans, layouts, source, ages=None):
        self.ids = np.asarray(ids, dtype=np.int64)
        self.xs = np.asarray(xs)
        self.ys = np.asarray(ys)
        self.genomes = genomes
        self.lifespans = np.asarray(lifespans, dtype=np.float64)
        self.layouts = layouts
        self.source = source
        # Age at the snapshot (None when the plants come from logs)
        self.ages = None if ages is None else np.asarray(ages, dtype=np.float64)

    def __len__(self):
        return len(self.ids)

    def subset(self, idx):
        idx = np.asarray(idx)
        return Population(self.ids[idx], self.xs[idx], self.ys[idx], self.genomes[idx],
                          self.lifespans[idx], [self.layouts[i] for i in idx], self.source,
                          None if self.ages is None else self.ages[idx])


def _event_lookups(events):
    birth_pos, birth_ticks, death_ticks = {}, {}, {}
    for ev, pid, tick, x, y in zip(events["event"], events["plant_id"], events["tick"],
                                   events["x"], events["y"]):
        if ev == "birth":
            birth_pos[pid] = (x, y)
            birth_ticks[pid] = tick
        elif ev == "death":
            death_ticks[pid] = tick
    return birth_pos, birth_ticks, death_ticks


def population_from_logs(genome_table, events, final_tick, min_lifespan=None) -> Population:
    """Every plant born during the logged window (the original behaviour)."""
    birth_pos, birth_ticks, death_ticks = _event_lookups(events)
    plant_ids = genome_table["plant_id"].to_pylist()
    raw = genome_table["genome"]
    keep = [i for i, pid in enumerate(plant_ids) if pid in birth_pos]
    ids = [plant_ids[i] for i in keep]
    lifespans = [death_ticks.get(pid, final_tick) - birth_ticks.get(pid, 0) for pid in ids]
    if min_lifespan is not None:
        sel = [k for k, ls in enumerate(lifespans) if ls >= min_lifespan]
        print(f"[INFO] Dropped {len(ids) - len(sel)} plants with lifespan < {min_lifespan} ticks")
        keep = [keep[k] for k in sel]
        ids = [ids[k] for k in sel]
        lifespans = [lifespans[k] for k in sel]
    genomes = np.array([np.frombuffer(raw[i].as_py(), dtype=np.uint8) for i in keep],
                       dtype=np.uint8).reshape(len(keep), -1)
    return Population(ids, [birth_pos[p][0] for p in ids], [birth_pos[p][1] for p in ids],
                      genomes, lifespans, [None] * len(ids), "plants born during the log")


def load_snapshot(path: str):
    """Load a save file. Returns (sim, header) or (None, None) without bindings."""
    try:
        sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
        import _plantbraingrid as pbg
    except ImportError as e:
        print(f"[WARN] Cannot load snapshot without the C++ bindings: {e}")
        return None, None
    with open(path, "rb") as f:
        data = f.read(40)
    w, h = struct.unpack_from("<II", data, 24)
    seed, = struct.unpack_from("<Q", data, 32)
    sim = pbg.Simulation(w, h, seed)
    sim.load_state(path)
    return sim, {"width": w, "height": h, "seed": seed}


def population_from_snapshot(sim, death_ticks=None, final_tick=None) -> Population:
    """Every plant alive in the snapshot, with its real body. If the logs replay
    from this snapshot, lifespans run to death (or the end of the replay);
    otherwise they are current ages."""
    start_tick = sim.tick()
    ids, xs, ys, genomes, lifespans, layouts, ages = [], [], [], [], [], [], []
    for p in sim.plants():
        pos = p.primary_position()
        layout = []
        for c in p.cells():
            name = CELL_TYPE_NAMES.get(int(c.type), str(c.type))
            if name != "Primary":
                layout.append((name, c.position.x - pos.x, c.position.y - pos.y))
        ages.append(p.age())
        age = p.age()
        if death_ticks is not None:
            age += death_ticks.get(p.id(), final_tick) - start_tick
        ids.append(p.id())
        xs.append(pos.x)
        ys.append(pos.y)
        genomes.append(np.frombuffer(p.brain().memory()[:GENOME_LEN], dtype=np.uint8))
        lifespans.append(age)
        layouts.append(layout)
    return Population(ids, xs, ys, np.array(genomes, dtype=np.uint8).reshape(len(ids), -1),
                      lifespans, layouts, f"plants alive at tick {start_tick:,}", ages)


def snapshot_stats(sim) -> dict:
    """Headline numbers for the state in a save file."""
    cell_counts: Counter = Counter()
    sizes, ages = [], []
    for p in sim.plants():
        cells = p.cells()
        sizes.append(len(cells))
        ages.append(p.age())
        for c in cells:
            cell_counts[CELL_TYPE_NAMES.get(int(c.type), str(c.type))] += 1
    return {
        "tick": sim.tick(), "plants": len(sizes), "seeds": sim.seed_count(),
        "cells": int(sum(sizes)), "cell_counts": cell_counts,
        "mean_cells": float(np.mean(sizes)) if sizes else 0.0,
        "max_cells": int(max(sizes)) if sizes else 0,
        "mean_age": float(np.mean(ages)) if ages else 0.0,
        "median_age": float(np.median(ages)) if ages else 0.0,
    }


# Species: one definition for every tool, in plantbraingrid/species.py
from plantbraingrid.species import (  # noqa: E402,F401
    SPECIES_MAX, SPECIES_COVERAGE, SPECIES_MIN_SHARE, SPECIES_MIN_SILHOUETTE,
    SPECIES_PENALTY, SPECIES_METHOD_VERSION, choose_species_cut, cluster_species,
    MAX_CLUSTERED, species_labels)


def species_name(label: int) -> str:
    return f"S{label + 1}" if label >= 0 else "minor"


MINOR_COLOR = (0.45, 0.45, 0.45, 1.0)


def species_color(label: int, palette) -> tuple:
    return palette[label] if label >= 0 else MINOR_COLOR


# ---------------------------------------------------------------------------
# Folded-in high-level plots
# ---------------------------------------------------------------------------

def parse_sim_log(path: str):
    """(tick, plants, seeds) rows from a big_sim.sh sim.log; later rows win when a
    resumed run repeats ticks."""
    import re
    pat = re.compile(r"tick\s+(\d+)\s+plants=\s*(\d+)\s+seeds=\s*(\d+)")
    rows = {}
    with open(path, errors="replace") as f:
        for line in f:
            m = pat.search(line)
            if m:
                t, p, s = map(int, m.groups())
                rows[t] = (p, s)
    ticks = sorted(rows)
    return ticks, [rows[t][0] for t in ticks], [rows[t][1] for t in ticks]


def plot_run_history(sim_log: str, img_dir: str, mark_tick=None) -> str:
    ticks, plants, seeds = parse_sim_log(sim_log)
    if mark_tick is not None:  # up to the analysed snapshot, like every other plot
        keep = [i for i, t in enumerate(ticks) if t <= mark_tick]
        ticks, plants, seeds = ([v[i] for i in keep] for v in (ticks, plants, seeds))
    if not ticks:
        return ""
    fig, ax = plt.subplots(figsize=(10, 3.6))
    ax.plot(ticks, plants, color="#4fc3f7", linewidth=1.0, label="plants")
    ax.plot(ticks, seeds, color="#ffb74d", linewidth=0.8, label="seeds in flight")
    if mark_tick is not None:
        ax.axvline(mark_tick, color="white", linestyle=":", linewidth=0.8,
                   label=f"analysed snapshot ({mark_tick:,})")
    ax.set_xlabel("Tick")
    ax.set_ylabel("Count")
    ax.set_title("Whole run (from sim.log)")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=8, loc="upper left")
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "run_history.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/run_history.png"


def _shared_matrix(genomes, order, cond_d=None):
    """Bytes shared between every pair of plants, rows and columns in `order`,
    floored at the chance level (1 in 256). Coloured on a log scale from
    there up: unrelated genomes differ in nearly every byte, so on a linear
    difference scale a lineage sharing ~10% of its bytes looks like noise.
    Returns (matrix, genome length, chance level)."""
    from scipy.spatial.distance import pdist, squareform
    if cond_d is None:
        cond_d = pdist(genomes, metric="hamming") * genomes.shape[1]
    D = squareform(np.asarray(cond_d, dtype=np.float32))[np.ix_(order, order)]
    L = genomes.shape[1]
    chance = L / 256
    return np.maximum(L - D, chance), L, chance


def plot_relatedness(genomes, labels, leaf_order, palette, img_dir, cond_d=None,
                     title="Genome relatedness", fname="relatedness.png") -> str:
    """Pairwise byte-difference heatmap of every plant, rows in dendrogram
    order, with a species colour strip along both axes. `cond_d` is the
    condensed distance vector from cluster_species (computed if not given)."""
    from matplotlib.colors import ListedColormap, LogNorm
    order = np.asarray(leaf_order)
    lab = labels[order]
    shared, L, chance = _shared_matrix(genomes, order, cond_d)

    fig = plt.figure(figsize=(9.5, 8.5))
    ax = fig.add_axes([0.08, 0.06, 0.74, 0.82])
    strip_l = fig.add_axes([0.055, 0.06, 0.02, 0.82])
    strip_t = fig.add_axes([0.08, 0.885, 0.74, 0.02])
    cax = fig.add_axes([0.85, 0.06, 0.025, 0.82])

    # Antialiased: thousands of rows are resampled to the image's pixels
    im = ax.imshow(shared, cmap="inferno", norm=LogNorm(vmin=chance, vmax=L),
                   interpolation="antialiased", aspect="auto")
    ax.set_xticks([])
    ax.set_yticks([])

    uniq = sorted(set(lab.tolist()))
    cmap = ListedColormap([species_color(u, palette) for u in uniq])
    idx = np.array([uniq.index(v) for v in lab])
    strip_l.imshow(idx[:, None], cmap=cmap, vmin=0, vmax=len(uniq) - 1, aspect="auto",
                   interpolation="nearest")
    strip_t.imshow(idx[None, :], cmap=cmap, vmin=0, vmax=len(uniq) - 1, aspect="auto",
                   interpolation="nearest")
    for s in (strip_l, strip_t):
        s.set_xticks([])
        s.set_yticks([])
    # Species labels along the left strip, at the middle of each run
    start = 0
    for i in range(1, len(lab) + 1):
        if i == len(lab) or lab[i] != lab[start]:
            if lab[start] >= 0 and i - start >= len(lab) * 0.03:
                strip_l.text(-0.6, (start + i - 1) / 2, species_name(lab[start]),
                             ha="right", va="center", fontsize=8, color="white")
            start = i
    fig.colorbar(im, cax=cax, label=f"bytes shared, of {L} (log scale; bottom = chance)")
    strip_t.set_title(f"{title} — {len(order)} plants, dendrogram order", fontsize=10)
    fig.savefig(os.path.join(img_dir, fname), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return f"images/{fname}"


def plot_species_map(pop, labels, palette, img_dir, world_w, world_h, water=None) -> str:
    """water: the water supply map, drawn faintly underneath (brighter =
    wetter ground), or None."""
    fig, ax = plt.subplots(figsize=(8.5, 8))
    ax.set_facecolor("black")
    if water is not None:
        ax.imshow(water, origin="upper", cmap="Greys_r", alpha=0.35,
                  vmin=0, vmax=max(float(np.max(water)), 1e-9),
                  extent=[0, world_w, world_h, 0], aspect="equal")
    minor = labels < 0
    if minor.any():
        ax.scatter(pop.xs[minor], pop.ys[minor], s=3, color=MINOR_COLOR, alpha=0.5,
                   linewidths=0, label=f"minor species (n={int(minor.sum())})")
    n_species = int(labels.max() + 1) if (labels >= 0).any() else 0
    for sp in range(n_species):
        m = labels == sp
        ax.scatter(pop.xs[m], pop.ys[m], s=5, color=palette[sp], linewidths=0,
                   label=f"{species_name(sp)} (n={int(m.sum())})")
    ax.set_xlim(0, world_w)
    ax.set_ylim(world_h, 0)
    ax.set_aspect("equal")
    ax.set_xlabel("X")
    ax.set_ylabel("Y")
    ax.set_title(f"Species map — {len(pop):,} {pop.source}"
                 + (" (grey: water supply)" if water is not None else ""), fontsize=10)
    ax.legend(fontsize=7, markerscale=3, loc="center left", bbox_to_anchor=(1.01, 0.5),
              frameon=False)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "species_map.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/species_map.png"


def _layout_of(pop, i):
    """Real body if known, otherwise decoded from the genome."""
    if pop.layouts[i] is not None:
        return pop.layouts[i]
    return extract_body_layout(bytes(pop.genomes[i]))


def body_shape_counts(pop, idx) -> tuple[Counter, dict]:
    """Count exact body shapes (cell types at offsets) among plants idx."""
    counter: Counter = Counter()
    examples = {}
    for i in idx:
        layout = _layout_of(pop, i)
        key = tuple(sorted((dx, dy, name) for name, dx, dy in layout))
        counter[key] += 1
        examples.setdefault(key, layout)
    return counter, examples


def typical_bodies(pop, idx, n, min_age=200):
    """Up to n representative bodies for plants idx: [(layout, count, pool)].
    Seedlings would dominate an exact-shape count, so only plants at least
    min_age ticks old are used when ages are known (and enough exist). Shapes
    rank by how many plants share them, ties by closeness to the pool's median
    cell count, so unique mature bodies still give a typical example."""
    pool = np.asarray(idx)
    if pop.ages is not None:
        adults = pool[pop.ages[pool] >= min_age]
        if len(adults) >= max(3, len(pool) // 5):
            pool = adults
    counter, examples = body_shape_counts(pop, pool)
    median_cells = np.median([len(k) for k in counter.elements()]) if counter else 0
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], abs(len(kv[0]) - median_cells)))
    return [(examples[k], c, len(pool)) for k, c in ranked[:n]], len(pool) < len(idx)


def _draw_body(ax, layout):
    draw_body(ax, layout)


def plot_species_bodies(pop, labels, palette, img_dir, n_species, per_species=4) -> str:
    """Gallery: one row per species, its most common exact body shapes."""
    from matplotlib.patches import Patch
    rows = [sp for sp in range(n_species)]
    if not rows:
        return ""
    fig, axes = plt.subplots(len(rows), per_species + 1,
                             figsize=(1.9 * (per_species + 1), 1.9 * len(rows)),
                             squeeze=False,
                             gridspec_kw={"width_ratios": [1.3] + [1] * per_species})
    used = set()
    for r, sp in enumerate(rows):
        idx = np.flatnonzero(labels == sp)
        top, adults_only = typical_bodies(pop, idx, per_species)
        head = axes[r][0]
        head.axis("off")
        sizes = [len(_layout_of(pop, i)) + 1 for i in idx]
        head.text(0.0, 0.62, species_name(sp), fontsize=13, fontweight="bold",
                  color=palette[sp], transform=head.transAxes)
        head.text(0.0, 0.40, f"{len(idx):,} plants\n{np.mean(sizes):.1f} cells avg",
                  fontsize=8, color="white", va="top", transform=head.transAxes)
        for c in range(per_species):
            ax = axes[r][c + 1]
            if c >= len(top):
                ax.axis("off")
                continue
            layout, cnt, pool = top[c]
            _draw_body(ax, layout)
            used.update(name for name, _, _ in layout)
            ax.set_title(f"{cnt / pool * 100:.0f}%" if cnt > 1 else "typical (unique)",
                         fontsize=8, pad=2)
            for s in ax.spines.values():
                s.set_color(palette[sp] if c == 0 else "#444444")
    used.add("Primary")
    handles = []
    for name in sorted(used, key=lambda n: CELL_NAME_TO_ID.get(n, 99)):
        r, g, b = CELL_COLORS_RGB.get(CELL_NAME_TO_ID.get(name, 0), (255, 0, 240))
        handles.append(Patch(facecolor=(r / 255, g / 255, b / 255), label=name))
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 7), fontsize=8,
               frameon=False, bbox_to_anchor=(0.5, y))
    src = "real bodies" if pop.layouts and pop.layouts[0] is not None else "decoded from genomes"
    who = "plants aged 200+ ticks" if pop.ages is not None else "all plants"
    fig.suptitle(f"Most common body plans per species ({src}, {who}; % sharing the exact shape)",
                 fontsize=11)
    plt.tight_layout(rect=(0, 0.03, 1, 0.97))
    fig.savefig(os.path.join(img_dir, "species_bodies.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/species_bodies.png"


def plot_species_composition(labels, palette, img_dir, n_species) -> str:
    counts = [int((labels == sp).sum()) for sp in range(n_species)]
    minor = int((labels < 0).sum())
    names = [species_name(sp) for sp in range(n_species)] + (["minor"] if minor else [])
    vals = counts + ([minor] if minor else [])
    colors = [palette[sp] for sp in range(n_species)] + ([MINOR_COLOR] if minor else [])
    fig, ax = plt.subplots(figsize=(8, 0.9 + 0.28 * len(vals)))
    y = np.arange(len(vals))[::-1]
    ax.barh(y, vals, color=colors)
    ax.set_yticks(y)
    ax.set_yticklabels(names, fontsize=8)
    total = max(sum(vals), 1)
    for yi, v in zip(y, vals):
        ax.text(v, yi, f"  {v:,} ({v / total * 100:.0f}%)", va="center", fontsize=7)
    ax.set_xlabel("Plants")
    ax.set_xlim(0, max(vals) * 1.25 if vals else 1)
    ax.set_title("Species sizes", fontsize=10)
    ax.grid(True, axis="x", alpha=0.25)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "species_sizes.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/species_sizes.png"


# ---------------------------------------------------------------------------
# Resources: soil supply and stock, light
# ---------------------------------------------------------------------------
#
# Each tile has a static per-tick supply (the Perlin terrain x
# *_supply_scale, before the season multiplier) and a current stock
# (World water_level / nutrient_level, starting at soil_initial_level x
# supply / highest supply on the map).
# Every soil_update_interval ticks the stock gains supply x season x interval
# and diffuses. Archived builds apply stock-dependent refill. Root budgets
# and local soil draw estimates use the corresponding engine's rule. Shade: every leaf adds near points to the tiles
# within leaf_shade_near_radius of it and far points out to leaf_shade_radius
# (Manhattan); a leaf's efficiency falls linearly with the points cast by
# other plants' leaves, never below leaf_min_efficiency, times the season's
# light.

# Sequential colormaps, dark to light, one hue per resource
RESOURCE_CMAPS = {
    "water": LinearSegmentedColormap.from_list("water", ["#000000", "#0d3b75", "#1e88e5", "#bbdefb"]),
    "nutrients": LinearSegmentedColormap.from_list("nutrients", ["#000000", "#5d2a00", "#ef6c00", "#ffe0b2"]),
    "light": LinearSegmentedColormap.from_list("light", ["#000000", "#4a3b00", "#c8a200", "#fff59d"]),
    "shade": LinearSegmentedColormap.from_list("shade", ["#000000", "#1b3a1b", "#43a047", "#c5e1a5"]),
}


def _pbg_module():
    sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
    import _plantbraingrid as pbg
    return pbg


def save_file_version(path: str):
    """Format version of a save file (u32 after the magic), or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
        return struct.unpack_from("<I", head, 4)[0] if len(head) == 8 else None
    except OSError:
        return None


def resource_arrays(world_w, world_h, world_seed, sim=None) -> dict | None:
    """Whole-map grids of the soil and light, from a loaded sim when available
    (otherwise a fresh world from the seed: starting stock, no
    plants). Keys: water, nutrients (current stock), water_supply,
    nutrient_supply (per tick, before the season multiplier), shade (points
    per tile, every leaf's), light (0..1: a new plant's SmallLeaf at that
    shade, before the season's light), cell_type, leaves (the living plants'
    leaves with their own shade, from a loaded sim), plus the season."""
    try:
        pbg = _pbg_module()
        world = sim.world() if sim is not None else pbg.World(world_w, world_h, world_seed)
        v = world.view(0, 0, world.width(), world.height())
        out = {k: np.asarray(v[k], dtype=np.float64)
               for k in ("water", "nutrients", "water_supply", "nutrient_supply", "light")}
        out["cell_type"] = np.asarray(v["cell_type"])
        cfg = pbg.get_config()
        if "shade" in v:
            out["shade"] = np.asarray(v["shade"], dtype=np.float64)
        else:  # older bindings: no shade map
            out["shade"] = np.zeros_like(out["light"])
        floor = float(getattr(cfg, "leaf_min_efficiency", 0.0))
        out["thresholds"] = {
            "SmallLeaf": (float(getattr(cfg, "small_leaf_shade_full", 0.0)),
                          float(getattr(cfg, "small_leaf_shade_zero", 20.0)), floor),
            "BigLeaf": (float(getattr(cfg, "big_leaf_shade_full", 5.0)),
                        float(getattr(cfg, "big_leaf_shade_zero", 25.0)), floor),
        }
        out["kernel"] = {k: int(getattr(cfg, k, 0)) for k in (
            "leaf_shade_radius", "leaf_shade_near_radius", "small_leaf_shade_near",
            "small_leaf_shade_far", "big_leaf_shade_near", "big_leaf_shade_far")}
        out["leaves"] = ({k: np.asarray(a) for k, a in sim.leaf_table().items()}
                         if sim is not None and hasattr(sim, "leaf_table") else None)
        idx = world.current_season_index()
        seasons = list(cfg.seasons)
        out["season"] = seasons[idx].name if 0 <= idx < len(seasons) else str(idx)
        out["light_mult"] = world.current_light_multiplier()
        out["water_mult"] = world.current_water_multiplier()
        out["nutrient_mult"] = world.current_nutrient_multiplier()
        out["tick"] = world.tick()
        out["live"] = sim is not None
        return out
    except Exception as e:  # noqa: BLE001 — resource maps are optional
        print(f"[WARN] Could not read soil and light maps: {e}")
        return None


def _soil_params():
    cfg = _pbg_module().get_config()
    cap = float(getattr(cfg, "soil_capacity", 100.0))
    return {
        "capacity": cap,
        "uncapped": bool(getattr(cfg, "soil_uncapped", False)),
        "draw_falloff": float(getattr(cfg, "soil_draw_falloff_level", 50.0)),
        # Amendment D1: refill slows from this level to 0 at capacity. Builds
        # without it clamp at capacity instead (the same as falloff == cap).
        "refill_falloff": float(getattr(cfg, "soil_refill_falloff_level", cap)),
        "interval": max(1, int(getattr(cfg, "soil_update_interval", 8))),
        "rates": {  # (water, nutrients) per tick from a tile at >= draw_falloff
            "FiberRoot": (cfg.fiber_root_water_rate, cfg.fiber_root_nutrient_rate),
            "TapRoot": (cfg.tap_root_water_rate, cfg.tap_root_nutrient_rate),
            "Primary": (cfg.primary_water_rate, 0.0),
        },
    }


def resource_summary(res: dict) -> dict:
    """Per resource: stock statistics, supply this season, the inflow the
    current stock would actually take in (refill slows as tiles fill), and a
    rough estimate of what every root and primary on the map draws per tick
    from the current stock (an upper bound: disabled roots count and the
    no-waste cap at full plant storage is ignored). Plus leaf light numbers."""
    p = _soil_params()
    ct = res["cell_type"]
    out = {}
    for key, supply_key, mult_key, col in (("water", "water_supply", "water_mult", 0),
                                            ("nutrients", "nutrient_supply", "nutrient_mult", 1)):
        level, supply, mult = res[key], res[supply_key], res[mult_key]
        nominal = supply * mult
        cap, rf = p["capacity"], p["refill_falloff"]
        if p["uncapped"]:
            batch = nominal * p["interval"]
        else:
            factor = (np.clip((cap - level) / (cap - rf), 0.0, 1.0) if cap > rf
                      else (level < cap).astype(float))
            batch = np.minimum(nominal * p["interval"] * factor, np.maximum(0.0, cap - level))
        rate = np.zeros_like(level)
        for name, rates in p["rates"].items():
            rate[ct == CELL_NAME_TO_ID[name]] = rates[col]
        f = p["draw_falloff"]
        falloff = np.minimum(1.0, level / f) if f > 0 else np.ones_like(level)
        draw = np.minimum(rate * falloff, level)
        if p["uncapped"] and key == "water":
            from scipy.ndimage import convolve
            y, x = np.ogrid[-3:4, -3:4]
            diamond = (np.abs(x) + np.abs(y) <= 3).astype(float)
            for name in ("FiberRoot", "TapRoot"):
                root_rate = p["rates"][name][0]
                tiles = ct == CELL_NAME_TO_ID[name]
                accessible = convolve(np.minimum(root_rate * falloff, level), diamond,
                                      mode="constant", cval=0)
                draw[tiles] = np.minimum(root_rate, accessible[tiles])
        out[key] = {
            "mean": float(level.mean()), "median": float(np.median(level)),
            "min": float(level.min()), "max": float(level.max()),
            "below_falloff": float((level < f).mean()), "below_10": float((level < 10).mean()),
            "full": float((level >= cap).mean()),
            "supply_mean": float(supply.mean()), "mult": float(mult),
            "supply_total": float(nominal.sum()), "inflow_total": float(batch.sum() / p["interval"]),
            "draw_total": float(draw.sum()), "drawing_tiles": int((rate > 0).sum()),
            "root_tiles_below_falloff": float((level[rate > 0] < f).mean()) if (rate > 0).any() else 0.0,
        }
    lv = res.get("leaves")
    eff = lv["efficiency"] if lv is not None else np.zeros(0)
    shade = lv["shade"] if lv is not None else np.zeros(0)
    out["light"] = {
        "leaves": int(eff.size),
        "leaf_mean": float(eff.mean()) if eff.size else 1.0,
        "leaf_shaded": float((eff < 1.0).mean()) if eff.size else 0.0,
        "leaf_shade_mean": float(shade.mean()) if shade.size else 0.0,
        "empty_shaded": float((res["shade"][ct == 0] > 0).mean()) if (ct == 0).any() else 0.0,
        "mult": float(res["light_mult"]),
    }
    out["params"] = p
    return out


def _map_panel(ax, fig, arr, cmap, title, label, vmin=0.0, vmax=None):
    vmax = float(arr.max()) if vmax is None else vmax
    extend = "max" if float(arr.max()) > vmax * 1.0001 else "neither"
    im = ax.imshow(arr, origin="upper", aspect="equal", cmap=cmap, vmin=vmin,
                   vmax=max(vmax, vmin + 1e-9), interpolation="nearest")
    ax.set_title(title, fontsize=9)
    ax.set_xticks([])
    ax.set_yticks([])
    cb = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.02, extend=extend)
    cb.set_label(label, fontsize=8)
    cb.ax.tick_params(labelsize=7)


def plot_soil_maps(res: dict, summ: dict, img_dir: str) -> str:
    """Rows water / nutrients; columns supply map, current stock map, stock
    histogram with the draw falloff and refill falloff levels marked."""
    p = summ["params"]
    cap = p["capacity"]
    fig, axes = plt.subplots(2, 3, figsize=(16, 10.5),
                             gridspec_kw={"width_ratios": [1, 1, 0.9]})
    for r, (key, supply_key, label) in enumerate((("water", "water_supply", "Water"),
                                                  ("nutrients", "nutrient_supply", "Nutrients"))):
        cmap = RESOURCE_CMAPS[key]
        s = summ[key]
        _map_panel(axes[r][0], fig, res[supply_key], cmap,
                   f"{label} supply (static), x{s['mult']:g} in {res['season']}",
                   "units / tick, before season")
        stock_note = "" if res["live"] else " (fresh world)"
        _map_panel(axes[r][1], fig, res[key], cmap,
                   f"{label} stock at tick {res['tick']:,}{stock_note}", "units in tile",
                   vmax=max(cap, float(np.percentile(res[key], 95))) if p["uncapped"] else cap)
        ax = axes[r][2]
        level = res[key].ravel()
        top = max(cap, float(level.max()))
        ax.hist(level, bins=np.linspace(0, top * 1.0001, 51), color=cmap(0.6), edgecolor="black",
                linewidth=0.3)
        ax.set_yscale("log")
        markers = [(10, "10", ":"), (p["draw_falloff"], "draw falloff", "--")]
        if not p["uncapped"]:
            markers.append((p["refill_falloff"], "refill slows", "-."))
        for x, txt, ls in markers:
            if 0 < x < top:
                ax.axvline(x, color="#dddddd", linestyle=ls, linewidth=0.9)
                ax.text(x, 1.0, f" {txt}", rotation=90, va="top", ha="right", fontsize=7,
                        color="#dddddd", transform=ax.get_xaxis_transform())
        ax.set_xlabel(f"{label.lower()} stock (units)", fontsize=8)
        ax.set_ylabel("tiles (log)", fontsize=8)
        ax.tick_params(labelsize=7)
        ax.set_title(f"mean {s['mean']:.1f}, median {s['median']:.1f}; "
                     f"{s['below_falloff'] * 100:.1f}% < {p['draw_falloff']:g}, "
                     f"{s['below_10'] * 100:.1f}% < 10", fontsize=9)
        ax.grid(True, axis="y", alpha=0.2)
    fig.suptitle("Soil: supply (what flows in) and stock (what is there now)", fontsize=11)
    plt.tight_layout(rect=(0, 0, 1, 0.97))
    fig.savefig(os.path.join(img_dir, "soil_maps.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "images/soil_maps.png"


def _efficiency_map(shade, full, zero, floor=0.0):
    """leaf_shade_efficiency of every tile's shade with these thresholds."""
    if zero <= full:
        return np.maximum((shade <= full).astype(np.float64), floor)
    return np.maximum(np.clip(1.0 - (shade - full) / (zero - full), 0.0, 1.0), floor)


def plot_light_map(res: dict, summ: dict, img_dir: str) -> str:
    """Top: shade points per tile, and the efficiency a new plant's SmallLeaf
    and BigLeaf would get there. Bottom: the real leaves' efficiency per leaf
    type (their own plant's shade excluded)."""
    lt = summ["light"]
    fig = plt.figure(figsize=(17, 10.5))
    gs = fig.add_gridspec(2, 3, height_ratios=[1, 0.7])
    shade = res["shade"]
    th = res["thresholds"]
    top = max(th["BigLeaf"][1], th["SmallLeaf"][1], 1.0) * 1.5
    _map_panel(fig.add_subplot(gs[0, 0]), fig, shade, RESOURCE_CMAPS["shade"],
               f"Shade points at tick {res['tick']:,} (every leaf's, own plant included)",
               "points", vmax=top)
    for col, name in ((1, "SmallLeaf"), (2, "BigLeaf")):
        full, zero, floor = th[name]
        _map_panel(fig.add_subplot(gs[0, col]), fig, _efficiency_map(shade, full, zero, floor),
                   RESOURCE_CMAPS["light"],
                   f"New {name}'s efficiency (1 up to {full:g} pts, {floor:g} from "
                   f"{full + (zero - full) * (1 - floor):g}); "
                   f"x {lt['mult']:g} in {res['season']}", "efficiency, 0..1", vmax=1.0)
    a2 = fig.add_subplot(gs[1, :2])
    a3 = fig.add_subplot(gs[1, 2])
    lv = res.get("leaves")
    if lv is not None and lv["efficiency"].size:
        for name, color in (("SmallLeaf", "#9ccc65"), ("BigLeaf", "#26a69a")):
            m = lv["cell_type"] == CELL_NAME_TO_ID[name]
            if m.any():
                a2.hist(lv["efficiency"][m], bins=np.linspace(0, 1.0001, 21), color=color,
                        alpha=0.75, edgecolor="black", linewidth=0.3,
                        label=f"{name} ({int(m.sum()):,}, mean {lv['efficiency'][m].mean():.2f})")
                a3.hist(lv["shade"][m], bins=40, color=color, alpha=0.75, edgecolor="black",
                        linewidth=0.3, label=name)
        a2.legend(fontsize=8, frameon=False)
        a3.legend(fontsize=8, frameon=False)
        a2.set_title(f"{lt['leaves']:,} leaves: mean efficiency {lt['leaf_mean']:.2f}, "
                     f"{lt['leaf_shaded'] * 100:.0f}% below 1", fontsize=9)
        a3.set_title(f"Leaves' shade from other plants (mean {lt['leaf_shade_mean']:.1f} pts)",
                     fontsize=9)
    else:
        a2.set_title("no leaves (or no loaded simulation)", fontsize=9)
    a2.set_xlabel("leaf light efficiency (energy x this)", fontsize=8)
    a2.set_ylabel("leaves", fontsize=8)
    a3.set_xlabel("shade points from other plants", fontsize=8)
    for ax in (a2, a3):
        ax.tick_params(labelsize=7)
        ax.grid(True, axis="y", alpha=0.2)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "light_map.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "images/light_map.png"


def resource_section(res: dict, img_dir: str, save_version=None) -> list:
    """Markdown lines for the Resources section."""
    summ = resource_summary(res)
    p = summ["params"]
    lines = ["## Resources", ""]
    if p["uncapped"]:
        inflow_note = "regardless of its stock or occupancy"
        draw_note = ("Roots share water over Manhattan distance 3; nutrients come from their own tile. "
                     f"Each soil tile's per-root offer declines below {p['draw_falloff']:g} units.")
    else:
        inflow_note = (f"(slowing to nothing as it fills from {p['refill_falloff']:g} to {p['capacity']:g})"
                       if p["refill_falloff"] < p["capacity"] else f"(up to {p['capacity']:g})")
        draw_note = (f"Each enabled root draws its full rate from a tile holding {p['draw_falloff']:g}+ "
                     "and proportionally less below that.")
    lines.append(
        f"Season at tick {res['tick']:,}: **{res['season']}** (light x{res['light_mult']:g}, "
        f"water inflow x{res['water_mult']:g}, nutrient inflow x{res['nutrient_mult']:g}). "
        f"*Supply* is each tile's fixed inflow per tick before the season multiplier; *stock* "
        f"is what the tile holds now. Every {p['interval']} ticks each tile gains supply x "
        f"season x {p['interval']} "
        f"{inflow_note} and is then blurred with the tiles around it. "
        f"Dead plants return their water and nutrients to their tiles. {draw_note}")
    lines.append("")
    if not res["live"]:
        lines.append("> No snapshot loaded: stock and light are those of a fresh world "
                     "(the starting stock, scaled to each tile's supply; no plants).")
        lines.append("")
    elif save_version is not None and save_version < 3:
        lines.append(f"> This save is format version {save_version}, which has no soil: the "
                     f"stock shown is a new world's starting stock, not the run's real soil.")
        lines.append("")
    lines.append("| | Water | Nutrients |")
    lines.append("|---|---|---|")
    w, n = summ["water"], summ["nutrients"]

    def row(label, fmt):
        lines.append(f"| {label} | {fmt(w)} | {fmt(n)} |")
    row("Stock mean / median", lambda s: f"{s['mean']:.1f} / {s['median']:.1f}")
    row("Stock min / max", lambda s: f"{s['min']:.1f} / {s['max']:.1f}")
    row(f"Tiles below {p['draw_falloff']:g} (roots draw less)",
        lambda s: f"{s['below_falloff'] * 100:.1f}%")
    row("Tiles below 10", lambda s: f"{s['below_10'] * 100:.1f}%")
    row(f"Tiles at {p['capacity']:g}+", lambda s: f"{s['full'] * 100:.1f}%")
    row("Supply per tile (mean, before season)", lambda s: f"{s['supply_mean']:.4f}/tick")
    row(f"Total supply per tick in {res['season']}",
        lambda s: f"{s['supply_total']:,.0f} (x{s['mult']:g})")
    row("Inflow per tick the current stock takes in", lambda s: f"{s['inflow_total']:,.0f}")
    row("Draw per tick by roots and primaries (rough)",
        lambda s: f"{s['draw_total']:,.0f} from {s['drawing_tiles']:,} tiles")
    row(f"Root / primary tiles below {p['draw_falloff']:g}",
        lambda s: f"{s['root_tiles_below_falloff'] * 100:.0f}%")
    lines.append("")
    lines.append("The draw is an upper bound from the grid alone. It includes switched-off roots "
                 "and ignores soil competition and finite plant storage.")
    lines.append("")
    lines.append(f"![Soil maps]({plot_soil_maps(res, summ, img_dir)})")
    lines.append("")
    lt = summ["light"]
    th = res["thresholds"]
    kn = res.get("kernel") or {}
    lines.append(
        f"Light: every leaf casts shade points on the tiles around it (Manhattan distance): "
        f"a SmallLeaf {kn.get('small_leaf_shade_near', '?')} within {kn.get('leaf_shade_near_radius', '?')} "
        f"tiles and {kn.get('small_leaf_shade_far', '?')} out to {kn.get('leaf_shade_radius', '?')}, "
        f"a BigLeaf {kn.get('big_leaf_shade_near', '?')} and {kn.get('big_leaf_shade_far', '?')}. "
        f"A leaf's shade is the points on its tile from other plants' leaves. Its energy is "
        f"rate x season light ({lt['mult']:g} now) x efficiency, which falls linearly from 1 at "
        f"{th['SmallLeaf'][0]:g} to 0 at {th['SmallLeaf'][1]:g} points for a SmallLeaf, "
        f"{th['BigLeaf'][0]:g} to {th['BigLeaf'][1]:g} for a BigLeaf, and is never below "
        f"{th['SmallLeaf'][2]:g}. "
        f"The maps show the summed points and what a new plant's leaf would get there. "
        + (f"{lt['leaves']:,} leaves, mean efficiency {lt['leaf_mean']:.2f}, "
           f"{lt['leaf_shaded'] * 100:.0f}% below 1; {lt['empty_shaded'] * 100:.0f}% of empty "
           f"tiles are in some leaf's shade." if lt["leaves"] else "No leaves on the map."))
    lines.append("")
    lines.append(f"![Light map]({plot_light_map(res, summ, img_dir)})")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Body plans over time: what each plant builds and tries to build
# ---------------------------------------------------------------------------

# CellActionRecord::Kind and ::Outcome (src/core/simulation.hpp)
KIND_PLACE, KIND_REMOVE, KIND_TOGGLE = range(3)
(OUT_PLACED, OUT_CONFLICT, OUT_OWN, OUT_REJECTED, OUT_OOB,
 OUT_REMOVED, OUT_NO_CELL, OUT_SWITCHED, OUT_ALREADY_SET, OUT_UNAFFORDABLE) = range(10)


def load_cell_actions(log_dir: str):
    """cell_actions.parquet as a dict of columns (older logs: placements.parquet,
    which held placements only), or None."""
    path = os.path.join(log_dir, "cell_actions.parquet")
    if os.path.exists(path):
        return pq.read_table(path).to_pydict()
    path = os.path.join(log_dir, "placements.parquet")
    if os.path.exists(path):
        t = pq.read_table(path).to_pydict()
        t["kind"] = [KIND_PLACE] * len(t["plant_id"])
        return t
    return None
_PLACEABLE_IDS = set(range(2, 14))  # every CellType but Empty and Primary


class PlantPlans:
    """Per-plant body plans over a replay window, from the placements in
    cell_actions.parquet and from bodies.parquet.

    A plant's plan is every offset (relative to its primary) where it held a
    cell or attempted a placement at a valid adjacent location (placed,
    re-placed on its own cell, cancelled by a conflict, or blocked by a thorn
    while adjacent). Attempts off the world or not touching the body are left
    out. Each offset gets the cell type the plant most often put or tried
    there."""

    def __init__(self, log_dir: str, birth_ticks: dict, death_ticks: dict, final_tick: int):
        votes: dict = {}      # pid -> {(dx, dy): Counter(type)}
        self.held: dict = {}  # pid -> offsets the plant actually had a cell on
        self.first: dict = {} # pid -> {(dx, dy): first tick seen}
        self.samples: dict = {}  # pid -> {tick: [(name, dx, dy)]}

        def note(pid, off, tname, weight, tick, held):
            votes.setdefault(pid, {}).setdefault(off, Counter())[tname] += weight
            f = self.first.setdefault(pid, {})
            if off not in f or tick < f[off]:
                f[off] = tick
            if held:
                self.held.setdefault(pid, set()).add(off)

        t = load_cell_actions(log_dir)
        for kind, pid, dx, dy, ct, oc, adj, cnt, ft in zip(
                t["kind"], t["plant_id"], t["dx"], t["dy"], t["cell_type"], t["outcome"],
                t["adjacent"], t["count"], t["first_tick"]):
            if kind != KIND_PLACE or ct not in _PLACEABLE_IDS or oc == OUT_OOB:
                continue
            if oc in (OUT_CONFLICT, OUT_REJECTED) and not adj:
                continue
            note(pid, (dx, dy), CELL_TYPE_NAMES.get(ct, str(ct)), cnt, ft,
                 oc in (OUT_PLACED, OUT_OWN))

        b = pq.read_table(os.path.join(log_dir, "bodies.parquet")).to_pydict()
        for tick, pid, dx, dy, ct in zip(b["tick"], b["plant_id"], b["dx"], b["dy"], b["cell_type"]):
            name = CELL_TYPE_NAMES.get(ct, str(ct))
            s = self.samples.setdefault(pid, {}).setdefault(tick, [])
            if name == "Primary":
                continue
            s.append((name, dx, dy))
            note(pid, (dx, dy), name, 1, tick, True)

        self.plans = {pid: {off: c.most_common(1)[0][0] for off, c in offs.items()}
                      for pid, offs in votes.items()}
        # Ticks each plant was watched for, and whether its plan still gained
        # new offsets in the last quarter of that time
        self.observed, self.growing = {}, {}
        start = min(birth_ticks.values()) if birth_ticks else 0
        for pid in set(self.samples) | set(self.plans):
            t0 = birth_ticks.get(pid, start)
            t1 = death_ticks.get(pid, final_tick)
            self.observed[pid] = t1 - t0
            late = t1 - (t1 - t0) / 4
            self.growing[pid] = any(ft >= late for ft in self.first.get(pid, {}).values()) \
                and t1 - t0 >= 200

    def plan(self, pid) -> dict:
        return self.plans.get(pid, {})

    def tokens(self, pid) -> set:
        return {(dx, dy, name) for (dx, dy), name in self.plan(pid).items()}


def plan_families(pids: list, plans: PlantPlans, threshold: float):
    """Cluster plans (sets of (dx, dy, type)) by average-linkage Jaccard
    distance, so near-identical plans and open-ended growers that differ only
    in how far they got fall into one family. Returns [(member pids, medoid
    pid)] largest first."""
    from scipy.spatial.distance import pdist, squareform
    from scipy.cluster.hierarchy import linkage, fcluster

    if not pids:
        return []
    if len(pids) == 1:
        return [(list(pids), pids[0])]
    vocab: dict = {}
    rows = []
    for pid in pids:
        rows.append([vocab.setdefault(tok, len(vocab)) for tok in plans.tokens(pid)])
    X = np.zeros((len(pids), max(len(vocab), 1)), dtype=bool)
    for i, cols in enumerate(rows):
        X[i, cols] = True
    d = pdist(X, metric="jaccard")
    d = np.nan_to_num(d, nan=0.0)  # two empty plans are identical
    labels = fcluster(linkage(d, method="average"), t=threshold, criterion="distance")
    D = squareform(d)
    fams = []
    for lab in set(labels.tolist()):
        idx = np.flatnonzero(labels == lab)
        medoid = idx[np.argmin(D[np.ix_(idx, idx)].mean(axis=1))]
        fams.append(([pids[i] for i in idx], pids[medoid]))
    fams.sort(key=lambda f: -len(f[0]))
    return fams


def family_consensus(members: list, plans: PlantPlans) -> dict:
    """{(dx, dy): (type, share of members planning it, share of those that
    ever held it)} for one family."""
    have: dict = {}
    for pid in members:
        held = plans.held.get(pid, set())
        for off, name in plans.plan(pid).items():
            have.setdefault(off, []).append((name, off in held))
    n = len(members)
    out = {}
    for off, lst in have.items():
        name = Counter(nm for nm, _ in lst).most_common(1)[0][0]
        out[off] = (name, len(lst) / n, sum(h for _, h in lst) / len(lst))
    return out


_cell_rgb = cell_rgb


def _draw_consensus(ax, cons: dict, min_share=0.2):
    """Cells in their legend colour, sized by the share of the family that plans
    them (a full tile = every member); hatched when plants mostly only
    attempted the cell without ever holding it."""
    from matplotlib.patches import Rectangle
    shown = {off: v for off, v in cons.items() if v[1] >= min_share}
    pts = [(0, 0)] + list(shown)
    ax.add_patch(Rectangle((-0.45, -0.45), 0.9, 0.9, facecolor=_cell_rgb("Primary"),
                           edgecolor=(0.3, 0.3, 0.3), linewidth=0.5))
    for (dx, dy), (name, share, held) in shown.items():
        side = 0.9 * max(np.sqrt(share), 0.35)  # area tracks share
        ax.add_patch(Rectangle((dx - side / 2, dy - side / 2), side, side, facecolor=_cell_rgb(name),
                               linewidth=0.8,
                               edgecolor="white" if held < 0.5 else (0.3, 0.3, 0.3),
                               hatch="///" if held < 0.5 else None))
    _frame_cells(ax, pts)
    return {name for name, _, _ in shown.values()}


_frame_cells = frame


def _draw_consensus_box(ax, cons, x, y, w, h, edge, min_share=0.2, *,
                        card_width=None, card_height=None, gid=None):
    """_draw_consensus into a w x h box centred on (x, y) in ax's data
    coordinates (y up, cells' dy down), framed in edge; cons None draws the
    empty frame. Returns the cell names drawn."""
    from matplotlib.patches import Rectangle
    shown = {off: v for off, v in (cons or {}).items() if v[1] >= min_share}
    pts = [(0, 0)] + list(shown)
    xs_, ys_ = [p[0] for p in pts], [p[1] for p in pts]
    span = max(max(xs_) - min(xs_), max(ys_) - min(ys_), 2) / 2 + 1   # as frame()
    cx, cy = (max(xs_) + min(xs_)) / 2, (max(ys_) + min(ys_)) / 2
    sx, sy = w / (2 * span), h / (2 * span)

    def cell(dx, dy, side, **kw):
        ax.add_patch(Rectangle((x + (dx - cx - side / 2) * sx, y - (dy - cy + side / 2) * sy),
                               side * sx, side * sy, zorder=5, **kw))

    card_width = w if card_width is None else card_width
    card_height = h if card_height is None else card_height
    ax.add_patch(Rectangle((x - card_width / 2, y - card_height / 2), card_width, card_height,
                           facecolor="black", edgecolor=edge, linewidth=2.5, zorder=4, gid=gid))
    if cons is None:
        return set()
    cell(0, 0, 0.9, facecolor=_cell_rgb("Primary"), edgecolor=(0.3, 0.3, 0.3), linewidth=0.5)
    for (dx, dy), (name, share, held) in shown.items():
        cell(dx, dy, 0.9 * max(np.sqrt(share), 0.35), facecolor=_cell_rgb(name), linewidth=0.8,
             edgecolor="white" if held < 0.5 else (0.3, 0.3, 0.3),
             hatch="///" if held < 0.5 else None)
    return {name for name, _, _ in shown.values()}


def _cell_legend(fig, used, y=-0.02):
    from matplotlib.patches import Patch
    used = set(used) | {"Primary"}
    handles = [Patch(facecolor=_cell_rgb(n), label=n)
               for n in sorted(used, key=lambda n: CELL_NAME_TO_ID.get(n, 99))]
    handles.append(Patch(facecolor="none", edgecolor="white", hatch="///",
                         label="attempted, rarely held"))
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 8), fontsize=8,
               frameon=False, bbox_to_anchor=(0.5, y))


def species_plan_families(pop, labels, plans, sp, threshold, min_observed):
    idx = np.flatnonzero(labels == sp)
    pids = [int(pop.ids[i]) for i in idx if plans.observed.get(int(pop.ids[i]), 0) >= min_observed]
    return pids, plan_families(pids, plans, threshold)


# A family is drawn only when at least this share of its species' tracked
# plants belong to it and an adult (a plant at least ADULT_AGE ticks old) was
# seen holding its body
MIN_FAMILY_SHARE = 0.02
ADULT_AGE = 100
# An adult holds a family's body when a body sample has this share of the
# family's core cells (those in at least half its plans), at the same offsets
# and of the same types
HELD_CORE_SHARE = 0.75


def held_by_adult(members, cons: dict, plans, start_ages: dict, start_tick: int) -> bool:
    """Whether a member of the family, while at least ADULT_AGE ticks old, held
    the family's core body (see HELD_CORE_SHARE) in a body sample. A family
    whose plans hold nothing beyond the primary never counts as held."""
    core = {off: v[0] for off, v in cons.items() if v[1] >= 0.5} or \
        {off: v[0] for off, v in cons.items() if v[1] >= 0.2}
    if not core:
        return False
    need = max(1, int(np.ceil(HELD_CORE_SHARE * len(core))))
    for pid in members:
        a0 = start_ages.get(pid)
        if a0 is None:
            continue
        for tick, cells in plans.samples.get(pid, {}).items():
            if a0 + tick - start_tick < ADULT_AGE:
                continue
            have = {(dx, dy): n for n, dx, dy in cells}
            if sum(have.get(off) == n for off, n in core.items()) >= need:
                return True
    return False


def shown_families(pids, fams, plans, start_ages: dict, start_tick: int) -> list:
    """The families worth drawing, as [(members, medoid, consensus)], largest
    first: at least MIN_FAMILY_SHARE of the tracked plants and held by an
    adult."""
    out = []
    for members, medoid in fams:
        if len(members) < MIN_FAMILY_SHARE * len(pids):
            continue
        cons = family_consensus(members, plans)
        if held_by_adult(members, cons, plans, start_ages, start_tick):
            out.append((members, medoid, cons))
    return out


def _family_title(members, pids, plans) -> str:
    grow = np.mean([plans.growing.get(p, False) for p in members]) * 100
    return f"{len(members) / len(pids) * 100:.0f}%" + (f" · {grow:.0f}% growing" if grow >= 5 else "")


def plot_plan_gallery(species_fams, plans, palette, img_dir, per_species=4) -> str:
    """One row per species: its largest plan families worth drawing (see
    shown_families) as consensus bodies."""
    rows = [(sp, pids, fams, shown) for sp, pids, fams, shown in species_fams if shown]
    if not rows:
        return ""
    fig, axes = plt.subplots(len(rows), per_species + 1,
                             figsize=(1.9 * (per_species + 1), 2.0 * len(rows)), squeeze=False,
                             gridspec_kw={"width_ratios": [1.3] + [1] * per_species})
    used = set()
    for r, (sp, pids, fams, shown) in enumerate(rows):
        head = axes[r][0]
        head.axis("off")
        head.text(0.0, 0.62, species_name(sp), fontsize=13, fontweight="bold",
                  color=palette[sp], transform=head.transAxes)
        head.text(0.0, 0.40, f"{len(pids):,} plants tracked\n{len(shown)} of {len(fams)} plan "
                  f"families shown", fontsize=8, color="white", va="top", transform=head.transAxes)
        for c in range(per_species):
            ax = axes[r][c + 1]
            if c >= len(shown):
                ax.axis("off")
                continue
            members, _, cons = shown[c]
            used |= _draw_consensus(ax, cons)
            ax.set_title(_family_title(members, pids, plans), fontsize=8, pad=2)
            for s in ax.spines.values():
                s.set_color(palette[sp] if c == 0 else "#444444")
    _cell_legend(fig, used)
    fig.suptitle("Body plan families per species (cells each plant held or tried to place; "
                 "smaller cell = planned by fewer of the family)", fontsize=10)
    plt.tight_layout(rect=(0, 0.03, 1, 0.97))
    fig.savefig(os.path.join(img_dir, "species_bodies.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/species_bodies.png"


def species_split_tree(sp_genomes: dict, lineage, snap_tick: int):
    """Join the snapshot's species into a tree by when their lineages split.

    Each species is traced back through the tree-of-life checkpoints before
    snap_tick: its ancestor in a checkpoint is the species there whose genomes
    share the most bytes with it (as in the tree of life). Then, again and
    again, the pair of groups whose ancestor chains meet in the latest
    checkpoint is joined (ties: the pair whose genomes share the most bytes
    on average), until one group is left. A join's `split` is the tick of the
    first checkpoint (or the snapshot) at which the two were separate
    species; `before` marks groups whose chains never meet (separate already
    at the first checkpoint), and `split` is None without checkpoints.

    sp_genomes: {species: genome sample}. Returns (root, joins in order),
    nodes being {"species": sp} or {"children": [a, b], "split", "before",
    "members", "order", "ancestor"} with order 0 for the first (most recent)
    join and ancestor the commonest body plan (as in the tree of life) of the
    species in which the two lineages meet, or None."""
    rows = [cp for cp in (lineage or []) if cp["tick"] < snap_tick and cp["sizes"]]
    ticks = [cp["tick"] for cp in rows] + [snap_tick]
    R = len(rows)
    best = lambda g, gens: int(np.argmax(_mean_shared_many(g, gens)))
    parents = [None] + [[int(np.argmax(r)) for r in
                         _mean_shared_matrix(rows[i]["genomes"], rows[i - 1]["genomes"])]
                        for i in range(1, R)]
    sps = sorted(sp_genomes)
    shared = {}
    for a in sps:
        for b, v in zip(sps, _mean_shared_many(sp_genomes[a], [sp_genomes[b] for b in sps])):
            shared[(a, b)] = v
    groups = []
    for sp in sps:
        chain = [None] * R
        if R:
            chain[R - 1] = best(sp_genomes[sp], rows[R - 1]["genomes"])
            for i in range(R - 1, 0, -1):
                chain[i - 1] = parents[i][chain[i]]
        groups.append({"node": {"species": sp}, "members": [sp], "chain": chain})

    def meet(a, b):
        for i in range(R - 1, -1, -1):
            if a["chain"][i] is not None and a["chain"][i] == b["chain"][i]:
                return i
        return -1

    def body_at(i, k):
        bodies = rows[i].get("bodies") or []
        body = bodies[k] if k is not None and k < len(bodies) else None
        return body if body and body.get("cells") else None

    def ancestor_body(a, b, r):
        # The commonest body of the species the two lineages meet in; if it
        # has none tracked, the nearest earlier ancestor's along the chain.
        # Lineages that never meet: the earliest ancestor of either.
        if r >= 0:
            for i in range(r, -1, -1):
                body = body_at(i, a["chain"][i])
                if body:
                    return body
        for g in (a, b):
            for i in range(R):
                body = body_at(i, g["chain"][i])
                if body:
                    return body
        return None

    joins = []
    while len(groups) > 1:
        cands = []
        for x in range(len(groups)):
            for y in range(x + 1, len(groups)):
                a, b = groups[x], groups[y]
                sim = np.mean([shared[(p, q)] for p in a["members"] for q in b["members"]])
                cands.append((meet(a, b), sim, x, y))
        r, _, x, y = max(cands)
        a, b = groups[x], groups[y]
        node = {"children": [a["node"], b["node"]], "members": a["members"] + b["members"],
                "split": ticks[r + 1] if R else None, "before": r < 0 and R > 0,
                "order": len(joins), "ancestor": ancestor_body(a, b, r)}
        if node["before"]:
            node["split"] = ticks[0]
        joins.append(node)
        chain = [c if i <= r else None for i, c in enumerate(a["chain"])]
        groups = [g for k, g in enumerate(groups) if k not in (x, y)]
        groups.append({"node": node, "members": node["members"], "chain": chain})
    return groups[0]["node"] if groups else None, joins


def order_tree_leaves(root, block_pos: dict, block_size: dict, max_exhaustive: int = 14):
    """Flip the children of the tree's joins so its leaf order follows the
    heatmap's dendrogram order as closely as possible: fewest plant pairs
    whose species come in opposite orders (a weighted Kendall distance between
    the two block orders). Exact over every combination of flips for up to
    max_exhaustive joins, otherwise each join's children by mean block
    position. block_pos: {species: mean dendrogram position}."""
    import itertools
    joins = []

    def collect(node):
        if "children" in node:
            joins.append(node)
            for c in node["children"]:
                collect(c)
    collect(root)

    def leaves(node, flips):
        if "species" in node:
            return [node["species"]]
        a, b = node["children"]
        if flips.get(id(node)):
            a, b = b, a
        return leaves(a, flips) + leaves(b, flips)

    def cost(seq):
        c = 0
        for i in range(len(seq)):
            for j in range(i + 1, len(seq)):
                if block_pos[seq[i]] > block_pos[seq[j]]:
                    c += block_size[seq[i]] * block_size[seq[j]]
        return c

    if len(joins) <= max_exhaustive:
        best = None
        for bits in itertools.product((False, True), repeat=len(joins)):
            seq = leaves(root, {id(j): f for j, f in zip(joins, bits)})
            key = (cost(seq), seq != sorted(seq, key=block_pos.get))
            if best is None or key < best[0]:
                best = (key, seq)
        return best[1]
    mean = lambda n: np.mean([block_pos[s] for s in n.get("members", [n.get("species")])])
    flips = {id(j): mean(j["children"][0]) > mean(j["children"][1]) for j in joins}
    return leaves(root, flips)


# Species-at-a-glance tree: height of a join's split label (inches); its body
# box is as big as the species' body boxes
TREE_LABEL_H = 0.17


def _fmt_tick(t: int) -> str:
    if t >= 1_000_000:
        return f"{t / 1e6:.2f}".rstrip("0").rstrip(".") + "M"
    if t >= 1000:
        return f"{t / 1e3:.0f}k"
    return str(t)


def plot_species_overview(genomes, labels, leaf_order, palette, species_fams, plans, img_dir,
                          cond_d=None, lineage=None, snap_tick=0, xs=None, ys=None,
                          world_w=None, world_h=None, per_species=5, linear=True,
                          fname="species_overview.png") -> str:
    """One figure per snapshot, left to right: a tree joining the species by
    when their lineages split (species_split_tree), each species' name and
    size, its body plan families (shown_families), where its plants are, and
    lines in its colour to its run of the species strip beside the
    relatedness heatmap (scale on the right). species_fams: [(species, tracked
    pids, families, shown families)] for every species."""
    from matplotlib.colors import ListedColormap, LogNorm
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path

    order = np.asarray(leaf_order)
    lab = labels[order]
    N = len(order)
    fam_of = {sp: (pids, fams, shown) for sp, pids, fams, shown in species_fams}
    pos_of = {}
    for sp in fam_of:
        pos = np.flatnonzero(lab == sp)
        if len(pos):
            pos_of[sp] = pos
    if not pos_of:
        return ""

    # Tree, with each join's children ordered by where they sit in the strip
    rng = np.random.default_rng(0)
    sample = {}
    for sp in pos_of:
        idx = np.flatnonzero(labels == sp)
        if len(idx) > LINEAGE_COMPARE:
            idx = rng.choice(idx, LINEAGE_COMPARE, replace=False)
        sample[sp] = genomes[idx]
    root, joins = species_split_tree(sample, lineage, snap_tick)
    if "species" in root:
        leaves = [root["species"]]
    else:
        leaves = order_tree_leaves(root, {sp: float(p.mean()) for sp, p in pos_of.items()},
                                   {sp: len(p) for sp, p in pos_of.items()})

    def child_order(node):  # children as the leaf order has them
        if "children" in node:
            first = lambda c: min(leaves.index(s) for s in c.get("members", [c.get("species")]))
            node["children"].sort(key=first)
            for c in node["children"]:
                child_order(c)
    child_order(root)
    n = len(leaves)
    # Heatmap blocks in the tree's leaf order (each species keeps its
    # dendrogram order inside its block; minor plants go last), so no lines
    # cross; the solver keeps that as close to the dendrogram order as it can
    rest = ~np.isin(lab, leaves)
    order = np.concatenate([order[lab == sp] for sp in leaves] + [order[rest]])
    lab = labels[order]
    pos_of = {sp: np.flatnonzero(lab == sp) for sp in leaves}
    ncols = max(1, min(per_species, max((len(fam_of[s][2]) for s in leaves), default=1)))

    # Layout in inches, left to right
    top, bottom = 0.75, 0.75
    H = max(9.0, 1.3 * n + top + bottom)
    rh = (H - top - bottom) / n
    side = min(rh * 0.72, 1.06)
    # Tree x: each join as far right as its children allow (box, spine,
    # clearance), but left of every younger join whose rows overlap its own,
    # so side-by-side lineages still read in time order. Offsets from the
    # leaves' end; the tree's width is whatever the deepest chain needs.
    halfs = {}
    for node in joins:
        anc = node.get("ancestor")
        halfs[id(node)] = side / 2 if anc and anc.get("cells") else 0.06
    rows_of = lambda nd: [leaves.index(s_) for s_ in nd.get("members", [nd.get("species")])]
    span = {id(nd): (min(rows_of(nd)), max(rows_of(nd))) for nd in joins}
    age = lambda nd: -1 if nd["split"] is None else nd["split"] - (1 if nd["before"] else 0)
    xoff = {}
    for nd in sorted(joins, key=lambda nd: (-age(nd), nd["order"])):
        h = halfs[id(nd)]
        lim = []
        for c in nd["children"]:
            if "species" in c:
                lim.append(-h - 0.27)
            else:
                lim.append(xoff[id(c)] - halfs[id(c)] - 0.22 - h)
        a, b = span[id(nd)]
        for m in joins:
            if id(m) in xoff and age(m) > age(nd) and span[id(m)][0] <= b and \
                    span[id(m)][1] >= a:
                lim.append(xoff[id(m)] - 0.15)
        xoff[id(nd)] = min(lim)
    # Then line up joins of the same split tick in x, oldest first, wherever
    # every one of them can reach a common x without passing a child, its
    # parent, a time-ordered neighbour or the tree's left end
    parent = {id(c): nd for nd in joins for c in nd["children"] if "children" in c}
    xmin = min(xoff.values(), default=0.0)

    def x_bounds(nd, xo):
        h, (a, b) = halfs[id(nd)], span[id(nd)]
        lo, hi = xmin, np.inf
        for c in nd["children"]:
            hi = min(hi, -h - 0.27 if "species" in c else xo[id(c)] - halfs[id(c)] - 0.22 - h)
        if id(nd) in parent:
            pn = parent[id(nd)]
            lo = max(lo, xo[id(pn)] + halfs[id(pn)] + 0.22 + h)
        for m in joins:
            if m is nd or span[id(m)][0] > b or span[id(m)][1] < a:
                continue
            if age(m) > age(nd):
                hi = min(hi, xo[id(m)] - 0.15)
            elif age(m) < age(nd):
                lo = max(lo, xo[id(m)] + 0.15)
        return lo, hi
    xoff_aligned = dict(xoff)
    for a_ in sorted({age(nd) for nd in joins}):
        group = [nd for nd in joins if age(nd) == a_]
        if len(group) < 2:
            continue
        bnds = [x_bounds(nd, xoff_aligned) for nd in group]
        L, U = max(b[0] for b in bnds), min(b[1] for b in bnds)
        if L <= U:
            x = float(np.clip(np.median([xoff_aligned[id(nd)] for nd in group]), L, U))
            for nd in group:
                xoff_aligned[id(nd)] = x
    tree_x = 0.25
    tree_w = 0.15 + max([-xoff[id(nd)] + halfs[id(nd)] for nd in joins], default=0.2)
    label_x, label_w = tree_x + tree_w + 0.1, 1.45
    body_x0, cell_w = label_x + label_w, 1.3
    map_x = body_x0 + ncols * cell_w + 0.15
    map_side = min(rh * 0.82, 1.25)
    strip_x = map_x + map_side + 1.7
    strip_w = 0.22
    hm = min(H - top - bottom, 9.0)
    hm_x = strip_x + strip_w + 0.06
    cbar_x, cbar_w = hm_x + hm + 0.15, 0.22
    W = cbar_x + cbar_w + 1.0
    hm_y = bottom + (H - top - bottom - hm) / 2

    fig = plt.figure(figsize=(W, H))
    tr = fig.dpi_scale_trans
    ax_box = lambda x, y, w, h: fig.add_axes([x / W, y / H, w / W, h / H])
    row_y = {sp: H - top - rh * (r + 0.5) for r, sp in enumerate(leaves)}

    # Heatmap, strip on its left, scale on its right
    ax = ax_box(hm_x, hm_y, hm, hm)
    strip = ax_box(strip_x, hm_y, strip_w, hm)
    cax = ax_box(cbar_x, hm_y, cbar_w, hm)
    shared, L, chance = _shared_matrix(genomes, order, cond_d)
    norm = None if linear else LogNorm(vmin=chance, vmax=L)
    im = ax.imshow(shared, cmap="inferno", norm=norm, vmin=0 if linear else None,
                   vmax=L if linear else None, interpolation="antialiased", aspect="auto")
    del shared
    ax.set_xticks([])
    ax.set_yticks([])
    fig.colorbar(im, cax=cax)
    cax.set_ylabel(f"bytes shared, of {L}" + (" (linear scale)" if linear else
                                              " (log scale; bottom = chance)"))
    uniq = sorted(set(lab.tolist()))
    idx = np.array([uniq.index(v) for v in lab])
    strip.imshow(idx[:, None], cmap=ListedColormap([species_color(u, palette) for u in uniq]),
                 vmin=0, vmax=max(len(uniq) - 1, 1), aspect="auto", interpolation="nearest")
    strip.set_xticks([])
    strip.set_yticks([])

    def y_of(p):  # strip row -> inches from the bottom of the figure
        return hm_y + hm * (1 - (p + 0.5) / N)

    # Tree: leaves at the right edge, joins in columns by order (oldest left).
    # Each join is a box with its ancestor's body (a dot without one) and its
    # split tick above; its line leaves the box's right edge for a spine just
    # right of it, so no line runs through a box or a label. Joins then move
    # up or down, as little as they can, off any line passing their column.
    tree_color = (0.75, 0.75, 0.75)
    nonlocal_used = set()
    leaf_x = tree_x + tree_w
    ys_ = {}
    xs_ = {}
    yof = lambda c: row_y[c["species"]] if "species" in c else ys_[id(c)]
    spine = lambda n: xs_[id(n)] + halfs[id(n)] + 0.12

    def segments():  # horizontal lines: (x0, x1, y, node they lead to)
        out = []
        for n in joins:
            for c in n["children"]:
                x1 = leaf_x if "species" in c else xs_[id(c)] - halfs[id(c)]
                out.append((spine(n), x1, yof(c), c))
        if "species" not in root:
            out.append((tree_x, xs_[id(root)] - halfs[id(root)], ys_[id(root)], root))
        return out

    y_min, y_max = bottom, H - top

    def blocked(n):  # (y intervals n's box and label must avoid, lowest y, highest y)
        h, x = halfs[id(n)], xs_[id(n)]
        bx0, bx1 = x - max(h, 0.22) - 0.05, x + max(h, 0.22) + 0.05
        bad = [(y - h - TREE_LABEL_H - 0.06, y + h + 0.06)
               for x0, x1, y, c in segments() if c is not n and x0 < bx1 and x1 > bx0]
        # Joins whose boxes share some x: boxes and labels must not meet
        bad += [(ys_[id(m)] - halfs[id(m)] - h - TREE_LABEL_H - 0.08,
                 ys_[id(m)] + halfs[id(m)] + TREE_LABEL_H + h + 0.08)
                for m in joins if m is not n and
                abs(xs_[id(m)] - x) < max(halfs[id(m)], 0.22) + max(h, 0.22) + 0.1]
        return bad, y_min + h, y_max - h - TREE_LABEL_H

    def layout_y(xo):
        """Place the joins in y for x offsets xo (each at its children's mean,
        moved as little as it can off lines and other boxes); returns how
        many joins still overlap something."""
        xs_.clear()
        xs_.update({id(nd): leaf_x + xo[id(nd)] for nd in joins})
        ys_.clear()
        for node in joins:  # joins come most recent first, so children are placed
            ys_[id(node)] = float(np.mean([yof(c) for c in node["children"]]))
        for _ in range(8):
            moved = False
            for n in sorted(joins, key=lambda n: -xs_[id(n)]):
                bad, lo, hi = blocked(n)
                want = float(np.mean([yof(c) for c in n["children"]]))
                free = lambda y: lo <= y <= hi and not any(a < y < b for a, b in bad)
                cands = [want] + [v for a, b in bad for v in (a, b)] + [lo, hi]
                ok = [y for y in cands if free(y)]
                y = min(ok, key=lambda y: abs(y - want)) if ok else want
                if abs(y - ys_[id(n)]) > 1e-6:
                    ys_[id(n)], moved = y, True
            if not moved:
                break
        clashes = 0
        for n in joins:
            bad, lo, hi = blocked(n)
            y = ys_[id(n)]
            clashes += not (lo <= y <= hi) or any(a < y < b for a, b in bad)
        return clashes

    packed_clashes = layout_y(xoff)
    if xoff_aligned != xoff and layout_y(xoff_aligned) > packed_clashes:
        layout_y(xoff)

    line = lambda xx, yy, color: fig.add_artist(plt.Line2D(xx, yy, transform=tr, color=color,
                                                          linewidth=1.8))
    for n in joins:
        x, y, h = xs_[id(n)], ys_[id(n)], halfs[id(n)]
        sx = spine(n)
        cys = [yof(c) for c in n["children"]]
        line([x + h, sx], [y, y], tree_color)
        line([sx, sx], [min(cys + [y]), max(cys + [y])], tree_color)
        label = None if n["split"] is None else \
            ("<" if n["before"] else "") + _fmt_tick(n["split"])
        anc = n.get("ancestor")
        if anc and anc.get("cells"):
            b = ax_box(x - h, y - h, 2 * h, 2 * h)
            b.set_facecolor("black")
            nonlocal_used.update(_draw_consensus(
                b, {(c[0], c[1]): (c[2], c[3], c[4]) for c in anc["cells"]}))
            for sp_ in b.spines.values():
                sp_.set_color("#888888")
        else:
            fig.add_artist(plt.Line2D([x], [y], transform=tr, marker="o", markersize=4,
                                      color="white", linewidth=0))
        if label:
            fig.text(x, y + h + 0.03, label, transform=tr, ha="center", va="bottom",
                     fontsize=8, color="white")
    for x0, x1, y, c in segments():
        line([x0, x1], [y, y], palette[c["species"]] if "species" in c else tree_color)

    used = set(nonlocal_used)
    total = len(labels)
    for sp in leaves:
        color = palette[sp]
        yc = row_y[sp]
        pids, fams, shown = fam_of[sp]
        size = int((labels == sp).sum())
        head = ax_box(label_x, yc - rh / 2, label_w, rh)
        head.axis("off")
        head.text(0.06, 0.6, species_name(sp), fontsize=13, fontweight="bold", color=color,
                  transform=head.transAxes, va="center")
        head.text(0.06, 0.36, f"{size:,} plants ({size / total * 100:.0f}%)", fontsize=8,
                  color="white", va="center", transform=head.transAxes)
        for c, (members, _, cons) in enumerate(shown[:ncols]):
            bx = body_x0 + c * cell_w + (cell_w - side) / 2
            b = ax_box(bx, yc - side / 2 - 0.08, side, side)
            used |= _draw_consensus(b, cons)
            b.set_title(_family_title(members, pids, plans), fontsize=7.5, pad=2)
            for s in b.spines.values():
                s.set_color(color if c == 0 else "#444444")
        # Where the species' plants are
        if xs is not None and world_w:
            m = ax_box(map_x, yc - map_side / 2, map_side, map_side)
            m.set_facecolor("black")
            sel = labels == sp
            m.scatter(xs[~sel], ys[~sel], s=0.3, color=(0.3, 0.3, 0.3), linewidths=0)
            m.scatter(xs[sel], ys[sel], s=1.2, color=color, linewidths=0)
            m.set_xlim(0, world_w)
            m.set_ylim(world_h, 0)
            m.set_xticks([])
            m.set_yticks([])
            for s in m.spines.values():
                s.set_color("#666666")
        # Bracket along the species' run of the strip, and a curve from its row
        pos = pos_of[sp]
        br_x = strip_x - 0.08
        y_lo, y_hi = y_of(pos.max()), y_of(pos.min())
        if y_hi - y_lo < 0.04:
            y_lo, y_hi = y_of(pos.mean()) - 0.02, y_of(pos.mean()) + 0.02
        fig.add_artist(plt.Line2D([br_x, br_x], [y_lo, y_hi], transform=tr, color=color,
                                  linewidth=3, solid_capstyle="butt"))
        x0, y1 = map_x + map_side + 0.08, y_of(pos.mean())
        dx = (br_x - x0) / 2
        path = Path([(x0, yc), (x0 + dx, yc), (br_x - dx, y1), (br_x, y1)],
                    [Path.MOVETO, Path.CURVE4, Path.CURVE4, Path.CURVE4])
        fig.add_artist(PathPatch(path, transform=tr, facecolor="none", edgecolor=color,
                                 linewidth=2))
    _cell_legend(fig, used, y=0.15 / H)
    fig.text(0.5, 1 - 0.3 / H, f"Species at tick {snap_tick:,} — when their lineages split, "
             f"body plan families (share of each species' tracked plants), where they live, "
             f"and genome relatedness of {N:,} plants", ha="center", va="center", fontsize=11,
             color="white")
    fig.savefig(os.path.join(img_dir, fname), dpi=130)
    plt.close(fig)
    return f"images/{fname}"


def plot_growth_timeline(pid, plans: PlantPlans, sp, fam_idx, color, img_dir, max_frames=7) -> str:
    """A family's medoid plant: its actual body at sampled ticks, then its
    plan with cells numbered in the order it first placed or tried them."""
    from matplotlib.patches import Rectangle
    samples = plans.samples.get(pid, {})
    ticks = sorted(samples)
    if len(ticks) > max_frames:
        ticks = [ticks[int(round(k))] for k in np.linspace(0, len(ticks) - 1, max_frames)]
    plan = plans.plan(pid)
    held = plans.held.get(pid, set())
    first = plans.first.get(pid, {})
    pts = [(0, 0)] + list(plan)
    for t in ticks:
        pts += [(dx, dy) for _, dx, dy in samples[t]]
    fig, axes = plt.subplots(1, len(ticks) + 1, figsize=(1.7 * (len(ticks) + 1), 2.3),
                             squeeze=False)
    used = set()
    t0 = ticks[0] if ticks else 0
    for k, t in enumerate(ticks):
        ax = axes[0][k]
        layout = samples[t]
        cells = {(0, 0): "Primary"}
        cells.update({(dx, dy): n for n, dx, dy in layout})
        for (cx, cy), n in cells.items():
            ax.add_patch(Rectangle((cx - 0.45, cy - 0.45), 0.9, 0.9, facecolor=_cell_rgb(n),
                                   edgecolor=(0.3, 0.3, 0.3), linewidth=0.5))
            used.add(n)
        _frame_cells(ax, pts)
        ax.set_title(f"+{t - t0} ticks", fontsize=8, pad=2)
    ax = axes[0][-1]
    # Cells the plant already had when the replay began have no placement
    # time; number only the ones it placed or tried during the replay.
    start_cells = {(dx, dy) for _, dx, dy in samples.get(min(samples), [])} if samples else set()
    later = sorted((o for o in plan if o not in start_cells), key=lambda o: (first.get(o, 0), o))
    order = {off: str(i + 1) for i, off in enumerate(later)}
    ax.add_patch(Rectangle((-0.45, -0.45), 0.9, 0.9, facecolor=_cell_rgb("Primary"),
                           edgecolor=(0.3, 0.3, 0.3), linewidth=0.5))
    for (dx, dy), n in plan.items():
        h = (dx, dy) in held
        ax.add_patch(Rectangle((dx - 0.45, dy - 0.45), 0.9, 0.9, facecolor=_cell_rgb(n),
                               edgecolor="white" if not h else (0.3, 0.3, 0.3), linewidth=0.8,
                               hatch=None if h else "///"))
        ax.text(dx, dy, order.get((dx, dy), "·"), ha="center", va="center", fontsize=6,
                color="white", fontweight="bold")
        used.add(n)
    _frame_cells(ax, pts)
    ax.set_title("plan (· = had at start,\nn = order first tried)", fontsize=7, pad=2)
    for s in ax.spines.values():
        s.set_color(color)
    _cell_legend(fig, used)
    fig.suptitle(f"{species_name(sp)} family {fam_idx + 1}: plant {pid} over the replay",
                 fontsize=9)
    plt.tight_layout(rect=(0, 0.08, 1, 0.95))
    fname = f"species_{sp}_family_{fam_idx}_timeline.png"
    fig.savefig(os.path.join(img_dir, fname), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return f"images/{fname}"


def plot_family_plan(members, plans, sp, fam_idx, img_dir, n_tracked) -> str:
    """The family's consensus (cells in at least half its plans) with the
    standard legend and cost table."""
    cons = family_consensus(members, plans)
    layout = [(name, dx, dy) for (dx, dy), (name, share, _) in cons.items() if share >= 0.5]
    plan = dict(Counter(n for n, _, _ in layout))
    return plot_body_plan(layout, plan, body_plan_key(plan) + " (cells in >= 50% of the family)",
                          sp, fam_idx, img_dir, count=len(members),
                          pct=len(members) / max(n_tracked, 1) * 100)

# ---------------------------------------------------------------------------
# Cell actions: do removes and toggles do anything?
# ---------------------------------------------------------------------------

_KIND_NAMES = {KIND_PLACE: "Place", KIND_REMOVE: "Remove", KIND_TOGGLE: "Toggle"}
_EFFECTIVE = {KIND_PLACE: {OUT_PLACED}, KIND_REMOVE: {OUT_REMOVED}, KIND_TOGGLE: {OUT_SWITCHED}}
_OUTCOME_NAMES = {OUT_PLACED: "placed", OUT_CONFLICT: "conflict", OUT_OWN: "own cell already",
                  OUT_REJECTED: "rejected", OUT_OOB: "off the world", OUT_REMOVED: "removed",
                  OUT_NO_CELL: "no cell of its own there", OUT_SWITCHED: "switched",
                  OUT_ALREADY_SET: "already in that state", OUT_UNAFFORDABLE: "unaffordable"}


def cell_action_table(actions: dict, n_plants: int) -> list:
    """Markdown rows: per action kind, plants using it, attempts, share that
    changed something, and the commonest outcomes."""
    by_kind: dict = {}
    for kind, pid, oc, cnt in zip(actions["kind"], actions["plant_id"], actions["outcome"],
                                  actions["count"]):
        k = by_kind.setdefault(kind, {"plants": set(), "eff_plants": set(), "n": 0, "eff": 0,
                                      "outcomes": Counter()})
        k["plants"].add(pid)
        k["n"] += cnt
        k["outcomes"][oc] += cnt
        if oc in _EFFECTIVE[kind]:
            k["eff"] += cnt
            k["eff_plants"].add(pid)
    rows = ["| Action | Plants using it | Attempts | Changed something | "
            "Plants it ever changed something for | Outcomes |",
            "|---|---|---|---|---|---|"]
    for kind in (KIND_PLACE, KIND_REMOVE, KIND_TOGGLE):
        k = by_kind.get(kind)
        if not k:
            rows.append(f"| {_KIND_NAMES[kind]} | 0 | 0 | — | 0 | |")
            continue
        outs = ", ".join(f"{_OUTCOME_NAMES.get(o, o)} {c / k['n'] * 100:.0f}%"
                         for o, c in k["outcomes"].most_common(4))
        rows.append(f"| {_KIND_NAMES[kind]} | {len(k['plants']):,} "
                    f"({len(k['plants']) / max(n_plants, 1) * 100:.0f}%) | {k['n']:,} | "
                    f"{k['eff'] / k['n'] * 100:.1f}% | {len(k['eff_plants']):,} | {outs} |")
    return rows


def disabled_cell_share(log_dir: str):
    """(ticks, share of plants with a switched-off cell, share of cells off)
    from the body samples."""
    b = pq.read_table(os.path.join(log_dir, "bodies.parquet"),
                      columns=["tick", "plant_id", "enabled"]).to_pydict()
    per_tick: dict = {}
    for tick, pid, en in zip(b["tick"], b["plant_id"], b["enabled"]):
        d = per_tick.setdefault(tick, {"plants": set(), "off_plants": set(), "cells": 0, "off": 0})
        d["plants"].add(pid)
        d["cells"] += 1
        if not en:
            d["off"] += 1
            d["off_plants"].add(pid)
    ticks = sorted(per_tick)
    return (ticks,
            [len(per_tick[t]["off_plants"]) / max(len(per_tick[t]["plants"]), 1) for t in ticks],
            [per_tick[t]["off"] / max(per_tick[t]["cells"], 1) for t in ticks])


# ---------------------------------------------------------------------------
# Brain usage: which genome addresses brains actually execute
# ---------------------------------------------------------------------------

def load_coverage(log_dir: str):
    """{plant_id: (executed bool array per address, ticks watched)} from
    coverage.parquet, or None if the log has none."""
    path = os.path.join(log_dir, "coverage.parquet")
    if not os.path.exists(path):
        return None
    t = pq.read_table(path).to_pydict()
    out = {}
    for pid, b, t0, t1 in zip(t["plant_id"], t["executed"], t["tick_from"], t["tick_to"]):
        out[pid] = (np.unpackbits(np.frombuffer(b, dtype=np.uint8)).astype(bool), t1 - t0)
    return out


def brain_usage(pop, coverage, min_observed):
    """Share of plants executing each address, over the analysed plants that
    were watched for at least min_observed ticks (all covered ones if too few)."""
    rows = [coverage[int(pid)] for pid in pop.ids if int(pid) in coverage]
    watched = [e for e, span in rows if span >= min_observed]
    if len(watched) < 10:
        watched = [e for e, _ in rows]
    if not watched:
        return None, 0
    E = np.array(watched)
    return E.mean(axis=0), len(watched)


def plot_brain_usage_by_species(pop, labels, coverage, min_observed, palette,
                                img_dir):
    """One row per species on a shared address axis: the share of that
    species' plants (watched min_observed+ ticks) executing each address."""
    rows = {}
    for pid, lab in zip(pop.ids, labels):
        c = coverage.get(int(pid))
        if lab >= 0 and c is not None and c[1] >= min_observed:
            rows.setdefault(int(lab), []).append(c[0])
    ks = sorted(rows)
    if not ks:
        return None
    L = len(rows[ks[0]][0])
    x = np.arange(L)
    LOG_FLOOR = 1e-3
    fig, axes = plt.subplots(len(ks), 1, figsize=(14, 1.5 * len(ks) + 1), sharex=True,
                             squeeze=False)
    for ax, k in zip(axes[:, 0], ks):
        f = np.mean(rows[k], axis=0)
        c = species_color(k, palette)
        # Log scale: code run by a few plants of the species stays visible
        # next to code all of them run. Addresses no plant runs sit on the floor.
        fl = np.maximum(f, LOG_FLOOR)
        ax.fill_between(x, LOG_FLOOR, fl, step="mid", color=c, alpha=0.55, lw=0)
        ax.plot(x, fl, drawstyle="steps-mid", color=c, lw=0.8)
        for a in range(128, L, 128):
            ax.axvline(a, color="w", lw=0.5, ls=":", alpha=0.35)
        ax.set_yscale("log")
        ax.set_ylim(LOG_FLOOR, 1.3)
        ax.set_yticks([1e-3, 1e-2, 1e-1, 1])
        ax.set_yticklabels(["0.1%", "1%", "10%", "100%"], fontsize=7)
        ax.minorticks_off()
        ax.set_xlim(0, L - 1)
        ax.set_ylabel(f"S{k + 1}\n{int((labels == k).sum())}", rotation=0, ha="right",
                      va="center", color=c, fontsize=10)
        ax.text(1.002, 0.5, f"{f.sum():.0f} B", transform=ax.transAxes, va="center",
                fontsize=8, color="0.8")
        ax.spines[["top", "right"]].set_visible(False)
    ticks = list(range(0, L, 128)) + [L - 1]
    axes[-1, 0].set_xticks(ticks)
    axes[-1, 0].set_xticklabels([f"0x{t:03X}" for t in ticks], fontsize=8)
    axes[-1, 0].set_xlabel("brain address")
    fig.suptitle("Share of each species' plants executing each brain address, log scale "
                 f"(plants watched {min_observed}+ ticks; right: mean bytes executed)",
                 fontsize=11)
    fig.tight_layout(rect=(0, 0, 0.98, 0.97))
    fig.savefig(os.path.join(img_dir, "brain_usage_by_species.png"), dpi=130,
                bbox_inches="tight")
    plt.close(fig)
    return "images/brain_usage_by_species.png"


def plot_brain_usage(exec_frac, mask, genomes, img_dir, threshold) -> str:
    """Share of plants executing each address, against how conserved each
    address is across the population, with the in-use region shaded."""
    L = genomes.shape[1]
    majority = np.array([np.bincount(genomes[:, j], minlength=256).max()
                         for j in range(L)]) / max(len(genomes), 1)
    x = np.arange(L)
    fig, ax = plt.subplots(figsize=(10, 3.4))
    start = None
    for j in range(L + 1):  # shade runs of in-use addresses
        inside = j < L and mask[j]
        if inside and start is None:
            start = j
        if not inside and start is not None:
            ax.axvspan(start - 0.5, j - 0.5, color="#4fc3f7", alpha=0.12, linewidth=0)
            start = None
    ax.plot(x, exec_frac, color="#4fc3f7", linewidth=0.9, label="share of plants executing")
    ax.plot(x, majority, color="#ffb74d", linewidth=0.7, alpha=0.9,
            label="share carrying the commonest byte")
    ax.axhline(threshold, color="white", linestyle=":", linewidth=0.7)
    ax.set_xlim(0, L)
    ax.set_ylim(0, 1.02)
    ax.set_xlabel("Brain address")
    ax.set_ylabel("Share of plants")
    ax.set_title(f"Brain usage — shaded: executed by ≥{threshold:.0%} of plants "
                 f"({int(mask.sum())} of {L} bytes)", fontsize=10)
    ax.legend(fontsize=8, loc="upper right")
    ax.grid(True, alpha=0.2)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "brain_usage.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/brain_usage.png"


def _runs(mask):
    """'a–b, c–d' address ranges where mask is set."""
    out, start = [], None
    for j in range(len(mask) + 1):
        inside = j < len(mask) and mask[j]
        if inside and start is None:
            start = j
        if not inside and start is not None:
            out.append(f"{start}–{j - 1}")
            start = None
    return ", ".join(out)


# ---------------------------------------------------------------------------
# World map: every plant cell over the terrain
# ---------------------------------------------------------------------------

def plot_world_map(sim, img_dir: str, zoom: int = 60) -> str:
    """The whole grid as a picture (plant cells in the legend colours over the
    dim current soil stock: blue = water, orange = nutrients, black = empty),
    plus a close-up of the most crowded zoom x zoom area so individual plants
    are visible."""
    from matplotlib.patches import Patch, Rectangle
    w, h = sim.world().width(), sim.world().height()
    v = sim.world().view(0, 0, w, h)
    ct = np.asarray(v["cell_type"])
    params = _soil_params()
    cap = max(params["capacity"], 1e-9)
    water_stock = np.asarray(v["water"])
    nutrient_stock = np.asarray(v["nutrients"])
    if params["uncapped"]:
        water_cap = max(cap, np.percentile(water_stock, 95))
        nutrient_cap = max(cap, np.percentile(nutrient_stock, 95))
    else:
        water_cap = nutrient_cap = cap
    water = np.clip(water_stock / water_cap, 0, 1)
    nut = np.clip(nutrient_stock / nutrient_cap, 0, 1)
    img = np.zeros((h, w, 3))
    img[..., 0] = 0.35 * nut
    img[..., 1] = 0.12 * nut + 0.10 * water
    img[..., 2] = 0.35 * water
    present = sorted(int(t) for t in np.unique(ct) if t != 0)
    for t in present:
        r, g, b = CELL_COLORS_RGB.get(t, (255, 0, 240))
        img[ct == t] = (r / 255, g / 255, b / 255)
    occupied = (ct != 0).astype(float)
    if occupied.any():
        from scipy.ndimage import uniform_filter
        dens = uniform_filter(occupied, zoom)
        half = zoom // 2
        dens[:half, :] = dens[-half:, :] = 0
        dens[:, :half] = dens[:, -half:] = 0
        cy, cx = np.unravel_index(np.argmax(dens), dens.shape)
    else:
        cy, cx = h // 2, w // 2
    y0, x0 = max(0, cy - zoom // 2), max(0, cx - zoom // 2)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(14, 7.2), gridspec_kw={"width_ratios": [1, 1]})
    a1.imshow(img, origin="upper", interpolation="nearest")
    a1.add_patch(Rectangle((x0 - 0.5, y0 - 0.5), zoom, zoom, fill=False, edgecolor="white",
                           linewidth=0.8))
    a1.set_title(f"World map at tick {sim.tick():,} — {sim.plant_count():,} plants", fontsize=10)
    a2.imshow(img[y0:y0 + zoom, x0:x0 + zoom], origin="upper", interpolation="nearest",
              extent=[x0 - 0.5, x0 + zoom - 0.5, y0 + zoom - 0.5, y0 - 0.5])
    a2.set_title(f"Close-up of the most crowded {zoom}x{zoom} area", fontsize=10)
    handles = [Patch(facecolor=np.array(CELL_COLORS_RGB.get(t, (255, 0, 240))) / 255,
                     label=CELL_TYPE_NAMES.get(t, str(t))) for t in present]
    handles += [Patch(facecolor=(0, 0.1, 0.35), label=f"water stock ({water_cap:g}+ at top color)"),
                Patch(facecolor=(0.35, 0.12, 0), label=f"nutrient stock ({nutrient_cap:g}+ at top color)")]
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 8), fontsize=8,
               frameon=False)
    plt.tight_layout(rect=(0, 0.05, 1, 1))
    fig.savefig(os.path.join(img_dir, "world_map.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/world_map.png"


def plant_type_composition(sim):
    """Return leaf and root maps and their plant counts from a saved world.

    Codes are empty, neither, first type only, second type only and both.
    The two type pairs are SmallLeaf/BigLeaf and FiberRoot/TapRoot.
    """
    pairs = [(CELL_NAME_TO_ID[a], CELL_NAME_TO_ID[b]) for a, b in
             (("SmallLeaf", "BigLeaf"), ("FiberRoot", "TapRoot"))]
    by_plant = {0: (0, 0)}
    counts = np.zeros((2, 5), dtype=int)
    for plant in sim.plants():
        if not plant.is_alive():
            continue
        cell_types = {int(cell.type) for cell in plant.cells()}
        codes = tuple(1 + (first in cell_types) + 2 * (second in cell_types)
                      for first, second in pairs)
        by_plant[plant.id()] = codes
        for index, code in enumerate(codes):
            counts[index, code] += 1

    world = sim.world()
    owners = np.asarray(world.view(0, 0, world.width(), world.height())["plant_id"])
    unique, inverse = np.unique(owners, return_inverse=True)
    codes_by_owner = np.array([by_plant.get(int(owner), (1, 1)) for owner in unique],
                              dtype=np.uint8)
    maps = codes_by_owner[inverse.reshape(owners.shape)].transpose(2, 0, 1)
    return maps, counts


def plot_plant_type_maps(sim, img_dir):
    """Draw separate full-resolution maps with the same category palette."""
    maps, counts = plant_type_composition(sim)
    # Three Okabe–Ito categorical colors, with separate shades for neither
    # and empty so an empty tile never looks like an occupied footprint.
    colors = ("#10151b", "#65727c", "#56b4e9", "#e69f00", "#cc79a7")
    cmap = ListedColormap(colors)
    paths = []
    for category, first, second, grid, totals in zip(
            ("leaf", "root"), ("SmallLeaf", "FiberRoot"), ("BigLeaf", "TapRoot"),
            maps, counts):
        fig, ax = plt.subplots(figsize=(8.5, 8.6), facecolor=colors[0])
        ax.imshow(grid, origin="upper", interpolation="nearest", cmap=cmap, vmin=-0.5, vmax=4.5)
        ax.set_title(f"{category.capitalize()} types at tick {sim.tick():,}",
                     loc="left", fontsize=15, pad=12)
        ax.set_xlabel("World x")
        ax.set_ylabel("World y")
        for spine in ax.spines.values():
            spine.set_color("#65727c")
        labels = ("Empty tile", f"Neither {category} type", f"{first} only",
                  f"{second} only", f"Both {category} types")
        handles = [mpatches.Patch(facecolor=colors[code], edgecolor="#65727c",
                                  label=label if code == 0 else f"{label} · {totals[code]:,} plants")
                   for code, label in enumerate(labels)]
        fig.legend(handles=[handles[2], handles[3], handles[4], handles[1], handles[0]],
                   loc="lower center", bbox_to_anchor=(0.5, 0.02), ncol=3,
                   fontsize=10, frameon=False)
        fig.tight_layout(rect=(0, 0.085, 1, 1))
        filename = f"{category}_type_map.png"
        fig.savefig(os.path.join(img_dir, filename), dpi=180, bbox_inches="tight")
        plt.close(fig)
        paths.append(f"images/{filename}")
    return tuple(paths)


# ---------------------------------------------------------------------------
# Run history from checkpoints: plant ages over the whole run
# ---------------------------------------------------------------------------

AGE_BIN = 50  # ticks per age bin in the lifespan heatmap



def max_plant_age() -> int:
    sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
    import _plantbraingrid as pbg
    return pbg.get_config().max_plant_age


def checkpoint_age_history(run_dir: str, backup_dir: str | None = None) -> dict:
    """{tick: {"hist": plants per AGE_BIN-tick age bin, "median": ..., "p90": ...,
    "plants": ..., "cells": {cell type: cells}, "have": {cell type: plants with
    at least one}}} for every checkpoint of a big_sim.sh run. Cached in
    analysis/age_history.json, so only new checkpoints are read (and the
    history outlives checkpoints that are thinned away later). backup_dir
    reads another folder of checkpoints into the same cache (an earlier leg
    of the run kept elsewhere)."""
    sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
    import _plantbraingrid as pbg
    import time
    cache_path = os.path.join(run_dir, "analysis", "age_history.json")
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            cache = json.load(f)
    sources = ({n: os.path.join(backup_dir, n) for n in sorted(os.listdir(backup_dir))
                if n.isdigit()} if backup_dir else history_checkpoints(run_dir))
    changed = False
    for n, path in sources.items():
        # Entries cached before cell counts were recorded are read again
        if ((n in cache and "cells" in cache[n]) or not os.path.exists(path)
                or time.time() - os.path.getmtime(path) < 10):
            continue  # cached, or may be mid-write
        try:
            sim, _ = load_snapshot(str(path))
        except Exception as e:  # noqa: BLE001 — skip unreadable checkpoints
            print(f"[WARN] Skipping {path}: {e}")
            continue
        plants = sim.plants()
        ages = np.array([p.age() for p in plants], dtype=np.int64)
        hist = np.bincount(ages // AGE_BIN) if len(ages) else np.zeros(1, dtype=np.int64)
        cells: Counter = Counter()
        have: Counter = Counter()
        for p in plants:
            types = [CELL_TYPE_NAMES.get(int(c.type), str(c.type)) for c in p.cells()]
            cells.update(types)
            have.update(set(types))
        cache[n] = {"hist": hist.tolist(),
                    "median": float(np.median(ages)) if len(ages) else 0.0,
                    "p90": float(np.percentile(ages, 90)) if len(ages) else 0.0,
                    "plants": len(plants), "cells": dict(cells), "have": dict(have)}
        changed = True
    if changed:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    return {int(k): v for k, v in cache.items()}


def _cell_color(name: str):
    ids = {v: k for k, v in CELL_TYPE_NAMES.items()}
    r, g, b = CELL_COLORS_RGB.get(ids.get(name, -1), (255, 0, 240))
    return (r / 255, g / 255, b / 255)


def cell_build_costs() -> dict:
    """{cell type: (energy, water, nutrients) to build one} from the live config."""
    import re
    pbg = _pbg_module()
    if pbg is None:
        return {}
    cfg = pbg.get_config()
    out = {}
    for name in CELL_TYPE_NAMES.values():
        c = getattr(cfg, re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower() + "_costs", None)
        if c is not None:
            out[name] = (c.build_energy, c.build_water, c.build_nutrients)
    return out


def _history_axes(ax, ticks, mark_tick):
    if mark_tick is not None:
        ax.axvline(mark_tick, color="white", linestyle=":", linewidth=0.8)
    ax.set_xlim(min(ticks), max(ticks))
    ax.set_xlabel("Tick")
    ax.grid(True, alpha=0.25)
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v / 1e6:g}M" if v >= 1e6
                                                   else f"{v / 1e3:g}k"))


def pooled_cell_history(history: dict, columns: int = 80):
    """Checkpoints with cell counts, pooled into `columns` equal time windows:
    (window mid ticks, [{cell type: mean cells}], [(min, max) of all cells]).
    Recent checkpoints are much closer together than old ones (the old ones
    were thinned), and close ones trace the swing within a year; pooling
    keeps one point per window so the line does not zigzag there."""
    ticks = [t for t in sorted(history) if "cells" in history[t]]
    if len(ticks) < 2:
        return [], [], []
    width = max(1, (ticks[-1] - ticks[0]) // columns + 1)
    groups: dict = {}
    for t in ticks:
        groups.setdefault((t - ticks[0]) // width, []).append(t)
    mids, means, spans = [], [], []
    for _, ts in sorted(groups.items()):
        tot = Counter()
        for t in ts:
            tot.update(history[t]["cells"])
        mids.append(float(np.mean(ts)))
        means.append({n: c / len(ts) for n, c in tot.items()})
        sums = [sum(history[t]["cells"].values()) for t in ts]
        spans.append((min(sums), max(sums)))
    return mids, means, spans


def plot_cell_history(history: dict, img_dir: str, mark_tick=None) -> str:
    """Cells of each type alive over the run (pooled checkpoints): linear
    scale, and the same lines on a log scale for the rare types."""
    ticks, cells, spans = pooled_cell_history(history)
    if len(ticks) < 2:
        return ""
    history = dict(zip(ticks, ({"cells": c} for c in cells)))
    totals = Counter()
    for t in ticks:
        totals.update(history[t]["cells"])
    names = [n for n, _ in totals.most_common()]
    fig, axes = plt.subplots(2, 1, figsize=(18, 13), sharex=True)
    for ax, log in zip(axes, (False, True)):
        for n in names:
            ys = [history[t]["cells"].get(n, 0) for t in ticks]
            ax.plot(ticks, ys, color=_cell_color(n), linewidth=1.8, marker="o", markersize=2.5,
                    label=f"{n} ({ys[-1]:,.0f} now)")
        ax.plot(ticks, [sum(history[t]["cells"].values()) for t in ticks], color="white",
                linewidth=1.2, linestyle="--", label="all cells")
        ax.fill_between(ticks, [lo for lo, _ in spans], [hi for _, hi in spans], color="white",
                        alpha=0.15, linewidth=0, label="all cells, range in the window")
        if log:
            ax.set_yscale("symlog", linthresh=10)
        ax.set_ylabel("cells alive" + (" (log)" if log else ""))
        _history_axes(ax, ticks, mark_tick)
    axes[0].set_xlabel("")
    axes[0].set_title("Cells by type over the whole run")
    axes[0].legend(fontsize=9, ncol=4, loc="upper center", bbox_to_anchor=(0.5, -0.02))
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "cell_history.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "images/cell_history.png"


def plot_biomass_history(history: dict, img_dir: str, mark_tick=None) -> str:
    """Biomass = what it cost to build every living cell. Top: stacked by cell
    type (energy + water + nutrients). Bottom: the three resources apart."""
    costs = cell_build_costs()
    ticks, cells, _ = pooled_cell_history(history)
    if len(ticks) < 2 or not costs:
        return ""
    history = dict(zip(ticks, ({"cells": c} for c in cells)))
    names = sorted({n for t in ticks for n in history[t]["cells"]},
                   key=lambda n: -sum(history[t]["cells"].get(n, 0) * sum(costs.get(n, (0, 0, 0)))
                                      for t in ticks))
    by_type = [[history[t]["cells"].get(n, 0) * sum(costs.get(n, (0, 0, 0))) for t in ticks]
               for n in names]
    fig, axes = plt.subplots(2, 1, figsize=(18, 12), sharex=True,
                             gridspec_kw={"height_ratios": [3, 2]})
    axes[0].stackplot(ticks, by_type, colors=[_cell_color(n) for n in names],
                      labels=[f"{n} ({ys[-1]:,.0f} now)" for n, ys in zip(names, by_type)],
                      alpha=0.9)
    total = np.sum(by_type, axis=0)
    axes[0].plot(ticks, total, color="white", linewidth=1.2, label=f"total ({total[-1]:,.0f} now)")
    axes[0].set_ylabel("build cost of living cells\n(energy + water + nutrients)")
    axes[0].set_title("Biomass over the whole run")
    axes[0].legend(fontsize=9, ncol=2, loc="upper left")
    for k, (label, color) in enumerate((("energy", "#ffd54f"), ("water", "#4fc3f7"),
                                        ("nutrients", "#ff8a65"))):
        ys = [sum(c * costs.get(n, (0, 0, 0))[k] for n, c in history[t]["cells"].items())
              for t in ticks]
        axes[1].plot(ticks, ys, color=color, linewidth=1.8, marker="o", markersize=2.5,
                     label=f"{label} ({ys[-1]:,.0f} now)")
    axes[1].set_ylabel("build cost of living cells")
    axes[1].legend(fontsize=9, loc="upper left")
    for ax in axes:
        _history_axes(ax, ticks, mark_tick)
    axes[0].set_xlabel("")
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "biomass_history.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "images/biomass_history.png"


def plot_cell_type_holders(sim, img_dir: str) -> str:
    """How many living plants have at least one cell of each type."""
    have: Counter = Counter()
    n = 0
    for p in sim.plants():
        n += 1
        have.update({CELL_TYPE_NAMES.get(int(c.type), str(c.type)) for c in p.cells()})
    names = [name for name in CELL_TYPE_NAMES.values() if name not in ("Empty", "Primary")]
    names.sort(key=lambda name: -have.get(name, 0))
    if not n:
        return ""
    fig, ax = plt.subplots(figsize=(11, 4.6))
    vals = [have.get(name, 0) for name in names]
    bars = ax.bar(names, vals, color=[_cell_color(name) for name in names], edgecolor="#888")
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width() / 2, v, f"{v:,}\n{v / n * 100:.0f}%", ha="center",
                va="bottom", fontsize=8)
    ax.set_ylim(0, max(vals + [1]) * 1.18)
    ax.set_ylabel("plants")
    ax.set_title(f"Plants with at least one cell of each type ({n:,} plants alive)")
    ax.tick_params(axis="x", labelrotation=30)
    ax.grid(True, axis="y", alpha=0.25)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "cell_type_holders.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/cell_type_holders.png"


def plot_death_causes(causes: dict, img_dir: str, window_ticks: int) -> str:
    """Share of deaths by cause, seedlings and established plants side by
    side, each as a percentage of that age group's deaths."""
    names = list(causes)
    young = np.array([causes[c][0] for c in names], dtype=float)
    old = np.array([causes[c][1] for c in names], dtype=float)
    total = int(young.sum() + old.sum())
    if not total:
        return ""
    fig, ax = plt.subplots(figsize=(12, 4.8))
    x = np.arange(len(names))
    top = 0.0
    for off, vals, color, label in (
            (-0.2, young, "#8d6e63", f"died younger than {SEEDLING_AGE} ticks"),
            (0.2, old, "#4fc3f7", f"lived {SEEDLING_AGE}+ ticks")):
        pct = vals / max(vals.sum(), 1.0) * 100
        ax.bar(x + off, pct, width=0.38, color=color,
               label=f"{label} ({int(vals.sum()):,} deaths)")
        for xi, pv, v in zip(x, pct, vals):
            ax.text(xi + off, pv, f"{pv:.0f}%\n{int(v):,}", ha="center", va="bottom", fontsize=8)
        top = max(top, pct.max())
    ax.set_xticks(x)
    ax.set_xticklabels(names, rotation=25, ha="right")
    ax.set_ylim(0, top * 1.2)
    ax.set_ylabel("% of that age group's deaths")
    ax.set_title(f"Cause of death, {total:,} deaths in the {window_ticks:,}-tick replay")
    ax.grid(True, axis="y", alpha=0.25)
    ax.legend(fontsize=9)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "death_causes.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/death_causes.png"


def _draw_death_location_panels(panels, world_w, world_h, img_dir, filename, title,
                                window_ticks, bin_size):
    """Render victim counts in grid-aligned bins with an independent log scale per panel."""
    x_edges = np.r_[np.arange(0, world_w, bin_size), world_w] - 0.5
    y_edges = np.r_[np.arange(0, world_h, bin_size), world_h] - 0.5
    columns = 3
    rows = (len(panels) + columns - 1) // columns
    background = "#10151b"
    cmap = ListedColormap(plt.get_cmap("cividis")(np.linspace(0.35, 1.0, 192)))
    fig, axes = plt.subplots(rows, columns, figsize=(12.0, 3.8 * rows + 1.2),
                             squeeze=False, facecolor=background)
    fig.text(0.052, 0.975, title, va="top", fontsize=20, weight="bold")
    fig.text(0.052, 0.939, f"{window_ticks:,}-tick replay · Victim primary tile · "
             f"{bin_size} × {bin_size} tile bins, clipped at world edges",
             va="top", fontsize=11, color="#c6d0d8")
    for ax, (label, points, unlocated) in zip(axes.flat, panels):
        counts, _, _ = np.histogram2d(points[:, 1], points[:, 0], bins=(y_edges, x_edges))
        peak = int(counts.max())
        total = len(points) + unlocated
        subtitle = f"{total:,} events · peak {peak:,} per bin"
        if unlocated:
            subtitle += f" · {unlocated:,} unlocated"
        ax.set_title(label, loc="left", fontsize=13, pad=18)
        ax.text(0, 1.015, subtitle, transform=ax.transAxes, fontsize=9, color="#c6d0d8")
        ax.set_facecolor(background)
        ax.pcolormesh(x_edges, y_edges, np.ma.masked_equal(counts, 0), shading="flat",
                      cmap=cmap, norm=LogNorm(vmin=1, vmax=max(1.01, peak)))
        ax.set(xlim=(x_edges[0], x_edges[-1]), ylim=(y_edges[-1], y_edges[0]), aspect="equal")
        ax.tick_params(labelsize=8, colors="#adb9c3", length=3)
        for spine in ax.spines.values():
            spine.set_color("#475665")
        if not peak:
            ax.text(0.5, 0.5, "No recorded locations", transform=ax.transAxes,
                    ha="center", va="center", color="#a8b6c1", fontsize=10)
    for ax in list(axes.flat)[len(panels):]:
        ax.set_visible(False)
    fig.text(0.052, 0.033, "Dark bins have zero events. Brighter bins have more events within that panel.",
             fontsize=10, color="#c6d0d8")
    fig.text(0.052, 0.017, "Each panel uses its own logarithmic count scale. "
             "Estimating local risk requires time spent by plants in each bin.",
             fontsize=10, color="#c6d0d8")
    fig.tight_layout(rect=(0.025, 0.057, 0.98, 0.91), h_pad=2.4)
    fig.savefig(os.path.join(img_dir, filename), dpi=175, facecolor=background)
    plt.close(fig)
    return f"images/{filename}"


def plot_death_location_maps(events, world_w, world_h, img_dir, window_ticks, *, age_limit=0,
                             bin_size=10):
    """Draw cause and shortage-operation atlases from the same per-death classifications."""
    groups, missing = death_location_data(events, world_w, world_h, age_limit)
    causes = (
        ("ran out of energy", "Energy shortfall"), ("ran out of water", "Water shortfall"),
        ("ran out of nutrients", "Nutrient shortfall"), ("primary Thorn", "Primary Thorn contact"),
        ("primary placement", "Primary displaced"), ("primary fire", "Primary burned"),
        ("old age", "Age limit"), ("primary missing", "Primary missing"), ("unknown", "Unknown cause"),
    )
    cause_panels = [("All deaths", np.concatenate([groups[key] for key in DEATH_CAUSES]),
                     sum(missing[key] for key in DEATH_CAUSES))]
    cause_panels.extend((label, groups[key], missing[key]) for key, label in causes
                        if key not in ("primary missing", "unknown") or len(groups[key]) or missing[key])
    operations = (
        ("UpkeepShortfall", "Upkeep"), ("PlacementShortfall", "Placement cost"),
        ("SeedLaunchShortfall", "Seed launch cost"), ("BrainPenaltyShortfall", "Instruction limit"),
        ("BuildShortfall", "Build cost"),
    )
    operation_panels = [("All recorded shortfalls",
                         np.concatenate([groups[key] for key, _ in operations]),
                         sum(missing[key] for key, _ in operations))]
    operation_panels.extend((label, groups[key], missing[key]) for key, label in operations)
    return (
        _draw_death_location_panels(cause_panels, world_w, world_h, img_dir,
                                    "death_location_maps.png", "Death locations by cause",
                                    window_ticks, bin_size),
        _draw_death_location_panels(operation_panels, world_w, world_h, img_dir,
                                    "death_operation_maps.png", "Death locations by resource operation",
                                    window_ticks, bin_size),
    )


LINEAGE_SAMPLE = 1200      # representative genomes saved for lineage consumers
LINEAGE_COMPARE = 80       # plants per species compared across checkpoints
LINEAGE_MIN_GAP = 400_000  # ticks between the checkpoints drawn (plus the newest)
LINEAGE_VERSION = 4        # saved labels, counts, and genome samples



def run_checkpoints(run_dir: str) -> dict:
    """{checkpoint name: path} of a run: sim_backup/, plus sim_backup_earlier/
    when the run has one (checkpoints of an earlier leg, e.g. from before the
    run was moved; the sim never writes or thins that folder)."""
    return {name: str(path) for name, path in sorted(local_checkpoints(run_dir).items())}


def founder_node(run_dir: str, *, include_body=True):
    """The tree's root: the founder genomes big_sim.sh copied into the run
    (*.asm; for older runs, the ones sim.log's Start line names, from
    examples/), as one species at tick 0 with the body each grows alone in
    300 ticks. None if no founder genome is found."""
    import re
    from plantbraingrid.brain_probe import load_genome, sandbox
    paths = sorted(os.path.join(run_dir, n) for n in os.listdir(run_dir) if n.endswith(".asm"))
    if not paths:
        # Runs started before big_sim.sh kept its founders: the genomes named
        # on sim.log's Start line, from this checkout's examples/ (which may
        # have changed since the run started)
        log = os.path.join(run_dir, "sim.log")
        if os.path.exists(log):
            with open(log) as f:
                m = re.search(r"Start:.*\(([^)]*)\)", f.read(2000))
            if m:
                ex = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples")
                for name in m.group(1).split(","):
                    stem = os.path.splitext(os.path.basename(name.strip()))[0]
                    hits = [os.path.join(dp, stem + ".asm") for dp, _, fs in os.walk(ex)
                            if stem + ".asm" in fs]
                    if hits:
                        paths.append(hits[0])
    if not paths:
        return None
    genomes, votes = [], {}
    for path in paths:
        g = load_genome(path)
        g = (g + bytes(GENOME_LEN))[:GENOME_LEN]
        genomes.append(np.frombuffer(g, dtype=np.uint8))
        if not include_body:
            continue
        sim, pid = sandbox(g)
        sim.run(300)
        plant = sim.find_plant(pid)
        if plant is None:
            continue
        pos = plant.primary_position()
        for c in plant.cells():
            name = CELL_TYPE_NAMES.get(int(c.type), str(c.type))
            if name != "Primary":
                votes.setdefault((c.position.x - pos.x, c.position.y - pos.y), Counter())[name] += 1
    count = len(paths)
    log = os.path.join(run_dir, "sim.log")
    if os.path.exists(log):
        with open(log) as f:
            m = re.search(r"Start:\s+(\d+) plants", f.read(2000))
        if m:
            count = int(m.group(1))
    cells = [[dx, dy, c.most_common(1)[0][0], sum(c.values()) / len(paths), 1.0]
             for (dx, dy), c in votes.items()]
    return {"tick": 0, "sizes": [count], "genomes": [np.array(genomes, dtype=np.uint8)],
            "bodies": [{"cells": cells, "share": 1.0, "tracked": len(paths),
                        "note": "founders: " + ", ".join(os.path.basename(q)[:-4] for q in paths)}]}


def _replay_logs(run_dir: str, name: str) -> str:
    return os.path.join(run_dir, "analysis", name, "logs")


def _has_replay(log_dir: str) -> bool:
    return all(os.path.exists(os.path.join(log_dir, f))
               for f in ("tick_stats.parquet", "plant_events.parquet", "cell_actions.parquet",
                         "bodies.parquet"))


def _species_bodies(log_dir: str, ids, labels, n_sp: int, plan_threshold: float,
                    min_observed: int) -> list:
    """Per species: its commonest body plan family from the replay in log_dir,
    as {"cells": [[dx, dy, type, share planning it, share holding it]],
    "share": of the species' tracked plants, "tracked": plants}."""
    _, b_ticks, d_ticks = _event_lookups(load_plant_events(log_dir))
    ticks = load_tick_stats(log_dir)["tick"]
    plans = PlantPlans(log_dir, b_ticks, d_ticks, max(ticks) if ticks else 0)
    out = []
    for sp in range(n_sp):
        pids = [int(i) for i in ids[labels == sp] if plans.observed.get(int(i), 0) >= min_observed]
        fams = plan_families(pids, plans, plan_threshold)
        if not fams:
            out.append({"cells": [], "share": 0.0, "tracked": 0})
            continue
        members = fams[0][0]
        cons = family_consensus(members, plans)
        out.append({"cells": [[dx, dy, nm, sh, held] for (dx, dy), (nm, sh, held) in cons.items()],
                    "share": len(members) / len(pids), "tracked": len(pids)})
    return out


def _snapshot_species_bodies(plants, labels, count):
    """Common exact living body for inherited checkpoints without replay logs."""
    forms = [Counter() for _ in range(count)]
    for plant, rank in zip(plants, labels):
        if rank < 0:
            continue
        origin = plant.primary_position()
        shape = tuple(sorted((cell.position.x - origin.x, cell.position.y - origin.y,
                              CELL_TYPE_NAMES.get(int(cell.type), str(cell.type)))
                             for cell in plant.cells() if cell.position != origin))
        forms[rank][shape] += 1
    result = []
    for shapes in forms:
        if not shapes:
            result.append(None)
            continue
        shape, count = shapes.most_common(1)[0]
        total = shapes.total()
        result.append({"cells": [[dx, dy, name, 1., 1.] for dx, dy, name in shape],
                       "share": count / total, "tracked": total, "note": "saved bodies"})
    return result


def lineage_cache_settings(threshold=None, min_size: int = 10, seed: int = 0,
                           replay_ticks: int = 1000, plan_threshold: float = .5,
                           min_observed: int = 300, *, resolution: str = "fine",
                           max_plants: int = MAX_CLUSTERED) -> str:
    """Stable key for a grouping and its cached body summaries."""
    settings = {
        "version": LINEAGE_VERSION, "species_method": SPECIES_METHOD_VERSION,
        "resolution": resolution, "threshold": threshold, "min_size": min_size,
        "seed": seed, "replay_ticks": replay_ticks, "plan_threshold": plan_threshold,
        "min_observed": min_observed, "sample_limit": LINEAGE_SAMPLE,
    }
    # Preserve the existing cache namespace for the default sampling limit.
    if max_plants != MAX_CLUSTERED:
        settings["max_plants"] = max_plants
    return json.dumps(settings, sort_keys=True, separators=(",", ":"))


def lineage_cache_directory(run_dir: str, threshold=None, min_size: int = 10, seed: int = 0,
                            replay_ticks: int = 1000, plan_threshold: float = .5,
                            min_observed: int = 300, *, resolution: str = "fine",
                           max_plants: int = MAX_CLUSTERED) -> str:
    settings = lineage_cache_settings(threshold, min_size, seed, replay_ticks, plan_threshold,
                                     min_observed, resolution=resolution, max_plants=max_plants)
    signature = hashlib.sha256(settings.encode()).hexdigest()[:16]
    return os.path.join(run_dir, "analysis", "lineage", f"{resolution}-{signature}")


def checkpoint_lineage(run_dir: str, threshold, min_size: int, seed: int, replay_ticks: int,
                       plan_threshold: float, min_observed: int, workers: int | None = None,
                       *, resolution: str = "fine", through_tick: int | None = None,
                       max_plants: int = MAX_CLUSTERED, full_history: bool = False) -> list:
    """Checkpoint groups and their most common body families.

    Reuse body replays across grouping methods. Keep labels and derived body
    families in a method-specific cache. If a snapshot was thinned, recluster
    its archived genome sample and mark the estimates in the resulting row.
    """
    import time
    from concurrent.futures import ProcessPoolExecutor

    legacy_dir = os.path.join(run_dir, "analysis", "lineage")
    cache_settings = lineage_cache_settings(threshold, min_size, seed, replay_ticks,
                                            plan_threshold, min_observed, resolution=resolution, max_plants=max_plants)
    cache_dir = lineage_cache_directory(run_dir, threshold, min_size, seed, replay_ticks,
                                        plan_threshold, min_observed, resolution=resolution, max_plants=max_plants)
    os.makedirs(cache_dir, exist_ok=True)
    sources = history_checkpoints(run_dir, through_tick=through_tick)
    run_root = Path(run_dir).resolve()

    def source_run(name):
        path = sources.get(name)
        return path.parent.parent if path and path.parent.name in (
            "sim_backup", "sim_backup_earlier", "archive") else run_root

    # A chain can span different rules and replay engines. Existing logs
    # belong to their source leg; otherwise use the saved bodies themselves.
    inherited = any(source_run(name) != run_root for name in sources)

    def cache_ticks(directory):
        return {int(n[:-4]) for n in os.listdir(directory) if n.endswith(".npz") and n[:-4].isdigit()}

    def through(tick):
        return through_tick is None or tick <= through_tick

    archived = {tick for tick in cache_ticks(legacy_dir) if through(tick)}
    current = {tick for tick in cache_ticks(cache_dir) if through(tick)}
    sources = {name: path for name, path in sources.items() if through(int(name))}
    for tick in archived | current:
        name = f"{tick:016d}"
        frozen = os.path.join(run_dir, "analysis", name, "brains", "checkpoint")
        if name not in sources and os.path.isfile(frozen):
            sources[name] = Path(frozen)

    names = sorted(set(sources) | {f"{tick:016d}" for tick in archived | current}, key=int)
    todo, last = [], None
    for i, name in enumerate(names):
        tick = int(name)
        path = sources.get(name)
        stable = path is not None and os.path.exists(path) and time.time() - os.path.getmtime(path) >= 10
        if tick in current:
            last = tick
            if stable:
                with np.load(os.path.join(cache_dir, f"{tick}.npz"), allow_pickle=False) as data:
                    if bool(data["estimated"]):
                        todo.append(name)
            continue
        if tick in archived or (stable and (full_history or last is None or tick - last >= LINEAGE_MIN_GAP
                                            or i == len(names) - 1)):
            todo.append(name)
            last = tick

    missing = [name for name in todo if not full_history and not inherited and name in sources and source_run(name) == run_root
               and os.path.exists(sources[name]) and not _has_replay(_replay_logs(run_dir, name))]
    if missing:
        sys.path.insert(0, _SCRIPT_DIR)
        from tree_of_life import _run_one_sim
        print(f"  replaying {len(missing)} checkpoints for {replay_ticks} ticks each...")
        workers = workers or max(1, (os.cpu_count() or 2) // 2)
        with ProcessPoolExecutor(max_workers=max(1, min(workers, len(missing)))) as executor:
            futures = [executor.submit(_run_one_sim, str(sources[name]), _replay_logs(run_dir, name),
                                       replay_ticks, 1) for name in missing]
            for name, future in zip(missing, futures):
                try:
                    future.result()
                except Exception as error:  # noqa: BLE001 — a checkpoint may be thinned
                    print(f"[WARN] Replay of checkpoint {name} failed: {error}")

    for name in todo:
        tick = int(name)
        path = sources.get(name)
        log_dir = _replay_logs(source_run(name), name)
        plants = None
        if path and os.path.exists(path):
            try:
                sim, _ = load_snapshot(str(path))
                plants = sim.plants()
            except Exception as error:  # noqa: BLE001 — e.g. thinned meanwhile
                print(f"[WARN] Skipping full snapshot {path}: {error}")
        if plants is not None:
            ids = np.array([p.id() for p in plants], dtype=np.int64)
            genomes = np.array([np.frombuffer(p.brain().memory()[:GENOME_LEN], dtype=np.uint8)
                                for p in plants], dtype=np.uint8)
            total = len(ids)
        elif tick in current:
            # Keep the estimated entry if the restored snapshot could not be read.
            continue
        elif tick in archived:
            try:
                with np.load(os.path.join(legacy_dir, f"{tick}.npz"), allow_pickle=False) as data:
                    ids, genomes, total = data["ids"], data["genomes"], int(data["total"])
            except (OSError, ValueError, KeyError) as error:
                print(f"[WARN] Skipping archived lineage sample at tick {tick}: {error}")
                continue
        else:
            continue
        if len(ids) < 2 and not full_history:
            continue

        if len(ids) >= 2:
            labels, species_info = species_labels(genomes, min_size=min_size, seed=seed, max_plants=max_plants,
                                                   threshold=threshold, resolution=resolution)
        else:
            labels = np.full(len(ids), 0 if tick == 0 else -1, dtype=int)
            species_info = {"group_cuts": []}
        n_sp = int(labels.max() + 1) if (labels >= 0).any() else 0
        counts = np.bincount(labels[labels >= 0], minlength=n_sp)
        estimated = total != len(ids)
        sizes = np.rint(counts * total / len(ids)).astype(int) if estimated and len(ids) else counts
        bodies = (_species_bodies(log_dir, ids, labels, n_sp, plan_threshold, min_observed)
                  if _has_replay(log_dir) else
                  _snapshot_species_bodies(plants, labels, n_sp)
                  if plants is not None and (inherited or full_history)
                  else [None] * n_sp)

        rng = np.random.default_rng(seed + tick)
        if len(ids) <= LINEAGE_SAMPLE:
            picks = np.arange(len(ids))
        else:
            picks = rng.choice(len(ids), LINEAGE_SAMPLE, replace=False)
            sampled = set(labels[picks])
            missing_ranks = set(range(n_sp)) - sampled
            if missing_ranks:
                picks = np.append(picks, [rng.choice(np.flatnonzero(labels == k))
                                          for k in sorted(missing_ranks)])
        destination = os.path.join(cache_dir, f"{tick}.npz")
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".npz", delete=False) as temp:
            temp_path = temp.name
            try:
                np.savez_compressed(temp, genomes=genomes[picks], labels=labels[picks],
                                    ids=ids[picks], total=total, sizes=sizes,
                                    member_ids=ids, member_labels=labels,
                                    group_cuts=np.asarray(species_info["group_cuts"]),
                                    bodies=json.dumps(bodies), estimated=estimated,
                                    settings=cache_settings, version=LINEAGE_VERSION)
            except BaseException:
                os.unlink(temp_path)
                raise
        os.replace(temp_path, destination)
        current.add(tick)

    return read_lineage_rows(run_dir, cache_dir, current, full_history=full_history)


def read_lineage_rows(run_dir, cache_dir, ticks=None, *, include_bodies=True, through_tick=None,
                      full_history=False):
    """Read the displayed checkpoint sequence without running replays."""
    if ticks is None:
        ticks = [int(name[:-4]) for name in os.listdir(cache_dir)
                 if name.endswith(".npz") and name[:-4].isdigit()]
    out = []
    for tick in sorted(ticks):
        if through_tick is not None and tick > through_tick:
            break
        with np.load(os.path.join(cache_dir, f"{tick}.npz"), allow_pickle=False) as data:
            labels, genomes = data["labels"], data["genomes"]
            sizes = (data["sizes"].tolist() if "sizes" in data
                     else np.bincount(labels[labels >= 0]).tolist())
            bodies = json.loads(str(data["bodies"])) if include_bodies and "bodies" in data else []
            out.append({"tick": tick, "sizes": sizes,
                        "estimated": bool(data["estimated"]) if "estimated" in data else False,
                        "genomes": [genomes[labels == k][:LINEAGE_COMPARE] for k in range(len(sizes))],
                        "bodies": bodies})
    kept = (out if full_history else
            [out[i] for i in lineage_display_rows(out, keep_first=False) if out[i]["sizes"]])
    if kept and kept[0]["tick"] > 0:
        if include_bodies and not full_history:
            root = founder_node(run_dir)
        else:
            root = founder_node(run_dir, include_body=False)
        if root is not None:
            kept.insert(0, root)
    return kept


def lineage_display_rows(lineage, *, keep_first=True):
    """Select the standard drawing cadence while always showing the newest row."""
    kept = []
    for i, row in enumerate(lineage):
        if not kept:
            kept.append(i)
        else:
            gap = row["tick"] - lineage[kept[-1]]["tick"]
            if gap >= LINEAGE_MIN_GAP:
                kept.append(i)
            elif i == len(lineage) - 1:
                if (len(kept) > 1 or not keep_first) and gap < LINEAGE_MIN_GAP // 4:
                    kept[-1] = i
                else:
                    kept.append(i)
    return kept


def _byte_hist(g: np.ndarray) -> np.ndarray:
    """(positions, 256) count of each byte value at each position of a group."""
    L = g.shape[1]
    pos = np.arange(L, dtype=np.int64)
    return np.bincount((pos * 256 + g.astype(np.int64)).ravel(),
                       minlength=L * 256).reshape(L, 256)


def _mean_shared_matrix(As, Bs) -> np.ndarray:
    """[i, j] = _mean_shared(As[i], Bs[j]), building each B's histogram once
    and looking every genome of each A up in it."""
    out = np.full((len(As), len(Bs)), np.nan)
    if not len(As) or not len(Bs):
        return out
    pos = np.arange(As[0].shape[1], dtype=np.int64)
    for j, b in enumerate(Bs):
        if len(b) == 0:
            continue
        hb = _byte_hist(b)
        for i, a in enumerate(As):
            if len(a):
                out[i, j] = int(hb[pos, a].sum()) / (len(a) * len(b))
    return out


def _mean_shared_many(a: np.ndarray, bs) -> list:
    """_mean_shared(a, b) for every b in bs, building a's histogram once."""
    if len(a) == 0:
        return [float("nan")] * len(bs)
    pos = np.arange(a.shape[1], dtype=np.int64)
    hist = _byte_hist(a)
    return [int(hist[pos, b].sum()) / (len(a) * len(b)) if len(b) else float("nan")
            for b in bs]


def _mean_shared(a: np.ndarray, b: np.ndarray) -> float:
    """Mean bytes two groups of genomes share, position by position, over all
    pairs (one of a, one of b). From a per-position histogram of a's bytes:
    each genome of b matches, at each position, as many of a as hold its byte
    there. That costs len(b) x positions instead of len(a) x len(b) x
    positions and gives exactly the pairwise mean (integer sum, one division)."""
    return _mean_shared_many(a, [b])[0]


def checkpoint_colors(lineage, *, settle=SETTLE, similarity=None):
    """Use adjacent-checkpoint links to build the shared lineage palette."""
    layers = [[(li, k) for k in range(len(row["sizes"]))]
              for li, row in enumerate(lineage)]
    sizes = {node: lineage[node[0]]["sizes"][node[1]]
             for layer in layers for node in layer}
    parents, similarities = {}, {}
    for li, row in enumerate(lineage[1:], 1):
        previous = lineage[li - 1]
        scores = (_mean_shared_matrix(row["genomes"], previous["genomes"])
                  if similarity is None else similarity(row, previous))
        for k, choices in enumerate(scores):
            eligible = np.isfinite(choices)
            if eligible.any():
                parent = int(np.argmax(np.where(eligible, choices, -np.inf)))
                parents[li, k] = li - 1, parent
                similarities[li, k] = float(choices[parent])
    return parents, similarities, lineage_colors(layers, parents, sizes, settle=settle)


def checkpoint_map_palette(path, ids, labels, colors):
    """Apply lineage colors only when the map and checkpoint share assignments."""
    if not os.path.isfile(path):
        return None
    with np.load(path, allow_pickle=False) as cached:
        members = dict(zip(cached["member_ids"], cached["member_labels"]))
    if any(members.get(pid) != label for pid, label in zip(ids, labels)):
        return None
    return [color.matplotlib for color in colors]


def plot_tree_of_life(lineage: list, img_dir: str, *, color_assignment=None,
                      show_dead_ends=False, compact=False) -> tuple:
    """Species at each checkpoint, drawn as their commonest body plan and
    joined to the species of the checkpoint before that their genomes share
    most bytes with. Returns (image, [mean shared bytes of every link])."""
    first_genomes = next((row["genomes"][0] for row in lineage if row["genomes"]), None)
    if len(lineage) < 2 or first_genomes is None:
        return "", []
    chance = first_genomes.shape[1] / 256.0
    parent_map, similarities, assignment = (color_assignment if color_assignment is not None
                                            else checkpoint_colors(lineage))

    layers = [[(li, k) for k in range(len(cp["sizes"]))]
              for li, cp in enumerate(lineage)]
    if not show_dead_ends:
        sizes = {(li, k): lineage[li]["sizes"][k] for layer in layers for li, k in layer}
        hidden = single_checkpoint_offshoots(layers, parent_map, sizes)
        layers = [[node for node in layer if node not in hidden] for layer in layers]
        parent_map = {node: parent for node, parent in parent_map.items()
                      if node not in hidden and parent not in hidden}
    display = lineage_display_rows(lineage) if compact else list(range(len(lineage)))
    if compact:
        visible_layers = [layers[i] for i in display]
        projected, display_similarities = {}, {}
        for earlier, later in zip(visible_layers, visible_layers[1:]):
            preceding = set(earlier)
            for child in later:
                ancestor = parent_map.get(child)
                while ancestor is not None and ancestor not in preceding:
                    ancestor = parent_map.get(ancestor)
                if ancestor is not None:
                    projected[child] = ancestor
                    if ancestor == parent_map[child]:
                        display_similarities[child] = similarities[child]
                    else:
                        a, b = ancestor
                        c, d = child
                        display_similarities[child] = _mean_shared(
                            lineage[a]["genomes"][b], lineage[c]["genomes"][d])
        layers, parent_map, similarities = visible_layers, projected, display_similarities
    row_number = {lineage_index: i for i, lineage_index in enumerate(display)}
    widest = max(map(len, layers))
    if not widest:
        return "", []
    fig_w = max(18.0, 2.3 * widest)
    row_h = 2.3
    for layer in layers[1:]:
        layer.sort(key=lambda node: -lineage[node[0]]["sizes"][node[1]])
    lanes = checkpoint_x(layers, parent_map, widest,
                         vertical_step=row_h * widest / (fig_w - 1.5))
    links, shared_all = [], []
    for layer in layers:
        for node in layer:
            if node in parent_map:
                links.append((parent_map[node], node, similarities[node]))
                shared_all.append(similarities[node])

    fig_h = row_h * len(display) + 1.5
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    ax.set_xlim(0, 1)
    ax.set_ylim(-0.5, len(display) - 0.5)
    from matplotlib.path import Path
    from matplotlib.patches import PathPatch

    # Keep the text inside the same card as the thumbnail, leaving a clear
    # routing strip between card borders even at the narrowest row spacing.
    side_in = 1.14
    w, h = side_in / (fig_w - 1.5), side_in / row_h
    card_width, card_height = 1.25 / (fig_w - 1.5), 1.75 / row_h
    positions = {(li, k): (lanes[li, k] / widest, row_number[li]) for layer in layers for li, k in layer}
    routes = checkpoint_routes(positions, [(a, b) for a, b, _ in links],
                               half_width=card_width / 2, half_height=card_height / 2)
    for (parent, child, sh), vertices in zip(links, routes):
        li, k = child
        color = assignment[child].matplotlib
        strong = sh >= 4 * chance
        path = Path(vertices, [Path.MOVETO, Path.CURVE4, Path.CURVE4, Path.CURVE4])
        ax.add_patch(PathPatch(path, facecolor="none", edgecolor=color,
                               alpha=0.9 if strong else 0.45,
                               linewidth=1.5 + 2.0 * math.log10(max(sh / chance, 1.0)),
                               linestyle="-" if strong else ":", capstyle="butt", zorder=1,
                               gid=f"branch-{parent[0]}-{parent[1] + 1}-{li}-{k + 1}"))
    used = set()
    for row, layer in enumerate(layers):
        cp = lineage[display[row]]
        for node in layer:
            x, y = positions[node]
            li, k = node
            color = assignment[node].matplotlib
            body = cp["bodies"][k] if k < len(cp["bodies"]) else None
            gid = f"node-{li}-{k + 1}"
            if body and body["cells"]:
                cons = {(dx, dy): (nm, sh, held) for dx, dy, nm, sh, held in body["cells"]}
                used |= _draw_consensus_box(ax, cons, x, y, w, h, color,
                                             card_width=card_width, card_height=card_height, gid=gid)
                note = body.get("note") or f"{body['share'] * 100:.0f}% of {body['tracked']} tracked"
            else:
                _draw_consensus_box(ax, None, x, y, w, h, color,
                                    card_width=card_width, card_height=card_height, gid=gid)
                ax.text(x, y, "no plan", color="#888888", fontsize=7, ha="center",
                        va="center", zorder=6)
                note = "insufficient tracking"
            label_offset = (card_height + h) / 4
            parent = parent_map.get((li, k))
            stagger = 0.063 / row_h if parent is not None else 0.0
            ax.text(x, y + label_offset + stagger, f"S{k + 1}: {cp['sizes'][k]:,} plants", fontsize=8,
                    ha="center", va="center", color="white", zorder=6,
                    gid=f"node-label-{li}-{k + 1}")
            if parent is not None:
                shared = similarities[li, k]
                ax.text(x, y + label_offset - stagger, f"{shared:.0f} bytes shared", fontsize=6.5,
                        ha="center", va="center", color="#cccccc", zorder=6,
                        gid=f"branch-label-{parent[0]}-{parent[1] + 1}-{li}-{k + 1}")
            ax.text(x, y - label_offset, note, fontsize=6.5, ha="center", va="center",
                    color="#aaaaaa", zorder=6)
    ax.set_yticks(range(len(display)))
    ax.set_yticklabels([f"{lineage[i]['tick']:,}" for i in display])
    ax.set_ylabel("tick (oldest at the bottom)")
    ax.set_xticks([])
    ax.set_title("Tree of life: commonest body plans linked by genome similarity "
                 "(mean bytes shared shown on each child card)")
    for sp in ("top", "right", "bottom"):
        ax.spines[sp].set_visible(False)
    # Fixed margins in inches: tight_layout and bbox_inches="tight" each
    # build a raster of the whole (very tall) figure just to measure text
    left, right, top, bottom = 1.3, 0.2, 0.7, 0.8
    fig.subplots_adjust(left=left / fig_w, right=1 - right / fig_w,
                        top=1 - top / fig_h, bottom=bottom / fig_h)
    _cell_legend(fig, used, y=0.15 / fig_h)
    # Vector: every checkpoint stays readable at any zoom, however long the run
    fig.savefig(os.path.join(img_dir, "tree_of_life.svg"))
    plt.close(fig)
    return "images/tree_of_life.svg", shared_all


def replay_death_ages(run_dir: str, min_age: int = 100) -> dict:
    """{start tick: median age at death of plants that died aged min_age+ during
    that checkpoint's replay} for every replay already logged for the run."""
    out = {}
    adir = os.path.join(run_dir, "analysis")
    if not os.path.isdir(adir):
        return out
    for n in sorted(os.listdir(adir)):
        path = os.path.join(adir, n, "logs", "plant_events.parquet")
        if not n.isdigit() or not os.path.exists(path):
            continue
        e = pq.read_table(path, columns=["event", "age"]).to_pydict()
        ages = [a for ev, a in zip(e["event"], e["age"]) if ev == "death" and a >= min_age]
        if ages:
            out[int(n)] = float(np.median(ages))
    return out


def plot_lifespan_heatmap(history: dict, death_ages: dict, img_dir: str, mark_tick=None,
                          columns: int = 60) -> str:
    """Ages of living plants over the run: tick across, age up, colour = share
    of plants at that age (log scale). Checkpoints are pooled into about
    `columns` windows, which averages out where in the season each one fell."""
    from matplotlib.colors import LogNorm
    ticks = sorted(history)
    if len(ticks) < 2:
        return ""
    per = max(1, len(ticks) // columns)
    groups = [ticks[i:i + per] for i in range(0, len(ticks), per)]
    n_bins = max(len(history[t]["hist"]) for t in ticks)
    H = np.zeros((n_bins, len(groups)))
    for j, g in enumerate(groups):
        for t in g:
            h = history[t]["hist"]
            H[:len(h), j] += h
    totals = H.sum(axis=0)
    share = H / np.maximum(totals, 1)
    centres = [np.mean(g) for g in groups]

    def pct(col, q):
        c = np.cumsum(col)
        return (np.searchsorted(c, q * c[-1]) + 0.5) * AGE_BIN if c[-1] else 0

    width = (groups[0][-1] - groups[0][0]) + (ticks[1] - ticks[0])
    fig, ax = plt.subplots(figsize=(10, 4))
    im = ax.imshow(np.where(share > 0, share, np.nan), origin="lower", aspect="auto",
                   cmap="magma", norm=LogNorm(vmin=1e-4, vmax=max(share.max(), 1e-3)),
                   extent=[centres[0] - width / 2, centres[-1] + width / 2, 0, n_bins * AGE_BIN],
                   interpolation="nearest")
    ax.plot(centres, [pct(H[:, j], 0.5) for j in range(len(groups))], color="#4fc3f7",
            linewidth=1.2, label="median age of living plants")
    ax.plot(centres, [pct(H[:, j], 0.9) for j in range(len(groups))], color="#4fc3f7",
            linewidth=0.9, linestyle="--", label="90th percentile")
    if death_ages:
        dt = sorted(death_ages)
        ax.scatter(dt, [death_ages[t] for t in dt], color="#aed581", s=24, zorder=3,
                   edgecolors="black", linewidths=0.5,
                   label="median age at death, plants that lived 100+ ticks (replays)")
    if mark_tick is not None:
        ax.axvline(mark_tick, color="white", linestyle=":", linewidth=0.8)
    ax.set_xlabel("Tick")
    ax.set_ylabel("Age (ticks)")
    ax.set_facecolor("black")
    ax.set_title(f"Plant ages over the run ({len(ticks)} checkpoints, {per} pooled per column)",
                 fontsize=10)
    ax.legend(fontsize=7, loc="upper left", framealpha=0.6)
    fig.colorbar(im, ax=ax, label="share of plants (log scale)", pad=0.01)
    plt.tight_layout()
    fig.savefig(os.path.join(img_dir, "lifespan_history.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/lifespan_history.png"


# ---------------------------------------------------------------------------
# --run: pick a run's checkpoint and replay it with logging
# ---------------------------------------------------------------------------

def run_liveness(run_dir: str, stale_after: float = 300.0) -> str | None:
    """A warning if the run's sim looks stopped: sim.log (written every 1,000
    ticks) is older than `stale_after` seconds or ends with big_sim.sh's
    SIM STOPPED line. None if it looks alive."""
    import time
    log = os.path.join(run_dir, "sim.log")
    if not os.path.exists(log):
        return None
    with open(log, "rb") as f:
        f.seek(max(0, os.path.getsize(log) - 4096))
        lines = f.read().decode(errors="replace").strip().splitlines()
    last = lines[-1].strip() if lines else ""
    age = time.time() - os.path.getmtime(log)
    if last.startswith("SIM STOPPED"):
        return f"The sim is not running: {last}"
    if age > stale_after:
        return (f"The sim looks stopped or crashed: sim.log was last written "
                f"{age / 60:.0f} min ago (last line: {last!r}).")
    return None


def prepare_run(run_dir: str, snapshot_tick, replay_ticks: int):
    """Return (log_dir, snapshot_path, sim_log, out_dir) for a big_sim.sh run
    directory, replaying the checkpoint once (cached in analysis/<tick>/logs)."""
    import time
    backup_dir = os.path.join(run_dir, "sim_backup")
    sources = run_checkpoints(run_dir)
    if snapshot_tick is not None:
        name = f"{snapshot_tick:016d}"
        work = os.path.join(run_dir, "analysis", name)
        candidates = [sources.get(name), os.path.join(work, "brains", "checkpoint"),
                      os.path.join(work, "fine", "brains", "checkpoint")]
        snap = next((path for path in candidates if path and os.path.isfile(path)), None)
    else:
        available, stable = [], []
        for name, path in sources.items():
            try:
                published = os.path.getmtime(path)
            except FileNotFoundError:
                continue
            available.append((int(name), name, path))
            if time.time() - published > 10:
                stable.append((int(name), name, path))
        _, name, snap = max(stable or available, default=(0, "", None))
        work = os.path.join(run_dir, "analysis", name)
    if snap is None:
        print(f"[ERR] No usable checkpoint in {backup_dir}", file=sys.stderr)
        sys.exit(1)
    log_dir = os.path.join(work, "logs")
    # Re-replay caches from before placement tracking existed
    if not all(os.path.exists(os.path.join(log_dir, f))
               for f in ("tick_stats.parquet", "cell_actions.parquet", "bodies.parquet",
                         "coverage.parquet")):
        sys.path.insert(0, _SCRIPT_DIR)
        from tree_of_life import _run_one_sim
        print(f"Replaying {snap} for {replay_ticks} ticks with logging...")
        _run_one_sim(snap, log_dir, replay_ticks, 1)
    sim_log = os.path.join(run_dir, "sim.log")
    return log_dir, snap, sim_log if os.path.exists(sim_log) else None, os.path.join(work, "report")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

GENOME_LEN = 1024


def main():
    parser = argparse.ArgumentParser(
        description="Generate Markdown overview report from simulation logs",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("log_dir", nargs="?", default=None,
                        help="Directory containing Parquet log files (not needed with --run)")
    parser.add_argument("--run", default=None,
                        help="big_sim.sh run directory: replay its newest checkpoint with "
                             "logging (cached) and report on it")
    parser.add_argument("--snapshot-tick", type=int, default=None,
                        help="With --run: analyse this checkpoint instead of the newest")
    parser.add_argument("--replay-ticks", type=int, default=1000,
                        help="With --run: ticks to replay for births, deaths and lifespans")
    parser.add_argument("--snapshot", default=None,
                        help="Save file the logs start from: analyse the plants alive in it, "
                             "with their real bodies")
    parser.add_argument("--sim-log", default=None,
                        help="big_sim.sh sim.log, for a whole-run population plot")
    parser.add_argument("--species-resolution", choices=("fine", "coarse"), default="fine",
                        help="Adaptive group resolution")
    parser.add_argument("--show-dead-ends", action="store_true",
                        help="Draw all inferred species in the tree of life")
    parser.add_argument("--all-checkpoints", action="store_true",
                        help="Draw every available checkpoint row in the tree of life")
    parser.add_argument("--skip-species-animation", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--species-threshold", type=float, default=None,
                        help="Override adaptive grouping with a fixed average-linkage distance in bytes")
    parser.add_argument("--min-species-size", type=int, default=10,
                        help="Smaller groups are reported together as 'minor'")
    parser.add_argument("--max-species-sections", type=int, default=8,
                        help="Detailed sections (and gallery rows) for this many species")
    parser.add_argument("--min-body-count", type=int, default=5,
                        help="Without placement logs: min occurrences for a body shape to be shown")
    parser.add_argument("--plan-threshold", type=float, default=0.5,
                        help="Body plans whose families differ by at most this Jaccard distance "
                             "(average linkage) are one plan family")
    parser.add_argument("--exec-threshold", type=float, default=0.5,
                        help="Brain addresses executed by at least this share of plants count "
                             "as in use (for the executed-region relatedness)")
    parser.add_argument("--exec-species-cut", type=float, default=0.65,
                        help="Executed-region groups: average-linkage cut as a share of the "
                             "in-use bytes")
    parser.add_argument("--min-observed", type=int, default=300,
                        help="Only plants watched for at least this many replay ticks get a plan")
    parser.add_argument("--max-plants", type=int, default=MAX_CLUSTERED,
                        help="Subsample if more plants than this")
    parser.add_argument("--output", type=str, default=None,
                        help="Output directory (adaptive fine reports default to fine/report)")
    parser.add_argument("--min-lifespan", type=int, default=None,
                        help="Without --snapshot: drop plants that lived fewer than N ticks")
    parser.add_argument("--seed", type=int, default=0, help="RNG seed for subsampling")
    args = parser.parse_args()

    out_dir = args.output
    adaptive_fine = args.species_resolution == "fine" and args.species_threshold is None
    if args.species_threshold is not None:
        report_subdir = f"fixed-{args.species_threshold:.15g}"
    else:
        report_subdir = "fine" if adaptive_fine else ""
    report_name = "report-all-branches" if args.show_dead_ends else "report"
    if args.all_checkpoints:
        report_name += "-all-checkpoints"
    run_dir = os.path.abspath(args.run) if args.run else None
    sim_warning = None
    if args.run:
        log_dir, snap, sim_log, run_out = prepare_run(os.path.abspath(args.run),
                                                      args.snapshot_tick, args.replay_ticks)
        import _plantbraingrid as native

        ensure_death_details(run_dir, snap, log_dir, args.replay_ticks, native.__file__,
                             hasattr(native.Plant, "death_cause"))
        args.snapshot = args.snapshot or snap
        args.sim_log = args.sim_log or sim_log
        if out_dir is None:
            out_dir = os.path.join(os.path.dirname(run_out), report_subdir, report_name)
        sim_warning = run_liveness(run_dir)
        if sim_warning:
            print(f"\n*** WARNING: {sim_warning} ***\n", file=sys.stderr)
    elif args.log_dir:
        log_dir = os.path.abspath(args.log_dir)
    else:
        parser.error("give a log_dir or --run")
    if out_dir is None:
        out_dir = os.path.join(log_dir, report_subdir, report_name)
    img_dir = os.path.join(out_dir, "images")
    os.makedirs(img_dir, exist_ok=True)

    md_lines: list[str] = []

    def md(line: str = ""):
        md_lines.append(line)

    # ── Load data ────────────────────────────────────────────────────────────
    print("Loading logs...")
    tick_stats = load_tick_stats(log_dir)
    events = load_plant_events(log_dir)
    death_attribution = log_attribution(log_dir)
    genome_table = load_genomes(log_dir)
    repro_path = os.path.join(log_dir, "reproduction_events.parquet")
    repro = pq.read_table(repro_path, columns=["father_id"]) if os.path.exists(repro_path) else None

    ticks = tick_stats["tick"]
    final_tick = max(ticks) if ticks else 0
    total_ticks = max(ticks) - min(ticks) + 1 if ticks else 0

    metadata = {}
    metadata_path = os.path.join(log_dir, "sim_metadata.json")
    if os.path.exists(metadata_path):
        with open(metadata_path) as f:
            metadata = json.load(f)
    world_w, world_h = metadata.get("width", 128), metadata.get("height", 128)
    world_seed = metadata.get("seed", 42)

    sim = snap_stats = None
    if args.snapshot:
        print(f"Loading snapshot {args.snapshot}...")
        sim, header = load_snapshot(args.snapshot)
        if sim is not None:
            world_w, world_h, world_seed = header["width"], header["height"], header["seed"]
            snap_stats = snapshot_stats(sim)

    # ── Population to analyse ────────────────────────────────────────────────
    if sim is not None:
        _, _, death_ticks = _event_lookups(events)
        logs_follow = metadata.get("start_tick") == sim.tick()
        if not logs_follow:
            print("[WARN] Logs do not start at the snapshot tick; lifespans are current ages")
        pop = population_from_snapshot(sim, death_ticks if logs_follow else None, final_tick)
    else:
        pop = population_from_logs(genome_table, events, final_tick, args.min_lifespan)
    if len(pop) == 0:
        print("[ERR] No plants to analyse.", file=sys.stderr)
        sys.exit(1)
    full_population_count = len(pop)
    if full_population_count > args.max_plants:
        rng = np.random.default_rng(args.seed)
        pop = pop.subset(np.sort(rng.choice(len(pop), size=args.max_plants, replace=False)))
        print(f"[INFO] Subsampled to {args.max_plants} plants")

    print(f"Clustering {len(pop)} genomes into species...")
    labels, leaf_order, cond_d, n_groups, species_cut, species_info = cluster_species(
        pop.genomes, args.species_threshold, args.min_species_size, args.seed,
        resolution=args.species_resolution)
    if args.species_threshold is None and args.species_resolution == "fine":
        print(f"  refined genome groups: {species_info}")
    else:
        print(f"  cut at {species_cut:.0f} bytes: {species_info}")
    n_species = int(labels.max() + 1) if (labels >= 0).any() else 0
    palette = make_palette(n_species)
    shares = np.array([(labels == sp).mean() for sp in range(n_species)])
    named_share = float(shares.sum())
    eff_species = 1.0 / float(((shares / named_share) ** 2).sum()) if named_share else 0.0

    # ── Headline numbers ─────────────────────────────────────────────────────
    md("# Simulation Overview Report")
    md()
    if sim_warning:
        md(f"> **Warning:** {sim_warning}")
        md()
    md("## Summary")
    md()
    md("| | |")
    md("|---|---|")
    md(f"| World | {world_w} x {world_h}, seed {world_seed} |")
    if snap_stats:
        s = snap_stats
        md(f"| Snapshot tick | {s['tick']:,} |")
        md(f"| Plants alive | {s['plants']:,} |")
        md(f"| Seeds in flight | {s['seeds']:,} |")
        md(f"| Cells per plant | {s['mean_cells']:.1f} mean, {s['max_cells']} max |")
        md(f"| Plant age | {s['mean_age']:,.0f} mean, {s['median_age']:,.0f} median ticks |")
    if len(pop) < full_population_count:
        md(f"| Population used for species figures | Seeded sample of {len(pop):,} "
           f"of {full_population_count:,} plants |")
    named_groups = f"{n_species}" if adaptive_fine else f"{n_species} ({n_groups} groups of any size)"
    md(f"| Species (≥{species_info['min_count']} plants) | {named_groups}; "
       f"effective number {eff_species:.1f} among named plants |")
    if adaptive_fine:
        coarse = species_info.get("coarse_species", n_species)
        md(f"| Species resolution | Fine genome groups, {coarse} under the coarse comparison |")
    md(f"| Species method | {species_info['method']} |")
    tree_policy = TREE_FULL_POLICY if args.show_dead_ends else TREE_PRUNING_POLICY
    md(f"| Tree policy | {tree_policy} |")
    md(f"| Tree rows | {'all' if args.all_checkpoints else 'compact'} |")
    md(f"| Death report | {DEATH_FORMAT} |")
    md(f"| Death attribution | {death_attribution} |")
    md("| Checkpoint history | verified-handoffs-v1 |")
    if n_species:
        md(f"| Largest species | {species_name(0)}, {shares[0] * 100:.0f}% of plants |")
    md(f"| In minor species | {(labels < 0).mean() * 100:.0f}% |")
    if len(cond_d):
        md(f"| Genome difference between plants | {np.median(cond_d):.0f} bytes median "
           f"(of {pop.genomes.shape[1]}) |")
    # Plant events identify actual births. seeds_germinated counts every
    # landed seed, including failed landings.
    birth_pos, birth_ticks, death_ticks_all = _event_lookups(events)
    # Plants alive when the log started are logged as births at its first tick
    start = metadata.get("start_tick")
    initial = (snap_stats["plants"] if snap_stats else
               sum(1 for t in birth_ticks.values() if t == start) if start is not None else 0)
    births = len(birth_ticks) - initial
    deaths = len(death_ticks_all)
    launched = sum(tick_stats.get("seeds_launched", []))
    per_k = 1000.0 / max(total_ticks, 1)
    md(f"| Replay window | {total_ticks:,} ticks from tick {min(ticks) if ticks else 0:,} |")
    md(f"| Births / deaths per 1k ticks | {births * per_k:,.0f} / {deaths * per_k:,.0f} |")
    md(f"| Seeds launched per 1k ticks | {launched * per_k:,.0f} |")
    if sim is not None and births > 0:
        alive0 = {p.id() for p in sim.plants()}
        born = [pid for pid in birth_ticks if pid not in alive0]
        died_young = [death_ticks_all[p] - birth_ticks[p] for p in born if p in death_ticks_all]
        if born:
            md(f"| Plants born in the replay that died in it | {len(died_young) / len(born) * 100:.0f}%"
               + (f", median age at death {np.median(died_young):.0f} ticks |" if died_young else " |"))
    if repro is not None and repro.num_rows:
        sexual = sum(1 for f in repro["father_id"].to_pylist() if f) / repro.num_rows
        md(f"| Seeds with a father | {sexual * 100:.0f}% |")
    md(f"| Lifespan ({pop.source}) | {np.median(pop.lifespans):,.0f} median, "
       f"{np.mean(pop.lifespans):,.0f} mean ticks |")
    md()
    if snap_stats:
        total_cells = max(snap_stats["cells"], 1)
        comp = ", ".join(f"{name} {cnt / total_cells * 100:.0f}%"
                         for name, cnt in snap_stats["cell_counts"].most_common())
        md(f"Cell mix: {comp}")
        md()

    # ── World map ────────────────────────────────────────────────────────────
    if sim is not None:
        print("Drawing the world map...")
        md("## World Map")
        md()
        md(f"![World map]({plot_world_map(sim, img_dir)})")
        md()
        leaf_map, root_map = plot_plant_type_maps(sim, img_dir)
        md("## Leaf and Root Types")
        md()
        md("Each plant's full occupied footprint shows which types it has in the saved body. "
           "Disabled cells count. Legends count plants, and empty tiles use a separate color.")
        md()
        md(f"![Leaf-type map showing SmallLeaf only, BigLeaf only, both or neither]({leaf_map})")
        md()
        md(f"[Open full-size leaf-type map]({leaf_map})")
        md()
        md(f"![Root-type map showing FiberRoot only, TapRoot only, both or neither]({root_map})")
        md()
        md(f"[Open full-size root-type map]({root_map})")
        md()

    # ── Resources: soil supply and stock, light ──────────────────────────────
    print("Drawing soil and light maps...")
    resources = resource_arrays(world_w, world_h, world_seed, sim)
    if resources is not None:
        version = save_file_version(args.snapshot) if args.snapshot and sim is not None else None
        for line in resource_section(resources, img_dir, version):
            md(line)

    # ── Population history ───────────────────────────────────────────────────
    print("Plotting population...")
    if args.sim_log and os.path.exists(args.sim_log):
        hist_img = plot_run_history(args.sim_log, img_dir,
                                    mark_tick=snap_stats["tick"] if snap_stats else None)
        if hist_img:
            md("## Population Over the Whole Run")
            md()
            md(f"![Run history]({hist_img})")
            md()
    if run_dir and os.path.isdir(os.path.join(run_dir, "sim_backup")):
        print("Reading plant ages from every checkpoint...")
        history = checkpoint_age_history(run_dir)
        if snap_stats:  # only up to the analysed snapshot, so the report is one moment
            history = {t: v for t, v in history.items() if t <= snap_stats["tick"]}
        life_img = plot_lifespan_heatmap(history, replay_death_ages(run_dir), img_dir,
                                         mark_tick=snap_stats["tick"] if snap_stats else None)
        if life_img:
            md("## Lifespan Over the Whole Run")
            md()
            md("Ages of the plants alive at the checkpoints (every "
               f"{sorted(history)[1] - sorted(history)[0]:,} ticks), neighbouring checkpoints "
               "pooled so the seasons average out. The band along the bottom is "
               "seedlings; the upper band shows how long established plants live (they die of "
               f"old age at {max_plant_age():,} ticks). Dots are the median age at death of "
               "plants that lived 100+ ticks, from each replay analysed so far.")
            md()
            md(f"![Lifespan history]({life_img})")
            md()
        mark = snap_stats["tick"] if snap_stats else None
        cell_img = plot_cell_history(history, img_dir, mark_tick=mark)
        if cell_img:
            md("## Cells Over the Whole Run")
            md()
            md("Living cells of each type at every checkpoint up to the analysed snapshot, on "
               "a linear and a log scale. Checkpoints are pooled into at most 80 time windows; "
               "where a window holds several, the shaded band shows how far all cells swing "
               "inside it.")
            md()
            md(f"![Cells by type over the run]({cell_img})")
            md()
        bio_img = plot_biomass_history(history, img_dir, mark_tick=mark)
        if bio_img:
            md("## Biomass Over the Whole Run")
            md()
            md("Biomass is what it cost to build every living cell, at today's build costs: "
               "stacked by cell type with energy, water and nutrients added up, then the "
               "three resources apart.")
            md()
            md(f"![Biomass over the run]({bio_img})")
            md()
    pop_img = plot_population(tick_stats, img_dir, metadata=metadata)
    md("## Population During the Replay Window")
    md()
    md(f"![Population]({pop_img})")
    md()
    lineage = None
    if run_dir and os.path.isdir(os.path.join(run_dir, "sim_backup")):
        print("Building the tree of life from the checkpoints...")
        lineage = checkpoint_lineage(run_dir, args.species_threshold, args.min_species_size,
                                     args.seed, args.replay_ticks, args.plan_threshold,
                                     args.min_observed, resolution=args.species_resolution,
                                     through_tick=snap_stats["tick"] if snap_stats else None,
                                     max_plants=args.max_plants, full_history=True)
        if snap_stats:  # only up to the analysed snapshot
            lineage = [cp for cp in lineage if cp["tick"] <= snap_stats["tick"]]
        color_assignment = checkpoint_colors(lineage)
        map_note = ""
        if (snap_stats and lineage and lineage[-1]["tick"] == snap_stats["tick"]
                and len(lineage[-1]["sizes"]) == n_species and not lineage[-1].get("estimated")):
            assignment = color_assignment[2]
            cache_dir = lineage_cache_directory(
                run_dir, args.species_threshold, args.min_species_size, args.seed,
                args.replay_ticks, args.plan_threshold, args.min_observed,
                resolution=args.species_resolution, max_plants=args.max_plants,
            )
            matched_palette = checkpoint_map_palette(
                os.path.join(cache_dir, f"{snap_stats['tick']}.npz"), pop.ids, labels,
                [assignment[len(lineage) - 1, rank] for rank in range(n_species)],
            )
            if matched_palette is not None:
                palette = matched_palette
                map_note = " This snapshot's species map uses these same colours."
        tree_img, tree_shared = plot_tree_of_life(
            lineage, img_dir, color_assignment=color_assignment, show_dead_ends=args.show_dead_ends,
            compact=not args.all_checkpoints)
        if tree_img:
            chance = GENOME_LEN / 256.0
            md("## Tree of Life")
            md()
            estimate_count = sum(row.get("estimated", False) for row in lineage)
            estimate_note = (f" {estimate_count} thinned checkpoints use their archived genome samples."
                             if estimate_count else "")
            sampling_note = (" The snapshot's species charts show the reference sample. "
                             "Lineage counts also assign the remaining genomes at complete checkpoints."
                             if len(pop) < full_population_count else "")
            drawn_rows = len(lineage) if args.all_checkpoints else len(lineage_display_rows(lineage))
            md(f"The tree draws {drawn_rows} of {len(lineage)} available checkpoints, grouped with the "
               "same resolution as the snapshot."
               f"{estimate_note}{sampling_note} Verified checkpoint handoffs connect successive "
               "run directories. Cards use the commonest body plan family from available replays "
               f"of {args.replay_ticks:,} ticks (plants observed for {args.min_observed}+ ticks), "
               "or the most common exact living body in a saved checkpoint when no replay is available. "
               "At each saved step, the inferred parent is the group whose genomes share the most "
               "bytes with the child. Links between displayed rows follow those inferred parents "
               "through any intervening saves. The number shows the mean shared bytes at the two endpoints "
               f"(unrelated genomes share about {chance:.0f} bytes; dotted lines are under "
               f"{4 * chance:.0f}, too weak to trust). The largest child carries forward its "
               "parent's identity on the colour wheel. Other children branch from its hue "
               "and the wheel spaces the colours as groups change. The colour of each link "
               f"matches the child.{map_note} "
               "Rows are unevenly spaced in time: the tick is on the left. Species numbers are sizes "
               "within one checkpoint, so S1 may identify different lineages across rows."
               + (f" Median displayed link: {np.median(tree_shared):.0f} bytes." if tree_shared else ""))
            md()
            if not args.show_dead_ends:
                md("The tree hides one-checkpoint offshoots with no inferred child in the next "
                   "available checkpoint. If all siblings end together, the largest is kept "
                   "as the continuation. The last checkpoint is too recent to judge. "
                   "This is a classification of the saved observations. An offshoot may have "
                   "persisted between saves. Use `--show-dead-ends` to show all branches at the displayed rows, "
                   "and `--all-checkpoints` to show every observed row.")
                md()
            md(f"![Tree of life]({tree_img})")
            md()
    if sim is not None:
        holders_img = plot_cell_type_holders(sim, img_dir)
        if holders_img:
            md("## Cell Types Plants Have")
            md()
            md(f"![Plants with each cell type]({holders_img})")
            md()
    death_img = ""
    age_limit = max_plant_age()
    if "energy" in events:
        causes = death_causes(events, age_limit)
        death_img = plot_death_causes(causes, img_dir, total_ticks)
        if death_img:
            md("## Cause of Death")
            md()
            md("Engine-recorded death reasons distinguish fire, Thorn damage, replacement "
               "during placement, and a missing primary. Thorn contact means damage from an "
               "adjacent existing Thorn. A Thorn placed directly on an enemy primary counts "
               "as placement overwrite. The death event does not record the placed cell type. "
               "Resource columns use the first "
               "negative resource in energy, water, nutrient order. Legacy logs can infer "
               "resource shortfalls and the age limit, and leave remaining deaths unknown.")
            md()
            md("| Cause | Under 100 ticks old | At least 100 ticks old | Total |")
            md("|---|---:|---:|---:|")
            for label, (young, old) in causes.items():
                md(f"| {label.capitalize()} | {young:,} | {old:,} | {young + old:,} |")
            exact_tags = Counter(tag for ev, tag in zip(
                events["event"], events.get("death_cause", [None] * len(events["event"])))
                if ev == "death" and tag)
            if exact_tags:
                md()
                md("| Recorded engine reason | Deaths |")
                md("|---|---:|")
                for tag, count in exact_tags.most_common():
                    md(f"| {tag} | {count:,} |")
            md()
            md(f"![Cause of death]({death_img})")
            md()
    location_img, operation_img = plot_death_location_maps(
        events, world_w, world_h, img_dir, total_ticks, age_limit=age_limit)
    md("### Death locations" if death_img else "## Death Locations")
    md()
    md("The maps count deaths at victim primary tiles. Bins are 10 × 10 tiles "
       "and clip at the world edges. Lighter bins show higher counts within "
       "each panel. Panels have separate logarithmic scales. Local risk "
       "would require measuring plant time in each bin.")
    md()
    md(f"![Death locations by cause]({location_img})")
    md()
    md(f"[Open full-size cause maps]({location_img})")
    md()
    md("The resource-operation maps use engine-recorded shortfall stages. "
       "Logs without that attribution have no recorded operation locations.")
    md()
    md(f"![Death locations by resource operation]({operation_img})")
    md()
    md(f"[Open full-size resource-operation maps]({operation_img})")
    md()

    # ── Body plan families (used by the species overview and body plans) ────
    shown = min(n_species, args.max_species_sections)
    plans = None
    if sim is not None and os.path.exists(os.path.join(log_dir, "bodies.parquet")) and \
            load_cell_actions(log_dir) is not None:
        print("Building body plans from placements...")
        _, b_ticks, d_ticks = _event_lookups(events)
        plans = PlantPlans(log_dir, b_ticks, d_ticks, final_tick)
    species_fams = []
    if plans is not None:
        start_ages = {} if pop.ages is None else \
            {int(pid): float(a) for pid, a in zip(pop.ids, pop.ages)}
        start_tick = sim.tick()
        for sp in range(n_species):
            pids, fams = species_plan_families(pop, labels, plans, sp, args.plan_threshold,
                                               args.min_observed)
            species_fams.append((sp, pids, fams,
                                 shown_families(pids, fams, plans, start_ages, start_tick)))
    all_species_fams, species_fams = species_fams, species_fams[:shown]

    # ── Species overview ─────────────────────────────────────────────────────
    print("Plotting species overview...")
    water_supply = resources["water_supply"] if resources is not None else None
    md("## Species")
    md()
    if args.species_threshold is None and args.species_resolution == "fine":
        coarse = species_info.get("coarse_species", n_species)
        md(f"{len(pop):,} {pop.source}. Fine groups use average-linkage genome distances "
           "and accept local splits supported by separation and subsampling. "
           f"The coarse comparison found {coarse} groups. Groups under "
           f"{species_info['min_count']} plants are shown as *minor*.")
    else:
        md(f"{len(pop):,} {pop.source}, grouped by average-linkage clustering on genome byte "
           f"differences, cut at {species_cut:.0f} bytes. Groups under "
           f"{species_info['min_count']} plants are shown as *minor*.")
    if args.species_threshold is None and args.species_resolution == "coarse":
        md()
        sil = species_info.get("silhouette", float("nan"))
        best = species_info.get("best_silhouette", sil)
        md(f"The cut is chosen per snapshot: of the cuts giving at most {SPECIES_MAX} species "
           f"that hold {SPECIES_COVERAGE:.0%}+ of plants (a species is at least "
           f"{SPECIES_MIN_SHARE:.0%} of plants), the best separated (mean silhouette on log "
           f"shared bytes, minor plants counting 0, less {SPECIES_PENALTY} per species, so "
           f"sub-families that "
           f"barely improve it stay together); under {SPECIES_MIN_SILHOUETTE} it is one "
           f"species. Here: "
           f"{species_info['reason']}, silhouette {sil:.3f} (best {best:.3f}).")
    md()
    md(f"![Species sizes]({plot_species_composition(labels, palette, img_dir, n_species)})")
    md()
    if plans is not None:
        overview_img = plot_species_overview(pop.genomes, labels, leaf_order, palette,
                                             all_species_fams, plans, img_dir, cond_d,
                                             lineage=lineage, snap_tick=start_tick,
                                             xs=pop.xs, ys=pop.ys, world_w=world_w,
                                             world_h=world_h)
        if overview_img:
            md("### Species at a glance")
            md()
            md("Left to right: when the species' lineages split, each species' size, body "
               "plan families and where its plants are (grey: all other plants), and genome "
               "relatedness (as below, but on a linear scale and with the species' blocks in "
               "the tree's order), each species joined to its run of the colour strip by "
               "a line in its colour. The tree traces every species back through the tree of "
               "life's checkpoints, back to the founders at tick 0 (its ancestor in each is the "
               "species there whose genomes share the most bytes with it) and joins, again and "
               "again, the two groups "
               "whose ancestors meet most recently, until one is left; a join is labelled "
               "with the first checkpoint at which the two were separate species, so the "
               "split happened between that and the checkpoint before, and shows the "
               "commonest body plan of the ancestor species in which the two lineages meet "
               "(if none of its plants was tracked long enough, the nearest earlier ancestor's; "
               "the founders' body for lineages that meet only at tick 0). "
               "Each join sits as far right as its children allow, but left of any "
               "younger join in the same rows, so the tree reads in time order without "
               "a time scale; joins of the same split tick are then lined up in x where "
               "that fits without making the tree wider or anything overlap. Each join's two "
               "branches are flipped so the species come as close to the heatmap's "
               "dendrogram order as possible (fewest plant pairs in swapped order); the "
               "heatmap's species blocks then follow the tree, so no lines cross. Bodies are drawn as in Body plans "
               f"below, and only for families holding at least {MIN_FAMILY_SHARE:.0%} of the "
               f"species' tracked plants whose body a plant {ADULT_AGE}+ ticks old was seen "
               f"holding.")
            md()
            md(f"![Species at a glance]({overview_img})")
            md()
    coverage = load_coverage(log_dir)
    by_sp = (plot_brain_usage_by_species(pop, labels, coverage, args.min_observed, palette,
                                         img_dir) if coverage else None)
    if by_sp:
        md("### Brain usage by species")
        md()
        md("Which brain addresses each species executes as code during the replay, one "
           "row per species on a shared address axis: the share of the species' plants "
           "that ran each byte, on a log scale (0.1% to 100%), so code only a few plants "
           "run shows next to the code all of them run. Bytes no plant ran sit on the floor.")
        md()
        md(f"![Brain usage by species]({by_sp})")
        md()
    md("### Relatedness")
    md()
    md(f"![Relatedness]({plot_relatedness(pop.genomes, labels, leaf_order, palette, img_dir, cond_d)})")
    md()

    # ── Cell actions ─────────────────────────────────────────────────────────
    actions = load_cell_actions(log_dir)
    if actions is not None and "kind" in actions:
        print("Summarising cell actions...")
        n_seen = len(set(events["plant_id"]))
        md("### Cell actions")
        md()
        md(f"Every PLACE_CELL, REMOVE_CELL and TOGGLE_CELL brains ran during the replay, and "
           f"what came of it ({n_seen:,} plants seen). *Changed something* means a cell was "
           f"added, removed or switched on/off.")
        md()
        for row in cell_action_table(actions, n_seen):
            md(row)
        md()
        if os.path.exists(os.path.join(log_dir, "bodies.parquet")):
            ticks_b, plants_off, cells_off = disabled_cell_share(log_dir)
            if ticks_b:
                md(f"Switched-off cells in the body samples: up to "
                   f"{max(plants_off) * 100:.1f}% of plants had one "
                   f"(mean {np.mean(plants_off) * 100:.1f}%); up to "
                   f"{max(cells_off) * 100:.2f}% of all cells were off.")
                md()

    # ── Brain usage and executed-region relatedness ──────────────────────────
    exec_frac = None
    if coverage:
        exec_frac, n_cov = brain_usage(pop, coverage, args.min_observed)
    if exec_frac is not None:
        print("Analysing brain usage...")
        mask = exec_frac >= args.exec_threshold
        L = int(mask.sum())
        per_plant = [int(coverage[int(p)][0].sum()) for p in pop.ids if int(p) in coverage]
        md("### Brain usage")
        md()
        md(f"Which brain addresses plants execute as code (opcodes and their arguments) "
           f"during the replay, over {n_cov:,} plants watched for {args.min_observed}+ ticks.")
        md()
        md(f"- In use (executed by ≥{args.exec_threshold:.0%} of plants): **{L} of "
           f"{pop.genomes.shape[1]} bytes**, at addresses {_runs(mask) or 'none'}")
        md(f"- Bytes a plant executes: {np.median(per_plant):.0f} median")
        md()
        md(f"![Brain usage]({plot_brain_usage(exec_frac, mask, pop.genomes, img_dir, args.exec_threshold)})")
        md()
        if by_sp:
            md("Per species: see *Brain usage by species* under Species at a glance.")
            md()
        if L >= 8:
            sub = pop.genomes[:, mask]
            ex_thr = args.exec_species_cut * L
            ex_labels, ex_order, ex_d, ex_groups, _, _ = cluster_species(sub, ex_thr, args.min_species_size)
            n_ex = int(ex_labels.max() + 1) if (ex_labels >= 0).any() else 0
            md("### Relatedness in the executed region")
            md()
            md(f"The same comparison using only the {L} in-use bytes. Groups here are "
               f"average-linkage clusters on those bytes, cut at {ex_thr:.0f} bytes "
               f"({args.exec_species_cut:.0%} of the region): **{n_ex}** groups of "
               f"{args.min_species_size}+ plants, {(ex_labels < 0).mean() * 100:.0f}% of plants "
               f"in smaller ones. Median difference between plants: {np.median(ex_d):.0f} of "
               f"{L} bytes (genome-wide: {np.median(cond_d):.0f} of {pop.genomes.shape[1]}).")
            md()
            img = plot_relatedness(sub, ex_labels, ex_order, make_palette(n_ex), img_dir, ex_d,
                                   title="Executed-region relatedness",
                                   fname="relatedness_executed.png")
            md(f"![Executed-region relatedness]({img})")
            md()
    md("### Where each species lives")
    md()
    md(f"![Species map]({plot_species_map(pop, labels, palette, img_dir, world_w, world_h, water_supply)})")
    md()
    if plans is not None:
        bodies_img = plot_plan_gallery(species_fams, plans, palette, img_dir)
    else:
        bodies_img = plot_species_bodies(pop, labels, palette, img_dir, shown)
    if bodies_img:
        md("### Body plans")
        md()
        if plans is not None:
            md(f"A plant's plan is every cell it held or tried to place at a valid adjacent "
               f"spot during the {total_ticks:,}-tick replay (plants watched for at least "
               f"{args.min_observed} ticks). Plans are grouped into families by Jaccard "
               f"distance (cut at {args.plan_threshold:g}), so plants that are mid-regrowth or "
               f"still extending a spine join the family they are building towards. Cells "
               f"keep their legend colour and shrink with the share of the family whose plan "
               f"has them (a full tile = every member); hatched cells were mostly "
               f"attempted but never held. *Growing* = the plan still gained new cells in the "
               f"last quarter of the time the plant was watched. Only families holding at "
               f"least {MIN_FAMILY_SHARE:.0%} of the species' tracked plants are drawn, and "
               f"only if a plant {ADULT_AGE}+ ticks old was seen holding the family's body "
               f"({HELD_CORE_SHARE:.0%} of the cells in at least half its plans); the "
               f"per-species tables below list every family.")
            md()
        md(f"![Species body plans]({bodies_img})")
        md()

    # ── Per-species detail ───────────────────────────────────────────────────
    md("## Species Detail")
    md()
    for sp in range(shown):
        mask = labels == sp
        idx = np.flatnonzero(mask)
        size = len(idx)
        color = palette[sp]
        name = species_name(sp)
        sp_life = pop.lifespans[mask]
        intra = pop.genomes[idx[:400]]
        intra_d = (intra[:, None, :] != intra[None, :, :]).sum(axis=2)
        cell_mix: Counter = Counter()
        for i in idx:
            cell_mix.update(n for n, _, _ in _layout_of(pop, i))

        md(f"### {name} ({size:,} plants, {size / len(pop) * 100:.0f}%)")
        md()
        md(f"- Centre of range: ({np.mean(pop.xs[mask]):.0f}, {np.mean(pop.ys[mask]):.0f})")
        md(f"- Genome difference within species: {np.median(intra_d[np.triu_indices(len(intra), 1)]) if len(intra) > 1 else 0:.0f} bytes median")
        md(f"- Lifespan: {np.median(sp_life):,.0f} median, {np.mean(sp_life):,.0f} mean, "
           f"{np.max(sp_life):,.0f} max ticks")
        md(f"- Cells per plant: {sum(cell_mix.values()) / size + 1:.1f} mean "
           f"(" + ", ".join(f"{n} {c / size:.1f}" for n, c in cell_mix.most_common()) + ")")
        md()

        print(f"  {name}: heatmap, lifespan, body plans, opcodes...")
        hm_img = plot_cluster_heatmap(pop.xs, pop.ys, mask, sp, color, img_dir, world_w, world_h)
        ls_img = plot_lifespan_histogram(sp_life, sp, color, img_dir)
        md("| Spatial distribution | Lifespan |")
        md("|---|---|")
        md(f"| ![{name} heatmap]({hm_img}) | ![{name} lifespan]({ls_img}) |")
        md()

        md("#### Body Plans")
        md()
        if plans is not None:
            _, pids, fams, shown_fams = species_fams[sp]
            if not fams:
                md(f"_No plant was watched for {args.min_observed}+ ticks._")
                md()
            else:
                md("| Family | Plants | Plan cells (mean) | Ever held | Still growing |")
                md("|---|---|---|---|---|")
                for k, (members, _) in enumerate(fams[:8]):
                    sizes = [len(plans.plan(p)) + 1 for p in members]
                    heldf = np.mean([len(plans.held.get(p, set()) & set(plans.plan(p)))
                                     / max(len(plans.plan(p)), 1) for p in members])
                    grow = np.mean([plans.growing.get(p, False) for p in members])
                    md(f"| {k + 1} | {len(members):,} ({len(members) / len(pids) * 100:.0f}%) | "
                       f"{np.mean(sizes):.1f} | {heldf * 100:.0f}% | {grow * 100:.0f}% |")
                md()
                fam_no = {id(m): k for k, (m, _) in enumerate(fams)}
                for members, medoid, _ in shown_fams[:3]:
                    k = fam_no[id(members)]
                    md(f"![{name} family {k + 1}]({plot_family_plan(members, plans, sp, k, img_dir, len(pids))})")
                    md()
                    md(f"![{name} family {k + 1} growth]({plot_growth_timeline(medoid, plans, sp, k, color, img_dir)})")
                    md()
        plan_idx = 0
        for layout, cnt, pool in ([] if plans is not None else typical_bodies(pop, idx, 3)[0]):
            if cnt < args.min_body_count and plan_idx > 0:
                break
            plan = Counter(n for n, _, _ in layout)
            bp_img = plot_body_plan(layout, dict(plan), body_plan_key(dict(plan)), sp, plan_idx,
                                    img_dir, count=cnt, pct=cnt / pool * 100)
            if bp_img:
                md(f"![{body_plan_key(dict(plan))}]({bp_img})")
                md()
            plan_idx += 1
        if plan_idx == 0 and plans is None:
            md(f"_No body plan appeared >= {args.min_body_count} times._")
            md()

        # Opcodes present (statically decoded) in at least 80% of the species' genomes
        presence: Counter = Counter()
        for i in idx:
            presence.update(set(extract_opcodes(bytes(pop.genomes[i]))) - {"UNK", "NOP"})
        # Ties by name: set order changes between Python runs
        common_ops = sorted(((op, c) for op, c in presence.items() if c >= size * 0.8),
                            key=lambda oc: (-oc[1], oc[0]))
        md("#### Common Operations (in >= 80% of genomes)")
        md()
        if common_ops:
            md("| Operation | Genomes | % of species |")
            md("|-----------|---------|--------------|")
            for op, c in common_ops[:25]:
                md(f"| {op} | {c:,} | {c / size * 100:.0f}% |")
        else:
            md("_No operation reached the 80% threshold._")
        md()
        md("---")
        md()

    md_path = os.path.join(out_dir, "overview.md")
    if run_dir and snap_stats and not args.skip_species_animation:
        if __package__:
            from .run_analysis_skill import SPECIES_ANIMATION, SPECIES_ANIMATION_LINK
            from .species_animation import generate_animation
        else:
            from run_analysis_skill import SPECIES_ANIMATION, SPECIES_ANIMATION_LINK
            from species_animation import generate_animation

        lineage_dir = lineage_cache_directory(
            run_dir, args.species_threshold, args.min_species_size, args.seed,
            args.replay_ticks, args.plan_threshold, args.min_observed,
            resolution=args.species_resolution, max_plants=args.max_plants,
        )
        try:
            generate_animation(run_dir, os.path.join(out_dir, SPECIES_ANIMATION),
                               until=snap_stats["tick"], all_checkpoints=True, mp4_only=True,
                               require_until=True, resolution=args.species_resolution,
                               lineage_dir=lineage_dir)
            md_lines[1:1] = ["", SPECIES_ANIMATION_LINK]
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
            print(f"[WARN] Species animation could not be produced: {error}", file=sys.stderr)
    with open(md_path, "w") as f:
        f.write("\n".join(md_lines))
        f.write("\n")
    print(f"\nReport written to {md_path}")
    if sim_warning:
        print(f"*** WARNING: {sim_warning} ***", file=sys.stderr)
    print(f"Images in {img_dir}/")


if __name__ == "__main__":
    main()
