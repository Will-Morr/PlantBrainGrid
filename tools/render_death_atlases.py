#!/usr/bin/env python3
"""Wrap a published overview's two native death maps for inline T3 browsing."""

import argparse
from html import escape
from pathlib import Path


def death_atlas_view(report):
    images = Path(report).resolve().parent / "images"
    cause = images / "death_location_maps.png"
    operation = images / "death_operation_maps.png"
    for path in (cause, operation):
        if not path.is_file():
            raise FileNotFoundError(path)
    return f"""<style>
#pbg-death-atlases {{color:var(--foreground);font:14px/1.35 var(--font-sans,system-ui)}}
#pbg-death-atlases .controls {{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 7px}}
#pbg-death-atlases button {{color:inherit;background:var(--secondary);font:inherit;border:1px solid var(--border);border-radius:var(--radius);padding:4px 9px;cursor:pointer}}
#pbg-death-atlases button[aria-pressed=true] {{border-color:var(--primary);font-weight:650}}
#pbg-death-atlases button:focus-visible,#pbg-death-atlases .atlas-view:focus-visible {{outline:2px solid var(--ring)}}
#pbg-death-atlases .zoom {{margin-left:auto}}
#pbg-death-atlases .atlas-view {{overflow:auto}}
#pbg-death-atlases img {{display:block;width:100%;height:auto}}
#pbg-death-atlases img[hidden] {{display:none}}
#pbg-death-atlases .expanded {{max-height:700px}}
#pbg-death-atlases .expanded img {{width:2100px;max-width:none}}
</style>
<section id="pbg-death-atlases" aria-label="Death locations">
  <div class="controls" role="group" aria-label="Death map controls">
    <button type="button" data-map="cause" aria-pressed="true" aria-controls="pbg-atlas-view">By cause</button>
    <button type="button" data-map="operation" aria-pressed="false" aria-controls="pbg-atlas-view">By resource operation</button>
    <button type="button" class="zoom" aria-pressed="false" aria-controls="pbg-atlas-view">Enlarge</button>
  </div>
  <div class="atlas-view" id="pbg-atlas-view" tabindex="0" aria-label="Scrollable death map">
    <img data-map="cause" src="{escape(str(cause), quote=True)}" alt="Native cause atlas showing all deaths and maps for each cause.">
    <img data-map="operation" src="{escape(str(operation), quote=True)}" alt="Native atlas showing where plants died by resource operation." hidden>
  </div>
</section>
<script>
{{
  const root = document.getElementById('pbg-death-atlases');
  const view = root.querySelector('.atlas-view');
  const zoom = root.querySelector('.zoom');
  const selectors = root.querySelectorAll('button[data-map]');
  const images = view.querySelectorAll('img[data-map]');
  for (const button of selectors) {{
    button.addEventListener('click', () => {{
      for (const option of selectors) option.setAttribute('aria-pressed', String(option === button));
      for (const panel of images) panel.hidden = panel.dataset.map !== button.dataset.map;
      view.scrollTo(0, 0);
    }});
  }}
  zoom.addEventListener('click', () => {{
    const expanded = view.classList.toggle('expanded');
    zoom.setAttribute('aria-pressed', String(expanded));
    zoom.textContent = expanded ? 'Fit width' : 'Enlarge';
    if (!expanded) view.scrollTo(0, 0);
  }});
}}
</script>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("overview", type=Path, help="Path to the published overview.md")
    args = parser.parse_args()
    report = args.overview.resolve(strict=True)
    destination = report.parent / "death-atlases-inline.html"
    destination.write_text(
        '<!doctype html>\n<html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<style>body{margin:0}</style>\n'
        + death_atlas_view(report) + "</html>\n"
    )
    print(destination)


if __name__ == "__main__":
    main()
