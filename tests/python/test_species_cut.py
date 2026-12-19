"""Coarse species cut (plantbraingrid.species, used by generate_overview and
brain_probe): on drifting genomes it should
find the lineages, put most plants in a species, and give 1-10 species."""

import numpy as np
import pytest

pytest.importorskip("scipy")
pytest.importorskip("matplotlib")
from plantbraingrid.species import cluster_species


def drifted(base, n, keep, rng):
    """n genomes that each keep `keep` of base's bytes and are random elsewhere."""
    g = np.repeat(base[None, :], n, axis=0)
    redo = rng.random(g.shape) > keep
    g[redo] = rng.integers(0, 256, redo.sum(), dtype=np.uint8)
    return g


def lineages(sizes, lineage_keep, plant_keep, seed=0):
    rng = np.random.default_rng(seed)
    root = rng.integers(0, 256, 1024, dtype=np.uint8)
    parts, truth = [], []
    for i, n in enumerate(sizes):
        founder = drifted(root, 1, lineage_keep, rng)[0]
        parts.append(drifted(founder, n, plant_keep, rng))
        truth += [i] * n
    return np.concatenate(parts), np.array(truth)


@pytest.mark.parametrize("plant_keep", [0.6, 0.15, 0.08])   # fresh lineages, and heavily drifted ones
def test_finds_lineages(plant_keep):
    # Lineages share ~5% of bytes with each other; plants of one lineage share
    # 15-60% (late in a run they differ in ~90% of bytes).
    sizes = [400, 300, 200, 100, 60]
    g, truth = lineages(sizes, 0.05, plant_keep)
    labels, *_ = cluster_species(g, None, 10, resolution="coarse")
    assert labels.max() + 1 == len(sizes)
    assert (labels >= 0).mean() >= 0.95
    for t in range(len(sizes)):           # each lineage is one species
        assert len(set(labels[truth == t].tolist())) == 1


@pytest.mark.parametrize("plant_keep", [0.9, 0.3, 0.1])
def test_one_lineage_is_one_species(plant_keep):
    g, _ = lineages([800], 0.05, plant_keep)
    labels, *_ = cluster_species(g, None, 10, resolution="coarse")
    assert labels.max() + 1 == 1 and (labels == 0).all()


def test_coarse_many_lineages_capped_at_ten():
    g, _ = lineages([60] * 25, 0.05, 0.4)
    labels, *_ = cluster_species(g, None, 10, resolution="coarse")
    assert 1 <= labels.max() + 1 <= 10
    assert (labels >= 0).mean() >= 0.8
