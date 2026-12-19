from pathlib import Path

import pytest

from tools import run_analysis_skill as skill


def build(data, html):
    if not data.exists():
        data.write_text("{}\n")
    html.write_text("<!doctype html><title>execution</title>\n")
    html.with_name("execution-inline.html").write_text(html.read_text())


def test_listing_reuses_only_complete_matching_inputs(tmp_path):
    first = {"scope": "sampled", "inputs": {"raw": "old"}, "tools": {"export": "foo"}}
    original, status = skill.execution_listing(tmp_path, first, build)
    assert status == "generated"

    def no_build(*_):
        pytest.fail("Unchanged inputs should use the listing cache")

    assert skill.execution_listing(tmp_path, first, no_build) == (original, "reused")
    newer = first | {"inputs": {"raw": "new"}}
    fresh, status = skill.execution_listing(tmp_path, newer, build)
    assert fresh != original
    assert original.is_dir()
    assert status == "generated"
    (fresh / "execution.html").unlink()
    complete, status = skill.execution_listing(tmp_path, newer, build)
    assert complete not in (fresh, original)
    assert status == "rerendered"
    assert (complete / "execution.json").samefile(fresh / "execution.json")


def test_renderer_changes_reuse_the_compiled_program_listing(tmp_path):
    old = {"inputs": {"raw": "abc"}, "tools": {"render_species_execution.py": "v1",
                                            "export_species_execution.py": "v1"}}
    original, _ = skill.execution_listing(tmp_path, old, build)
    revised = old | {"tools": old["tools"] | {"render_species_execution.py": "v2"}}

    def render_only(data, html):
        assert data.samefile(original / "execution.json")
        html.write_text("<html>new appearance</html>")
        html.with_name("execution-inline.html").write_text("<html>short</html>")

    updated, status = skill.execution_listing(tmp_path, revised, render_only)
    assert status == "rerendered" and updated != original


def test_partial_listing_is_never_published(tmp_path):
    with pytest.raises(ValueError, match="incomplete"):
        skill.execution_listing(tmp_path, {"scope": "sampled"},
                                lambda data, html: data.write_text("{}"))
    assert not list(tmp_path.iterdir())


def test_link_is_idempotent_and_preserves_review_text(tmp_path):
    index = tmp_path / "index.md"
    content = "# Impact\n\nThe written review.\n"
    index.write_text(content)
    for name in ("first", "second"):
        folder = tmp_path / name
        folder.mkdir()
        listing = folder / "execution.html"
        listing.write_text("view")
        skill.link_execution_listing(index, listing)
        once = index.read_text()
        skill.link_execution_listing(index, listing)
        assert index.read_text() == once
        assert once.count("generated-species-execution") == 1
        assert "The written review." in once
        assert skill.local_links_exist(index)
    assert "first/execution.html" not in index.read_text()



def test_runner_exports_saved_evidence_and_reuses_finished_artifact(tmp_path):
    source = tmp_path / "observation.json"
    source.write_text("{}")
    calls = []

    def run(engine, module, arguments):
        calls.append((engine, module, arguments))
        if module.endswith("export_species_execution"):
            assert arguments[:2] == ["--population", str(tmp_path)]
            assert arguments[-2] == "--out"
            Path(arguments[-1]).write_text('{"format":"species-execution-v2","mode":"opening-residents","groups":{}}')
        else:
            assert module.endswith("render_species_execution")
            assert Path(arguments[0]).is_file()
            Path(arguments[1]).write_text("<html>test</html>")

    inputs = {"archived": source}
    options = ["--population", str(tmp_path)]
    listing, data, outcome = skill.build_species_execution(
        tmp_path, "opening-residents", inputs, options, "verified", run)
    assert outcome == "generated" and len(calls) == 3
    assert skill.build_species_execution(tmp_path, "opening-residents", inputs, options,
                                         "verified", run) == (listing, data, "reused")
    assert len(calls) == 3


def test_tampered_execution_data_is_not_reused(tmp_path):
    identity = {"scope": "sampled"}
    original, _ = skill.execution_listing(tmp_path, identity, build)
    (original / "execution.json").write_text('{"tampered": true}')
    fresh, status = skill.execution_listing(tmp_path, identity, build)
    assert fresh != original and status == "generated"
    assert (fresh / "execution.json").read_text() == "{}\n"


@pytest.mark.parametrize("bad", ["variant", "instruction", "flow", "endpoint"])
def test_listing_publication_rejects_unsupported_cohort_evidence(bad):
    flow = {"carriers": 2, "target_key": "form"}
    row = {"key": "form", "carriers": 2, "retained": 4, "flows": [flow]}
    variant = {"member_ids": [101, 102], "carriers": 2, "rows": [row]}
    dataset = {"format": skill.EXECUTION_LISTING_FORMAT, "mode": "opening-residents",
               "groups": {"S1": {"residents": 5, "variants": [variant]}}}
    skill.validate_execution_listing(dataset, "opening-residents")
    if bad == "variant":
        variant["member_ids"] = [101, 101]
    elif bad == "instruction":
        row["carriers"] = 1
    elif bad == "flow":
        flow["carriers"] = 1
    else:
        flow["target_key"] = "absent"
    with pytest.raises(ValueError, match="unsupported"):
        skill.validate_execution_listing(dataset, "opening-residents")
