#!/usr/bin/env python3
"""Animate where a big_sim.sh run's species live, checkpoint by checkpoint.

One frame per saved checkpoint with cached species (run generate_overview.py first).
Each frame draws every plant's cells on the world, each tile in its owner's
species colour (--sigma N instead draws a density map blurred by N tiles).

Colours show relatedness. Each species is linked to the species of the frame
before whose genomes share the most bytes with its own (as in the tree of
life). The biggest child of a species keeps its colour; when a species
splits, the other children start at exactly the parent's hue and drift away.
Hues sit on a perceptually uniform wheel (OKLCH, fixed lightness and chroma)
and settle towards even spacing that keeps their order around the wheel:
every frame each hue moves part of the way to its evenly spaced target, and
after SETTLE frames with the same set of species they are exactly evenly
spaced. A species appearing or dying restarts the count.

    tools/species_animation.py ~/PlantBrainGrid/runs/<run>             # gif + mp4
    tools/species_animation.py ~/PlantBrainGrid/runs/<run> --fps 5 --until 40000000

Needs the run's sim build on PYTHONPATH (as for the overview) to read the
checkpoints. Output goes to runs/<run>/analysis/species_animation.{gif,mp4}.
"""
import argparse
import math
import os
import shutil
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy.ndimage import gaussian_filter

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _SCRIPT_DIR)

if __package__:
    from .run_history import history_checkpoints
else:
    from run_history import history_checkpoints

SETTLE = 15          # frames with an unchanged species set until hues are evenly spaced
LIGHTNESS = 0.74     # OKLCH lightness and chroma of every species colour
CHROMA = 0.15
GENOME_LEN = 1024
COMPARE = 80         # genomes per species compared between frames (as the tree of life)


# ── Colour ──────────────────────────────────────────────────────────────────

def oklch_to_srgb(L: float, C: float, h_deg: float) -> tuple:
    """OKLCH to 8-bit sRGB; chroma is reduced until the colour is in gamut, so
    every hue keeps the same lightness."""
    def convert(c):
        a, b = c * math.cos(math.radians(h_deg)), c * math.sin(math.radians(h_deg))
        l_ = L + 0.3963377774 * a + 0.2158037573 * b
        m_ = L - 0.1055613458 * a - 0.0638541728 * b
        s_ = L - 0.0894841775 * a - 1.2914855480 * b
        l, m, s = l_ ** 3, m_ ** 3, s_ ** 3
        rgb = (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
               -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
               -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)
        return rgb
    c = C
    while True:
        rgb = convert(c)
        if all(-1e-4 <= v <= 1 + 1e-4 for v in rgb) or c <= 0:
            break
        c -= 0.005

    def enc(v):
        v = min(max(v, 0.0), 1.0)
        v = 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055
        return int(round(v * 255))
    return tuple(enc(v) for v in rgb)


def _wrap(d):
    """Angle difference into (-180, 180]."""
    return (d + 180.0) % 360.0 - 180.0


class HueWheel:
    """Hues of the tracked species: forks start at the parent's hue, and all
    hues settle to even spacing (order kept) over SETTLE unchanged frames."""

    def __init__(self, settle: int = SETTLE):
        self.settle = settle
        self.hue: dict = {}      # identity -> degrees
        self.stable = 0          # frames since the set of identities last changed

    def step(self, ids: list, fork_from: dict):
        """ids: identities in this frame; fork_from: new identity -> the
        identity whose hue it starts at (None: a species with no parent)."""
        old = set(self.hue)
        for i in ids:
            if i not in self.hue:
                src = fork_from.get(i)
                self.hue[i] = self.hue[src] if src in self.hue else None
        for i in old - set(ids):
            del self.hue[i]
        if set(ids) != old:
            self.stable = 0
        n = len(ids)
        if n == 0:
            return
        if all(h is None for h in self.hue.values()):   # the first frame: evenly spaced
            for r, i in enumerate(sorted(ids)):
                self.hue[i] = 360.0 * r / n
            self.stable = self.settle
            return
        for i in ids:   # a species with no parent (not made by link()) starts at 0
            if self.hue[i] is None:
                self.hue[i] = 0.0
        # Targets: evenly spaced, in the current order around the wheel (ties,
        # i.e. fresh forks, by identity), rotated to move the hues least
        order = sorted(ids, key=lambda i: (self.hue[i] % 360.0, i))
        base = {i: 360.0 * r / n for r, i in enumerate(order)}
        off = math.degrees(math.atan2(
            sum(math.sin(math.radians(self.hue[i] - base[i])) for i in ids),
            sum(math.cos(math.radians(self.hue[i] - base[i])) for i in ids)))
        k = max(1, self.settle - self.stable)    # frames left to settle
        frac = 1.0 if k == 1 else 2.0 / (k + 1)  # eases in: big steps first
        for i in ids:
            d = _wrap(off + base[i] - self.hue[i])
            self.hue[i] = (self.hue[i] + d * frac) % 360.0
        self.stable += 1

    def rgb(self, i) -> tuple:
        return oklch_to_srgb(LIGHTNESS, CHROMA, self.hue[i])


