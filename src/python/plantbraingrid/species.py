"""What a species is, for every tool (tools/generate_overview.py, brain_probe).

Species are supported subgroups in an average-linkage genome tree. The fine
view tests local splits, allowing a supported subgroup to split at a different
distance from another subgroup. The earlier global cut remains available as a
coarse view, and explicit byte cuts describe a fixed comparison.

    from plantbraingrid.species import species_labels
    labels, info = species_labels(genomes)   # (n, 1024) uint8; -1 = minor
"""

from __future__ import annotations

from collections import Counter

import numpy as np

# The legacy global comparison examines at most ten named groups.
SPECIES_MAX = 10
SPECIES_COVERAGE = 0.8     # minimum share represented at a candidate split
SPECIES_MIN_SHARE = 0.01   # a species is at least this share of plants (and min_size)
SPECIES_MIN_SILHOUETTE = 0.05  # weaker separation than this is one species
SPECIES_PENALTY = 0.005    # silhouette an extra species must add to be worth it
SILHOUETTE_SAMPLE = 2000
SPECIES_METHOD_VERSION = "local-stability-v3"
LOCAL_SAMPLE = 1000
LOCAL_MIN_SILHOUETTE = 0.17
LOCAL_MIN_SIDE = 0.10
LOCAL_MAX_OVERLAP = 0.04
LOCAL_MIN_RECALL = 0.88
SATELLITE_SAMPLE = 128
SATELLITE_MAX_RELATIVE_SIZE = 0.5
SATELLITE_WEAK_SEPARATION = 0.20
SATELLITE_LOW_NOVELTY_SEPARATION = 0.32
SATELLITE_LOW_NOVELTY_FRACTION = 0.10


def _silhouette(D: np.ndarray, labels: np.ndarray) -> float:
    """Mean silhouette over all points under the square distance matrix D.
    Minor plants (-1) score 0, so leaving plants out of species never raises
    it."""
    total = len(labels)
    keep = labels >= 0
    D, labels = D[np.ix_(keep, keep)], labels[keep]
    groups = np.unique(labels)
    if len(groups) < 2:
        return float("nan")
    onehot = (labels[:, None] == groups[None, :]).astype(np.float64)
    counts = onehot.sum(0)
    mean_to = D @ onehot                       # sum of distances to each group
    own = groups.searchsorted(labels)
    idx = np.arange(len(labels))
    a_sum = mean_to[idx, own]
    own_n = counts[own] - 1
    a = np.where(own_n > 0, a_sum / np.maximum(own_n, 1), 0.0)
    mean_to /= counts
    mean_to[idx, own] = np.inf
    b = mean_to.min(1)
    s = np.where(own_n > 0, (b - a) / np.maximum(np.maximum(a, b), 1e-12), 0.0)
    return float(s.sum() / total)


def _species_labels(raw: np.ndarray, min_count: int) -> np.ndarray:
    """fcluster ids -> 0.. by size, largest first; groups under min_count -> -1,
    except the largest group, which is always a species (so a small
    population of one lineage is one species, not all minor)."""
    counts = Counter(raw.tolist())
    labels = np.full(len(raw), -1, dtype=int)
    for rank, (cl, size) in enumerate(sorted(counts.items(), key=lambda kv: -kv[1])):
        if size < min_count and rank > 0:
            break
        labels[raw == cl] = rank
    return labels


