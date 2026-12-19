# Frozen dynres14 VM trace observer

The patch adds ordered VM accesses and indexed action outcomes to the frozen
dynres14 native source. It applies only to the archived release. The ordinary
source build, saved-state format, and live service keep their own versions.

From the repository root, build into a new directory using the archived run:

```sh
nice -n 10 taskset -c 2,3 venv/bin/python tools/build_vm_trace_observer.py \
  runs/20261217_102422_dynres14_350_s64 --out /tmp/dynres14-observer
```

The builder needs CMake, a C++ compiler, Python 3.12 with its development
headers, GNU patch, and pybind11. CMake can find an installed pybind11 or
fetch its pinned version. An existing source checkout can be supplied with
`--pybind-source`. The default destination is the run's
`analysis/runtime/vm-access-trace-v2` directory. Use a new `--out` directory
when verifying a run that already has an observer.

It verifies the frozen source archive, checkpoint, baseline native module,
and patch SHA-256 before compiling. The source archive is unpacked in
temporary storage. The output is published only after archived, basic-traced
and detailed-traced executions reproduce 257 pinned full-state hashes.
`manifest.json` identifies the exact inputs and derived native binary.
The original archived binary, checkpoint, and observer remain in place.

Detailed mode records ordered opcode and operand fetches, reads, writes,
address resolution, stack operations, and RNG draws for each executed VM
instruction. Each queued action has a processing result, separate from the
action request and subsequent environmental changes. A terminal trace is
available in the death callback when the VM ran on that tick. Analysis should
check the trace's world tick and keep terminal and rejected outcomes explicit.

The standalone `tests/test_dynres14_mate_rejection.cpp` fixture checks the
frozen release's fatal seed-shortfall rule. Build `plantbraingrid_core` with
CMake from the extracted dynres14 archive or its patched observer source,
then compile against that source's headers and static library:

```sh
c++ -std=c++20 -I"$dynres14_source/src" \
  tools/observers/tests/test_dynres14_mate_rejection.cpp \
  "$dynres14_build/libplantbraingrid_core.a" -pthread -o /tmp/dynres14-mate-rejection
/tmp/dynres14-mate-rejection
```

The normal C++ test suite covers mate preference timing and viability rules
shared with the developer build. The frozen release charges the full launch
request, while the clean developer build can clamp costs to available stocks.
