#!/usr/bin/env python3
"""Render every cell type's colour (swatches and one mock body holding them all) from
plantbraingrid.visualization.CELL_COLORS, on a dark background, for reviewing the palette.

Usage: tools/cell_palette.py out.png   (needs the bindings on PYTHONPATH)"""
import sys
import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt, numpy as np
from matplotlib.patches import Rectangle
import os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "python"))
import _plantbraingrid as pbg
from plantbraingrid.visualization import CELL_COLORS
names = {int(v): k for k, v in pbg.CellType.__members__.items()}
inv = {v: k for k, v in names.items()}
fig, (a1, a2) = plt.subplots(1, 2, figsize=(16, 6), facecolor="black", gridspec_kw={"width_ratios": [2.2, 1.2]})
for ax in (a1, a2): ax.set_facecolor("black"); ax.axis("off"); ax.set_aspect("equal")
for i, t in enumerate(range(1, 14)):
    x, y = (i % 7) * 1.5, -(i // 7) * 2.0
    a1.add_patch(Rectangle((x, y), 1.2, 1.2, color=np.array(CELL_COLORS[t]) / 255, ec="#555", lw=0.8))
    a1.text(x + 0.6, y - 0.15, names[t], color="w", ha="center", va="top", fontsize=9)
a1.set_xlim(-0.2, 10.5); a1.set_ylim(-2.8, 1.5); a1.set_title("Every cell type", color="w")
body = {(0, 0): "Primary", (0, -1): "SmallLeaf", (0, -2): "BigLeaf", (1, -1): "SmallLeaf", (-1, -2): "BigLeaf",
        (0, 1): "FiberRoot", (0, 2): "TapRoot", (1, 1): "Anther", (-1, 0): "StoreEnergy", (-2, 0): "StoreWater",
        (-1, 1): "StoreNutrients", (1, 0): "Bark", (2, 0): "Thorn", (1, 2): "Haustorium", (-1, -1): "FireStarter"}
for (x, y), n in body.items():
    c = np.array(CELL_COLORS[inv[n]]) / 255
    a2.add_patch(Rectangle((x, -y), 0.95, 0.95, color=c, ec="#222", lw=0.6))
    a2.text(x + 0.475, -y + 0.475, n.replace("Store", "Store\n"), ha="center", va="center", fontsize=6.5,
            color="black" if c.mean() > 0.55 else "white")
a2.set_xlim(-2.5, 3.5); a2.set_ylim(-3, 3.5); a2.set_title("All cells side by side in one body", color="w")
fig.savefig(sys.argv[1], dpi=100, bbox_inches="tight", facecolor="black")
