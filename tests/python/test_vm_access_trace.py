"""Native VM tracing observes ordered access without amending execution."""

import _plantbraingrid as pbg


def run(program, setup=(), *, detailed=True):
    genome = [0] * 1024
    genome[8:8 + len(program)] = program
    for address, byte in setup:
        genome[address] = byte
    sim = pbg.Simulation(20, 20, 64)
    sim.set_thread_count(1)
    plant = sim.add_plant(pbg.GridCoord(8, 8), genome)
    resources = plant.resources()
    resources.energy = resources.water = resources.nutrients = 100
    brain = plant.brain()
    brain.enable_tracing(True, detailed=detailed)
    sim.advance_tick()
    return brain.last_trace()


def test_overlapping_code_write_records_future_fetch_and_unchanged_write():
    trace = run([0x20, 12, 0, 0xC0, 0, 5, 0, 1, 1], [(5, 1)])
    assert trace["world_tick"] == 1
    write, alias, halt = trace["steps"]
    assert write["accesses"] == [
        ("opcode", 8, 0x20, 0x20), ("operand", 9, 12, 12),
        ("operand", 10, 0, 0), ("operand", 11, 0xC0, 0xC0),
        ("resolve", 12, 0, 0), ("write", 12, 0, 0xC0),
    ]
    assert alias["raw_opcode"] == 0xC0
    assert alias["opcode"] == 0x20
    assert alias["accesses"][-1] == ("write", 5, 1, 1)
    assert halt["opcode"] == 1 and trace["halted"]


def test_last_alias_branch_to_fallthrough_and_return_stack_are_explicit():
    trace = run([
        0x20, 3, 0x80, 55,         # load r3
        0x05, 0, 0xC0, 54, 18, 0, # JUMP_IF_NEQ to its fall-through IP
        0x06, 30, 0,              # CALL
        0x07,                     # empty RET (starts the call again)
    ], [(30, 0x07)])
    branch = trace["steps"][1]
    assert branch["branch_taken"] is True
    assert branch["next_ip"] == 18
    assert branch["accesses"][-2:] == [("resolve", 0xC000, 3, 3), ("read", 3, 55, 55)]
    assert trace["steps"][2]["accesses"][-1] == ("stack_push", 21, 0, 1)
    assert trace["steps"][3]["accesses"][-1] == ("stack_pop", 21, 1, 0)
    assert trace["steps"][4]["accesses"][-1] == ("stack_pop", 8, 0, 0)
    assert trace["hit_instruction_limit"]


def test_randomize_accesses_cover_wrapped_addresses_and_rng_order():
    trace = run([0x31, 0xFC, 0x03, 9, 1])
    ops = trace["steps"][0]["accesses"]
    assert [a[1] for a in ops if a[0] == "write"] == [1020, 1021, 1022, 1023, 0, 1, 2, 3, 4]
    assert [i for i, a in enumerate(ops) if a[0] == "random_draw"] == [5, 14]


def test_wrap_fetch_and_basic_trace_contract():
    program = [0x02, 0xFF, 0x03, 0x00, 0, 0, 0x01]
    trace = run(program, [(1023, 0x20)])
    # The jump reaches the last byte, then the write's operands wrap to code
    # start (8), with no accidental fetch through the register range.
    assert [a[1] for a in trace["steps"][1]["accesses"][:4]] == [1023, 8, 9, 10]
    basic = run([0x80, 64, 10, 1], detailed=False)
    assert basic["steps"][0]["criterion"] == 0
    assert basic["mate_criteria"] == [(0, 10, 0, 0)]
    assert basic["selected_mate_id"] == 0
    assert "accesses" not in basic["steps"][0]
