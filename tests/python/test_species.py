import os
from pathlib import Path

import numpy as np
import pytest

from plantbraingrid.brain_review import pick_newborns
from plantbraingrid import species
from plantbraingrid.species import assign_species, species_labels


def separated_groups():
    rng = np.random.default_rng(2026)
    genomes = np.repeat(rng.integers(0, 256, (4, 128), dtype=np.uint8), 40, axis=0)
    mutations = rng.random(genomes.shape) < 0.10
    genomes[mutations] = rng.integers(0, 256, mutations.sum(), dtype=np.uint8)
    return genomes


def test_supported_multiway_groups_survive_subsampling():
    genomes = separated_groups()
    expected = np.repeat(np.arange(4), 40)
    whole, info = species_labels(genomes)
    assert info["species"] == 4
    assert np.array_equal(whole[:, None] == whole, expected[:, None] == expected)
    for seed in (1, 17):
        sampled, metadata = species_labels(genomes, max_plants=100, seed=seed)
        assert metadata["clustered"] == 100
        assert np.array_equal(sampled[:, None] == sampled, expected[:, None] == expected)


def test_fine_search_reaches_late_supported_frontier(monkeypatch):
    # Nested shared prefixes create nine distinct merge heights. Simulate
    # rejecting the coarse intermediate frontiers while leaving the scoring
    # and resampling of the final ten-way frontier real.
    group_count, group_size, block = 10, 16, 32
    centers = np.zeros((group_count, group_count * block), dtype=np.uint8)
    for rank in range(group_count):
        centers[rank, rank * block:] = rank + 1
    genomes = np.repeat(centers, group_size, axis=0)
    real_score = species._split_score
    tried = []

    def reject_coarser_frontiers(distances, counts, genome_length):
        tried.append(len(counts))
        if len(counts) < group_count:
            return None
        return real_score(distances, counts, genome_length)

    monkeypatch.setattr(species, "_split_score", reject_coarser_frontiers)
    expected = np.repeat(np.arange(group_count), group_size)
    found, info = species_labels(genomes)

    assert tried == list(range(2, group_count + 1))
    assert info["species"] == group_count
    assert np.array_equal(found[:, None] == found, expected[:, None] == expected)


def test_fine_folds_low_novelty_satellite_without_folding_distinct_group(monkeypatch):
    rng = np.random.default_rng(781)
    centers = np.zeros((3, 256), dtype=np.uint8)
    centers[1, :25] = 1
    centers[2, :] = 2
    genomes = np.repeat(centers, [96, 36, 70], axis=0)
    mutations = rng.random(genomes.shape) < .15
    genomes[mutations] = rng.integers(4, 256, mutations.sum(), dtype=np.uint8)

    with monkeypatch.context() as patch:
        patch.setattr(species, "_consolidate_satellites",
                      lambda distances, n, groups, genome_length: groups)
        original, _ = species_labels(genomes)
    assert np.array_equal(np.bincount(original), [96, 70, 36])

    labels, metadata = species_labels(genomes)
    assert labels.tolist() == [0] * 132 + [1] * 70
    assert metadata["method"] == "local-stability-v3"
    assert len(metadata["group_cuts"]) == 2


def test_satellite_merges_cannot_chain_across_a_distinct_pair():
    from scipy.spatial.distance import squareform

    groups = [np.arange(100), np.arange(100, 132), np.arange(132, 152)]
    distances = np.full((152, 152), 30.0)
    np.fill_diagonal(distances, 0)
    for a, b, value in [(0, 1, 38), (0, 2, 39), (1, 2, 48)]:
        distances[np.ix_(groups[a], groups[b])] = value
        distances[np.ix_(groups[b], groups[a])] = value

    merged = species._consolidate_satellites(
        squareform(distances), 152, [(ids, 35.) for ids in groups], 256)
    assert [len(ids) for ids, _ in merged] == [132, 20]
    assert [cut for _, cut in merged] == [38., 35.]