def choose_species_cut(genomes: np.ndarray, Z: np.ndarray, min_count: int, seed: int = 0):
    """Pick the average-linkage cut height for species.

    Genomes drift apart all run long (late on, plants of one lineage still
    differ in ~90% of bytes), so no fixed byte cut keeps matching the lineages.
    Instead a cut just below each of the top real splits (merges of two
    groups of min_count+ plants; a lone outlier joining late is not a split)
    is a candidate. Candidates must give at most SPECIES_MAX species holding
    at least SPECIES_COVERAGE of plants. Each is scored by mean silhouette
    on a sample of plants, with distances in log shared bytes (minor plants
    count 0), less SPECIES_PENALTY per
    species, and the best score wins. Without the penalty, silhouette on
    drifting genomes keeps creeping up as lineages split into sub-families
    (by ~0.001-0.005 a species), so the cap would decide; a genuinely separate
    lineage, even a small one, adds much more. If even the best silhouette is under
    SPECIES_MIN_SILHOUETTE the population is one species. If no candidate
    meets the coverage, the one with the most coverage is used. Returns
    (cut, info) where info describes the choice."""
    from scipy.cluster.hierarchy import fcluster
    from scipy.spatial.distance import pdist, squareform
    n = len(genomes)
    size = np.concatenate([np.ones(n), Z[:, 3]])
    real = np.minimum(size[Z[:, 0].astype(int)], size[Z[:, 1].astype(int)]) >= min_count
    h = np.unique(Z[real, 2])[::-1][:60]          # highest real splits first
    one = (float(Z[-1, 2]) + 1.0, {"species": 1, "coverage": 1.0, "silhouette": float("nan"),
                                   "reason": "no clear split"})
    if len(h) == 0:
        return one
    rng = np.random.default_rng(seed)
    sample = np.sort(rng.choice(n, size=min(n, SILHOUETTE_SAMPLE), replace=False))
    # Score on log shared bytes (the relatedness heatmap's scale): drift
    # pushes byte differences of relatives towards those of strangers, which
    # would shrink silhouettes towards 0 as a run ages; shared-byte ratios
    # between relatives and strangers stay large.
    L = genomes.shape[1]
    diff = pdist(genomes[sample], metric="hamming") * L
    D = squareform(np.log(L / np.maximum(L - diff, 1.0)))
    cands = []
    heights = np.unique(Z[:, 2])
    for hi in h:
        # Just under this split: lower cuts only detach more outliers
        below = heights[heights < hi]
        cut = float((hi + below[-1]) / 2) if len(below) else float(hi) / 2
        labels = _species_labels(fcluster(Z, t=cut, criterion="distance"), min_count)
        k = int(labels.max() + 1)
        if k > SPECIES_MAX:
            continue
        cov = float((labels >= 0).mean())
        cands.append((cut, k, cov, labels))
    if not cands:
        return one
    ok = [c for c in cands if c[2] >= SPECIES_COVERAGE]
    pool = [c for c in (ok or [max(cands, key=lambda c: c[2])]) if c[1] >= 2]
    if not pool:
        return one
    scored = [(cut, k, cov, _silhouette(D, labels[sample])) for cut, k, cov, labels in pool]
    best_sil = max(sc[3] for sc in scored)
    if best_sil < SPECIES_MIN_SILHOUETTE:
        return one[0], dict(one[1], silhouette=best_sil,
                            reason="no split separates the genomes clearly")
    cut, k, cov, sil = max(scored, key=lambda sc: (sc[3] - SPECIES_PENALTY * sc[1], -sc[1]))
    reason = ("best separation, less a penalty per species"
              if ok else f"no split puts {SPECIES_COVERAGE:.0%} of plants in species; most coverage")
    return cut, {"species": k, "coverage": cov, "silhouette": sil, "best_silhouette": best_sil,
                 "reason": reason}


def _distance_block(distances, n, order):
    """Recover a bounded square submatrix from scipy's condensed distances."""
    left = order[:, None]
    right = order[None, :]
    lo, hi = np.minimum(left, right), np.maximum(left, right)
    index = n * lo - lo * (lo + 1) // 2 + hi - lo - 1
    block = distances[index]
    np.fill_diagonal(block, 0)
    return block


