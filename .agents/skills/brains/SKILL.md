---
name: brains
description: Generate or reuse PlantBrainGrid brain traces and their matching fine-grained overview on one saved checkpoint, then interpret the traced execution in T3. Use for /brains or an explicit request for the standard brain review.
---

Have a `gpt-6.2-sol` subagent do all execution and evidence inspection. If already the designated Sol worker, run the helper directly from the PlantBrainGrid checkout:

```sh
venv/bin/python tools/run_analysis_skill.py brains
```

This also ensures the matching overview. If both skills were requested, run this once for both. Use `--run` and `--snapshot-tick` for an explicitly selected archive.

The helper's `impact_index` is the primary review context. Its `execution_listing` link shows the retained execution variants of the selected newborns, with observed instruction addresses and routing. An explicit resident comparison also returns `resident_execution_listing` for its opening population. Each displayed variant, instruction form, and arrow requires execution evidence from at least two distinct plants in the same species. Use the opening-resident listing for fuller coverage when available. A blank group can reflect insufficient shared evidence in the sampled cohort. A listing can be regenerated from its saved trace evidence without rerunning the simulation. Use it to identify consequential instructions and explain their actual instruction addresses, outcomes, and dependencies. Start with committed actions, realized mating, and their inputs. Treat charged failures, renewals, timing overhead and unresolved observations separately. For mating, check the same-tick search and emission, and read expired or redundant preferences in the separate mate audit. A criterion may be unused while its instruction remains relevant for an independent effect. Use the full probe index, raw ordered traces, and body or growth cards for selected drilldown. Preserve completed written analyses. The generated `analysis.md` scaffold is work material until it contains a real analysis.

For an explicit request to compare the checkpoint's living population, add `--resident-impact` to the same invocation. This uses the matching fine-resolution membership and the 1,000-tick archived replay window. Keep this resident cohort separate from the selected newborn sample. Use the on-disk resident capture when its checkpoint, cohort, native observer, archived validation and observation settings match. A new slice can take several minutes to recompute from the saved raw records. An unchanged invocation reuses the derived files, and a comparison-only change can reuse the current slice.

The listing consolidates independently shared instruction forms and transfers. A column can contain different paths from different plants in its family. To refresh both listings from the same checkpoint, use the helper with `--run RUN --snapshot-tick TICK --resident-impact`. To restyle a saved `execution_listing_data` or `resident_execution_listing_data`, run the renderer directly. Add `--preview` for an inline T3 version.

```sh
venv/bin/python -P tools/render_species_execution.py PATH/TO/execution.json PATH/TO/execution.html
```

To plot retained instructions by named resident group, use the comparison JSON from the helper's `population_comparison` field.

```sh
venv/bin/python -P tools/render_impact_heatmap.py PATH/TO/comparison.json PATH/TO/instruction-heatmap.html
```

For exact unique-step and instruction-address drilldowns, pass a matching detail file. `RESIDENT_DIR` is the directory containing `capture.json`, `profiles.ndjson.gz`, and the recorded raw-trace location. The extraction checks the resulting counts against the saved profiles. `--png` adds a static view.

```sh
venv/bin/python tools/extract_brain_impact_counts.py RESIDENT_DIR instruction-details.json
venv/bin/python -P tools/render_impact_heatmap.py RESIDENT_DIR/comparison.json instruction-heatmap.html --details instruction-details.json --png instruction-heatmap.png
```

This uses existing resident profiles without loading the simulation. Read the denominator in each view and distinguish the fraction of opening residents carrying an instruction from that instruction's share of attributed roles. Group numbers belong to the saved checkpoint.

Have Sol return verified T3 links to the impact index and matching overview, with selected evidence links and any completed written analysis. Distinguish retained causal chains from trace gaps, uncertain effects and potential hereditary contribution. A dynamic slice describes observed execution. It does not prove the result of removing code.
