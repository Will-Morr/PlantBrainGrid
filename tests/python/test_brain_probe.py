"""Tests for plantbraingrid.brain_probe (brain tracing and reverse engineering)."""

import json
import random

import pytest

pytestmark = pytest.mark.requires_bindings

P = 8  # program start (after the 8 registers)


def genome(code, size=1024):
    g = bytearray(size)
    g[P:P + len(code)] = bytes(code)
    return bytes(g)


# LOAD_IMM [0x70], 7 ; COPY [0x71] <- [0x70] ; PLACE_CELL SmallLeaf (+1,0) ; HALT
SIMPLE = genome([0x20, 0x70, 0x00, 7,
                 0x21, 0x71, 0x00, 0x70, 0x00,
                 0x60, 2, 1, 0,
                 0x01])


def test_trace_binding_has_full_steps():
    from plantbraingrid.brain_probe import sandbox
    sim, pid = sandbox(SIMPLE)
    sim.find_plant(pid).brain().enable_tracing(True)
    sim.advance_tick()
    t = sim.find_plant(pid).brain().last_trace()
    assert t["start_ip"] == P and t["halted"] and t["end_ip"] == P + 14
    load, copy, place, halt = t["steps"]
    assert load["args"] == bytes([0x70, 0x00, 7])
    assert load["writes"] == [(0x70, 0, 7)]
    assert copy["reads"] == [(0x70, 7)] and copy["writes"] == [(0x71, 0, 7)]
    assert place["action"] == 0 and halt["action"] is None
    assert t["actions"] == [{"type": "PlaceCell", "position": (33, 32), "cell_type": 2}]


def test_probe_reports_execution_memory_and_actions():
    from plantbraingrid.brain_probe import format_report, probe, sandbox
    sim, pid = sandbox(SIMPLE)
    r = probe(sim, pid, ticks=3)

    assert [t["tick"] for t in r["ticks"]] == [0, 1, 2]
    t0 = r["ticks"][0]
    assert t0["instructions"] == 4 and t0["halted"] and t0["changed_writes"] == 2
    # Later ticks run NOPs up to 0x70, whose value 7 (written as data) executes
    # as RET with an empty call stack. That resumes at the start of the code
    # (address 8, skipping the registers), and the program runs again:
    # 90 NOPs + RET + 4 instructions
    t1 = r["ticks"][1]
    assert (t1["start_ip"], t1["end_ip"], t1["instructions"]) == (P + 14, P + 14, 95)

    live = {e["ip"]: e for e in r["live_code"]}
    assert live[P]["instruction"] == "LOAD_IMM [0x0070], 7"
    assert live[P]["writes"] == {"0x0070": "7*3"}
    assert live[0x70]["instruction"] == "RET"
    assert {"from": 0x70, "to": P, "count": 2, "kind": "return"} in r["control_flow"]

    mem = {m["addr"]: m for m in r["memory"]}
    assert mem[0x70]["writes"] == 3 and mem[0x70]["changed"] == 1
    assert mem[0x70]["kind"] == "CODE"  # written as data, executed as code
    assert mem[0x71]["kind"] == "data"
    assert {(d["addr"], d["old"], d["new"]) for d in r["memory_diff"]} == {(0x70, 0, 7), (0x71, 0, 7)}

    (act,) = r["actions"]
    assert act["action"] == "PlaceCell SmallLeaf (+1,+0)"
    assert act["source_ip"] == P + 9
    assert act["outcomes"] == {"placed": 1, "already there": 2}

    json.dumps(r)  # the report is JSON-serializable
    text = format_report(r)
    assert "PlaceCell SmallLeaf (+1,+0)" in text and "LOAD_IMM [0x0070], 7" in text