# ── Data ────────────────────────────────────────────────────────────────────

def _load_frame(args):
    """(tick, xs, ys, ids, genomes, w, h, owner) of every plant in a
    checkpoint; owner maps each tile to the index of the plant whose cell is
    on it (-1: empty)."""
    path, = args
    from generate_overview import load_snapshot
    sim, _ = load_snapshot(path)
    w, h = sim.world().width(), sim.world().height()
    owner = np.full((h, w), -1, dtype=np.int32)
    xs, ys, ids, gs = [], [], [], []
    for k, p in enumerate(sim.plants()):
        pos = p.primary_position()
        xs.append(pos.x)
        ys.append(pos.y)
        ids.append(p.id())
        gs.append(np.frombuffer(p.brain().memory()[:GENOME_LEN], dtype=np.uint8))
        for c in p.cells():
            owner[c.position.y, c.position.x] = k
    return (sim.tick(), np.array(xs), np.array(ys), np.array(ids, dtype=np.int64),
            np.array(gs, dtype=np.uint8).reshape(len(ids), -1), w, h, owner)


def _byte_hist(g):
    L = g.shape[1]
    pos = np.arange(L, dtype=np.int64)
    return np.bincount((pos * 256 + g.astype(np.int64)).ravel(),
                       minlength=L * 256).reshape(L, 256)


def label_all(frame, lin):
    """Species of every plant: the lineage's label for the plants it
    clustered, else the species whose genomes share the most bytes with it."""
    ids, genomes = frame[3], frame[4]
    n_sp = int(lin["labels"].max() + 1) if (lin["labels"] >= 0).any() else 0
    known = dict(zip(lin["ids"].tolist(), lin["labels"].tolist()))
    out = np.array([known.get(int(i), -2) for i in ids])
    todo = np.where(out == -2)[0]
    if len(todo) and n_sp:
        pos = np.arange(genomes.shape[1], dtype=np.int64)
        scores = np.zeros((len(todo), n_sp))
        for k in range(n_sp):
            g = lin["genomes"][lin["labels"] == k]
            scores[:, k] = _byte_hist(g)[pos, genomes[todo]].sum(axis=1) / len(g)
        out[todo] = scores.argmax(axis=1)
    return out


def link(cur_lin, prev_lin):
    """Parent species (in the frame before) of each species of this frame."""
    from generate_overview import _mean_shared_matrix
    def groups(lin):
        n = int(lin["labels"].max() + 1) if (lin["labels"] >= 0).any() else 0
        return [lin["genomes"][lin["labels"] == k][:COMPARE] for k in range(n)]
    m = _mean_shared_matrix(groups(cur_lin), groups(prev_lin))
    return [int(np.argmax(r)) for r in m]


# ── Drawing ─────────────────────────────────────────────────────────────────

