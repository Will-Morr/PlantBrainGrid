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

def _import_pbg():
    try:
        import _plantbraingrid as pbg
    except ImportError:
        import sys
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))
        try:
            import _plantbraingrid as pbg
        except ImportError:
            return None
    return pbg


_NEIGHBOURS = ((1, 0), (-1, 0), (0, 1), (0, -1))


def soil_draw(level: float, max_rate: float, falloff: float) -> float:
    """What one root (or the primary) draws from a tile holding `level`:
    the full rate at falloff or more, proportionally less below, never more
    than the tile holds. Mirrors ResourceSystem::soil_draw."""
    if not level > 0 or not max_rate > 0:
        return 0.0
    draw = max_rate * (level / falloff) if 0 < falloff and level < falloff else max_rate
    return min(draw, level)


def _leaf_efficiency(pbg, cfg, name: str, shade: float) -> float:
    """Light efficiency of a leaf at `shade` points of other plants' shade.
    Mirrors leaf_shade_efficiency (C++): 1 up to <leaf>_shade_full, linear
    to 0 at <leaf>_shade_zero, never below leaf_min_efficiency."""
    fn = getattr(pbg, "leaf_shade_efficiency", None)
    if fn is not None:
        return float(fn(getattr(pbg.CellType, name), float(shade)))
    if int(getattr(cfg, "leaf_shade_radius", 0)) <= 0:
        return 1.0
    key = "small" if name == "SmallLeaf" else "big"
    full = float(getattr(cfg, f"{key}_leaf_shade_full", 0.0))
    zero = float(getattr(cfg, f"{key}_leaf_shade_zero", 20.0))
    floor = min(1.0, max(0.0, float(getattr(cfg, "leaf_min_efficiency", 0.0))))
    if shade <= full:
        return 1.0
    if not zero > full or shade >= zero:
        return floor
    return max(floor, 1.0 - (shade - full) / (zero - full))


def _exposure_from_grid(world, plant) -> dict:
    """{(x, y): exposed_sides} for the plant's cells, from the grid as it is
    now (used when the plant's cached values are pending a refresh). Same
    rule as ResourceSystem::refresh_exposure."""
    import numpy as np
    cells = list(plant.cells())
    xs = [c.position.x for c in cells]
    ys = [c.position.y for c in cells]
    W, H = world.width(), world.height()
    x0, y0 = max(0, min(xs) - 1), max(0, min(ys) - 1)
    x1, y1 = min(W, max(xs) + 2), min(H, max(ys) + 2)
    owner = np.asarray(world.view(x0, y0, x1 - x0, y1 - y0)["plant_id"])
    out = {}
    for c in cells:
        x, y = c.position.x, c.position.y
        exposed = 0
        for ddx, ddy in _NEIGHBOURS:
            nx, ny = x + ddx, y + ddy
            if not (0 <= nx < W and 0 <= ny < H) or owner[ny - y0, nx - x0] == 0:
                exposed += 1
        out[(x, y)] = exposed
    return out


