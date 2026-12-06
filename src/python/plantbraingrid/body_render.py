"""Render plant bodies to PNG: one plant's card, galleries, growth timelines.

Shared by tools/brain_probe.py (`body`, `species --render`, `probe --render`)
and tools/generate_overview.py. Needs matplotlib; costs and income come from
the live config when the C++ bindings are importable.

A layout is a list of (cell_name, dx, dy) or (cell_name, dx, dy, enabled)
relative to the primary cell; the primary itself is implied at (0, 0).

    from plantbraingrid.body_render import layout_of, render_card
    render_card(layout_of(plant), "plant.png", title="plant 42", sim=sim, plant=plant)
"""

from __future__ import annotations

import os
from collections import Counter
from typing import Iterable, List, Optional, Sequence, Tuple

from plantbraingrid.brain_viewer import CELL_TYPE_NAMES
from plantbraingrid.visualization import CELL_COLORS

CELL_NAME_TO_ID = {v: k for k, v in CELL_TYPE_NAMES.items()}
# Config field holding each cell type's build and upkeep costs
_COST_FIELDS = {
    "Primary": "primary_costs", "SmallLeaf": "small_leaf_costs", "BigLeaf": "big_leaf_costs",
    "FiberRoot": "fiber_root_costs", "TapRoot": "tap_root_costs", "Anther": "anther_costs",
    "Bark": "bark_costs", "Thorn": "thorn_costs", "FireStarter": "fire_starter_costs",
    "StoreEnergy": "store_energy_costs", "StoreWater": "store_water_costs",
    "StoreNutrients": "store_nutrients_costs", "Haustorium": "haustorium_costs",
}

Layout = List[Tuple]


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.style.use("dark_background")
    return plt


def cell_rgb(name: str) -> Tuple[float, float, float]:
    r, g, b = CELL_COLORS.get(CELL_NAME_TO_ID.get(name, -1), (255, 0, 240))
    return (r / 255, g / 255, b / 255)


def _cells(layout: Iterable[Tuple]) -> dict:
    """{(dx, dy): (name, enabled)} including the primary."""
    cells = {(0, 0): ("Primary", True)}
    for c in layout:
        cells[(c[1], c[2])] = (c[0], c[3] if len(c) > 3 else True)
    return cells


# ─── Getting layouts ────────────────────────────────────────────────────────

def layout_of(plant) -> Layout:
    """A live plant's cells as [(name, dx, dy, enabled)], primary excluded."""
    px, py = plant.primary_position().x, plant.primary_position().y
    out = []
    for c in plant.cells():
        dx, dy = c.position.x - px, c.position.y - py
        if (dx, dy) != (0, 0):
            out.append((CELL_TYPE_NAMES.get(int(c.type), str(c.type)), dx, dy, bool(c.enabled)))
    return out


def body_key(layout: Layout) -> str:
    """Short text summary, e.g. '3 SmallLeaf, 1 Anther, 1 FiberRoot'."""
    counts = Counter(c[0] for c in layout)
    return ", ".join(f"{n} {k}" for k, n in counts.most_common()) or "primary only"


# ─── Economics ──────────────────────────────────────────────────────────────

def economics(layout: Layout, sim=None, plant=None) -> Optional[dict]:
    """Build cost, income and upkeep per tick, each [energy, water, nutrients],
    from the live config (None without the bindings).

    With sim and plant, income uses the ground under each root and the current
    season (what the plant actually earns now); otherwise light 1, ground
    levels 1 and season multipliers 1 (a per-unit comparison)."""
    try:
        import _plantbraingrid as pbg
    except ImportError:
        import sys
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))
        try:
            import _plantbraingrid as pbg
        except ImportError:
            return None
    cfg = pbg.get_config()
    cells = _cells(layout)
    build, upkeep, income = [0.0] * 3, [0.0] * 3, [0.0] * 3
    if sim is not None and plant is not None:
        world = sim.world()
        light, wm, nm = (world.current_light_multiplier(), world.current_water_multiplier(),
                         world.current_nutrient_multiplier())
        px, py = plant.primary_position().x, plant.primary_position().y

        def ground(dx, dy):
            wc = world.cell_at(px + dx, py + dy)
            return wc.water_level, wc.nutrient_level
    else:
        light = wm = nm = 1.0

        def ground(dx, dy):
            return 1.0, 1.0

    for (dx, dy), (name, enabled) in cells.items():
        c = getattr(cfg, _COST_FIELDS.get(name, ""), None)
        if c is not None:
            if name != "Primary":
                build = [build[0] + c.build_energy, build[1] + c.build_water,
                         build[2] + c.build_nutrients]
            upkeep = [upkeep[0] + c.maintain_energy, upkeep[1] + c.maintain_water,
                      upkeep[2] + c.maintain_nutrients]
        if not enabled:
            continue
        if name == "SmallLeaf":
            income[0] += cfg.small_leaf_energy_rate * light
        elif name == "BigLeaf":
            income[0] += cfg.big_leaf_energy_rate * light
        elif name in ("FiberRoot", "TapRoot", "Primary"):
            water, nutrients = ground(dx, dy)
            if name == "FiberRoot":
                income[1] += water * cfg.fiber_root_water_rate * wm
                income[2] += nutrients * cfg.fiber_root_nutrient_rate * nm
            elif name == "TapRoot":
                income[1] += water * cfg.tap_root_water_rate * wm
                income[2] += nutrients * cfg.tap_root_nutrient_rate * nm
            else:
                income[1] += water * cfg.primary_water_rate * wm
    return {"build": build, "income": income, "upkeep": upkeep,
            "net": [i - u for i, u in zip(income, upkeep)],
            "basis": "this plant's ground and season" if sim is not None else
                     "light, ground and season at 1"}


