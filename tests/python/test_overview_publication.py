import json
from pathlib import Path
import subprocess
import sys

from tools import run_analysis_skill as skill


def test_publishes_real_workspace_files_from_symlinked_cache(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    run = workspace / "runs" / "run"
    run.mkdir(parents=True)
    external = tmp_path / "archive"
    (external / "report" / "images").mkdir(parents=True)
    (external / "report" / "images" / "plot.png").write_bytes(b"plot")
    overview = "# Overview\n\n![Plot](images/plot.png)\n"
    (external / "report" / "overview.md").write_text(overview)
    animation = external / "species-animation.mp4"
    animation.write_bytes(b"original video")
    (run / "analysis").symlink_to(external, target_is_directory=True)
    source = run / "analysis" / "report"
    monkeypatch.setattr(skill, "ROOT", workspace)
    publication = skill.overview_publication_root(run, "0000000000000123")

    first = skill.publish_workspace_overview(source, publication, animation)
    report = first / "overview.md"
    assert skill.SPECIES_ANIMATION_LINK in report.read_text()
    assert skill.local_links_exist(report)
    for path in (report, first / "images" / "plot.png", first / animation.name):
        assert path.resolve() == path
        assert path.is_relative_to(workspace)
    assert (source / "overview.md").read_text() == overview
    assert skill.publish_workspace_overview(source, publication, animation) == first

    animation.write_bytes(b"updated video")
    second = skill.publish_workspace_overview(source, publication, animation)
    assert second != first
    assert (first / animation.name).read_bytes() == b"original video"
    assert (second / animation.name).read_bytes() == b"updated video"


def test_publishes_report_when_movie_is_unavailable(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    report_text = f"# Overview\n\n{skill.SPECIES_ANIMATION_LINK}\n\nText.\n"
    (source / "overview.md").write_text(report_text)

    result = skill.publish_workspace_overview(source, tmp_path / "published")
    assert skill.SPECIES_ANIMATION_LINK not in (result / "overview.md").read_text()
    assert (source / "overview.md").read_text() == report_text


def test_runner_publishes_movies_for_new_and_reused_overviews(tmp_path, monkeypatch, capsys):
    run = tmp_path / "runs" / "run"
    run.mkdir(parents=True)
    pin = run / "0000000000000123"
    pin.write_bytes(b"checkpoint")
    binding = run / "frozen.so"
    binding.write_bytes(b"native")
    monkeypatch.setattr(sys, "argv", ["run_analysis_skill.py", "overview", "--run", str(run)])
    monkeypatch.setattr(skill, "ROOT", tmp_path)
    monkeypatch.setattr(skill.os, "sched_setaffinity", lambda *args: None)
    monkeypatch.setattr(skill.os, "nice", lambda *args: 0)
    monkeypatch.setattr(skill, "native_binding", lambda *args: (binding, skill.checksum(binding)))
    monkeypatch.setattr(skill, "instrumented_binding", lambda *args: binding)
    monkeypatch.setattr(skill, "find_checkpoint", lambda *args: pin)
    monkeypatch.setattr(skill, "species_method", lambda: "fine-test")
    monkeypatch.setattr(skill, "valid_overview",
                        lambda directory, *args: (directory / "overview.md").is_file())
    invocations = []

    def run_module(arguments, **kwargs):
        assert str(binding) in arguments
        output = Path(arguments[arguments.index("--output") + 1])
        if "tools.generate_overview" in arguments:
            invocations.append("report")
            assert "--skip-species-animation" in arguments
            output.mkdir()
            (output / "overview.md").write_text("# Overview\n")
            return subprocess.CompletedProcess(arguments, 0)

        invocations.append("movie")
        assert "tools.species_animation" in arguments
        assert arguments[arguments.index("--until") + 1] == "123"
        assert "--all-checkpoints" in arguments and "--require-until" in arguments
        if invocations.count("movie") == 3:
            raise subprocess.CalledProcessError(1, arguments, stderr="The last checkpoint is missing.\n")
        video = output.with_suffix(".mp4")
        if video.is_file():
            return subprocess.CompletedProcess(arguments, 0, stdout="Species animation: reused\n")
        video.parent.mkdir(parents=True)
        video.write_bytes(b"movie")
        return subprocess.CompletedProcess(arguments, 0, stdout="Species animation: generated\n")

    monkeypatch.setattr(skill.subprocess, "run", run_module)

    skill.main()
    first = json.loads(capsys.readouterr().out)
    assert first["overview_status"] == first["species_animation_status"] == "generated"
    skill.main()
    second = json.loads(capsys.readouterr().out)
    assert second["overview_status"] == second["species_animation_status"] == "reused"
    assert second["overview"] == first["overview"]
    assert second["species_animation"] == first["species_animation"]

    skill.main()
    fallback = json.loads(capsys.readouterr().out)
    assert fallback["species_animation_error"] == "The last checkpoint is missing."
    assert "species_animation" not in fallback
    assert Path(fallback["overview"]).is_file()
    assert Path(first["species_animation"]).is_file()
    assert invocations == ["report", "movie", "movie", "movie"]
