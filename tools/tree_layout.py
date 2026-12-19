"""Compact layouts and curved routes between adjacent checkpoint rows."""

import math

import numpy as np
from scipy.optimize import isotonic_regression


TREE_PRUNING_POLICY = "prune-single-checkpoint-dead-ends-v1"
TREE_FULL_POLICY = "show-all-checkpoints-v1"


def single_checkpoint_offshoots(layers, parents, sizes, *, secondary_edges=()):
    """Find historical leaf siblings using the original adjacent links."""
    rows = {node: row for row, layer in enumerate(layers) for node in layer}
    order = {node: index for layer in layers for index, node in enumerate(layer)}
    children = {}
    outgoing = set()
    for child, parent in parents.items():
        if child in rows and parent in rows and rows[child] == rows[parent] + 1:
            children.setdefault(parent, []).append(child)
            outgoing.add(parent)
    outgoing.update(parent for parent, child in secondary_edges
                    if child in rows and parent in rows and rows[child] == rows[parent] + 1)
    hidden = set()
    for siblings in children.values():
        if len(siblings) < 2 or rows[siblings[0]] == len(layers) - 1:
            continue
        leaves = [child for child in siblings if child not in outgoing]
        if len(leaves) == len(siblings):
            # Keep the size-ranked continuation when the entire branch ends.
            continuation = max(siblings, key=lambda node: (sizes[node], -order[node]))
            leaves.remove(continuation)
        hidden.update(leaves)
    return hidden


def checkpoint_x(layers, parents, width, *, vertical_step=1.0):
    """Place nodes in lane units with one parent per node.

    Every candidate projects the previous row's order onto contiguous sibling
    blocks. Continuous optimization can then shorten edges without changing
    that order or reducing clearance between nodes.
    """
    layers = [list(layer) for layer in layers]
    nodes = [node for layer in layers for node in layer]
    indices = {node: index for index, node in enumerate(nodes)}
    parent_ids = np.array([indices[p] for p in parents.values()], dtype=int)
    child_ids = np.array([indices[c] for c in parents], dtype=int)
    depth = dict.fromkeys(nodes, 0)
    for child in reversed(nodes):
        if child in parents:
            parent = parents[child]
            depth[parent] = max(depth[parent], depth[child] + 1)

    def orders(mode):
        previous = {}
        for layer in layers:
            groups = {}
            for node in layer:
                groups.setdefault(parents.get(node), []).append(node)
            ordered = []
            for parent in sorted(groups, key=lambda p: previous.get(p, len(previous))):
                siblings = groups[parent]
                if mode == "reverse":
                    siblings.reverse()
                elif mode in ("center", "outside"):
                    ranked = sorted(siblings, key=depth.get, reverse=True)
                    if mode == "center":
                        siblings = ranked[1::2][::-1] + ranked[::2]
                    else:
                        siblings = ranked
                ordered.extend(siblings)
            previous = {node: rank for rank, node in enumerate(ordered)}
            yield ordered

    def length(x):
        return np.hypot(vertical_step, x[child_ids] - x[parent_ids]).sum()

    best = None
    degree = np.bincount(np.r_[parent_ids, child_ids], minlength=len(nodes))
    if not len(parent_ids):
        return {node: (rank + 0.5) * width / len(layer)
                for layer in layers for rank, node in enumerate(layer)}

    # The gradient of Euclidean length is Lipschitz with this bound.
    step = vertical_step / (2 * degree.max())
    for mode in ("input", "center", "outside", "reverse"):
        rows = [np.array([indices[node] for node in layer])
                for layer in orders(mode) if layer]
        x = np.empty(len(nodes))
        projections = []
        for row in rows:
            lane = np.arange(len(row), dtype=float)
            x[row] = (lane + 0.5) * width / len(row)
            projections.append((row, lane, width - len(row) + 0.5))
        baseline = x.copy()
        for _ in range(240):
            delta = x[child_ids] - x[parent_ids]
            slope = delta / np.hypot(vertical_step, delta)
            gradient = (np.bincount(child_ids, slope, minlength=len(nodes))
                        - np.bincount(parent_ids, slope, minlength=len(nodes)))
            updated = x - step * gradient
            for row, lane, upper in projections:
                if len(row) == 1:
                    updated[row] = np.clip(updated[row], 0.5, upper)
                else:
                    fit = isotonic_regression(updated[row] - lane).x
                    updated[row] = lane + np.clip(fit, 0.5, upper)
            movement = np.max(np.abs(updated - x))
            x = updated
            if movement < 1e-5:
                break
        for candidate in (baseline, x):
            cost = length(candidate)
            if best is None or cost < best[0]:
                best = cost, candidate
    return dict(zip(nodes, best[1]))


def planar_snapshot_links(layers, rows, links, width, *, vertical_step):
    """Lay out closest parents first, then retain compatible secondary links."""
    candidates = []
    for link in links:
        parent, child = link["from_global_id"], link["to_global_id"]
        if parent in rows and child in rows and rows[child] == rows[parent] + 1:
            candidates.append((parent, child, link))
    candidates.sort(key=lambda edge: (edge[2]["distance"], edge[0], edge[1]))

    parents = {}
    for parent, child, _ in candidates:
        parents.setdefault(child, parent)
    x = checkpoint_x(layers, parents, width, vertical_step=vertical_step)
    accepted = {}
    drawn = []
    for primary in (True, False):
        for parent, child, link in candidates:
            if (parents[child] == parent) != primary:
                continue
            strip = accepted.setdefault(rows[parent], [])
            edge = x[parent], x[child]
            if edge in strip:
                continue
            if primary or all((edge[0] - a) * (edge[1] - b) >= 0 for a, b in strip):
                strip.append(edge)
                drawn.append(link)
    return x, drawn


def checkpoint_routes(positions, edges, *, half_width, half_height):
    """Route planar adjacent-row edges through the clear space between cards.

    Fan-out ports follow the destination order, and fan-in ports follow the
    source order. Every curve in a strip then has the same strictly increasing
    Y profile. At any height, X is the same convex blend of the two port
    positions for every edge, so the port order cannot reverse.
    """
    edges = list(edges)
    outgoing, incoming = {}, {}
    for parent, child in edges:
        if positions[child][1] - positions[parent][1] != 1:
            raise ValueError("Checkpoint routes require adjacent rows")
        outgoing.setdefault(parent, []).append(child)
        incoming.setdefault(child, []).append(parent)

    def ports(neighbors):
        offsets = {}
        for node, others in neighbors.items():
            ordered = sorted(others, key=lambda other: positions[other][0])
            spread = 0.72 * half_width if len(ordered) > 1 else 0.0
            for other, offset in zip(ordered, np.linspace(-spread, spread, len(ordered))):
                offsets[node, other] = positions[node][0] + float(offset)
        return offsets

    top_ports, bottom_ports = ports(outgoing), ports(incoming)
    for parent, child in edges:
        x0, x1 = top_ports[parent, child], bottom_ports[child, parent]
        low = positions[parent][1] + half_height
        high = positions[child][1] - half_height
        if low >= high:
            raise ValueError("Checkpoint cards leave no corridor for branches")
        bend = (high - low) * 0.42
        yield (x0, low), (x0, low + bend), (x1, high - bend), (x1, high)
