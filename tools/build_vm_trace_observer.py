#!/usr/bin/env python3
"""Build and verify the ordered VM observer against the frozen dynres14 release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ARCHIVE = "PlantBrainGrid-dynres14-source.tar.gz"
ARCHIVE_SHA256 = "bfe25634375594f1c578ca190a5448927f8d1d04cb226c4ede3c5a2d2fdd73e7"
BASELINE_SHA256 = "262e7e48b1f4c809445fa462331043399ebcff47d714c54fc20321e32f6f6953"
PATCH_SHA256 = "b88dadcb23480af880e244f0d1d58eaa69aef189dfc69c7f2cd32b651f28d180"
CHECKPOINT = 8_750_000
CHECKPOINT_SHA256 = "4deebcb6d7b98f65b03bc3edf2f8f2031cdf13171c5f2e0d76b7b7692dbc03d0"
BOUNDARIES = 257
HISTORY_SHA256 = "49c1b22ca35d03147ed0832c566b7eb2739f965bcc3396bee8679abdeb02b7c6"
VERIFY = """\
from pathlib import Path
import sys
import _plantbraingrid as native
module, checkpoint, mode, boundaries = sys.argv[1:]
assert Path(native.__file__).resolve() == Path(module).resolve()
sim = native.Simulation(1, 1, 0)
sim.set_thread_count(2)
sim.load_state(checkpoint)
assert sim.tick() == 8750000
if mode in {'basic', 'full'}:
    for plant in sim.plants():
        plant.brain().enable_tracing(True, detailed=mode == 'full')
for index in range(int(boundaries)):
    print(sim.tick(), sim.state_hash())
    if index + 1 < int(boundaries):
        sim.advance_tick()
"""


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_sha(path, expected):
    if file_sha(path) != expected:
        raise ValueError(f"Unexpected SHA-256 for {path}")


def native_module(directory):
    matches = list(directory.glob("_plantbraingrid*.so"))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one native module in {directory}")
    return matches[0]


def build(run, destination, jobs, pybind_source):
    archive = run / "archive" / ARCHIVE
    baseline = native_module(run / "sim_build")
    patch = Path(__file__).with_name("observers") / "vm-access-trace-v2.patch"
    checkpoint = run / "sim_backup" / f"{CHECKPOINT:016d}"
    for path, sha in (
        (archive, ARCHIVE_SHA256), (baseline, BASELINE_SHA256),
        (patch, PATCH_SHA256), (checkpoint, CHECKPOINT_SHA256),
    ):
        verify_sha(path, sha)
    if (run / "config_overrides.txt").is_file():
        raise ValueError("Expected the original dynres14 run without config_overrides.txt")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".vm-observer-") as temp:
        work = Path(temp)
        with tarfile.open(archive) as source_tar:
            source_tar.extractall(work, filter="data")
        source = work / "PlantBrainGrid-dynres14"
        build_dir = work / "build"
        output = work / "output"
        output.mkdir()
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", str(patch)],
                       cwd=source, check=True)
        configure = [
            "cmake", "-S", str(source), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_TESTS=OFF", "-DBUILD_BENCH=OFF", f"-DPython3_EXECUTABLE={sys.executable}",
        ]
        if pybind_source:
            configure.append(f"-DFETCHCONTENT_SOURCE_DIR_PYBIND11={pybind_source}")
        log_path = output / "build.log"
        try:
            with log_path.open("w") as log:
                subprocess.run(configure, stdout=log, stderr=subprocess.STDOUT, check=True)
                subprocess.run(["cmake", "--build", str(build_dir), "--parallel", str(jobs),
                                "--target", "_plantbraingrid"], stdout=log, stderr=subprocess.STDOUT,
                               check=True)
        except subprocess.CalledProcessError:
            print("\n".join(log_path.read_text().splitlines()[-25:]), file=sys.stderr)
            raise
        module = native_module(build_dir)
        verification = {}
        (output / "verify.py").write_text(VERIFY)
        for mode, binding in (("archived", baseline), ("basic", module), ("full", module)):
            trace = output / f"{mode}.txt"
            env = dict(os.environ, PYTHONPATH=str(binding.parent))
            with trace.open("wb") as stream:
                subprocess.run([sys.executable, str(output / "verify.py"), str(binding),
                                str(checkpoint), mode, str(BOUNDARIES)],
                               cwd=work, env=env, stdout=stream, check=True)
            verify_sha(trace, HISTORY_SHA256)
            verification[mode] = file_sha(trace)
        (output / "sim_build").mkdir()
        shutil.copy2(module, output / "sim_build" / module.name)
        shutil.copy2(patch, output / "instrumentation.patch")
        manifest = {
            "baseline_sha256": BASELINE_SHA256,
            "instrumented_sha256": file_sha(module),
            "source_archive": ARCHIVE,
            "source_archive_sha256": ARCHIVE_SHA256,
            "patch_sha256": PATCH_SHA256,
            "validation": verification,
            "validation_checkpoint": CHECKPOINT,
            "validation_checkpoint_sha256": CHECKPOINT_SHA256,
            "validation_boundaries": BOUNDARIES,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        if destination.exists():
            raise FileExistsError(destination)
        output.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--out", type=Path, help="New output directory, defaults to the run's observer runtime")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--pybind-source", type=Path, help="Optional existing pybind11 source checkout")
    args = parser.parse_args()
    run = args.run.resolve()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    out = (args.out or run / "analysis/runtime/vm-access-trace-v2").resolve()
    if out.exists():
        parser.error(f"output already exists: {out}")
    try:
        build(run, out, args.jobs, args.pybind_source.resolve() if args.pybind_source else None)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(out)


if __name__ == "__main__":
    main()
