#!/usr/bin/env python3
"""Publish or reuse verified PlantBrainGrid analysis at one frozen checkpoint."""

import argparse
import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit


if __package__:
    from .death_log import EXACT, LEGACY, FORMAT as DEATH_FORMAT, instrumented_binding, log_attribution
else:
    from death_log import EXACT, LEGACY, FORMAT as DEATH_FORMAT, instrumented_binding, log_attribution

ROOT = Path(__file__).resolve().parents[1]
HEADER = struct.Struct("<IIQQIIQ")
BOOTSTRAP = """
import pathlib, runpy, sys
binding, module, *args = sys.argv[1:]
import _plantbraingrid
if pathlib.Path(_plantbraingrid.__file__).resolve() != pathlib.Path(binding):
    raise SystemExit("The subprocess loaded a different native binding")
sys.argv = [module, *args]
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


def systemctl(*args):
    return subprocess.check_output(["systemctl", "--user", *args], text=True)


def active_runs():
    units = systemctl("list-units", "plantsim-*.service", "--state=running",
                      "--plain", "--no-legend", "--no-pager")
    matches = []
    for line in units.splitlines():
        if not line.strip():
            continue
        unit = line.split()[0]
        props = dict(line.split("=", 1) for line in
                     systemctl("show", unit, "-p", "MainPID", "-p", "InvocationID",
                               "-p", "FreezerState").splitlines())
        # A cgroup-frozen service still has SubState=running and a live PID.
        if props.get("FreezerState", "running") != "running":
            continue
        pid = int(props["MainPID"])
        if pid <= 0:
            continue
        try:
            run = Path(f"/proc/{pid}/cwd").resolve(strict=True)
        except FileNotFoundError:
            continue
        if run.parent == ROOT / "runs" and (run / "sim_backup").is_dir():
            matches.append((run, unit, pid, props["InvocationID"]))
    return matches


def active_run():
    matches = active_runs()
    if len(matches) != 1:
        raise ValueError("Expected exactly one running PlantBrainGrid service. Give --run for a specific archive.")
    return matches[0]


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def species_method():
    """Read the workspace method without importing a native binding in the runner."""
    source = ROOT / "src/python/plantbraingrid/species.py"
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "SPECIES_METHOD_VERSION"
                for target in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str) and value:
                return value
    raise ValueError(f"No literal species method version in {source}.")


def native_binding(run, pid):
    matches = list((run / "sim_build").glob("_plantbraingrid*.so"))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one frozen native extension in {run / 'sim_build'}.")
    binding = matches[0].resolve(strict=True)
    signature = checksum(binding)
    manifest = run / "archive" / "SHA256SUMS"
    archived = []
    if manifest.is_file():
        for entry in manifest.read_text().splitlines():
            digest, _, path = entry.partition("  ")
            if path in (f"sim_build/{binding.name}", f"runtime/{binding.name}"):
                archived.append(digest)
        if signature not in archived:
            raise ValueError(f"Frozen binding fails the archive checksum in {manifest}.")
    if pid is not None:
        mapped = []
        for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) != 6 or "_plantbraingrid" not in fields[5]:
                continue
            path = Path(fields[5])
            if not path.is_file() or int(fields[4]) != path.stat().st_ino:
                raise ValueError("The live model maps an extension whose current file identity cannot be verified.")
            mapped.append(path.resolve())
        if len(set(mapped)) != 1 or checksum(mapped[0]) != signature:
            raise ValueError("The live extension and frozen replay binding differ.")
    elif not archived:
        raise ValueError(f"Cannot verify the archived native extension without {manifest}.")
    return binding, signature


def checkpoint_tick(path):
    try:
        with path.open("rb") as stream:
            magic, version, tick, _, width, height, _ = HEADER.unpack(stream.read(HEADER.size))
            if (magic, version) not in ((0x50424753, 4), (0x50424753, 5)) or min(width, height) < 1:
                return None
            tiles = width * height
            stream.seek(0, os.SEEK_END)
            offset = stream.tell() - (8 + tiles * (16 if version == 5 else 8))
            if offset < HEADER.size:
                return None
            stream.seek(offset)
            return tick if struct.unpack("<Q", stream.read(8))[0] == tiles else None
    except (OSError, struct.error):
        return None


def find_checkpoint(run, tick):
    paths = (run / "sim_backup").iterdir() if tick is None else [
        run / "sim_backup" / f"{tick:016d}"]
    for path in sorted(paths, reverse=True):
        if re.fullmatch(r"[0-9]{16}", path.name) and checkpoint_tick(path) == int(path.name):
            return path
    raise ValueError(f"No complete matching v4/v5 checkpoint in {run / 'sim_backup'}.")


def existing_file(path):
    return path.is_file() and path.stat().st_size > 0


IMPACT_FORMAT = "observed-impact-v1"


def slice_constant(name):
    source = ROOT / "src/python/plantbraingrid/causal_slice.py"
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise ValueError(f"The causal slicer does not declare {name}.")


def impact_binding(run, baseline):
    """Load only a verified same-run observational derivative of a frozen engine."""
    for version in ("v2", "v1"):
        root = run / "analysis" / "runtime" / f"vm-access-trace-{version}"
        manifest = root / "manifest.json"
        if not manifest.is_file():
            continue
        data = json.loads(manifest.read_text())
        candidates = list((root / "sim_build").glob("_plantbraingrid*.so"))
        source = Path(data["source_archive"])
        if (len(candidates) != 1 or source.name != str(source)
                or checksum(baseline) != data["baseline_sha256"]
                or checksum(candidates[0]) != data["instrumented_sha256"]
                or checksum(root / "instrumentation.patch") != data["patch_sha256"]
                or checksum(run / "archive" / source) != data["source_archive_sha256"]):
            raise ValueError(f"Brain trace observer failed provenance validation: {manifest}")
        verification = data.get("validation", {})
        if (not all(verification.get(key) for key in ("archived", "basic", "full"))
                or len(set(verification.values())) != 1
                or any(checksum(root / f"{key}.txt") != verification[key]
                       for key in ("archived", "basic", "full"))):
            raise ValueError(f"Brain trace observer lacks matched parity evidence: {manifest}")
        return candidates[0].resolve()
    return baseline


def slice_step_limit():
    value = int(os.environ.get("PBG_MAX_SLICE_STEPS", slice_constant("DEFAULT_MAX_SLICE_STEPS")))
    if value <= 0:
        raise ValueError("PBG_MAX_SLICE_STEPS must be positive.")
    return value


def valid_impact(directory, picks, binding_sha256=None, expected_revision=None, step_limit=None):
    try:
        summary = json.loads((directory / "summary.json").read_text())
        return (summary["format"] == IMPACT_FORMAT and summary["picks"] == picks
                and (binding_sha256 is None or summary.get("native_sha256") == binding_sha256)
                and (expected_revision is None or summary.get("slice_revision") == expected_revision)
                and (step_limit is None or summary.get("slice_step_limit") == step_limit)
                and summary["plants"] == sum(map(len, picks.values()))
                and local_links_exist(directory / "index.md")
                and all(existing_file(directory / f"S{rank}" / f"{plant}_{name}")
                        for rank, group in picks.items() for plant in group
                        for name in ("trace.jsonl.gz", "impact.json")))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def valid_impact_raw(directory, picks, binding_sha256):
    summary = _json_file(directory / "summary.json")
    return (matching_metadata(summary, {"picks": picks, "native_sha256": binding_sha256,
                                       "plants": sum(map(len, picks.values()))})
            and all(existing_file(directory / f"S{rank}" / f"{plant}_trace.jsonl.gz")
                    for rank, group in picks.items() for plant in group))


def local_links_exist(markdown):
    for link in re.findall(r"\]\(([^()\n]+)\)", markdown.read_text()):
        url = urlsplit(link)
        if url.scheme or url.netloc or not url.path:
            continue
        if not existing_file(markdown.parent / unquote(url.path)):
            return False
    return True


OVERVIEW_MAPS = ("leaf_type_map", "root_type_map", "death_location_maps", "death_operation_maps")
OVERVIEW_TREE_POLICY = "prune-single-checkpoint-dead-ends-v1"
SPECIES_ANIMATION = "species-animation"
SPECIES_ANIMATION_LINK = f"[Play the species animation (MP4)]({SPECIES_ANIMATION}.mp4)"


def overview_figure_paths(directory):
    return {name: str(directory / "images" / f"{name}.png") for name in OVERVIEW_MAPS}


def overview_publication_root(run, checkpoint_name):
    run_key = hashlib.sha256(os.fsencode(run)).hexdigest()[:12]
    return ROOT / "runs" / ".published-overviews" / f"{run.name}-{run_key}" / checkpoint_name


def publish_workspace_overview(overview, publication, animation=None):
    """Publish a self-contained copy, including from an HDD-backed report cache."""
    publication.mkdir(parents=True, exist_ok=True)
    if publication.resolve() != publication:
        raise ValueError(f"The overview publication directory traverses a symbolic link: {publication}")

    report = overview / "overview.md"
    report_text = report.read_text()
    assets = {}
    for link in re.findall(r"\]\(([^()\n]+)\)", report_text):
        url = urlsplit(link)
        if url.scheme or url.netloc or not url.path:
            continue
        relative = Path(unquote(url.path))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"The overview links outside its directory: {link}")
        if relative != Path(f"{SPECIES_ANIMATION}.mp4"):
            assets[relative] = overview / relative
    report_text = report_text.replace(SPECIES_ANIMATION_LINK + "\n", "")
    if animation:
        heading, newline, rest = report_text.partition("\n")
        report_text = f"{heading}{newline}\n{SPECIES_ANIMATION_LINK}\n{rest}"
        assets[Path(f"{SPECIES_ANIMATION}.mp4")] = animation
    signatures = {str(relative): checksum(source) for relative, source in sorted(assets.items())}
    signatures["overview.md"] = hashlib.sha256(report_text.encode()).hexdigest()
    identity = hashlib.sha256(json.dumps(signatures, sort_keys=True).encode()).hexdigest()[:16]
    target = publication / f"report-{identity}"
    paths = [Path(name) for name in signatures]

    def complete(directory):
        return all((file := directory / relative).resolve() == file and existing_file(file)
                   and checksum(file) == signatures[str(relative)] for relative in paths)

    for directory in (target, *sorted(publication.glob(f"{target.name}-*"))):
        if complete(directory):
            return directory
    with tempfile.TemporaryDirectory(prefix=".overview-", dir=publication) as scratch:
        work = Path(scratch) / "report"
        work.mkdir()
        for relative, source in assets.items():
            destination = work / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        (work / "overview.md").write_text(report_text)
        if not complete(work) or not local_links_exist(work / "overview.md"):
            raise ValueError("The workspace overview copy is incomplete.")
        if target.exists() or target.is_symlink():
            target = publication / f"{target.name}-{Path(scratch).name.rsplit('-', 1)[-1]}"
        work.rename(target)
    return target


def valid_overview(directory, tick, method, attribution=None):
    report = directory / "overview.md"
    text = report.read_text() if existing_file(report) else ""
    core_images = ("world_map.png", "population.png", "species_map.png")
    return (f"| Snapshot tick | {tick:,} |" in text
            and "| Species resolution | Fine genome groups" in text
            and f"| Species method | {method} |" in text.splitlines()
            and "| Checkpoint history | verified-handoffs-v1 |" in text.splitlines()
            and f"| Tree policy | {OVERVIEW_TREE_POLICY} |" in text.splitlines()
            and "| Tree rows | compact |" in text.splitlines()
            and f"| Death report | {DEATH_FORMAT} |" in text.splitlines()
            and any(f"| Death attribution | {mode} |" in text.splitlines()
                    for mode in ((attribution,) if attribution else (EXACT, LEGACY)))
            and all(f"(images/{name})" in text for name in core_images)
            and all(re.search(rf"!\[[^\]\n]*\]\(images/{name}\.png\)", text)
                    for name in OVERVIEW_MAPS)
            and local_links_exist(report))


def valid_brains(directory, tick, method):
    index = directory / "index.md"
    digest = directory / "digest.json"
    if not existing_file(index) or not existing_file(digest) or not local_links_exist(index):
        return False
    try:
        report = json.loads(digest.read_text())
        if (report["tick"] != tick or report["species_resolution"] != "fine"
                or report.get("species_method") != method):
            return False
        picks = {(int(rank), plant) for rank, ids in report["picks"].items() for plant in ids}
        if {item["plant"] for item in report["rows"]} != {plant for _, plant in picks}:
            return False
    except (ValueError, KeyError, TypeError):
        return False
    return all(existing_file(directory / f"S{rank}" / f"{plant}_{ext}")
               for rank, plant in picks for ext in ("probe.txt", "probe.json", "body.png"))


def reusable(directory, valid, tick, method):
    for candidate in [directory, *sorted(directory.parent.glob(f"{directory.name}-regenerated-*"))]:
        if valid(candidate, tick, method):
            return candidate
    return None


def publish_report(kind, parent, tick, method, build, *, overview_validator=valid_overview):
    target = parent / ("report" if kind == "overview" else "brains")
    valid = overview_validator if kind == "overview" else valid_brains
    if found := reusable(target, valid, tick, method):
        return found, "reused"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{kind}-", dir=parent) as scratch:
        work = Path(scratch) / "output"
        build(work)
        if not valid(work, tick, method):
            raise ValueError(f"The generated {kind} has the wrong species method or incomplete artifacts.")
        if found := reusable(target, valid, tick, method):
            return found, "reused"
        if target.exists():
            target = parent / f"{target.name}-regenerated-{Path(scratch).name.rsplit('-', 1)[-1]}"
        if kind == "brains":
            index = work / "index.md"
            index.write_text(index.read_text().replace(str(work / "checkpoint"), str(target / "checkpoint")))
            digest = work / "digest.json"
            report = json.loads(digest.read_text())
            report["save"] = str(target / "checkpoint")
            digest.write_text(json.dumps(report, indent=1) + "\n")
        work.rename(target)
    return target, "generated"


RESIDENT_OBSERVATION = "resident-ordered-vm-v1"


def _json_file(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def matching_metadata(record, expected):
    return isinstance(record, dict) and all(record.get(key) == value for key, value in expected.items())


def resident_derived_identity(observation, season_ticks):
    return {
        "observation": observation,
        "slice_format": IMPACT_FORMAT,
        "slice_revision": slice_constant("SLICE_REVISION"),
        "slice_step_limit": slice_step_limit(),
        "examples_per_resident": 4,
        "comparison_source_sha256": checksum(ROOT / "tools/compare_brain_population.py"),
        "renderer_source_sha256": checksum(ROOT / "tools/render_brain_population.py"),
        "complete_season_ticks": season_ticks,
    }


def resident_raw_archive(directory, metadata, members):
    """Check the exact resident inventory without decompressing the archive."""
    local = directory / "raw-traces"
    pointer = metadata.get("raw_trace_archive")
    raw = local if local.is_dir() else Path(pointer) if isinstance(pointer, str) else local
    raw = raw.resolve()
    if not raw.is_dir() or raw.parent.parent != directory.parent.resolve() or raw.name != "raw-traces":
        return None
    try:
        files = list(raw.glob("*.ndjson.gz"))
        observed = {int(f.name.removesuffix(".ndjson.gz")) for f in files}
        sizes = [f.stat().st_size for f in files if f.is_file() and not f.is_symlink()]
        if (len(files) != len(sizes) or len(observed) != len(files) or not observed <= members
                or len(files) != len(members) - metadata["zero_vm_ticks"]
                or any(size <= 0 for size in sizes)
                or sum(sizes) != metadata["raw_trace_archive_bytes"]):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return raw


def resident_action(target, observation, derived, members):
    """Choose packaged output, presentation only, re-slice, or fresh observation."""
    to_present = to_slice = None
    for directory in sorted(target.glob("population-impact*")):
        finalized = _json_file(directory / "capture.json")
        data = finalized or _json_file(directory / "observation.json")
        if not matching_metadata(data, observation):
            continue
        if not resident_raw_archive(directory, data, members):
            continue
        has_profiles = existing_file(directory / "profiles.ndjson.gz")
        if not (has_profiles or existing_file(directory / "resident_observations.ndjson.gz")):
            continue
        current_slice = finalized and has_profiles and matching_metadata(data, {key: derived[key] for key in
            ("slice_format", "slice_revision", "slice_step_limit", "examples_per_resident")})
        if current_slice and existing_file(directory / "examples.ndjson.gz"):
            if (_json_file(directory / "derived.json") == derived
                    and all(existing_file(directory / name) for name in
                            ("comparison.json", "population-impact.html"))):
                return "reused", directory
            to_present = to_present or directory
        to_slice = to_slice or directory
    if to_present:
        return "presentation-only", to_present
    if to_slice:
        return "raw-reslice", to_slice
    return "observed", None


def resident_impact(run, target, tick, method, checkpoint, engine, run_module):
    """Generate the optional resident-cohort comparison with exact fine membership."""
    import numpy as np

    expected = {"species_method": method, "resolution": "fine", "threshold": None,
                "min_size": 10, "seed": 0, "replay_ticks": 1000, "plan_threshold": .5,
                "min_observed": 300}
    memberships = []
    for file in (run / "analysis" / "lineage").glob(f"fine-*/{tick}.npz"):
        with np.load(file, allow_pickle=False) as cache:
            if "member_ids" not in cache or bool(cache["estimated"]):
                continue
            settings = json.loads(str(cache["settings"].item()))
            if all(settings.get(k) == v for k, v in expected.items()) and settings.get("max_plants", 6000) == 6000:
                memberships.append(file)
    if len(memberships) != 1:
        raise ValueError("The resident review needs exactly one complete matching lineage membership.")
    membership = memberships[0]
    with np.load(membership, allow_pickle=False) as cache:
        members = {int(plant) for plant in cache["member_ids"]}
        if len(members) != len(cache["member_ids"]):
            raise ValueError("The resident membership has duplicate plant IDs.")
    tick_stats = target.parent / "logs" / "tick_stats.parquet"
    if not tick_stats.is_file():
        raise ValueError("The resident review requires the matching archived replay statistics.")
    metadata = json.loads((tick_stats.parent / "sim_metadata.json").read_text())
    starts = [season["start_tick"] for season in metadata["seasons"]]
    end_ticks = starts[1:] + [starts[0] + metadata["season_cycle_length"]]
    lengths = {end - start for start, end in zip(starts, end_ticks)}
    season_ticks = next(iter(lengths)) if len(lengths) == 1 else None
    comparator = ["--complete-season-ticks", str(season_ticks)] if season_ticks else []
    observation = {"checkpoint_sha256": checksum(checkpoint), "membership_sha256": checksum(membership),
                   "native_sha256": checksum(engine), "opening_tick": tick, "closing_tick": tick + 1000,
                   "expected_tick_stats_sha256": checksum(tick_stats), "species_method": method,
                   "resident_count": len(members), "observation_format": RESIDENT_OBSERVATION,
                   "outcome_observation": "native-action-results",
                   "exact_state_check": "per-tick archived counters",
                   "slice_scope": "complete observed history per resident"}
    derived = resident_derived_identity(observation, season_ticks)
    mode, candidate = resident_action(target, observation, derived, members)
    if mode == "reused":
        directory = candidate
    else:
        with tempfile.TemporaryDirectory(prefix=".population-impact-", dir=target) as work:
            directory = target / f"population-impact-{Path(work).name.rsplit('-', 1)[-1]}"
            # Publish raw observation independently of slower reduction/rendering. If it
            # completes before an interruption, the next invocation can resume from it.
            stage = directory if mode == "observed" else Path(work) / "output"
            if mode == "presentation-only":
                stage.mkdir()
                source_metadata = _json_file(candidate / "capture.json")
                source_metadata["raw_trace_archive"] = str(resident_raw_archive(candidate, source_metadata, members))
                (stage / "capture.json").write_text(json.dumps(source_metadata, indent=2) + "\n")
                for name in ("profiles.ndjson.gz", "examples.ndjson.gz"):
                    os.link(candidate / name, stage / name)
            elif mode == "raw-reslice":
                run_module(engine, "tools.capture_brain_population",
                           ["reslice", str(candidate), str(stage), "--checkpoint", str(checkpoint),
                            "--examples", str(derived["examples_per_resident"]),
                            "--max-slice-steps", str(derived["slice_step_limit"])])
            else:
                run_module(engine, "tools.capture_brain_population",
                           [str(checkpoint), str(membership), str(stage), "--ticks", "1000",
                            "--batch-ticks", "4", "--expected-tick-stats", str(tick_stats),
                            "--exact-outcomes", "--examples", str(derived["examples_per_resident"]),
                            "--max-slice-steps", str(derived["slice_step_limit"])])
            output_metadata = _json_file(stage / "capture.json")
            if not matching_metadata(output_metadata, observation | {key: derived[key] for key in
                    ("slice_format", "slice_revision", "slice_step_limit", "examples_per_resident")}):
                raise ValueError("Resident capture or slice provenance changed during processing.")
            run_module(engine, "tools.compare_brain_population",
                       [str(stage / "profiles.ndjson.gz"), str(stage / "comparison.json"), *comparator])
            run_module(engine, "tools.render_brain_population", [str(stage)])
            (stage / "derived.json").write_text(json.dumps(derived, indent=2) + "\n")
            if stage != directory:
                stage.rename(directory)
    return {"population_impact": str(directory / "population-impact.html"),
            "population_comparison": str(directory / "comparison.json"),
            "population_impact_status": mode}


EXECUTION_LISTING_FORMAT = "species-execution-v2"
EXECUTION_LISTING_FILES = ("execution.json", "execution.html", "execution-inline.html")


def execution_listing_identity(scope, sources):
    """Bind a listing to the precise archived inputs and presentation code."""
    names = ("export_species_execution.py", "render_species_execution.py")
    return {
        "scope": scope, "format": EXECUTION_LISTING_FORMAT,
        "minimum_distinct_plants": 2,
        "inputs": {name: checksum(path) for name, path in sources.items()},
        "tools": {name: checksum(ROOT / "tools" / name) for name in names},
        "decoder_sha256": checksum(ROOT / "src/python/plantbraingrid/brain_viewer.py"),
    }


def execution_source_identity(identity):
    return {**identity, "tools": {name: value for name, value in identity.get("tools", {}).items()
                                  if name != "render_species_execution.py"}}


def validate_execution_listing(dataset, scope):
    if not matching_metadata(dataset, {"format": EXECUTION_LISTING_FORMAT, "mode": scope}) or (
            not isinstance(dataset.get("groups"), dict)):
        raise ValueError("The species execution export has the wrong format or cohort.")
    for group in dataset["groups"].values():
        for variant in group["variants"]:
            members = variant["member_ids"]
            rows_by_key = {row["key"]: row for row in variant["rows"]}
            if (len(set(members)) != len(members) or len(members) != variant["carriers"]
                    or not 2 <= len(members) <= group["residents"]
                    or not rows_by_key or len(rows_by_key) != len(variant["rows"])):
                raise ValueError("The species execution export contains an unsupported variant.")
            for row in variant["rows"]:
                if not 2 <= row["carriers"] <= len(members) or row["retained"] < row["carriers"]:
                    raise ValueError("The species execution export contains an unsupported instruction.")
                for field, endpoint in (("flows", "target_key"), ("inputs", "source_key")):
                    for edge in row.get(field, []):
                        peer = rows_by_key.get(edge[endpoint])
                        if peer is None or not 2 <= edge["carriers"] <= min(
                                row["carriers"], peer["carriers"]):
                            raise ValueError("The species execution export contains an unsupported arrow.")


def cached_execution_listing(parent, identity):
    name = "species-execution"
    cached_data = None
    for directory in [parent / name, *sorted(parent.glob(f"{name}-regenerated-*"))]:
        receipt = _json_file(directory / "receipt.json") or {}
        previous = receipt.get("identity")
        artifact_hashes = receipt.get("artifacts", {})
        data = directory / "execution.json"
        if previous == identity and all(
                existing_file(directory / filename)
                and artifact_hashes.get(filename) == checksum(directory / filename)
                for filename in EXECUTION_LISTING_FILES):
            return directory, cached_data
        if (isinstance(previous, dict) and existing_file(data)
                and execution_source_identity(previous) == execution_source_identity(identity)
                and artifact_hashes.get(data.name) == checksum(data)):
            cached_data = cached_data or data
    return None, cached_data


def execution_listing(parent, identity, build):
    """Reuse a finished listing, or publish its HTML and structured data together."""
    name = "species-execution"
    directory, cached_data = cached_execution_listing(parent, identity)
    if directory:
        return directory, "reused"
    with tempfile.TemporaryDirectory(prefix=".species-execution-", dir=parent) as scratch:
        stage = Path(scratch) / "output"
        stage.mkdir()
        data = stage / "execution.json"
        if cached_data:
            os.link(cached_data, data)
        build(data, stage / "execution.html")
        if not all(existing_file(stage / name) for name in EXECUTION_LISTING_FILES):
            raise ValueError("The generated species execution listing is incomplete.")
        receipt = {"identity": identity, "artifacts": {
            filename: checksum(stage / filename) for filename in EXECUTION_LISTING_FILES}}
        (stage / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        directory = parent / name
        if directory.exists():
            directory = parent / f"{name}-regenerated-{Path(scratch).name.rsplit('-', 1)[-1]}"
        stage.rename(directory)
    return directory, "rerendered" if cached_data else "generated"


def build_species_execution(parent, scope, sources, export_options, engine, run_module):
    identity = execution_listing_identity(scope, sources)

    def build(data, html):
        if not data.exists():
            run_module(engine, "tools.export_species_execution", [*export_options, "--out", str(data)])
        validate_execution_listing(_json_file(data), scope)
        run_module(engine, "tools.render_species_execution", [str(data), str(html)])
        run_module(engine, "tools.render_species_execution",
                   [str(data), str(html.with_name("execution-inline.html")), "--preview"])
        if execution_listing_identity(scope, sources) != identity:
            raise ValueError("The species execution listing inputs changed during generation.")

    directory, status = execution_listing(parent, identity, build)
    return str(directory / "execution.html"), str(directory / "execution.json"), status


def newborn_execution_inputs(checkpoint, brains, impact, picks):
    inputs = {"checkpoint": checkpoint, "sampling": brains / "digest.json",
              "impact": impact / "summary.json"}
    for rank, group in picks.items():
        for plant in group:
            name = f"S{rank}/{plant}_trace.jsonl.gz"
            inputs[name] = impact / name
    return inputs


def link_execution_listing(index, listing):
    """Update a single generated navigation link, preserving the text of the review."""
    marker = "<!-- generated-species-execution -->"
    label = "[Species execution listing]"
    relative = os.path.relpath(listing, index.parent)
    raw = index.read_text()
    lines = raw.splitlines(keepends=True)
    link = f"{label}({relative}) {marker}\n"
    for offset, line in enumerate(lines):
        if marker in line:
            if line == link:
                return
            lines[offset] = link
            break
    else:
        lines[2:2] = [link, "\n"]
    with tempfile.NamedTemporaryFile("w", prefix=".execution-index-", dir=index.parent,
                                     delete=False) as staged:
        staged.write("".join(lines))
        temp = Path(staged.name)
    try:
        os.chmod(temp, index.stat().st_mode & 0o777)
        temp.replace(index)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("overview", "brains"))
    parser.add_argument("--run", type=Path)
    parser.add_argument("--snapshot-tick", type=int)
    parser.add_argument("--resident-impact", action="store_true", help="Include fixed-cohort resident impact")
    parser.add_argument("--dry-run", action="store_true", help="Verify provenance and show intended outputs")
    args = parser.parse_args()

    run, unit, pid, invocation = active_run() if args.run is None else (args.run.resolve(), None, None, None)
    overrides = run / "config_overrides.txt"
    if overrides.is_file() and overrides.read_text().strip():
        raise ValueError("The built-in replay tools do not restore per-run configuration overrides.")

    allowed = os.sched_getaffinity(0)
    affinity = sorted(allowed & {2, 3}) or sorted(allowed)[:2]
    os.sched_setaffinity(0, affinity)
    os.nice(max(0, 10 - os.nice(0)))
    binding, binding_hash = native_binding(run, pid)
    source = find_checkpoint(run, args.snapshot_tick)
    tick = int(source.name)
    source_hash = checksum(source)
    method = species_method()
    brain_binding = impact_binding(run, binding) if args.mode == "brains" else binding
    brain_binding_hash = checksum(brain_binding)
    expected_revision = slice_constant("SLICE_REVISION") if args.mode == "brains" else None
    step_limit = slice_step_limit() if args.mode == "brains" else None
    if args.resident_impact and args.mode != "brains":
        parser.error("--resident-impact is available with brains")
    target = run / "analysis" / source.name / "fine"
    publication = overview_publication_root(run, source.name)
    capability = """import pathlib,sys