def _font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def render(frame, labels, colors: dict, sizes: dict, hues: dict, scale: int,
           sigma: float, panel_w: int = 300) -> Image.Image:
    tick, xs, ys, _, _, w, h, owner = frame
    sp_list = sorted(colors, key=lambda s: -sizes[s])
    pal = np.array([colors[s] for s in sp_list], dtype=np.float32)
    base = np.array([18, 18, 22], dtype=np.float32)       # empty ground, faintly
    if sigma <= 0:
        # Every plant's cells, sharp: each tile in its owner's species colour
        rank = {s: j for j, s in enumerate(sp_list)}
        plant_col = np.array([rank.get(int(l), -1) for l in labels] + [-1])
        sp_of_tile = plant_col[owner]                       # owner -1 -> the extra -1
        img = np.where((sp_of_tile >= 0)[..., None], pal[np.maximum(sp_of_tile, 0)], base)
    else:
        # Smoothed density of primaries: each tile takes the densest species' colour
        dens = np.zeros((len(sp_list), h, w), dtype=np.float32)
        for j, s in enumerate(sp_list):
            m = labels == s
            np.add.at(dens[j], (ys[m], xs[m]), 1.0)
            dens[j] = gaussian_filter(dens[j], sigma, mode="constant")
        total = dens.sum(axis=0)
        top = dens.argmax(axis=0)
        ref = np.percentile(total[total > 0], 99) if (total > 0).any() else 1.0
        bright = np.clip(total / ref, 0, 1) ** 0.6
        img = np.maximum(pal[top] * bright[..., None], base)
    world = Image.fromarray(img.astype(np.uint8)).resize((w * scale, h * scale), Image.NEAREST)

    H = max(h * scale, 520)
    out = Image.new("RGB", (w * scale + panel_w, H), (0, 0, 0))
    out.paste(world, (0, 0))
    d = ImageDraw.Draw(out)
    x0 = w * scale + 16
    d.text((x0, 12), f"tick {tick:,}", fill=(235, 235, 235), font=_font(20, True))
    d.text((x0, 40), f"{len(xs):,} plants, {len(sp_list)} species", fill=(170, 170, 170),
           font=_font(13))
    # Hue wheel: where each species sits on the colour circle
    cx, cy, r = x0 + 70, 140, 55
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(70, 70, 70), width=2)
    for s in sp_list:
        a = math.radians(hues[s] - 90)
        px, py = cx + r * math.cos(a), cy + r * math.sin(a)
        rr = 4 + 6 * math.sqrt(sizes[s] / max(sizes.values()))
        d.ellipse((px - rr, py - rr, px + rr, py + rr), fill=colors[s], outline=(0, 0, 0))
    y = 215
    f = _font(14)
    for rank, s in enumerate(sp_list):
        if y > H - 24:
            break
        d.rectangle((x0, y, x0 + 18, y + 18), fill=colors[s])
        d.text((x0 + 28, y), f"S{rank + 1}  {sizes[s]:,} plants", fill=(225, 225, 225), font=f)
        y += 26
    return out


# ── Main ────────────────────────────────────────────────────────────────────

def cached_checkpoints(run, lineage_dir, start, until):
    """Return the verified saved checkpoints that have matching lineage rows."""
    sources = history_checkpoints(run, through_tick=until)
    return {int(name): path for name, path in sources.items()
            if int(name) >= start and os.path.isfile(os.path.join(lineage_dir, f"{int(name)}.npz"))}