def economics(layout: Layout, sim=None, plant=None) -> Optional[dict]:
    """Build cost, income and upkeep per tick, each [energy, water, nutrients],
    from the live config (None without the bindings).

    With sim and plant: this tick's numbers. Leaves earn rate x season light x
    their light efficiency at their shade (shade-map points on the leaf's
    tile minus the plant's own leaves' points, as the next upkeep will
    compute them from the map now); each enabled
    root (and the primary, water only) draws rate x min(1, stock / falloff)
    from the current stock of its own tile, scaled down if the plant's
    storage cannot take it all; water upkeep is scaled by each cell's exposed
    sides. The draw depends on the soil now, so it is not a sustainable
    income: a tile drawn faster than its supply runs down. Exposure is the
    plant's cached value (what the sim charges), or recomputed from the grid
    if a refresh is pending.

    Without them, a per-unit comparison: light 1, no shade, every root at its
    full rate (soil at or above the falloff level), exposure from the layout
    alone (no other plants around).

    Also returns 'leaf_efficiency' {(dx, dy): efficiency} for shaded leaves,
    'leaf_shade' {(dx, dy): shade points} for every leaf, and 'roots'
    [(name, dx, dy, enabled, water stock, water supply, water draw, nutrient
    stock, nutrient supply, nutrient draw)]."""
    pbg = _import_pbg()
    if pbg is None:
        return None
    cfg = pbg.get_config()
    cells = _cells(layout)
    falloff = float(getattr(cfg, "soil_draw_falloff_level", 0.0))
    exp_base = float(getattr(cfg, "water_exposure_base", 1.0))
    exp_step = float(getattr(cfg, "water_exposure_step", 0.0))
    rates = {"FiberRoot": (cfg.fiber_root_water_rate, cfg.fiber_root_nutrient_rate),
             "TapRoot": (cfg.tap_root_water_rate, cfg.tap_root_nutrient_rate),
             "Primary": (cfg.primary_water_rate, 0.0)}
    live = sim is not None and plant is not None
    env, cached = {}, True
    if live:
        world = sim.world()
        light = world.current_light_multiplier()
        px, py = plant.primary_position().x, plant.primary_position().y
        dirty = plant.env_dirty() if hasattr(plant, "env_dirty") else False
        if dirty:
            cached = False
            grid_exposure = _exposure_from_grid(world, plant)
        rs = getattr(pbg, "ResourceSystem", None)
        now = (list(rs.current_leaf_shade(plant, world))
               if rs is not None and hasattr(rs, "current_leaf_shade") else None)
        for k, c in enumerate(plant.cells()):
            key = (c.position.x - px, c.position.y - py)
            shade = now[k] if now is not None else int(getattr(c, "shade", 0))
            exposed = (grid_exposure[(c.position.x, c.position.y)] if dirty
                       else int(getattr(c, "exposed_sides", 1)))
            env[key] = (max(0, shade), exposed)

        def soil(dx, dy):
            x, y = px + dx, py + dy
            if not world.in_bounds(x, y):
                return 0.0, 0.0, 0.0, 0.0
            wc = world.cell_at(x, y)
            ws = world.water_supply_at(x, y) if hasattr(world, "water_supply_at") else 0.0
            ns = world.nutrient_supply_at(x, y) if hasattr(world, "nutrient_supply_at") else 0.0
            return wc.water_level, ws, wc.nutrient_level, ns
    else:
        light = 1.0
        for (dx, dy) in cells:
            exposed = sum((dx + a, dy + b) not in cells for a, b in _NEIGHBOURS)
            env[(dx, dy)] = (0, exposed)

        def soil(dx, dy):
            return None

    build, upkeep, income = [0.0] * 3, [0.0] * 3, [0.0] * 3
    leaf_eff, leaf_shade, roots = {}, {}, []
    for (dx, dy), (name, enabled) in cells.items():
        shade, exposed = env.get((dx, dy), (0, 1))
        c = getattr(cfg, _COST_FIELDS.get(name, ""), None)
        if c is not None:
            if name != "Primary":
                build = [build[0] + c.build_energy, build[1] + c.build_water,
                         build[2] + c.build_nutrients]
            upkeep = [upkeep[0] + c.maintain_energy,
                      upkeep[1] + c.maintain_water * (exp_base + exp_step * exposed),
                      upkeep[2] + c.maintain_nutrients]
        if name in ("SmallLeaf", "BigLeaf"):
            eff = _leaf_efficiency(pbg, cfg, name, shade)
            leaf_shade[(dx, dy)] = shade
            if eff < 1.0:
                leaf_eff[(dx, dy)] = eff
            if enabled:
                rate = cfg.small_leaf_energy_rate if name == "SmallLeaf" else cfg.big_leaf_energy_rate
                income[0] += rate * light * eff
        elif name in rates and (enabled or name == "Primary"):
            wr, nr = rates[name]
            s = soil(dx, dy)
            if s is None:  # per-unit comparison: full rate
                income[1] += wr
                income[2] += nr
                continue
            wl, ws, nl, ns = s
            wd, nd = soil_draw(wl, wr, falloff), soil_draw(nl, nr, falloff)
            roots.append([name, dx, dy, enabled, wl, ws, wd, nl, ns, nd])
        elif name in rates:
            roots.append([name, dx, dy, False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    capped = []
    if live and roots:
        # No waste: the plant never draws more than its free storage
        n_store = Counter(n for n, _ in cells.values())
        res = plant.resources()
        for k, (cur, store) in enumerate(((res.water, "StoreWater"),
                                          (res.nutrients, "StoreNutrients"))):
            col = 6 if k == 0 else 9
            want = sum(r[col] for r in roots)
            free = max(0.0, cfg.base_resource_cap + cfg.store_capacity_bonus * n_store[store] - cur)
            if want > free:
                capped.append("water" if k == 0 else "nutrients")
                for r in roots:
                    r[col] *= free / want
            income[1 + k] = sum(r[col] for r in roots)
    if live:
        basis = (f"this tick: season light {light:g}, draw at current soil"
                 + (", exposure recomputed (refresh pending)" if not cached else ""))
        if capped:
            basis += f"; {' and '.join(capped)} draw cut to free storage"
    else:
        basis = "per unit: light 1, no shade, roots at full rate, exposure of the layout alone"
    return {"build": build, "income": income, "upkeep": upkeep,
            "net": [i - u for i, u in zip(income, upkeep)], "basis": basis,
            "leaf_efficiency": leaf_eff, "leaf_shade": leaf_shade, "roots": [tuple(r) for r in roots], "live": live}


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
              labels: Optional[dict] = None, shade: Optional[dict] = None) -> set:
    """Draw a body on ax: cells in the viewer's colours, disabled cells hatched.
    labels maps (dx, dy) to text drawn on the cell. shade maps (dx, dy) of
    shaded leaves to their light efficiency (0..1): those leaves are dimmed
    towards black and labelled with it. Returns the names used."""
    from matplotlib.patches import Rectangle
    cells = _cells(layout)
    labels = dict(labels or {})
    for (dx, dy), (name, enabled) in cells.items():
        rgb = cell_rgb(name)
        if shade and (dx, dy) in shade:
            k = 0.25 + 0.75 * shade[(dx, dy)]
            rgb = tuple(v * k for v in rgb)
            labels.setdefault((dx, dy), f"{shade[(dx, dy)]:.1f}")
        ax.add_patch(Rectangle((dx - 0.45, dy - 0.45), 0.9, 0.9, facecolor=rgb,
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
    Pass sim and plant (or their econ) for this tick's numbers: draw from the
    current soil under each root, shaded leaves dimmed and labelled with their
    light efficiency, water upkeep by exposed sides."""
    import matplotlib.gridspec as gridspec
    from matplotlib.patches import Rectangle
    plt = _plt()
    cells = _cells(layout)
    ys = [p[1] for p in cells]
    fig = plt.figure(figsize=(10, max(3.5, (max(ys) - min(ys) + 3) * 0.4 + 1.5)))
    gs = gridspec.GridSpec(1, 3, width_ratios=[3, 2, 2.5], wspace=0.3)

    econ = econ if econ is not None else economics(layout, sim, plant)
    shade = (econ or {}).get("leaf_efficiency") or {}
    ax = fig.add_subplot(gs[0])
    draw_body(ax, layout, shade=shade)
    ax.set_title("Body (x right, y down)" + ("\nshaded leaves dimmed, labelled with light "
                                             "efficiency" if shade else ""), fontsize=9)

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

    ax_t = fig.add_subplot(gs[2])
    ax_t.axis("off")
    if econ:
        def fmt(v):
            if abs(v) <= 1e-9:
                return "—"
            return f"{v:.2f}" if abs(v) >= 0.005 else "0.00"
        live = econ.get("live", False)
        rows = [[r, fmt(econ["build"][i]), fmt(econ["income"][i]), fmt(econ["upkeep"][i]),
                 fmt(econ["net"][i])] for i, r in enumerate(["Energy", "Water", "Nutrients"])]
        tbl = ax_t.table(cellText=rows,
                         colLabels=["", "Build", "Income/t" if not live else "This tick",
                                    "Upkeep/t", "Net/t"],
                         loc="upper center", cellLoc="center",
                         colWidths=[0.26, 0.18, 0.2, 0.2, 0.18])
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(7)
        tbl.scale(1.15, 1.3)
        for (row, _), cell in tbl.get_celld().items():
            cell.set_edgecolor("gray")
            cell.set_text_props(color="white")
            cell.set_facecolor("#333333" if row == 0 else "#1a1a1a")
        import textwrap
        ax_t.set_title("Resources", fontsize=8, pad=8)
        notes = [f"Basis: {econ['basis']}."]
        if live:
            notes.append("Root income is this tick's draw from the current soil, not a "
                         "guaranteed rate: a tile drawn faster than its supply runs down.")
        roots = econ.get("roots") or []
        if roots:
            notes.append("Root tiles: stock (supply/t) -> draw/t")
            for name, dx, dy, en, wl, ws, wd, nl, ns, nd in roots[:8]:
                txt = (f"{name} ({dx:+d},{dy:+d}): W {wl:.0f} ({ws:.3g}) -> {wd:.2f}")
                if name != "Primary":
                    txt += f", N {nl:.0f} ({ns:.3g}) -> {nd:.2f}"
                notes.append(txt + ("" if en else " [off]"))
            if len(roots) > 8:
                notes.append(f"... and {len(roots) - 8} more")
        if notes:
            ax_t.text(0.0, 0.42, "\n".join(textwrap.fill(n, 62, subsequent_indent="  ")
                                           for n in notes),
                      fontsize=6.5, color="#cccccc", va="top", transform=ax_t.transAxes,
                      family="monospace" if roots else None)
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