@pytest.mark.parametrize("kind", ["identical", "homogeneous", "independent", "gradient", "outliers"])
def test_no_supported_split_stays_at_root(kind):
    rng = np.random.default_rng(81)
    genomes = np.zeros((160, 160), dtype=np.uint8)
    if kind == "gradient":
        genomes = (np.arange(160)[None, :] < np.arange(160)[:, None]).astype(np.uint8)
    elif kind == "homogeneous":
        mutations = rng.random(genomes.shape) < .20
        genomes[mutations] = rng.integers(1, 256, mutations.sum(), dtype=np.uint8)
    elif kind == "independent":
        genomes = rng.integers(0, 256, genomes.shape, dtype=np.uint8)
    elif kind == "outliers":
        genomes[-8:] = rng.integers(1, 256, genomes[-8:].shape, dtype=np.uint8)
    labels, info = species_labels(genomes)
    assert (labels == 0).all()
    assert info["reason"] == "no supported local split"


def test_coarse_and_fixed_resolutions_are_separate():
    genomes = separated_groups()
    _, coarse = species_labels(genomes, resolution="coarse")
    _, fine = species_labels(genomes)
    fixed, info = species_labels(genomes, threshold=128)
    assert fine["coarse_cut"] == coarse["cut"]
    assert fine["coarse_species"] == coarse["species"]
    assert info["resolution"] == "fixed"
    assert (fixed == 0).all()


def test_nearest_eligible_assignment_and_newborn_fallback():
    genomes = np.array([[1, 0, 0], [4, 4, 4]], dtype=np.uint8)
    references = [np.array([[0, 0, 0]]), np.array([[1, 1, 1]])]
    cuts = [0, 2]
    assert assign_species(genomes, references, cuts).tolist() == [1, -1]
    born = {50: {"genome": genomes[0], "lived": 23}}
    refs = dict(enumerate(references, 1))
    assert pick_newborns(born, refs, cuts, 5, 800) == {1: [], 2: [50]}
    assert pick_newborns({}, refs, cuts, 5, 800) == {1: [], 2: []}


@pytest.mark.parametrize("tick, fine_count, coarse_count",
                         [(7_000_000, 17, 4), (9_250_000, 15, 7), (14_250_000, 15, 2)])
def test_archived_dynres12_resolution(tick, fine_count, coarse_count):
    run = os.environ.get("PBG_SPECIES_CHECKPOINT_RUN")
    if not run:
        pytest.skip("Set PBG_SPECIES_CHECKPOINT_RUN to the archived dynres12 run directory")
    from plantbraingrid.brain_probe import load_save

    checkpoint = Path(run) / "analysis" / f"{tick:016d}" / "brains" / "checkpoint"
    sim, _ = load_save(str(checkpoint))
    genomes = np.stack([np.frombuffer(p.brain().memory(), dtype=np.uint8)
                        for p in sim.plants() if p.is_alive()])
    fine, observed = species_labels(genomes)
    coarse, legacy = species_labels(genomes, resolution="coarse")
    assert observed["species"] == fine_count
    assert legacy["species"] == coarse_count
    assert observed["coverage"] >= .95
    if tick == 14_250_000:
        daughters = np.bincount(fine[coarse == 1])
        largest = np.argsort(-daughters)[:3]
        assert daughters[largest].tolist() == [130, 98, 54]
        for seed in (1, 12):
            check, metadata = species_labels(genomes, seed=seed)
            assert metadata["coverage"] >= .95
            assert all(any(np.array_equal(fine == rank, check == j) for j in range(metadata["species"]))
                       for rank in largest)


@pytest.mark.parametrize("tick, fine_count, coarse_count",
                         [(5_000_000, 16, 9), (5_250_000, 14, 8), (8_250_000, 14, 7)])
def test_dynres13d_handover_checkpoints(tick, fine_count, coarse_count):
    run = os.environ.get("PBG_SPECIES_DYNRES13D_RUN")
    if not run:
        pytest.skip("Set PBG_SPECIES_DYNRES13D_RUN to the dynres13d run directory")
    from plantbraingrid.brain_probe import load_save

    checkpoint = Path(run) / "sim_backup" / f"{tick:016d}"
    sim, _ = load_save(str(checkpoint))
    assert sim.tick() == tick
    genomes = np.stack([np.frombuffer(p.brain().memory(), dtype=np.uint8)
                        for p in sim.plants() if p.is_alive()])
    _, info = species_labels(genomes)
    assert info["species"] == fine_count
    assert info["coarse_species"] == coarse_count
    assert info["coverage"] >= .965