def lineage_directory(run, resolution, lineage_dir):
    if lineage_dir is not None:
        return lineage_dir
    if resolution == "legacy":
        return os.path.join(run, "analysis", "lineage")
    from generate_overview import lineage_cache_directory
    return lineage_cache_directory(run, resolution=resolution)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run", help="runs/<run> directory of a big_sim.sh run")
    ap.add_argument("--fps", type=float, default=5.0)
    ap.add_argument("--settle", type=int, default=SETTLE,
                    help="frames until an unchanged set of species is evenly spaced")
    ap.add_argument("--scale", type=int, default=2, help="pixels per tile")
    ap.add_argument("--sigma", type=float, default=0.0,
                    help="0 (default): every plant's cells, sharp; >0: a density map of "
                         "primaries blurred by this many tiles")
    ap.add_argument("--from", dest="start", type=int, default=0)
    ap.add_argument("--until", type=int, default=None)
    ap.add_argument("--resolution", choices=("fine", "coarse", "legacy"), default=None,
                    help="Overview grouping resolution (default: fine if cached, otherwise legacy)")
    ap.add_argument("--lineage-dir", help="Use a specific overview cache")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--output", default=None,
                    help="output path without extension (default analysis/species_animation)")
    args = ap.parse_args()

    run = os.path.abspath(args.run)
    lin_dir = lineage_directory(run, args.resolution or "fine", args.lineage_dir)
    if args.resolution is None and args.lineage_dir is None and not os.path.isdir(lin_dir):
        lin_dir = lineage_directory(run, "legacy", None)
    checkpoints = cached_checkpoints(run, lin_dir, args.start, args.until)
    ticks = list(checkpoints)
    if not ticks:
        sys.exit("No checkpoints with cached species for this selection. Run generate_overview.py "
                 "with the same resolution or select the matching lineage cache.")
    print(f"{len(ticks)} frames, {ticks[0]:,} to {ticks[-1]:,}")
    lins = {}
    for t in ticks:
        d = np.load(os.path.join(lin_dir, f"{t}.npz"))
        lins[t] = {"labels": d["labels"], "genomes": d["genomes"], "ids": d["ids"]}

    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        frames = list(ex.map(_load_frame, [(str(checkpoints[t]),) for t in ticks],
                             chunksize=2))

    wheel = HueWheel(args.settle)
    ident: dict = {}            # species index in the previous frame -> identity
    next_id = 0
    images = []
    for fi, (t, frame) in enumerate(zip(ticks, frames)):
        lin = lins[t]
        n_sp = int(lin["labels"].max() + 1) if (lin["labels"] >= 0).any() else 0
        labels = label_all(frame, lin)
        sizes_k = {k: int((labels == k).sum()) for k in range(n_sp)}
        fork_from, new_ident = {}, {}
        if fi == 0:
            for k in range(n_sp):
                new_ident[k] = next_id
                next_id += 1
        else:
            parents = link(lin, lins[ticks[fi - 1]])
            kids: dict = {}
            for k, p in enumerate(parents):
                kids.setdefault(p, []).append(k)
            for p, ks in kids.items():
                ks.sort(key=lambda k: -sizes_k[k])
                new_ident[ks[0]] = ident[p]           # the biggest child carries on
                for k in ks[1:]:                       # the others fork from its hue
                    new_ident[k] = next_id
                    fork_from[next_id] = ident[p]
                    next_id += 1
        wheel.step([new_ident[k] for k in range(n_sp)], fork_from)
        ident = new_ident
        colors = {k: wheel.rgb(ident[k]) for k in range(n_sp)}
        hues = {k: wheel.hue[ident[k]] for k in range(n_sp)}
        images.append(render(frame, labels, colors, sizes_k, hues, args.scale, args.sigma))

    out = args.output or os.path.join(run, "analysis", "species_animation")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    ms = int(round(1000 / args.fps))
    # Own palette per frame, no dithering (the default RGB->P conversion dithers
    # flat colours into noise)
    pal_frames = [im.quantize(colors=256, method=Image.Quantize.MEDIANCUT,
                              dither=Image.Dither.NONE) for im in images]
    pal_frames[0].save(out + ".gif", save_all=True, append_images=pal_frames[1:], duration=ms,
                       loop=0, optimize=False)
    print("wrote", out + ".gif")
    if shutil.which("ffmpeg"):
        frames_dir = out + "_frames"
        os.makedirs(frames_dir, exist_ok=True)
        for i, im in enumerate(images):
            im.save(os.path.join(frames_dir, f"{i:05d}.png"))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
                        "-i", os.path.join(frames_dir, "%05d.png"),
                        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
                        "-c:v", "libx264", "-tune", "animation", "-crf", "12", out + ".mp4"], check=True)
        shutil.rmtree(frames_dir)
        print("wrote", out + ".mp4")


if __name__ == "__main__":
    main()