# ─── Drawing primitives ─────────────────────────────────────────────────────

def frame(ax, points: Sequence[Tuple[int, int]]) -> None:
    """Square, black, tick-free axes around these cell offsets (y down)."""
    xs = [p[0] for p in points] or [0]
    ys = [p[1] for p in points] or [0]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 2) / 2 + 1
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    ax.set_xlim(cx - span, cx + span)
    ax.set_ylim(cy + span, cy - span)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_facecolor("black")


def draw_body(ax, layout: Layout, frame_points: Optional[Sequence] = None,
              labels: Optional[dict] = None) -> set:
    """Draw a body on ax: cells in the viewer's colours, disabled cells hatched.
    labels maps (dx, dy) to text drawn on the cell. Returns the names used."""
    from matplotlib.patches import Rectangle
    cells = _cells(layout)
    for (dx, dy), (name, enabled) in cells.items():
        ax.add_patch(Rectangle((dx - 0.45, dy - 0.45), 0.9, 0.9, facecolor=cell_rgb(name),
                               edgecolor="white" if not enabled else (0.3, 0.3, 0.3),
                               linewidth=0.8 if not enabled else 0.5,
                               hatch=None if enabled else "xx"))
        if labels and (dx, dy) in labels:
            ax.text(dx, dy, labels[(dx, dy)], ha="center", va="center", fontsize=6,
                    color="white", fontweight="bold")
    frame(ax, list(frame_points) if frame_points else list(cells))
    return {name for name, _ in cells.values()}


def legend(fig, names: Iterable[str], disabled: bool = False, extra=()) -> None:
    from matplotlib.patches import Patch
    names = set(names) | {"Primary"}
    handles = [Patch(facecolor=cell_rgb(n), label=n)
               for n in sorted(names, key=lambda n: CELL_NAME_TO_ID.get(n, 99))]
    if disabled:
        handles.append(Patch(facecolor="none", edgecolor="white", hatch="xx", label="disabled"))
    handles.extend(extra)
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 7), fontsize=8,
               frameon=False, bbox_to_anchor=(0.5, -0.02))


