"""Resolve one saved run's ancestry from byte-verified handoff records."""

from hashlib import file_digest
from pathlib import Path
import re

EARLIER_DIR = "sim_backup_earlier"
_SOURCE = re.compile(r"^(?:Waiting for atomic publication of|Verifying requested durable checkpoint) "
                     r"(.+)/sim_backup/([0-9]{16}) at ", re.MULTILINE)
_DIGEST = re.compile(r"^Final durable checkpoint ([0-9]{16}): ([0-9a-f]{64})$", re.MULTILINE)


def local_checkpoints(run):
    """Numerically named saves retained in this run, including relocated saves."""
    result = {}
    for name in (EARLIER_DIR, "sim_backup"):
        directory = Path(run) / name
        if directory.is_dir():
            result.update({p.name: p for p in directory.iterdir() if p.name.isdigit() and p.is_file()})
    return result


def _handoff(run, checkpoint_digest):
    record = run / "archive/handover.log"
    if not record.is_file():
        return None
    text = record.read_text()
    sources, digests = _SOURCE.findall(text), _DIGEST.findall(text)
    if len(sources) != 1 or len(digests) != 1 or sources[0][1] != digests[0][0]:
        raise ValueError(f"Cannot verify source and boundary in {record}")
    source, checkpoint = sources[0]
    # Archived logs can name the former absolute checkout, so resolve the
    # recorded run name only within the destination's sibling runs.
    parent = (run.parent / Path(source).name).resolve()
    if parent == run or parent.parent != run.parent or not parent.is_dir():
        raise ValueError(f"Cannot locate the recorded parent of {run}")
    expected = digests[0][1]
    matches = []
    for leg in (parent, run):
        candidates = [leg / "sim_backup" / checkpoint, leg / EARLIER_DIR / checkpoint]
        # A dedicated handover copy may outlive normal checkpoint retention.
        candidates.append(leg / "archive/handover.pbgs")
        match = next((path for path in candidates if path.is_file() and checkpoint_digest(path) == expected), None)
        if match is None:
            raise ValueError(f"Checkpoint {checkpoint} in {leg} does not match {record}")
        matches.append(match)
    return parent, int(checkpoint), matches[1]


def _sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def history_checkpoints(run, *, through_tick=None, checkpoint_digest=_sha256):
    """Return verified history as {save name: path}, with the child owning each boundary.

    Raises for a recorded but unverifiable handoff. Checkpoints from an
    ancestor after the branch cutoff are never part of this run's history.
    """
    leg = Path(run).resolve()
    seen = set()
    result = {}
    ceiling = through_tick
    while True:
        if leg in seen:
            raise ValueError(f"Cycle in recorded simulation history at {leg}")
        seen.add(leg)
        handoff = _handoff(leg, checkpoint_digest)
        floor = handoff[1] if handoff else 0
        checkpoints = local_checkpoints(leg)
        if handoff:
            checkpoints[f"{floor:016d}"] = handoff[2]
        for name, path in checkpoints.items():
            tick = int(name)
            if tick >= floor and (ceiling is None or tick <= ceiling):
                result.setdefault(f"{tick:016d}", path)
        if handoff is None:
            break
        leg, tick, _ = handoff
        ceiling = tick - 1 if ceiling is None else min(ceiling, tick - 1)
    return dict(sorted(result.items()))
