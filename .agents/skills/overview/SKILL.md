---
name: overview
description: Generate or reuse the fine-grained PlantBrainGrid overview at the active run's newest saved checkpoint and interpret it in T3. Use for /overview or an explicit request for this run report.
---

Have a `gpt-6.2-sol` subagent do all execution and evidence inspection. If already the designated Sol worker, run the helper directly from the PlantBrainGrid checkout:

```sh
venv/bin/python tools/run_analysis_skill.py overview
```

Use `brains` instead if both skills were requested in this user turn. That single invocation pins one checkpoint and ensures its overview before its brain review. The helper also accepts an explicit `--run` and `--snapshot-tick` when the user requests a particular archive.

Have Sol return the JSON links and quantitative evidence from the output, pinned checkpoint and available replay logs. The parent first displays the local Markdown report, the `species_animation` MP4 and useful figures as clickable T3 file links, then provides its own interpretation automatically. Use the published JSON paths so T3 can open the files even when the run's analysis cache is stored elsewhere. Distinguish the saved snapshot, replay observations and live progress. Leave existing written reports intact and report any concrete verification blocker, including any `species_animation_error`.

The helper also publishes a cached species animation by default, including when it reuses a report. The animation follows the fine species assignments and lineage colors through the pinned checkpoint, drawing every available matching saved checkpoint. The overview links to the adjacent MP4.

The tree of life uses all available checkpoint observations through the pin, including verified run handoffs, and draws a spaced selection of rows. Links follow inferred ancestry through intervening checkpoints. It hides single-checkpoint offshoots with no inferred child at the next observation. An unsplit continuation, the largest continuation of a group whose children all end together, and the newest checkpoint are protected from pruning. Use `--show-dead-ends` to restore hidden branches and `--all-checkpoints` to draw intervening rows.

```sh
venv/bin/python tools/tree_of_life.py RUN --history --until TICK --show-dead-ends
```

For the T3 presentation, include both native death-location heatmaps inline. Use the actual published `overview` path from the helper result, including its regenerated directory when applicable:

```sh
venv/bin/python tools/render_death_atlases.py /absolute/path/to/published/overview.md
```

Preview the returned HTML with T3 `html_preview`, then use `html_render` at the reported height. This view switches between causes and resource operations and allows enlargement. Keep the native PNG links available in the overview. Interpret the maps as event counts from the replay window. Local risk requires plant-time exposure.
