"""Classification and victim coordinates for overview death summaries."""

from itertools import repeat
from numbers import Integral

import numpy as np


DEATH_CAUSES = ("ran out of energy", "ran out of water", "ran out of nutrients", "old age",
                "primary fire", "primary placement", "primary Thorn", "primary missing", "unknown")
DEATH_LABELS = {
    "PrimaryFire": "primary fire", "PrimaryPlacement": "primary placement",
    "PrimaryThorn": "primary Thorn", "PrimaryMissing": "primary missing", "OldAge": "old age",
}
SHORTFALL_CAUSES = {"UpkeepShortfall", "BrainPenaltyShortfall", "SeedLaunchShortfall",
                    "PlacementShortfall", "BuildShortfall"}
SEEDLING_AGE = 100


def classify_death(tag, energy, water, nutrients, age, age_limit):
    """Use engine attribution where present, otherwise infer resource or age."""
    cause = DEATH_LABELS.get(tag, "unknown")
    if tag is None or tag in SHORTFALL_CAUSES:
        for index, amount in enumerate((energy, water, nutrients)):
            if amount is not None and amount < 0:
                return DEATH_CAUSES[index]
        if tag is None and age_limit and age is not None and age >= age_limit:
            return "old age"
    return cause


def death_causes(events, age_limit: int) -> dict:
    out = {cause: [0, 0] for cause in DEATH_CAUSES}
    for event, energy, water, nutrients, age, tag in _cause_rows(events):
        if event == "death":
            cause = classify_death(tag, energy, water, nutrients, age, age_limit)
            out[cause][0 if age is None or age < SEEDLING_AGE else 1] += 1
    return out


def _column(events, name):
    if name in events:
        return events[name]
    return repeat(None, len(events["event"]))


def _cause_rows(events):
    return zip(*(_column(events, name) for name in
                 ("event", "energy", "water", "nutrients", "age", "death_cause")))


def death_location_data(events, width, height, age_limit=0):
    """Return victim primary tiles (x, y) and missing totals by cause and phase.

    Birth rows also log the opening residents. The primary coordinate is immutable
    for a plant ID, so a known birth position can recover an invalid death coordinate.
    """
    def valid_tile(x, y):
        return (isinstance(x, Integral) and isinstance(y, Integral)
                and 0 <= x < width and 0 <= y < height)

    keys = (*DEATH_CAUSES, *sorted(SHORTFALL_CAUSES))
    groups = {name: [] for name in keys}
    missing = dict.fromkeys(keys, 0)
    births = {
        plant_id: (x, y)
        for event, plant_id, x, y in zip(events["event"], _column(events, "plant_id"),
                                          _column(events, "x"), _column(events, "y"))
        if event == "birth" and plant_id is not None and valid_tile(x, y)
    }
    for cause_row, plant_id, x, y in zip(_cause_rows(events), _column(events, "plant_id"),
                                        _column(events, "x"), _column(events, "y")):
        event, energy, water, nutrients, age, tag = cause_row
        if event != "death":
            continue
        cause = classify_death(tag, energy, water, nutrients, age, age_limit)
        tile = (x, y) if valid_tile(x, y) else births.get(plant_id)
        for key in ((cause, tag) if tag in SHORTFALL_CAUSES else (cause,)):
            if tile is None:
                missing[key] += 1
            else:
                groups[key].append(tile)
    return {name: np.asarray(tiles, dtype=np.int32).reshape(-1, 2)
            for name, tiles in groups.items()}, missing
