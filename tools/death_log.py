"""Exact death fields and the verified legacy replay extension."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

DEATH_FIELDS = ("death_cause", "death_source_id", "death_resource_mask")
FORMAT = "primary-mechanism-v1"
EXACT = "engine-recorded"
LEGACY = "legacy-inferred"


def death_fields(plant=None):
    if not hasattr(plant, "death_cause"):
        return dict.fromkeys(DEATH_FIELDS)
    return dict(death_cause=plant.death_cause().name,
                death_source_id=plant.death_source_id(),
                death_resource_mask=plant.death_resource_mask())


def _digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def instrumented_binding(run, baseline):
    root = Path(run) / "analysis/runtime/death-causes-v1"
    manifest = root / "manifest.json"
    if not manifest.is_file():
        return None
    data = json.loads(manifest.read_text())
    bindings = list((root / "sim_build").glob("_plantbraingrid*.so"))
    source = Path(data["source_archive"])
    if (len(bindings) != 1 or source.name != str(source)
            or _digest(baseline) != data["baseline_sha256"]
            or _digest(bindings[0]) != data["instrumented_sha256"]
            or _digest(root / "instrumentation.patch") != data["patch_sha256"]
            or _digest(Path(run) / "archive" / source) != data["source_archive_sha256"]):
        raise ValueError(f"Death diagnostic runtime failed provenance validation: {manifest}")
    return bindings[0].resolve()


def read_events(log_dir):
    import pyarrow.parquet as pq

    directory = Path(log_dir)
    base = directory / "plant_events.parquet"
    table = pq.read_table(base)
    overlay = directory / "death_details.parquet"
    if overlay.is_file():
        details = pq.read_table(overlay)
        metadata = details.schema.metadata or {}
        if metadata.get(b"baseline_events_sha256") != _digest(base).encode():
            raise ValueError(f"Death details no longer match {base}")
        if len(table) != len(details):
            raise ValueError(f"Death details row count differs from {base}")
        for field in DEATH_FIELDS:
            if field in table.column_names:
                table = table.drop([field])
            table = table.append_column(field, details[field])
        table = table.replace_schema_metadata({**(table.schema.metadata or {}), b"death_attribution": EXACT.encode()})
    return table


def log_attribution(log_dir):
    import pyarrow.parquet as pq
    files = Path(log_dir)
    overlay = files / "death_details.parquet"
    if overlay.is_file():
        metadata = pq.read_schema(overlay).metadata or {}
        if metadata.get(b"baseline_events_sha256") != _digest(files / "plant_events.parquet").encode():
            raise ValueError(f"Death details no longer match the archived events in {files}")
        return EXACT
    schema = pq.read_schema(files / "plant_events.parquet")
    return EXACT if (schema.metadata or {}).get(b"death_attribution") == EXACT.encode() else LEGACY


def ensure_death_details(run, checkpoint, log_dir, ticks, baseline, native_has_causes):
    """Add a derived sidecar only after replaying the same checkpoint and comparing all saved rows."""
    import pyarrow.parquet as pq

    engine = baseline if native_has_causes else instrumented_binding(run, baseline)
    if engine is None or log_attribution(log_dir) == EXACT:
        return
    log_dir = Path(log_dir)
    with tempfile.TemporaryDirectory(prefix=".death-replay-", dir=log_dir.parent) as tmp:
        work = Path(tmp)
        code = """
from pathlib import Path
import sys
binding, checkpoint, out, ticks, root = sys.argv[1:]
sys.path[:0] = [str(Path(binding).parent), root]
import _plantbraingrid as native
assert Path(native.__file__).resolve() == Path(binding).resolve()
assert hasattr(native.Plant, "death_cause")
from tools.tree_of_life import _run_one_sim
_run_one_sim(checkpoint, out, int(ticks), 1)
"""
        print(f"Verifying exact death attribution for {checkpoint}...")
        subprocess.run([sys.executable, "-P", "-c", code, str(engine), str(checkpoint),
                        str(work), str(ticks), str(Path(__file__).resolve().parents[1])], check=True)

        for name in ("plant_events", "tick_stats", "reproduction_events", "bodies", "coverage",
                     "genomes", "cell_actions"):
            original = pq.read_table(log_dir / f"{name}.parquet")
            diagnostic = pq.read_table(work / f"{name}.parquet")
            fields = [f for f in original.column_names
                      if f not in (*DEATH_FIELDS, "tick_ms")]
            original, diagnostic = original.select(fields), diagnostic.select(fields)
            if name == "cell_actions":
                sort_keys = [(field, "ascending") for field in fields]
                original, diagnostic = original.sort_by(sort_keys), diagnostic.sort_by(sort_keys)
            if not original.equals(diagnostic):
                raise ValueError(f"Death diagnostic replay differs from frozen baseline: {name}")

        details = pq.read_table(work / "plant_events.parquet", columns=list(DEATH_FIELDS))
        schema_metadata = {b"baseline_events_sha256": _digest(log_dir / "plant_events.parquet").encode(),
                           b"checkpoint_sha256": _digest(checkpoint).encode(),
                           b"instrumented_binding_sha256": _digest(engine).encode()}
        pq.write_table(details.replace_schema_metadata(schema_metadata), work / "death_details.parquet")
        os.replace(work / "death_details.parquet", log_dir / "death_details.parquet")
