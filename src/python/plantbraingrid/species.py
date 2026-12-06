"""What a species is, for every tool (tools/generate_overview.py, brain_probe).

Species are average-linkage clusters on genome byte differences (Hamming
distance over the whole 1024-byte brain). The cut through the dendrogram is
chosen per snapshot (choose_species_cut), because genomes drift apart all run
long and no fixed byte threshold keeps matching the lineages. Expected: most
plants in a species, and roughly 1-10 species.

    from plantbraingrid.species import species_labels
    labels, info = species_labels(genomes)   # (n, 1024) uint8; -1 = minor
"""

from __future__ import annotations

from collections import Counter

import numpy as np

# How species are cut from the dendrogram (choose_species_cut). Expected:
# most plants in a species, and roughly 1-10 species.
SPECIES_MAX = 10           # at most this many species
SPECIES_COVERAGE = 0.8     # named species must hold at least this share of plants
SPECIES_MIN_SHARE = 0.01   # a species is at least this share of plants (and min_size)
SPECIES_MIN_SILHOUETTE = 0.05  # weaker separation than this is one species
SPECIES_PENALTY = 0.005    # silhouette an extra species must add to be worth it
SILHOUETTE_SAMPLE = 2000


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


def cluster_species(genomes: np.ndarray, threshold, min_size: int, seed: int = 0):
    """Average-linkage clusters on genome byte differences. With threshold
    None the cut comes from choose_species_cut and groups under
    max(min_size, SPECIES_MIN_SHARE of plants) are minor; with a threshold
    (bytes) groups under min_size are. Labels are 0.. by size, largest first;
    minor plants get -1. Returns (labels, leaf_order, condensed distances,
    n_groups_any_size, cut used, info)."""
    from scipy.spatial.distance import pdist
    from scipy.cluster.hierarchy import linkage, fcluster, leaves_list

    n = len(genomes)
    if n < 2:
        return (np.zeros(n, dtype=int), np.arange(n), np.zeros(0), n, threshold or 0.0,
                {"reason": "too few plants"})
    d = pdist(genomes, metric="hamming") * genomes.shape[1]
    Z = linkage(d, method="average")
    if threshold is None:
        min_count = max(min_size, int(np.ceil(SPECIES_MIN_SHARE * n)))
        threshold, info = choose_species_cut(genomes, Z, min_count, seed)
    else:
        min_count, info = min_size, {"reason": "fixed cut"}
    raw = fcluster(Z, t=threshold, criterion="distance")
    labels = _species_labels(raw, min_count)
    info["min_count"] = min_count
    return labels, leaves_list(Z), d, len(set(raw.tolist())), threshold, info


# Defaults shared by the tools, so a species means the same in each
MIN_SPECIES_SIZE = 10
MAX_CLUSTERED = 6000       # clustering is O(n^2) memory; above this, sample


def species_labels(genomes: np.ndarray, min_size: int = MIN_SPECIES_SIZE,
                   max_plants: int = MAX_CLUSTERED, seed: int = 0):
    """Species label for every genome (0.. largest first, -1 = minor).

    Up to max_plants genomes are clustered directly (cluster_species). Above
    that, a seeded random sample of max_plants is clustered (the same sample
    generate_overview takes with the same seed) and every other plant joins
    the species whose sampled members it is closest to on average, if that
    mean distance is within the cut (the average-linkage rule), else minor.
    Returns (labels, info); info has cut, species, coverage, silhouette, reason."""
    genomes = np.asarray(genomes, dtype=np.uint8)
    n = len(genomes)
    if n <= max_plants:
        labels, _, _, _, cut, info = cluster_species(genomes, None, min_size, seed)
        return labels, dict(info, cut=float(cut), clustered=n)
    rng = np.random.default_rng(seed)
    sample = np.sort(rng.choice(n, size=max_plants, replace=False))
    sub_labels, _, _, _, cut, info = cluster_species(genomes[sample], None, min_size, seed)
    labels = np.full(n, -1, dtype=int)
    labels[sample] = sub_labels
    rest = np.setdiff1d(np.arange(n), sample)
    k = int(sub_labels.max() + 1)
    if k > 0:
        members = [genomes[sample[sub_labels == s]] for s in range(k)]
        for b in range(0, len(rest), 16):
            chunk = genomes[rest[b:b + 16]]
            mean_d = np.stack([(chunk[:, None, :] != m[None, :, :]).sum(2).mean(1)
                               for m in members], axis=1)
            best = mean_d.argmin(1)
            ok = mean_d[np.arange(len(chunk)), best] <= cut
            labels[rest[b:b + 16]] = np.where(ok, best, -1)
    info = dict(info, cut=float(cut), clustered=max_plants,
                coverage=float((labels >= 0).mean()))
    return labels, info
