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