binding=pathlib.Path(sys.argv[1])
sys.path.insert(0,str(binding.parent))
import _plantbraingrid as native
assert pathlib.Path(native.__file__).resolve()==binding
print("yes" if hasattr(native.Plant,"death_cause") else "no")
"""
    derived = instrumented_binding(run, binding)
    logs = target.parent / "logs"
    has_exact_logs = ((logs / "plant_events.parquet").is_file()
                      and log_attribution(logs) == EXACT)
    supports_deaths = has_exact_logs or bool(derived) or subprocess.check_output(
        [sys.executable, "-P", "-c", capability, str(binding)], text=True).splitlines()[-1] == "yes"
    attribution = EXACT if supports_deaths else LEGACY

    def overview_validator(directory, tick, method):
        return valid_overview(directory, tick, method, attribution)

    result = {"run": str(run), "service": unit, "invocation": invocation, "tick": tick,
              "checkpoint": str(source), "checkpoint_sha256": source_hash, "binding": str(binding),
              "binding_sha256": binding_hash, "affinity": affinity, "species_method": method}
    result["death_attribution"] = attribution
    if args.dry_run:
        overview = reusable(target / "report", overview_validator, tick, method) or target / "report"
        result["overview"] = str(overview / "overview.md")
        result["overview_publication_directory"] = str(publication)
        result.update(overview_figure_paths(overview))
        if args.mode == "brains":
            brains = reusable(target / "brains", valid_brains, tick, method) or target / "brains"
            result["brain_index"] = str(brains / "index.md")
            digest = _json_file(brains / "digest.json")
            current_impact = brains / "impact"
            if digest and "picks" in digest:
                current_impact = next((directory for directory in
                                       [current_impact, *sorted(brains.glob("impact-regenerated-*"))]
                                       if valid_impact(directory, digest["picks"], brain_binding_hash,
                                                       expected_revision, step_limit)), current_impact)
            result["impact_index"] = str(current_impact / "index.md")
            if digest and "picks" in digest:
                inputs = newborn_execution_inputs(source, brains, current_impact, digest["picks"])
                if all(existing_file(path) for path in inputs.values()):
                    identity = execution_listing_identity("selected-newborns", inputs)
                    directory, _ = cached_execution_listing(current_impact, identity)
                    if directory:
                        result["execution_listing"] = str(directory / "execution-inline.html")
                        result["execution_listing_full"] = str(directory / "execution.html")
                        result["execution_listing_status"] = "reused"
            result["brain_binding"] = str(brain_binding)
            result["brain_binding_sha256"] = brain_binding_hash
        print(json.dumps(result, indent=2))
        return

    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (binding.parent, ROOT / "src/python", ROOT))))
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "ARROW_NUM_THREADS"):
        env[var] = "1"

    def run_module(engine, module, options, *, capture_stdout=False):
        child_env = dict(env)
        child_env["PYTHONPATH"] = os.pathsep.join(map(str, (engine.parent, ROOT / "src/python", ROOT)))
        completed = subprocess.run(
            [sys.executable, "-P", "-c", BOOTSTRAP, str(engine), module, *options],
            cwd=ROOT, env=child_env, stdout=subprocess.PIPE if capture_stdout else sys.stderr,
            stderr=subprocess.PIPE if capture_stdout else None,
            text=capture_stdout, check=True,
        )
        if completed.stderr:
            print(completed.stderr, end="", file=sys.stderr)
        return completed.stdout

    def build(kind, output):
        if checksum(source) != source_hash or checksum(binding) != binding_hash:
            raise ValueError("The pinned checkpoint or native extension changed before analysis.")
        common = ["--snapshot-tick", str(tick), "--species-resolution", "fine"]
        if kind == "overview":
            module = "tools.generate_overview"
            options = ["--run", str(run), *common, "--output", str(output), "--skip-species-animation"]
        else:
            module = "plantbraingrid.brain_review"
            options = [str(run), *common, "--out", str(output)]
        engine = binding if kind == "overview" else brain_binding
        if kind == "brains" and checksum(engine) != brain_binding_hash:
            raise ValueError("The verified brain trace binding changed before analysis.")
        run_module(engine, module, options)
        if checksum(source) != source_hash:
            raise ValueError("The pinned checkpoint changed during analysis.")

    (run / "analysis").mkdir(exist_ok=True)
    with (run / "analysis" / ".on-demand.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        overview, status = publish_report("overview", target, tick, method,
                                          lambda out: build("overview", out),
                                          overview_validator=overview_validator)
        animation = None
        try:
            if checksum(source) != source_hash or checksum(binding) != binding_hash:
                raise ValueError("The pinned checkpoint or native extension changed before animation.")
            output = target / "animation" / SPECIES_ANIMATION
            messages = run_module(binding, "tools.species_animation", [
                str(run), "--until", str(tick), "--require-until", "--all-checkpoints", "--resolution", "fine",
                "--workers", "1", "--mp4-only", "--output", str(output),
            ], capture_stdout=True)
            print(messages, end="", file=sys.stderr)
            if checksum(source) != source_hash or checksum(binding) != binding_hash:
                raise ValueError("The pinned checkpoint or native extension changed during animation.")
            video = output.with_suffix(".mp4")
            if not existing_file(video):
                raise ValueError("The species animation did not produce an MP4 file.")
            animation = video
            if match := re.search(r"^Species animation: (generated|reused)$", messages, re.MULTILINE):
                result["species_animation_status"] = match[1]
        except subprocess.CalledProcessError as error:
            diagnostic = (error.stderr or "").strip().splitlines()
            result["species_animation_error"] = (diagnostic[-1] if diagnostic else
                                                 f"Species animation exited with status {error.returncode}.")
        except (OSError, ValueError) as error:
            result["species_animation_error"] = str(error)
        published = publish_workspace_overview(overview, publication, animation)
        result.update(overview=str(published / "overview.md"), overview_status=status)
        result.update(overview_figure_paths(published))
        if animation:
            result["species_animation"] = str(published / animation.name)
        if args.mode == "brains":
            try:
                brains, status = publish_report("brains", target, tick, method, lambda out: build("brains", out))
                picks = json.loads((brains / "digest.json").read_text())["picks"]
                impact_candidates = [brains / "impact", *sorted(brains.glob("impact-regenerated-*"))]
                impact = next((candidate for candidate in impact_candidates
                               if valid_impact(candidate, picks, brain_binding_hash, expected_revision, step_limit)), None)
                impact_mode = "reused"
                if impact is None:
                    raw = next((candidate for candidate in impact_candidates
                                if valid_impact_raw(candidate, picks, brain_binding_hash)), None)
                    impact_mode = "raw-reslice" if raw else "observed"
                    impact = brains / "impact"
                    if checksum(brains / "checkpoint") != source_hash or checksum(brain_binding) != brain_binding_hash:
                        raise ValueError("The cached checkpoint or verified trace binding has changed.")
                    with tempfile.TemporaryDirectory(prefix=".impact-", dir=brains) as scratch:
                        staged = Path(scratch) / "impact"
                        os.link(brains / "index.md", Path(scratch) / "index.md")
                        options = [str(run), "--impact-from", str(brains), "--out", str(staged)]
                        if raw:
                            options.extend(["--impact-raw-from", str(raw)])
                        run_module(brain_binding, "plantbraingrid.brain_review", options)
                        if not valid_impact(staged, picks, brain_binding_hash, expected_revision, step_limit):
                            raise ValueError("The generated brain impact evidence is incomplete.")
                        if impact.exists():
                            impact = brains / f"impact-regenerated-{Path(scratch).name.rsplit('-', 1)[-1]}"
                        staged.rename(impact)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                result["brain_error"] = str(error)
                print(json.dumps(result, indent=2))
                return 1
            result.update(brain_index=str(brains / "index.md"), brain_digest=str(brains / "digest.json"),
                          brains_status=status, impact_index=str(impact / "index.md"),
                          impact_summary=str(impact / "summary.json"), impact_status=impact_mode,
                          brain_binding=str(brain_binding),
                          brain_binding_sha256=brain_binding_hash)
            try:
                specimen_inputs = newborn_execution_inputs(source, brains, impact, picks)
                listing, data, listing_status = build_species_execution(
                    impact, "selected-newborns", specimen_inputs,
                    ["--brain-review", str(brains), "--impact", str(impact)], brain_binding, run_module)
                inline = Path(listing).with_name("execution-inline.html")
                link_execution_listing(impact / "index.md", inline)
                result.update(execution_listing=str(inline), execution_listing_full=listing,
                              execution_listing_data=data,
                              execution_listing_status=listing_status)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                result["execution_listing_error"] = str(error)
                print(json.dumps(result, indent=2))
                return 1
            if args.resident_impact:
                try:
                    result.update(resident_impact(run, target, tick, method, source, brain_binding, run_module))
                    population = Path(result["population_comparison"]).parent
                    population_inputs = {"checkpoint": source, "capture": population / "capture.json",
                                         "profiles": population / "profiles.ndjson.gz"}
                    listing, data, listing_status = build_species_execution(
                        population, "opening-residents", population_inputs,
                        ["--population", str(population)], brain_binding, run_module)
                    inline = Path(listing).with_name("execution-inline.html")
                    result.update(resident_execution_listing=str(inline), resident_execution_listing_full=listing,
                                  resident_execution_listing_data=data, resident_execution_listing_status=listing_status)
                except (OSError, ValueError, subprocess.CalledProcessError) as error:
                    result["resident_impact_error"] = str(error)
                    print(json.dumps(result, indent=2))
                    return 1
            analysis = brains / "analysis.md"
            if existing_file(analysis) and not re.search(r"\bTODO\b", analysis.read_text()):
                if local_links_exist(analysis):
                    result["written_analysis"] = str(analysis)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"PlantBrainGrid analysis: {error}")