def _stable_split(block, counts, cut, rng):
    """Rebuild average linkage on two independently resampled populations."""
    from scipy.cluster.hierarchy import fcluster, linkage
    from scipy.spatial.distance import squareform

    ranges = np.cumsum([0, *counts])
    for _ in range(2):
        picked = [start + rng.choice(count, size=max(2, (3 * count + 3) // 4), replace=False)
                  for start, count in zip(ranges, counts)]
        order = np.concatenate(picked)
        tree = linkage(squareform(block[np.ix_(order, order)], checks=False), method="average")
        labels = fcluster(tree, t=cut, criterion="distance")
        start = 0
        used = set()
        for ids in picked:
            end = start + len(ids)
            overlap = np.bincount(labels[start:end])
            best = int(overlap.argmax())
            if best in used or overlap[best] < LOCAL_MIN_RECALL * len(ids):
                return False
            used.add(best)
            start = end
    return True


def _split_score(block, counts, genome_length):
    """Require support in each daughter and limit overlap in raw distances."""
    ranges = np.cumsum([0, *counts])
    groups = [slice(start, end) for start, end in zip(ranges, ranges[1:])]
    within = [np.quantile(block[g, g], 0.60) for g in groups]
    for i, a in enumerate(groups):
        for j in range(i):
            if np.quantile(block[a, groups[j]], 0.05) < max(within[i], within[j]) * (
                    1 - LOCAL_MAX_OVERLAP):
                return None
    relative = np.log(genome_length / np.maximum(genome_length - block, 1.0))
    scores = []
    for i, group in enumerate(groups):
        own = relative[group, group].sum(axis=1) / (counts[i] - 1)
        other = np.min([relative[group, g].mean(axis=1)
                        for j, g in enumerate(groups) if j != i], axis=0)
        scores.append((other - own) / np.maximum(np.maximum(other, own), 1e-12))
    pooled = sum(score.sum() for score in scores) / len(block)
    if pooled < LOCAL_MIN_SILHOUETTE or min(score.mean() for score in scores) < LOCAL_MIN_SIDE:
        return None
    return float(pooled)


def _consolidate_satellites(distances, n, groups, genome_length):
    """Fold weak satellites into larger groups after stable splits are found.

    A small branch can survive resampling without carrying enough novel
    variation to warrant a separate reported species. Relative distance
    measures separation against the more diverse group. Raw distances
    distinguish an overlapping tail from a modest but clean gap.
    """
    def transformed(values):
        return np.log(genome_length / np.maximum(genome_length - values, 1.0))

    samples, within = [], []
    for ids, _ in groups:
        selected = ids[np.linspace(0, len(ids) - 1, min(len(ids), SATELLITE_SAMPLE), dtype=int)]
        samples.append(selected)
        block = _distance_block(distances, n, selected)
        pairs = block[np.triu_indices(len(selected), 1)]
        within.append((pairs.mean(), np.quantile(pairs, .85), transformed(pairs).mean()))

    count = len(groups)
    weak = np.zeros((count, count), dtype=bool)
    links = np.zeros((count, count))
    candidates = []
    for i in range(count):
        for j in range(i):
            a, b = samples[i], samples[j]
            cross = _distance_block(distances, n, np.r_[a, b])[:len(a), len(a):]
            cross_mean = transformed(cross).mean()
            if cross_mean == 0:
                continue
            baseline, tail, relative = np.maximum(within[i], within[j])
            separation = (cross_mean - relative) / cross_mean
            excess = (np.median(cross) - baseline) / max(genome_length - baseline, 1)
            overlapping = (separation < SATELLITE_WEAK_SEPARATION
                           and np.quantile(cross, .05) <= tail)
            low_novelty = (separation < SATELLITE_LOW_NOVELTY_SEPARATION
                           and excess < SATELLITE_LOW_NOVELTY_FRACTION)
            if overlapping or low_novelty:
                weak[i, j] = weak[j, i] = True
                links[i, j] = links[j, i] = cross.mean()
                candidates.append((separation, i, j))

    # Require weak separation between every pair across a merge. This keeps
    # an intermediate branch from joining two distinct anchors by chaining.
    owners = list(range(count))
    clusters = [[rank] for rank in owners]
    sizes = [len(ids) for ids, _ in groups]
    cuts = [cut for _, cut in groups]
    for _, i, j in sorted(candidates):
        a, b = owners[i], owners[j]
        if a == b:
            continue
        if sizes[a] > sizes[b]:
            a, b = b, a
        across = np.ix_(clusters[a], clusters[b])
        if sizes[a] > SATELLITE_MAX_RELATIVE_SIZE * sizes[b] or not weak[across].all():
            continue
        cuts[b] = max(cuts[a], cuts[b], links[across].max())
        sizes[b] += sizes[a]
        for member in clusters[a]:
            owners[member] = b
        clusters[b].extend(clusters[a])
        clusters[a] = []
    return [(np.concatenate([groups[i][0] for i in cluster]), cuts[k])
            for k, cluster in enumerate(clusters) if cluster]


def _fine_species(distances, Z, order, genome_length, min_count, seed):
    n = len(order)
    children = Z[:, :2].astype(int)
    size = np.r_[np.ones(n, dtype=int), Z[:, 3].astype(int)]
    height = np.r_[np.zeros(n), Z[:, 2]]
    start = np.empty(len(size), dtype=int)
    start[order] = np.arange(n)
    for i, (a, b) in enumerate(children, n):
        start[i] = min(start[a], start[b])
    rng = np.random.default_rng(seed)

    def members(node):
        return order[start[node]:start[node] + size[node]]

    def sample(node, limit):
        ids = members(node)
        if len(ids) <= limit:
            return ids
        return ids[np.sort(rng.choice(len(ids), size=limit, replace=False))]

    def supported_split(node):
        # Try the largest merge first. When several distinct daughters
        # joined at similar heights, an arbitrary binary division can fail
        # even though a lower, multiway cut is stable. Continue down
        # the tree until a split is supported or the frontier loses
        # coverage. The merge-gap check skips tied/nearby heights, and
        # each expensive check only sees a bounded genome sample.
        frontier = [node]
        minimum_coverage = SPECIES_COVERAGE * size[node]
        while frontier:
            top = max(frontier, key=lambda q: height[q])
            if top < n:
                break
            frontier.remove(top)
            frontier.extend(q for q in children[top - n] if size[q] >= min_count)
            if sum(size[q] for q in frontier) < minimum_coverage:
                break
            if len(frontier) < 2:
                continue
            inner = max(height[q] for q in frontier)
            gap = height[top] - inner
            if gap < max(1., (genome_length - height[top]) * 0.015):
                continue
            samples = [sample(q, LOCAL_SAMPLE // len(frontier)) for q in frontier]
            block = _distance_block(distances, n, np.concatenate(samples))
            counts = [len(ids) for ids in samples]
            score = _split_score(block, counts, genome_length)
            cut = float(inner + gap / 2)
            if score is not None and _stable_split(block, counts, cut, rng):
                return frontier, cut, score
        return None

    groups, scores = [], []
    pending = [(len(size) - 1, float(height[-1]))]
    while pending:
        node, membership_cut = pending.pop()
        result = supported_split(node)
        if result is not None:
            daughters, cut, score = result
            scores.append(score)
            pending.extend((q, cut) for q in daughters)
            continue
        groups.append((members(node), membership_cut))

    if len(groups) > 1:
        groups = _consolidate_satellites(distances, n, groups, genome_length)
    groups.sort(key=lambda item: (-len(item[0]), item[0].min()))
    labels = np.full(n, -1, dtype=int)
    for rank, (ids, _) in enumerate(groups):
        labels[ids] = rank
    cuts = [cut for _, cut in groups]
    return labels, cuts, scores


def cluster_species(genomes: np.ndarray, threshold, min_size: int, seed: int = 0, *,
                    resolution: str = "fine"):
    """Group an average-linkage tree built from genome byte differences.

    The fine default recursively accepts supported local splits and folds weak
    satellites into larger groups. Coarse mode
    chooses a single distance using the legacy global score. An explicit
    threshold uses a single distance in bytes. Named groups are ranked by
    descending size, with minor genomes marked -1. The legacy return tuple
    includes a scalar cut, which is the maximum of the group cuts in fine
    mode. Use info["group_cuts"] when assigning or reporting fine membership.
    """
    from scipy.spatial.distance import pdist
    from scipy.cluster.hierarchy import linkage, fcluster, leaves_list

    n = len(genomes)
    if resolution not in ("fine", "coarse"):
        raise ValueError("Species resolution must be fine or coarse")
    if n < 2:
        return (np.zeros(n, dtype=int), np.arange(n), np.zeros(0), n, threshold or 0.0,
                {"reason": "too few plants", "min_count": min_size,
                 "coverage": float(n > 0), "species": n, "group_cuts": [threshold or 0.0] * n,
                 "coarse_cut": threshold or 0.0, "coarse_species": n, "silhouette": float("nan"),
                 "best_silhouette": float("nan"), "method": SPECIES_METHOD_VERSION,
                 "resolution": resolution if threshold is None else "fixed"})
    d = pdist(genomes, metric="hamming") * genomes.shape[1]
    Z = linkage(d, method="average")
    order = leaves_list(Z)
    if threshold is None:
        min_count = max(2, min_size, int(np.ceil(SPECIES_MIN_SHARE * n)))
        threshold, info = choose_species_cut(genomes, Z, min_count, seed)
        coarse = _species_labels(fcluster(Z, t=threshold, criterion="distance"), min_count)
        info.update(coarse_cut=threshold, coarse_species=int(coarse.max() + 1))
        if resolution == "fine":
            labels, cuts, scores = _fine_species(d, Z, order, genomes.shape[1], min_count, seed)
            info.update(method=SPECIES_METHOD_VERSION, resolution=resolution,
                        min_count=min_count, coverage=float((labels >= 0).mean()),
                        species=len(cuts), group_cuts=cuts,
                        silhouette=float(np.mean(scores)) if scores else float("nan"),
                        best_silhouette=max(scores, default=float("nan")),
                        reason="stable local splits" if scores else "no supported local split")
            return labels, order, d, len(cuts), max(cuts), info
    else:
        min_count, info = min_size, {"reason": "fixed cut", "coarse_cut": threshold}
        resolution = "fixed"
    raw = fcluster(Z, t=threshold, criterion="distance")
    labels = _species_labels(raw, min_count)
    k = int(labels.max() + 1)
    info.update(min_count=min_count, coverage=float((labels >= 0).mean()), species=k,
                group_cuts=[threshold] * k, method=SPECIES_METHOD_VERSION,
                resolution=resolution)
    info.setdefault("coarse_species", k)
    return labels, order, d, len(set(raw.tolist())), threshold, info


# Defaults shared by the tools, so a species means the same in each
MIN_SPECIES_SIZE = 10
MAX_CLUSTERED = 6000       # clustering is O(n^2) memory; above this, sample


def assign_species(genomes, members, group_cuts):
    """Assign genomes to the closest eligible reference group, or mark minor."""
    from scipy.spatial.distance import cdist

    labels = np.full(len(genomes), -1, dtype=int)
    if not members:
        return labels
    references = [np.asarray(group, dtype=float) for group in members]
    for start in range(0, len(genomes), 128):
        chunk = np.asarray(genomes[start:start + 128], dtype=float)
        mean_d = np.stack([cdist(chunk, group, "hamming").mean(axis=1)
                           for group in references], axis=1) * chunk.shape[1]
        eligible = np.where(mean_d <= np.asarray(group_cuts) + 1e-9, mean_d, np.inf)
        best = eligible.argmin(axis=1)
        valid = np.isfinite(eligible[np.arange(len(chunk)), best])
        labels[start:start + len(chunk)] = np.where(valid, best, -1)
    return labels


def species_labels(genomes: np.ndarray, min_size: int = MIN_SPECIES_SIZE,
                   max_plants: int = MAX_CLUSTERED, seed: int = 0, *,
                   threshold=None, resolution: str = "fine"):
    """Species label for every genome (0.. largest first, -1 = minor).

    Up to max_plants genomes are clustered directly (cluster_species). Above
    that, a seeded random sample of max_plants is clustered (the same sample
    generate_overview takes with the same seed) and every other plant joins
    the closest sampled species whose group cut admits its mean distance
    (the average-linkage rule), else minor.
    Returns (labels, info); info has cut, species, coverage, silhouette, reason."""
    genomes = np.asarray(genomes, dtype=np.uint8)
    n = len(genomes)
    if n <= max_plants:
        labels, _, _, _, cut, info = cluster_species(
            genomes, threshold, min_size, seed, resolution=resolution)
        return labels, dict(info, cut=float(cut), clustered=n)
    rng = np.random.default_rng(seed)
    sample = np.sort(rng.choice(n, size=max_plants, replace=False))
    sub_labels, _, _, _, cut, info = cluster_species(
        genomes[sample], threshold, min_size, seed, resolution=resolution)
    labels = np.full(n, -1, dtype=int)
    labels[sample] = sub_labels
    rest = np.setdiff1d(np.arange(n), sample)
    k = int(sub_labels.max() + 1)
    if k > 0:
        members = [genomes[sample[sub_labels == s]] for s in range(k)]
        labels[rest] = assign_species(genomes[rest], members, info["group_cuts"])
    info = dict(info, cut=float(cut), clustered=max_plants,
                coverage=float((labels >= 0).mean()))
    return labels, info