def test_probe_flags_self_modifying_code_and_branches():
    from plantbraingrid.brain_probe import probe, sandbox
    # 0x08 LOAD_IMM [0x14], 0  -> rewrites PLACE_CELL's dx operand at 0x14
    # 0x0C JUMP_IF_ZERO [0x14], 0x0012 (taken: the byte is now 0)
    # 0x11 HALT (skipped)
    # 0x12 PLACE_CELL SmallLeaf (dx, 1) ; HALT
    g = genome([0x20, 0x14, 0x00, 0,
                0x04, 0x14, 0x00, 0x12, 0x00,
                0x01,
                0x60, 2, 5, 1,
                0x01])
    sim, pid = sandbox(g)
    r = probe(sim, pid, ticks=1)
    live = {e["ip"]: e for e in r["live_code"]}
    assert live[0x0C]["taken"] == 1 and live[0x0C]["fell_through"] == 0
    assert 0x11 not in live
    assert live[0x12]["self_modified"] == ["0x0014"]
    assert live[0x12]["instruction"] == "PLACE_CELL SmallLeaf, (+0,+1)"
    mem = {m["addr"]: m for m in r["memory"]}
    assert mem[0x14]["kind"] == "CODE"
    assert r["actions"][0]["outcomes"] == {"placed": 1}


def test_tracing_does_not_change_results():
    from plantbraingrid.brain_probe import probe, sandbox
    g = random.Random(5).randbytes(1024)
    a, pa = sandbox(g)
    b, pb = sandbox(g)
    probe(a, pa, ticks=10)  # stops early if the plant dies
    assert a.world().tick() > 0
    while b.world().tick() < a.world().tick():
        b.advance_tick()
    assert a.state_hash() == b.state_hash()


def test_species_census_groups_genomes():
    import _plantbraingrid as pbg
    from plantbraingrid.brain_probe import species_census
    rng = random.Random(1)
    a, b = rng.randbytes(1024), rng.randbytes(1024)
    sim = pbg.Simulation(128, 128, 3)
    for i in range(20):
        mutant = bytearray(a)
        mutant[100 + i] ^= 0xFF  # a few bytes apart: same species
        sim.add_plant(pbg.GridCoord(4 + 5 * i, 10), list(mutant))
    for i in range(12):
        mutant = bytearray(b)
        mutant[300 + i] ^= 0xFF
        sim.add_plant(pbg.GridCoord(4 + 5 * i, 40), list(mutant))
    census = species_census(sim)
    assert [s["size"] for s in census] == [20, 12]
    assert census[0]["_minor_plants"] == 0
    assert census[0]["representative_pos"][1] == 10
    assert census[1]["cells_per_plant"] == {"Primary": 1.0}


def test_census_matches_overview_species():
    """brain_probe and generate_overview share one species definition."""
    import numpy as np
    from plantbraingrid.species import cluster_species, species_labels
    rng = np.random.default_rng(0)
    root = rng.integers(0, 256, 1024, dtype=np.uint8)
    parts = []
    for n in (60, 40, 25):
        f = root.copy()
        redo = rng.random(1024) > 0.3
        f[redo] = rng.integers(0, 256, redo.sum(), dtype=np.uint8)
        g = np.repeat(f[None], n, axis=0)
        redo = rng.random(g.shape) > 0.5
        g[redo] = rng.integers(0, 256, redo.sum(), dtype=np.uint8)
        parts.append(g)
    G = np.concatenate(parts)
    labels, info = species_labels(G)
    assert (labels == cluster_species(G, None, 10)[0]).all()
    assert info["species"] == 3
    # Sampled path: every plant still gets the lineage it came from
    sampled, _ = species_labels(G, max_plants=80)
    assert (sampled >= 0).all()
    truth = np.repeat([0, 1, 2], [60, 40, 25])
    for t in range(3):
        assert len(set(sampled[truth == t].tolist())) == 1