def _save(fig, path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fig.savefig(path, dpi=150, bbox_inches="tight")
    _plt().close(fig)
    return path


# ─── Figures ────────────────────────────────────────────────────────────────

def render_card(layout: Layout, path: str, title: str = "", header: str = "",
                sim=None, plant=None, econ: Optional[dict] = None) -> str:
    """One body with its cell counts and a build / income / upkeep table.
    Pass sim and plant for income from the plant's real ground and season."""
    import matplotlib.gridspec as gridspec
    from matplotlib.patches import Rectangle
    plt = _plt()
    cells = _cells(layout)
    ys = [p[1] for p in cells]
    fig = plt.figure(figsize=(10, max(3.5, (max(ys) - min(ys) + 3) * 0.4 + 1.5)))
    gs = gridspec.GridSpec(1, 3, width_ratios=[3, 2, 2.5], wspace=0.3)

    ax = fig.add_subplot(gs[0])
    draw_body(ax, layout)
    ax.set_title("Body (x right, y down)", fontsize=9)

    ax_l = fig.add_subplot(gs[1])
    ax_l.axis("off")
    if header:
        ax_l.text(0.0, 1.0, header, fontsize=9, color="white", fontweight="bold",
                  va="top", transform=ax_l.transAxes)
    counts = Counter(n for n, _ in cells.values())
    off = Counter(n for n, en in cells.values() if not en)
    y = 0.90
    for name, cnt in sorted(counts.items(), key=lambda kv: (kv[0] != "Primary", -kv[1])):
        ax_l.add_patch(Rectangle((0.0, y - 0.03), 0.06, 0.04, facecolor=cell_rgb(name),
                                 edgecolor="white", linewidth=0.5,
                                 transform=ax_l.transAxes, clip_on=False))
        ax_l.text(0.09, y - 0.01, f"{cnt}x {name}" + (f" ({off[name]} off)" if off[name] else ""),
                  fontsize=8, color="white", va="center", transform=ax_l.transAxes)
        y -= 0.07

    econ = econ if econ is not None else economics(layout, sim, plant)
    ax_t = fig.add_subplot(gs[2])
    ax_t.axis("off")
    if econ:
        def fmt(v):
            return f"{v:.2f}" if abs(v) > 1e-9 else "—"
        rows = [[r, fmt(econ["build"][i]), fmt(econ["income"][i]), fmt(econ["upkeep"][i]),
                 fmt(econ["net"][i])] for i, r in enumerate(["Energy", "Water", "Nutrients"])]
        tbl = ax_t.table(cellText=rows, colLabels=["", "Build", "Income/t", "Upkeep/t", "Net/t"],
                         loc="upper center", cellLoc="center",
                         colWidths=[0.26, 0.18, 0.2, 0.2, 0.18])
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(7)
        tbl.scale(1.15, 1.3)
        for (row, _), cell in tbl.get_celld().items():
            cell.set_edgecolor("gray")
            cell.set_text_props(color="white")
            cell.set_facecolor("#333333" if row == 0 else "#1a1a1a")
        ax_t.set_title(f"Resources ({econ['basis']})", fontsize=8, pad=8)
    fig.suptitle(title or body_key(layout), fontsize=9, y=0.98)
    return _save(fig, path)


def render_gallery(items: Sequence[Tuple[str, Layout]], path: str, title: str = "",
                   ncols: int = 5) -> str:
    """Many bodies side by side: items are (caption, layout)."""
    plt = _plt()
    n = max(len(items), 1)
    ncols = min(ncols, n)
    nrows = (n + ncols - 1) // ncols
    fig, axes = plt.subplots(nrows, ncols, figsize=(2.0 * ncols, 2.4 * nrows + 0.6), squeeze=False)
    used, any_off = set(), False
    for k in range(nrows * ncols):
        ax = axes[k // ncols][k % ncols]
        if k >= len(items):
            ax.axis("off")
            continue
        caption, layout = items[k]
        used |= draw_body(ax, layout)
        any_off |= any(len(c) > 3 and not c[3] for c in layout)
        ax.set_title(caption, fontsize=7, pad=2)
    legend(fig, used, disabled=any_off)
    if title:
        fig.suptitle(title, fontsize=10)
    plt.tight_layout(rect=(0, 0.05, 1, 0.96), h_pad=1.5)
    return _save(fig, path)


def render_timeline(frames: Sequence[Tuple[str, Layout]], path: str, title: str = "") -> str:
    """A body over time, one panel per (caption, layout), all at one scale."""
    plt = _plt()
    pts = [(0, 0)] + [(c[1], c[2]) for _, lay in frames for c in lay]
    fig, axes = plt.subplots(1, max(len(frames), 1), figsize=(1.8 * max(len(frames), 1), 2.5),
                             squeeze=False)
    used, any_off = set(), False
    for k, (caption, layout) in enumerate(frames):
        ax = axes[0][k]
        used |= draw_body(ax, layout, frame_points=pts)
        any_off |= any(len(c) > 3 and not c[3] for c in layout)
        ax.set_title(caption, fontsize=8, pad=2)
    legend(fig, used, disabled=any_off)
    if title:
        fig.suptitle(title, fontsize=9)
    plt.tight_layout(rect=(0, 0.1, 1, 0.92))
    return _save(fig, path)


def sample_frames(history: Sequence[Tuple[int, Layout]], max_frames: int = 8) -> list:
    """Pick up to max_frames (tick, layout) entries: the first, the last, and
    every change of body in between (evenly thinned if there are too many)."""
    if not history:
        return []
    keep = [0] + [i for i in range(1, len(history))
                  if sorted(history[i][1]) != sorted(history[i - 1][1])]
    if keep[-1] != len(history) - 1:
        keep.append(len(history) - 1)
    if len(keep) > max_frames:
        step = (len(keep) - 1) / (max_frames - 1)
        keep = sorted({keep[round(j * step)] for j in range(max_frames)})
    return [history[i] for i in keep]
