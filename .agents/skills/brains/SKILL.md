---
name: brains
description: Generate or reuse PlantBrainGrid brain traces and their matching fine-grained overview on one saved checkpoint, then interpret the traced execution in T3. Use for /brains or an explicit request for the standard brain review.
---

Have a `gpt-6.2-sol` subagent do all execution and evidence inspection. If already the designated Sol worker, run the helper directly from the PlantBrainGrid checkout:

```sh
venv/bin/python tools/run_analysis_skill.py brains
```

This also ensures the matching overview. If both skills were requested, run this once for both. Use `--run` and `--snapshot-tick` for an explicitly selected archive.

The helper's `impact_index` is the primary review context. Use it to identify consequential instructions and explain their actual instruction addresses, outcomes, and dependencies. Start with committed actions, realized mating, and their inputs. Treat charged failures, renewals, timing overhead and unresolved observations separately. For mating, check the same-tick search and emission, and read expired or redundant preferences in the separate mate audit. A criterion may be unused while its instruction remains relevant for an independent effect. Use the full probe index, raw ordered traces, and body or growth cards for selected drilldown. Preserve completed written analyses. The generated `analysis.md` scaffold is work material until it contains a real analysis.

For an explicit request to compare the checkpoint's living population, add `--resident-impact` to the same invocation. This uses the matching fine-resolution membership and the 1,000-tick archived replay window. Keep this resident cohort separate from the selected newborn sample. Use the on-disk resident capture when its checkpoint, cohort, native observer, archived validation and observation settings match. A new slice can take several minutes to recompute from the saved raw records. An unchanged invocation reuses the derived files, and a comparison-only change can reuse the current slice.

Have Sol return verified T3 links to the impact index and matching overview, with selected evidence links and any completed written analysis. Distinguish retained causal chains from trace gaps, uncertain effects and potential hereditary contribution. A dynamic slice describes observed execution. It does not prove the result of removing code.