def test_cli_species_probe_and_disasm(tmp_path, capsys):
    import _plantbraingrid as pbg
    from plantbraingrid.brain_probe import main
    sim = pbg.Simulation(64, 64, 3)
    for i in range(4):
        p = sim.add_plant(pbg.GridCoord(10 + 5 * i, 20), list(SIMPLE))
        p.resources().energy = 500.0
        p.resources().water = 500.0  # else the primary's water upkeep kills it in tick 0
    run = tmp_path / "run" / "sim_backup"
    run.mkdir(parents=True)
    sim.save_state(str(run / "0000000000000000"))

    main(["species", str(tmp_path / "run")])
    assert "4 living plants; 1 species, 0 plants in none" in capsys.readouterr().out

    main(["probe", str(tmp_path / "run"), "--ticks", "2", "--json"])
    r = json.loads(capsys.readouterr().out)
    assert r["species"]["size"] == 4 and len(r["ticks"]) == 2

    main(["probe", str(tmp_path / "run"), "--at", "25,20", "--ticks", "1", "--isolate", "2"])
    out = capsys.readouterr().out
    assert "Isolated: removed 3 plants" in out and "== Live code ==" in out

    main(["disasm", "--genome", "hex:" + SIMPLE[:22].hex(), "--from", "8", "--count", "4"])
    assert "PLACE_CELL SmallLeaf, (+1,+0)" in capsys.readouterr().out


def test_brain_viewer_show_trace():
    from plantbraingrid.brain_probe import sandbox
    from plantbraingrid.brain_viewer import BrainViewer
    sim, pid = sandbox(SIMPLE)
    brain = sim.find_plant(pid).brain()
    brain.enable_tracing(True)
    sim.advance_tick()
    text = BrainViewer(brain).show_trace(brain.last_trace())
    assert "4 instructions" in text and "halted" in text
    assert "LOAD_IMM [0x0070], 7   -> [0x0070]=7" in text


def test_examples_assemble_and_grow():
    from plantbraingrid.brain_probe import load_genome, probe, sandbox
    import glob
    import os
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    for path in sorted(glob.glob(os.path.join(root, "examples", "*.asm"))):
        sim, pid = sandbox(load_genome(path), energy=100, water=100, nutrients=50)
        r = probe(sim, pid, ticks=40)
        assert r.get("alive_end"), path
        assert r["cells_end"] > 1, path
        for a in r["actions"]:
            if a["action"].startswith("PlaceCell"):
                assert set(a["outcomes"]) <= {"placed"}, (path, a)


def test_body_rendering(tmp_path, capsys):
    pytest.importorskip("matplotlib")
    from plantbraingrid.body_render import economics, layout_of, render_card, render_gallery
    from plantbraingrid.brain_probe import load_genome, main, probe, sandbox
    import os
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    asm = os.path.join(root, "examples", "simple_leaf_grower.asm")

    sim, pid = sandbox(load_genome(asm), energy=100, water=100, nutrients=50)
    r = probe(sim, pid, ticks=30)
    # Start plus one entry per placed cell
    assert [len(lay) for _, lay in r["body_history"]] == [0, 1, 2, 3, 4]
    plant = sim.find_plant(pid)
    layout = layout_of(plant)
    assert sorted((n, dx, dy) for n, dx, dy, _ in layout) == [
        ("FiberRoot", 0, 1), ("SmallLeaf", -1, 0), ("SmallLeaf", 0, -1), ("SmallLeaf", 1, 0)]
    econ = economics(layout)
    import _plantbraingrid as pbg
    assert econ["build"][0] == 38.0
    assert econ["income"][0] == pytest.approx(3 * pbg.get_config().small_leaf_energy_rate)
    assert os.path.getsize(render_card(layout, str(tmp_path / "c.png"), sim=sim, plant=plant))
    assert os.path.getsize(render_gallery([("a", layout), ("b", [])], str(tmp_path / "g.png")))

    out = tmp_path / "body.png"
    main(["body", "--genome", asm, "--energy", "100", "--water", "100", "--nutrients", "50",
          "--ticks", "30", "-o", str(out)])
    text = capsys.readouterr().out
    assert "5 cells: 3 SmallLeaf, 1 FiberRoot" in text
    assert out.exists() and (tmp_path / "body_growth.png").exists()
