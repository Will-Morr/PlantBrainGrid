#!/usr/bin/env python3
"""Animate where a big_sim.sh run's species live, checkpoint by checkpoint.

One frame per checkpoint of the overview's tree of life, using the overview's
versioned species cache. Run generate_overview.py first.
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
Compressed frames are shared by sibling runs in runs/.species_animation_cache.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from zipfile import ZipFile
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from PIL import GifImagePlugin, Image, ImageDraw, ImageFont, __version__ as PIL_VERSION
from scipy import __version__ as SCIPY_VERSION
from scipy.ndimage import gaussian_filter

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _SCRIPT_DIR)

if __package__:
    from .run_history import history_checkpoints
    from .species_colors import SETTLE
else:
    from run_history import history_checkpoints
    from species_colors import SETTLE

GENOME_LEN = 1024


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
            np.array(gs, dtype=np.uint8).reshape(len(ids), GENOME_LEN), w, h, owner)


def _byte_hist(g):
    L = g.shape[1]
    pos = np.arange(L, dtype=np.int64)
    return np.bincount((pos * 256 + g.astype(np.int64)).ravel(),
                       minlength=L * 256).reshape(L, 256)


def label_all(frame, lin):
    """Use cached assignments when present and classify any unsampled plants."""
    ids, genomes = frame[3], frame[4]
    n_sp = int(lin["labels"].max() + 1) if (lin["labels"] >= 0).any() else 0
    known = dict(zip(lin.get("member_ids", lin["ids"]),
                     lin.get("member_labels", lin["labels"])))
    out = np.array([known.get(int(i), -2) for i in ids], dtype=int)
    todo = np.where(out == -2)[0]
    if len(todo) and "group_cuts" in lin:
        from plantbraingrid.species import assign_species
        members = [lin["genomes"][lin["labels"] == k] for k in range(n_sp)]
        out[todo] = assign_species(genomes[todo], members, lin["group_cuts"])
    elif len(todo) and n_sp:
        pos = np.arange(genomes.shape[1], dtype=np.int64)
        scores = np.zeros((len(todo), n_sp))
        for k in range(n_sp):
            g = lin["genomes"][lin["labels"] == k]
            scores[:, k] = _byte_hist(g)[pos, genomes[todo]].sum(axis=1) / len(g)
        out[todo] = scores.argmax(axis=1)
    return out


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
    if not sp_list:
        img = np.broadcast_to(base, (h, w, len(base)))
    elif sigma <= 0:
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
    for s in sp_list:
        if y > H - 24:
            break
        d.rectangle((x0, y, x0 + 18, y + 18), fill=colors[s])
        d.text((x0 + 28, y), f"S{s + 1}  {sizes[s]:,} plants", fill=(225, 225, 225), font=f)
        y += 26
    return out


# ── Main ────────────────────────────────────────────────────────────────────

def cached_checkpoints(run, lineage_dir, start, until, **history_options):
    """Return the verified saved checkpoints that have matching lineage rows."""
    sources = history_checkpoints(run, through_tick=until, **history_options)
    return {int(name): path for name, path in sources.items()
            if int(name) >= start and os.path.isfile(os.path.join(lineage_dir, f"{int(name)}.npz"))}


def lineage_directory(run, resolution, lineage_dir):
    if lineage_dir is not None:
        return lineage_dir
    if resolution == "legacy":
        return os.path.join(run, "analysis", "lineage")
    from generate_overview import lineage_cache_directory
    return lineage_cache_directory(run, resolution=resolution)


def lineage_frames(run, resolution, lineage_dir, start, until):
    lineage_dir = lineage_directory(run, resolution, lineage_dir)
    checkpoints = cached_checkpoints(run, lineage_dir, start, until)
    cached = {}
    for tick in checkpoints:
        cached[tick] = load_lineage(Path(lineage_dir) / f"{tick}.npz")
    return checkpoints, cached


def animation_colors(run, lineage_dir, until, *, settle=SETTLE, all_checkpoints=False, cache=None):
    """Compute colors before cropping, including historical rows without saves."""
    from generate_overview import checkpoint_colors, read_lineage_rows

    if cache is None:
        lineage = read_lineage_rows(run, lineage_dir, include_bodies=False, through_tick=until,
                                   full_history=all_checkpoints)
        _, _, assignment = checkpoint_colors(lineage, settle=settle)
    else:
        lineage = cache.color_rows(run, lineage_dir, until, all_checkpoints)
        _, _, assignment = checkpoint_colors(lineage, settle=settle, similarity=cache.similarity)
    return {row["tick"]: [assignment[li, k] for k in range(len(row["sizes"]))]
            for li, row in enumerate(lineage)}


# Bump when snapshot decoding or frame appearance changes.
FRAME_VERSION = 1
ENCODE_VERSION = 1
COLOR_VERSION = 1
LINEAGE_KEYS = ("labels", "genomes", "ids", "member_ids", "member_labels", "group_cuts")


def load_lineage(path):
    with np.load(path, allow_pickle=False) as data:
        return {key: data[key] for key in LINEAGE_KEYS if key in data}


def file_signature(path):
    status = path.stat()
    return [status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns]


def identity(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def lineage_digest(path):
    """Ignore body-plan and reporting-only changes when comparing frame inputs."""
    digest = hashlib.sha256()
    with ZipFile(path) as archive:
        for key in LINEAGE_KEYS:
            name = key + ".npy"
            if name in archive.namelist():
                digest.update(key.encode() + b"\0")
                with archive.open(name) as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


class AnimationCache:
    """Stat-indexed content identities and compressed frames shared by sibling runs."""

    def __init__(self, directory, index):
        self.directory = directory
        self.index = index
        index.execute("CREATE TABLE IF NOT EXISTS files "
                      "(kind TEXT, signature TEXT, digest TEXT, PRIMARY KEY(kind, signature))")
        index.execute("CREATE TABLE IF NOT EXISTS colors (key TEXT PRIMARY KEY, scores BLOB)")

    def digest(self, path, kind, reader):
        signature = json.dumps(file_signature(path))
        row = self.index.execute("SELECT digest FROM files WHERE kind = ? AND signature = ?",
                                 (kind, signature)).fetchone()
        if row is not None:
            return row[0]
        digest = reader(path)
        if json.dumps(file_signature(path)) != signature:
            raise RuntimeError(f"Animation input changed during reading: {path}")
        self.index.execute("INSERT OR IGNORE INTO files VALUES (?, ?, ?)", (kind, signature, digest))
        return digest

    def checkpoint_digest(self, path):
        return self.digest(path, "snapshot", sha256_file)

    def color_rows(self, run, lineage_dir, until, all_checkpoints):
        from generate_overview import founder_node, lineage_display_rows

        def read_metadata(path):
            with np.load(path, allow_pickle=False) as data:
                if "sizes" in data:
                    sizes = data["sizes"].tolist()
                else:
                    labels = data["labels"]
                    sizes = np.bincount(labels[labels >= 0]).tolist()
            return json.dumps(sizes)

        rows = []
        for path in sorted(lineage_dir.glob("*.npz"), key=lambda path: (
                int(path.stem) if path.stem.isdigit() else -1)):
            if not path.stem.isdigit():
                continue
            tick = int(path.stem)
            if until is not None and tick > until:
                break
            sizes = json.loads(self.digest(path, "color-sizes", read_metadata))
            rows.append({"tick": tick, "sizes": sizes, "path": path})
        if not all_checkpoints:
            rows = [rows[i] for i in lineage_display_rows(rows, keep_first=False) if rows[i]["sizes"]]
        if rows and rows[0]["tick"] > 0:
            root = founder_node(run, include_body=False)
            if root is not None:
                rows.insert(0, root)
        return rows

    def similarity(self, current, previous):
        from generate_overview import LINEAGE_COMPARE, _mean_shared_matrix

        def group_key(row):
            if "path" in row:
                return self.digest(row["path"], "lineage", lineage_digest), row["sizes"]
            return [hashlib.sha256(group).hexdigest() for group in row["genomes"]], row["sizes"]

        def groups(row):
            if "genomes" in row:
                return row["genomes"]
            with np.load(row["path"], allow_pickle=False) as data:
                labels, genomes = data["labels"], data["genomes"]
            row["genomes"] = [genomes[labels == k][:LINEAGE_COMPARE] for k in range(len(row["sizes"]))]
            return row["genomes"]

        key = identity([COLOR_VERSION, LINEAGE_COMPARE, group_key(current), group_key(previous)])
        shape = len(current["sizes"]), len(previous["sizes"])
        saved = self.index.execute("SELECT scores FROM colors WHERE key = ?", (key,)).fetchone()
        scores = (np.frombuffer(saved[0], dtype="<f8").reshape(shape) if saved is not None
                  else _mean_shared_matrix(groups(current), groups(previous)))
        if "path" in previous:
            previous.pop("genomes", None)
        if saved is None:
            self.index.execute("INSERT OR IGNORE INTO colors VALUES (?, ?)",
                               (key, scores.astype("<f8", copy=False).tobytes()))
        return scores

    def frame_path(self, key):
        return self.directory / key[:2] / (key + ".png")


def render_cached_frame(job):
    path, lineage, destination, tick, styles, scale, sigma, source_stat, lineage_stat = job
    if destination.is_file():
        return destination
    frame = _load_frame((str(path),))
    if frame[0] != tick:
        raise RuntimeError(f"Checkpoint {path} contains tick {frame[0]}, expected {tick}.")
    lin = load_lineage(lineage)
    labels = label_all(frame, lin)
    sizes = {k: int((labels == k).sum()) for k in range(len(styles))}
    colors = {k: style.rgb for k, style in enumerate(styles)}
    hues = {k: style.hue for k, style in enumerate(styles)}
    if source_stat != file_signature(path) or lineage_stat != file_signature(lineage):
        raise RuntimeError(f"Animation input changed during rendering at tick {tick}.")
    image = render(frame, labels, colors, sizes, hues, scale, sigma)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with temporary_output(destination) as temporary:
        image.save(temporary, format="PNG", compress_level=3)
    return destination


def frame_paths(jobs, workers):
    if workers == 1:
        yield from map(render_cached_frame, jobs)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            # Submit at most one batch, so workers cannot accumulate large snapshots.
            for offset in range(0, len(jobs), workers):
                yield from pool.map(render_cached_frame, jobs[offset:offset + workers])



@contextmanager
def temporary_output(destination):
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=destination.suffix,
                                     delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
        if temporary.stat().st_size == 0:
            raise RuntimeError(f"Animation output was empty: {destination}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def write_gif_frame(stream, path, fps, first):
    with Image.open(path) as image:
        palette = image.quantize(colors=256, method=Image.Quantize.MEDIANCUT,
                                 dither=Image.Dither.NONE)
    if first:
        header, _ = GifImagePlugin.getheader(palette, info={"loop": 0})
        stream.writelines(header)
    stream.writelines(GifImagePlugin.getdata(palette, duration=round(1000 / fps),
                                            include_color_table=not first))


def encode(jobs, destinations, fps, workers, ffmpeg):
    with ExitStack() as stack:
        gif = None
        if ".gif" in destinations:
            temporary = stack.enter_context(temporary_output(destinations[".gif"]))
            gif = stack.enter_context(temporary.open("wb"))
        video = None
        if ".mp4" in destinations:
            temporary = stack.enter_context(temporary_output(destinations[".mp4"]))
            video = stack.enter_context(subprocess.Popen([
                ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps),
                "-f", "image2pipe", "-vcodec", "png", "-threads", "1", "-i", "pipe:0",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-threads", "1", "-tune", "animation", "-crf", "12",
                "-movflags", "+faststart", str(temporary),
            ], stdin=subprocess.PIPE))
        try:
            for i, path in enumerate(frame_paths(jobs, workers)):
                if gif is not None:
                    write_gif_frame(gif, path, fps, first=i == 0)
                if video is not None:
                    with path.open("rb") as frame:
                        shutil.copyfileobj(frame, video.stdin)
        except BrokenPipeError as error:
            raise RuntimeError("ffmpeg stopped before encoding all animation frames.") from error
        if gif is not None:
            gif.write(b";")
        if video is not None:
            video.stdin.close()
            if video.wait():
                raise RuntimeError(f"ffmpeg animation encoding failed with exit code {video.returncode}.")


def reusable_output(manifest, key, destinations):
    try:
        return json.loads(manifest.read_text()) == {
            "inputs": key,
            "outputs": {suffix: file_signature(path) for suffix, path in destinations.items()},
        }
    except (OSError, ValueError):
        return False


def generate_animation(run, output, *, until=None, workers=1, all_checkpoints=True,
                       resolution="fine", lineage_dir=None, fps=5, scale=2, sigma=0,
                       settle=SETTLE, start=0, mp4_only=True, require_until=False):
    run = Path(run).resolve()
    output = Path(output).absolute()
    if not (math.isfinite(fps) and fps > 0 and scale > 0 and workers > 0
            and math.isfinite(sigma) and sigma >= 0):
        raise ValueError("Animation requires positive fps, scale, and workers, and nonnegative sigma.")
    fps, sigma = float(fps), float(sigma)
    ffmpeg = shutil.which("ffmpeg")
    if mp4_only and not ffmpeg:
        raise RuntimeError("ffmpeg is required to generate the species animation MP4.")
    destinations = {}
    if not mp4_only:
        destinations[".gif"] = Path(str(output) + ".gif")
    if ffmpeg:
        destinations[".mp4"] = Path(str(output) + ".mp4")
    lineage_dir = Path(lineage_directory(run, resolution, lineage_dir))
    if not lineage_dir.is_dir():
        raise ValueError(f"No lineage cache at {lineage_dir}. Run generate_overview.py first.")
    directory = run.parent / ".species_animation_cache"
    directory.mkdir(exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = Path(str(output) + ".animation.json")
    version = [FRAME_VERSION, np.__version__, PIL_VERSION, SCIPY_VERSION]
    lock = Path(str(output) + ".animation.lock")
    with (lock.open("a") as guard,
          closing(sqlite3.connect(directory / "index.sqlite", timeout=30, isolation_level=None)) as index):
        fcntl.flock(guard, fcntl.LOCK_EX)
        cache = AnimationCache(directory, index)
        checkpoints = cached_checkpoints(run, lineage_dir, start, until,
                                         checkpoint_digest=cache.checkpoint_digest)
        styles = animation_colors(run, lineage_dir, until, settle=settle,
                                  all_checkpoints=all_checkpoints, cache=cache) if checkpoints else {}
        ticks = [tick for tick in checkpoints if tick in styles]
        if not ticks:
            raise ValueError("No checkpoints with cached species for this selection. "
                             "Run generate_overview.py with the same resolution.")
        if require_until and ticks[-1] != until:
            raise ValueError(f"Species animation needs a saved checkpoint and lineage at tick {until}.")
        jobs, keys = [], []
        for tick in ticks:
            path = checkpoints[tick]
            lineage = lineage_dir / f"{tick}.npz"
            source_stat, lineage_stat = file_signature(path), file_signature(lineage)
            key = identity([version, tick, scale, sigma, cache.checkpoint_digest(path),
                            cache.digest(lineage, "lineage", lineage_digest),
                            [(style.rgb, style.hue) for style in styles[tick]]])
            keys.append(key)
            jobs.append((path, lineage, cache.frame_path(key), tick, styles[tick], scale, sigma,
                         source_stat, lineage_stat))
        output_key = identity([ENCODE_VERSION, keys, fps, list(destinations)])
        if reusable_output(manifest, output_key, destinations):
            return "reused"
        reused = sum(job[2].is_file() for job in jobs)
        print(f"{len(jobs)} frames, {ticks[0]:,} to {ticks[-1]:,} ({reused} cached)", flush=True)
        encode(jobs, destinations, fps, workers, ffmpeg)
        with temporary_output(manifest) as temporary:
            temporary.write_text(json.dumps({
                "inputs": output_key,
                "outputs": {suffix: file_signature(path) for suffix, path in destinations.items()},
            }) + "\n")
    return "generated"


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
    ap.add_argument("--require-until", action="store_true",
                    help="Require a rendered frame at the exact --until tick")
    ap.add_argument("--all-checkpoints", action="store_true",
                    help="Animate every saved checkpoint with matching cached species")
    ap.add_argument("--resolution", choices=("fine", "coarse", "legacy"), default="fine",
                    help="Overview grouping resolution, or legacy for old unversioned caches")
    ap.add_argument("--lineage-dir", help="Use a specific overview cache, e.g. with a custom threshold")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--mp4-only", action="store_true", help="Skip the GIF and require ffmpeg")
    ap.add_argument("--output", default=None,
                    help="output path without extension (default analysis/species_animation)")
    args = ap.parse_args()
    output = args.output or Path(args.run) / "analysis/species_animation"
    try:
        status = generate_animation(args.run, output, start=args.start, until=args.until,
                                    fps=args.fps, settle=args.settle, scale=args.scale,
                                    sigma=args.sigma, all_checkpoints=args.all_checkpoints,
                                    resolution=args.resolution, lineage_dir=args.lineage_dir,
                                    workers=args.workers, mp4_only=args.mp4_only,
                                    require_until=args.require_until)
    except (ValueError, RuntimeError) as error:
        sys.exit(str(error))
    print(f"Species animation: {status}")


if __name__ == "__main__":
    main()
