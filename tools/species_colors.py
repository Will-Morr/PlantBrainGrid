"""Perceptually uniform and lineage-aware colors for species plots."""

from collections import defaultdict
import math
from typing import NamedTuple


SETTLE = 15
LIGHTNESS = 0.74
CHROMA = 0.15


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
        changed = set(ids) != old
        if changed:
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
        frac = 1.0 if k == 1 else 2.0 / (k + 1)
        # Give fresh branches a legible gap even if every child had the same hue.
        if changed:
            frac = max(frac, 0.5)
        for i in ids:
            d = _wrap(off + base[i] - self.hue[i])
            self.hue[i] = (self.hue[i] + d * frac) % 360.0
        self.stable += 1

    def rgb(self, i) -> tuple:
        return oklch_to_srgb(LIGHTNESS, CHROMA, self.hue[i])


class LineageColor(NamedTuple):
    rgb: tuple[int, int, int]
    hue: float
    identity: int

    @property
    def matplotlib(self) -> tuple[float, float, float]:
        return tuple(channel / 255 for channel in self.rgb)


def lineage_colors(layers, parents, sizes, *, settle=SETTLE):
    """Color temporal nodes while carrying identities along their strongest branches.

    Nodes are unique keys, and parents maps each linked child to a node in
    the preceding layer. The largest child retains that parent's identity.
    Other children inherit its starting hue and adjust around the wheel.
    """
    wheel = HueWheel(settle)
    previous = {}
    colors = {}
    next_id = 0
    for layer in layers:
        children = defaultdict(list)
        for node in layer:
            children[parents.get(node)].append(node)
        continued = {
            max(nodes, key=lambda node: sizes[node]): previous[parent]
            for parent, nodes in children.items() if parent in previous
        }
        identities = {}
        forks = {}
        for node in layer:
            if node in continued:
                identities[node] = continued[node]
                continue
            identities[node] = next_id
            parent = parents.get(node)
            if parent in previous:
                forks[next_id] = previous[parent]
            next_id += 1
        wheel.step(list(identities.values()), forks)
        for node, identity in identities.items():
            colors[node] = LineageColor(wheel.rgb(identity), wheel.hue[identity], identity)
        previous = identities
    return colors


def rank_palette(count):
    """The same wheel for a single snapshot without lineage information."""
    nodes = range(max(count, 1))
    return [color.matplotlib for color in
            lineage_colors([nodes], {}, {}).values()]
