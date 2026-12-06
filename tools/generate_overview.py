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
  - Water and nutrient distribution maps
  - Per species: spatial heatmap, lifespan histogram, body plans, opcode usage

With --snapshot (the save file the logs replay from) the analysed plants are
the ones alive in it, with their real bodies; without it, every plant born in
the log, with bodies decoded from PLACE_CELL bytes in the genome.

Usage:
    # Standard update for a big_sim.sh run: replays the newest checkpoint for
    # 1000 ticks (cached), writes runs/<run>/analysis/<tick>/report/overview.md
    python tools/generate_overview.py --run runs/20261206_003431_350_s64
    python tools/generate_overview.py logs/
    python tools/generate_overview.py logs/ --snapshot save.bin --sim-log sim.log
    python tools/generate_overview.py logs/ --species-threshold 350 --output report/

Requirements:
    pip install pyarrow numpy matplotlib scipy
"""

import argparse
import json
import math
import os
import struct
import sys
from collections import Counter

import numpy as np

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
    from matplotlib.colors import LinearSegmentedColormap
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

try:
    from plantbraingrid.brain_viewer import OPCODES, NUM_OPCODES, CELL_TYPE_NAMES
except ImportError:
    NUM_OPCODES = 0xA0
    OPCODES = {}
    CELL_TYPE_NAMES = {}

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
# Cell type costs (mirroring config.hpp defaults)
# ---------------------------------------------------------------------------

# (build_energy, build_water, build_nutrients, maint_energy, maint_water, maint_nutrients)
CELL_COSTS = {
    "Primary":        (10,  0,  0,  0.1,  0,     0),
    "SmallLeaf":      (10,  0,  0,  0,    0.2,   0),
    "BigLeaf":        (25,  0,  10, 0,    0.4,   0.3),
    "FiberRoot":      (8,   0,  0,  0.2,  0,     0),
    "TapRoot":        (12,  0,  0,  0.1,  0,     0),
    "Anther":         (10,  0,  0,  0.2,  0,     0),
    "Bark":           (0,   1,  1,  0,    0.01,  0.01),
    "Thorn":          (5,   0,  0,  0,    0.01,  0),
    "FireStarter":    (30,  0,  0,  0,    0,     0),
    "StoreEnergy":    (10,  0,  0,  0,    0.02,  0),
    "StoreWater":     (10,  0,  0,  0,    0.02,  0),
    "StoreNutrients": (10,  0,  0,  0,    0.02,  0),
    "Haustorium":     (10,  0,  0,  0.1,  0,     0),
}

# Income per cell per tick (energy, water, nutrients); mirrors config.hpp rates
CELL_INCOME = {
    "SmallLeaf":  (1.0, 0,   0),
    "BigLeaf":    (5.0, 0,   0),
    "Primary":    (0,   0.2, 0),
    "FiberRoot":  (0,   1.2, 2.5),
    "TapRoot":    (0,   3.5, 0),
}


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
    t = pq.read_table(path)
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
    base = (
        [plt.get_cmap("tab20")(i) for i in range(20)]
        + [plt.get_cmap("tab20b")(i) for i in range(20)]
    )
    return [base[i % len(base)] for i in range(max(n, 1))]


# ---------------------------------------------------------------------------
# Plot helpers — each returns relative path to saved image
# ---------------------------------------------------------------------------

DEFAULT_SEASON_DEFS = [
    ("Spring",  0,   "#2e7d32"),  # green
    ("Summer", 200,  "#f9a825"),  # gold
    ("Fall",   400,  "#e65100"),  # orange
]
DEFAULT_SEASON_CYCLE_LENGTH = 600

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


# Cell name -> cell type ID (for colour lookup)
CELL_NAME_TO_ID = {v: k for k, v in CELL_TYPE_NAMES.items()}

# Visualizer-matching RGB colours (0-255)
CELL_COLORS_RGB = {
    0: (50, 50, 50),       1: (139, 69, 19),     2: (34, 139, 34),
    3: (0, 100, 0),        4: (139, 90, 43),      5: (255, 220, 50),
    6: (101, 67, 33),      7: (128, 128, 128),    8: (255, 69, 0),
    9: (110, 55, 90),      10: (255, 200, 50),    11: (50, 150, 255),
    12: (180, 120, 60),    13: (200, 0, 0),
}


def _compute_body_costs(plan: dict[str, int]):
    """Return (total_build, total_income, total_maint) each [energy, water, nutrients]."""
    total_build = [0.0, 0.0, 0.0]
    total_income = [0.0, 0.0, 0.0]
    total_maint = [0.0, 0.0, 0.0]
    for name, count in plan.items():
        costs = CELL_COSTS.get(name, (0, 0, 0, 0, 0, 0))
        income = CELL_INCOME.get(name, (0, 0, 0))
        total_build[0] += costs[0] * count
        total_build[1] += costs[1] * count
        total_build[2] += costs[2] * count
        total_maint[0] += costs[3] * count
        total_maint[1] += costs[4] * count
        total_maint[2] += costs[5] * count
        total_income[0] += income[0] * count
        total_income[1] += income[1] * count
        total_income[2] += income[2] * count
    return total_build, total_income, total_maint


def plot_body_plan(layout: list[tuple[str, int, int]], plan: dict[str, int],
                   plan_key: str, cluster_id: int, plan_idx: int,
                   img_dir: str, count: int = 0, pct: float = 0.0) -> str:
    """Render body plan as a self-contained image with grid, cell legend, stats, and cost table."""
    import matplotlib.gridspec as gridspec
    from matplotlib.patches import Rectangle

    # Build cell grid: primary at (0,0) plus all PLACE_CELL offsets
    cells: dict[tuple[int, int], str] = {(0, 0): "Primary"}
    for name, dx, dy in layout:
        cells[(dx, dy)] = name

    if not cells:
        return ""

    all_x = [p[0] for p in cells]
    all_y = [p[1] for p in cells]
    min_x, max_x = min(all_x) - 1, max(all_x) + 1
    min_y, max_y = min(all_y) - 1, max(all_y) + 1
    grid_h = max_y - min_y + 1

    # 3 columns: grid | cell legend | cost table
    fig = plt.figure(figsize=(10, max(3.5, grid_h * 0.4 + 1.5)))
    gs = gridspec.GridSpec(1, 3, width_ratios=[3, 2, 2.5], wspace=0.3)

    # ── Left: visual grid ────────────────────────────────────────────────────
    ax_grid = fig.add_subplot(gs[0])
    ax_grid.set_xlim(min_x - 0.5, max_x + 0.5)
    ax_grid.set_ylim(min_y - 0.5, max_y + 0.5)
    ax_grid.set_aspect("equal")
    ax_grid.set_facecolor("black")
    ax_grid.set_title("Body Layout", fontsize=9)

    for (cx, cy), name in cells.items():
        cid_cell = CELL_NAME_TO_ID.get(name, 0)
        r, g, b = CELL_COLORS_RGB.get(cid_cell, (255, 0, 240))
        ax_grid.add_patch(Rectangle(
            (cx - 0.45, cy - 0.45), 0.9, 0.9,
            facecolor=(r / 255, g / 255, b / 255),
            edgecolor=(0.3, 0.3, 0.3), linewidth=0.5,
        ))

    ax_grid.tick_params(labelsize=6)
    ax_grid.invert_yaxis()

    # ── Middle: cell count legend ────────────────────────────────────────────
    ax_legend = fig.add_subplot(gs[1])
    ax_legend.axis("off")

    sorted_cells = sorted(plan.items(), key=lambda x: -x[1])
    sorted_cells.insert(0, ("Primary", 1))

    # Header with count and percentage
    ax_legend.text(0.0, 1.0, f"{count} plants ({pct:.1f}%)",
                   fontsize=9, color="white", fontweight="bold",
                   va="top", transform=ax_legend.transAxes)

    y_pos = 0.90
    for name, cnt in sorted_cells:
        cid_cell = CELL_NAME_TO_ID.get(name, 0)
        r, g, b = CELL_COLORS_RGB.get(cid_cell, (255, 0, 240))
        color = (r / 255, g / 255, b / 255)
        ax_legend.add_patch(Rectangle(
            (0.0, y_pos - 0.03), 0.06, 0.04,
            facecolor=color, edgecolor="white", linewidth=0.5,
            transform=ax_legend.transAxes, clip_on=False,
        ))
        ax_legend.text(0.09, y_pos - 0.01, f"{cnt}x {name}",
                       fontsize=8, color="white", va="center",
                       transform=ax_legend.transAxes)
        y_pos -= 0.07

    # ── Right: cost table ────────────────────────────────────────────────────
    ax_table = fig.add_subplot(gs[2])
    ax_table.axis("off")

    total_build, total_income, total_maint = _compute_body_costs(plan)

    def fmt(v):
        return f"{v:.2f}" if v != 0 else "—"

    table_data = [
        ["Energy",    fmt(total_build[0]), fmt(total_income[0]), fmt(total_maint[0])],
        ["Water",     fmt(total_build[1]), fmt(total_income[1]), fmt(total_maint[1])],
        ["Nutrients", fmt(total_build[2]), fmt(total_income[2]), fmt(total_maint[2])],
    ]
    col_labels = ["", "Build", "Income/t", "Maint/t"]

    tbl = ax_table.table(
        cellText=table_data, colLabels=col_labels,
        loc="upper center", cellLoc="center",
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(7)
    tbl.scale(1.0, 1.3)
    # Style table cells for dark background
    for (row, col), cell in tbl.get_celld().items():
        cell.set_edgecolor("gray")
        cell.set_text_props(color="white")
        if row == 0:
            cell.set_facecolor("#333333")
        else:
            cell.set_facecolor("#1a1a1a")

    ax_table.set_title("Resource Costs", fontsize=9, pad=8)

    fig.suptitle(plan_key, fontsize=9, y=1.01)
    plt.tight_layout()

    fname = f"cluster_{cluster_id}_body_{plan_idx}.png"
    path = os.path.join(img_dir, fname)
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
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


# ---------------------------------------------------------------------------
# Species: average-linkage clustering on genome byte differences
# ---------------------------------------------------------------------------

def cluster_species(genomes: np.ndarray, threshold: float, min_size: int):
    """Group genomes whose clusters differ by at most `threshold` bytes on
    average (average linkage). Labels are 0.. by size, largest first; plants in
    groups smaller than min_size get -1. Returns (labels, leaf_order, condensed
    distances, n_groups_any_size)."""
    from scipy.spatial.distance import pdist
    from scipy.cluster.hierarchy import linkage, fcluster, leaves_list

    n = len(genomes)
    if n < 2:
        return np.zeros(n, dtype=int), np.arange(n), np.zeros(0), n
    d = pdist(genomes, metric="hamming") * genomes.shape[1]
    Z = linkage(d, method="average")
    raw = fcluster(Z, t=threshold, criterion="distance")
    counts = Counter(raw.tolist())
    labels = np.full(n, -1, dtype=int)
    for rank, (cl, size) in enumerate(sorted(counts.items(), key=lambda kv: -kv[1])):
        if size < min_size:
            break
        labels[raw == cl] = rank
    return labels, leaves_list(Z), d, len(counts)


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


def plot_relatedness(genomes, labels, leaf_order, palette, img_dir, max_plants=500, seed=0,
                     title="Genome relatedness", fname="relatedness.png") -> str:
    """Pairwise byte-difference heatmap, rows in dendrogram order, with a species
    colour strip along both axes."""
    from matplotlib.colors import ListedColormap
    n = len(genomes)
    order = np.asarray(leaf_order)
    if n > max_plants:
        rng = np.random.default_rng(seed)
        chosen = np.zeros(n, dtype=bool)
        chosen[rng.choice(n, size=max_plants, replace=False)] = True
        order = order[chosen[order]]
    g = genomes[order]
    D = (g[:, None, :] != g[None, :, :]).sum(axis=2)
    lab = labels[order]

    fig = plt.figure(figsize=(9.5, 8.5))
    ax = fig.add_axes([0.08, 0.06, 0.74, 0.82])
    strip_l = fig.add_axes([0.055, 0.06, 0.02, 0.82])
    strip_t = fig.add_axes([0.08, 0.885, 0.74, 0.02])
    cax = fig.add_axes([0.85, 0.06, 0.025, 0.82])

    im = ax.imshow(D, cmap="inferno", vmin=0, vmax=g.shape[1] * 0.75,
                   interpolation="nearest", aspect="auto")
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
    fig.colorbar(im, cax=cax, label="bytes different")
    strip_t.set_title(f"{title} — {len(order)} plants, dendrogram order", fontsize=10)
    fig.savefig(os.path.join(img_dir, fname), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return f"images/{fname}"


def plot_species_map(pop, labels, palette, img_dir, world_w, world_h, water=None) -> str:
    fig, ax = plt.subplots(figsize=(8.5, 8))
    ax.set_facecolor("black")
    if water is not None:
        ax.imshow(water, origin="upper", cmap="Greys_r", alpha=0.35,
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
    ax.set_title(f"Species map — {len(pop):,} {pop.source}", fontsize=10)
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
    from matplotlib.patches import Rectangle
    cells = {(0, 0): "Primary"}
    for name, dx, dy in layout:
        cells[(dx, dy)] = name
    for (cx, cy), name in cells.items():
        r, g, b = CELL_COLORS_RGB.get(CELL_NAME_TO_ID.get(name, 0), (255, 0, 240))
        ax.add_patch(Rectangle((cx - 0.45, cy - 0.45), 0.9, 0.9,
                               facecolor=(r / 255, g / 255, b / 255),
                               edgecolor=(0.3, 0.3, 0.3), linewidth=0.5))
    xs = [p[0] for p in cells]
    ys = [p[1] for p in cells]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 2) / 2 + 1
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    ax.set_xlim(cx - span, cx + span)
    ax.set_ylim(cy + span, cy - span)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_facecolor("black")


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
               frameon=False, bbox_to_anchor=(0.5, -0.02))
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


def terrain_arrays(world_w, world_h, world_seed, sim=None):
    """(water, nutrients) grids, from a loaded sim when available."""
    try:
        if sim is not None:
            v = sim.world().terrain_view(0, 0, world_w, world_h)
            return np.asarray(v["water"]), np.asarray(v["nutrients"])
        sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
        import _plantbraingrid as pbg
        v = pbg.World(world_w, world_h, world_seed).terrain_view(0, 0, world_w, world_h)
        return np.asarray(v["water"]), np.asarray(v["nutrients"])
    except Exception as e:  # noqa: BLE001 — terrain is optional decoration
        print(f"[WARN] Could not read terrain: {e}")
        return None, None


def save_terrain_maps(water, nutrients, img_dir) -> tuple[str, str]:
    if water is None:
        return "", ""
    out = []
    for arr, title, stops, fname in (
        (water, "Water Distribution", ["black", "#1565C0", "#42A5F5"], "water_map.png"),
        (nutrients, "Nutrient Distribution", ["black", "#E65100", "#FFD54F"], "nutrient_map.png"),
    ):
        fig, ax = plt.subplots(figsize=(6, 6))
        ax.imshow(arr, origin="upper", aspect="equal",
                  cmap=LinearSegmentedColormap.from_list(fname, stops))
        ax.set_title(title)
        ax.set_xlabel("X")
        ax.set_ylabel("Y")
        plt.tight_layout()
        fig.savefig(os.path.join(img_dir, fname), dpi=150, bbox_inches="tight")
        plt.close(fig)
        out.append(f"images/{fname}")
    return out[0], out[1]


# ---------------------------------------------------------------------------
# Body plans over time: what each plant builds and tries to build
# ---------------------------------------------------------------------------

# CellActionRecord::Kind and ::Outcome (src/core/simulation.hpp)
KIND_PLACE, KIND_REMOVE, KIND_TOGGLE = range(3)
(OUT_PLACED, OUT_CONFLICT, OUT_OWN, OUT_REJECTED, OUT_OOB,
 OUT_REMOVED, OUT_NO_CELL, OUT_SWITCHED, OUT_ALREADY_SET) = range(9)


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


def _cell_rgb(name):
    r, g, b = CELL_COLORS_RGB.get(CELL_NAME_TO_ID.get(name, 0), (255, 0, 240))
    return (r / 255, g / 255, b / 255)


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


def _frame_cells(ax, pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 2) / 2 + 1
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    ax.set_xlim(cx - span, cx + span)
    ax.set_ylim(cy + span, cy - span)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_facecolor("black")


def _cell_legend(fig, used):
    from matplotlib.patches import Patch
    used = set(used) | {"Primary"}
    handles = [Patch(facecolor=_cell_rgb(n), label=n)
               for n in sorted(used, key=lambda n: CELL_NAME_TO_ID.get(n, 99))]
    handles.append(Patch(facecolor="none", edgecolor="white", hatch="///",
                         label="attempted, rarely held"))
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 8), fontsize=8,
               frameon=False, bbox_to_anchor=(0.5, -0.02))


def species_plan_families(pop, labels, plans, sp, threshold, min_observed):
    idx = np.flatnonzero(labels == sp)
    pids = [int(pop.ids[i]) for i in idx if plans.observed.get(int(pop.ids[i]), 0) >= min_observed]
    return pids, plan_families(pids, plans, threshold)


def plot_plan_gallery(species_fams, plans, palette, img_dir, per_species=4) -> str:
    """One row per species: its largest plan families as consensus bodies."""
    rows = [(sp, pids, fams) for sp, pids, fams in species_fams if fams]
    if not rows:
        return ""
    fig, axes = plt.subplots(len(rows), per_species + 1,
                             figsize=(1.9 * (per_species + 1), 2.0 * len(rows)), squeeze=False,
                             gridspec_kw={"width_ratios": [1.3] + [1] * per_species})
    used = set()
    for r, (sp, pids, fams) in enumerate(rows):
        head = axes[r][0]
        head.axis("off")
        head.text(0.0, 0.62, species_name(sp), fontsize=13, fontweight="bold",
                  color=palette[sp], transform=head.transAxes)
        head.text(0.0, 0.40, f"{len(pids):,} plants tracked\n{len(fams)} plan families",
                  fontsize=8, color="white", va="top", transform=head.transAxes)
        for c in range(per_species):
            ax = axes[r][c + 1]
            if c >= len(fams):
                ax.axis("off")
                continue
            members, _ = fams[c]
            used |= _draw_consensus(ax, family_consensus(members, plans))
            grow = np.mean([plans.growing.get(p, False) for p in members]) * 100
            ax.set_title(f"{len(members) / len(pids) * 100:.0f}%"
                         + (f" · {grow:.0f}% growing" if grow >= 5 else ""), fontsize=8, pad=2)
            for s in ax.spines.values():
                s.set_color(palette[sp] if c == 0 else "#444444")
    _cell_legend(fig, used)
    fig.suptitle("Body plan families per species (cells each plant held or tried to place; "
                 "smaller cell = planned by fewer of the family)", fontsize=10)
    plt.tight_layout(rect=(0, 0.03, 1, 0.97))
    fig.savefig(os.path.join(img_dir, "species_bodies.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)
    return "images/species_bodies.png"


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
                  OUT_ALREADY_SET: "already in that state"}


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
# Run history from checkpoints: plant ages over the whole run
# ---------------------------------------------------------------------------

AGE_BIN = 50  # ticks per age bin in the lifespan heatmap



def max_plant_age() -> int:
    sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
    import _plantbraingrid as pbg
    return pbg.get_config().max_plant_age


def checkpoint_age_history(run_dir: str) -> dict:
    """{tick: {"hist": plants per AGE_BIN-tick age bin, "median": ..., "p90": ...}}
    for every checkpoint of a big_sim.sh run. Cached in
    analysis/age_history.json, so only new checkpoints are read."""
    sys.path.insert(0, os.path.join(_SCRIPT_DIR, ".."))
    import _plantbraingrid as pbg
    import time
    cache_path = os.path.join(run_dir, "analysis", "age_history.json")
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            cache = json.load(f)
    backup_dir = os.path.join(run_dir, "sim_backup")
    names = sorted(n for n in os.listdir(backup_dir) if not n.startswith("."))
    changed = False
    for n in names:
        path = os.path.join(backup_dir, n)
        if n in cache or time.time() - os.path.getmtime(path) < 10:  # may be mid-write
            continue
        try:
            sim, _ = load_snapshot(path)
        except Exception as e:  # noqa: BLE001 — skip unreadable checkpoints
            print(f"[WARN] Skipping {path}: {e}")
            continue
        ages = np.array([p.age() for p in sim.plants()], dtype=np.int64)
        hist = np.bincount(ages // AGE_BIN) if len(ages) else np.zeros(1, dtype=np.int64)
        cache[n] = {"hist": hist.tolist(),
                    "median": float(np.median(ages)) if len(ages) else 0.0,
                    "p90": float(np.percentile(ages, 90)) if len(ages) else 0.0}
        changed = True
    if changed:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    return {int(k): v for k, v in cache.items()}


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

def prepare_run(run_dir: str, snapshot_tick, replay_ticks: int):
    """Return (log_dir, snapshot_path, sim_log, out_dir) for a big_sim.sh run
    directory, replaying the checkpoint once (cached in analysis/<tick>/logs)."""
    import time
    backup_dir = os.path.join(run_dir, "sim_backup")
    names = sorted(n for n in os.listdir(backup_dir) if not n.startswith("."))
    if snapshot_tick is not None:
        names = [n for n in names if int(n) == snapshot_tick]
    else:
        # Checkpoints are written in place; skip one that may still be mid-write
        names = [n for n in names
                 if time.time() - os.path.getmtime(os.path.join(backup_dir, n)) > 10] or names
    if not names:
        print(f"[ERR] No usable checkpoint in {backup_dir}", file=sys.stderr)
        sys.exit(1)
    snap = os.path.join(backup_dir, names[-1])
    work = os.path.join(run_dir, "analysis", names[-1])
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
    parser.add_argument("--species-threshold", type=float, default=400,
                        help="Average-linkage cut: genomes whose groups differ by at most "
                             "this many bytes on average are one species")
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
    parser.add_argument("--max-plants", type=int, default=6000,
                        help="Subsample if more plants than this")
    parser.add_argument("--output", type=str, default=None,
                        help="Output directory (default: <log_dir>/report)")
    parser.add_argument("--min-lifespan", type=int, default=None,
                        help="Without --snapshot: drop plants that lived fewer than N ticks")
    parser.add_argument("--seed", type=int, default=0, help="RNG seed for subsampling")
    args = parser.parse_args()

    out_dir = args.output
    run_dir = os.path.abspath(args.run) if args.run else None
    if args.run:
        log_dir, snap, sim_log, run_out = prepare_run(os.path.abspath(args.run),
                                                      args.snapshot_tick, args.replay_ticks)
        args.snapshot = args.snapshot or snap
        args.sim_log = args.sim_log or sim_log
        out_dir = out_dir or run_out
    elif args.log_dir:
        log_dir = os.path.abspath(args.log_dir)
    else:
        parser.error("give a log_dir or --run")
    out_dir = out_dir or os.path.join(log_dir, "report")
    img_dir = os.path.join(out_dir, "images")
    os.makedirs(img_dir, exist_ok=True)

    md_lines: list[str] = []

    def md(line: str = ""):
        md_lines.append(line)

    # ── Load data ────────────────────────────────────────────────────────────
    print("Loading logs...")
    tick_stats = load_tick_stats(log_dir)
    events = load_plant_events(log_dir)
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
    if len(pop) > args.max_plants:
        rng = np.random.default_rng(args.seed)
        pop = pop.subset(np.sort(rng.choice(len(pop), size=args.max_plants, replace=False)))
        print(f"[INFO] Subsampled to {args.max_plants} plants")

    print(f"Clustering {len(pop)} genomes into species (threshold {args.species_threshold:g})...")
    labels, leaf_order, cond_d, n_groups = cluster_species(
        pop.genomes, args.species_threshold, args.min_species_size)
    n_species = int(labels.max() + 1) if (labels >= 0).any() else 0
    palette = make_palette(n_species)
    shares = np.array([(labels == sp).mean() for sp in range(n_species)])
    eff_species = 1.0 / float((shares ** 2).sum()) if n_species else 0.0

    # ── Headline numbers ─────────────────────────────────────────────────────
    md("# Simulation Overview Report")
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
    md(f"| Species (≥{args.min_species_size} plants) | {n_species} "
       f"({n_groups} groups of any size); effective number {eff_species:.1f} |")
    if n_species:
        md(f"| Largest species | {species_name(0)}, {shares[0] * 100:.0f}% of plants |")
    md(f"| In minor species | {(labels < 0).mean() * 100:.0f}% |")
    if len(cond_d):
        md(f"| Genome difference between plants | {np.median(cond_d):.0f} bytes median "
           f"(of {pop.genomes.shape[1]}) |")
    # Births and deaths come from plant_events: TickStats.plants_died misses
    # plants cleared before germination, and seeds_germinated counts every
    # landed seed, including discarded ones.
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
    pop_img = plot_population(tick_stats, img_dir, metadata=metadata)
    md("## Population During the Replay Window")
    md()
    md(f"![Population]({pop_img})")
    md()

    # ── Species overview ─────────────────────────────────────────────────────
    print("Plotting species overview...")
    water, nutrients = terrain_arrays(world_w, world_h, world_seed, sim)
    md("## Species")
    md()
    md(f"{len(pop):,} {pop.source}, grouped by average-linkage clustering on genome byte "
       f"differences, cut at {args.species_threshold:g} bytes. Groups under "
       f"{args.min_species_size} plants are shown as *minor*.")
    md()
    md(f"![Species sizes]({plot_species_composition(labels, palette, img_dir, n_species)})")
    md()
    md("### Relatedness")
    md()
    md(f"![Relatedness]({plot_relatedness(pop.genomes, labels, leaf_order, palette, img_dir, seed=args.seed)})")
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
    coverage = load_coverage(log_dir)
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
        if L >= 8:
            sub = pop.genomes[:, mask]
            ex_thr = args.exec_species_cut * L
            ex_labels, ex_order, ex_d, ex_groups = cluster_species(sub, ex_thr, args.min_species_size)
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
            img = plot_relatedness(sub, ex_labels, ex_order, make_palette(n_ex), img_dir,
                                   seed=args.seed, title="Executed-region relatedness",
                                   fname="relatedness_executed.png")
            md(f"![Executed-region relatedness]({img})")
            md()
    md("### Where each species lives")
    md()
    md(f"![Species map]({plot_species_map(pop, labels, palette, img_dir, world_w, world_h, water)})")
    md()
    shown = min(n_species, args.max_species_sections)
    plans = None
    if sim is not None and os.path.exists(os.path.join(log_dir, "bodies.parquet")) and \
            load_cell_actions(log_dir) is not None:
        print("Building body plans from placements...")
        _, b_ticks, d_ticks = _event_lookups(events)
        plans = PlantPlans(log_dir, b_ticks, d_ticks, final_tick)
    species_fams = []
    if plans is not None:
        for sp in range(shown):
            pids, fams = species_plan_families(pop, labels, plans, sp, args.plan_threshold,
                                               args.min_observed)
            species_fams.append((sp, pids, fams))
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
               f"last quarter of the time the plant was watched.")
            md()
        md(f"![Species body plans]({bodies_img})")
        md()

    water_img, nutrient_img = save_terrain_maps(water, nutrients, img_dir)
    if water_img:
        md("## Terrain Distribution")
        md()
        md("| Water | Nutrients |")
        md("|-------|-----------|")
        md(f"| ![Water]({water_img}) | ![Nutrients]({nutrient_img}) |")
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
            _, pids, fams = species_fams[sp]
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
                for k, (members, medoid) in enumerate(fams[:3]):
                    if k > 0 and len(members) < args.min_body_count:
                        break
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
        common_ops = [(op, c) for op, c in presence.most_common() if c >= size * 0.8]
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
    with open(md_path, "w") as f:
        f.write("\n".join(md_lines))
        f.write("\n")
    print(f"\nReport written to {md_path}")
    print(f"Images in {img_dir}/")


if __name__ == "__main__":
    main()
