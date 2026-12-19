# Standalone species execution explorer

The explorer is a self-contained HTML report. Open it in a browser or serve its
explicit resident and newborn pages on a private listener. The browser needs
no T3 session, simulation process, or access to the original run directory.
Append `#S9` to open a species, or `#S9:0x025D` to open a specific listed
instruction address.

## Generate or refresh the report

Run the standard analysis helper from the repository root with the intended
saved checkpoint:

```sh
venv/bin/python tools/run_analysis_skill.py brains \
  --run "$run_dir" --snapshot-tick "$tick" --resident-impact
```

Use the JSON result's `resident_execution_listing_full` and
`execution_listing_full` paths for the standalone resident and newborn pages.
The helper reuses matching saved traces and reports where available. To restyle
an existing structured listing without running analysis, use its
`resident_execution_listing_data` or `execution_listing_data` path:

```sh
venv/bin/python tools/render_species_execution.py "$listing_json" "$page_html"
```

The resident listing compares plants alive at the checkpoint. The newborn
listing compares selected probes. Every displayed form and flow has support
from at least two plants within its species family. Counts and cohorts are
labeled separately in the explorer.

## Private HTTP publication

Use a systemd socket bound to the intended private interface and address.
Configure the corresponding service to run:

```sh
venv/bin/python tools/serve_species_execution.py \
  --resident "$published_html/resident.html" \
  --newborn "$published_html/newborn.html"
```

The service expects one inherited listening socket. It serves `GET` and
`HEAD` at `/` and, when configured, `/newborn/`. It does not mount a directory.
Publish the generated HTML files only. Keep input JSON, raw traces, run
checkpoints, and deployment paths outside the publication.

Replace the configured HTML files or their symlinks atomically when updating
the checkpoint. The server reads each configured file on request, so an
update does not require restarting a simulation or the report listener.
