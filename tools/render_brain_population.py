#!/usr/bin/env python3
"""Render a compact HTML summary of an observed population comparison."""
import argparse
from html import escape
import json
from pathlib import Path


def render(capture, comparison):
    assessment = comparison["assessment"]
    groups = comparison["groups"]
    cross = {(str(r["left"]), str(r["right"])): r
             for r in comparison["cross_group"]}
    columns = sorted(groups, key=int)
    matrix = '<tr><th scope="col">Group</th>' + "".join(
        f'<th scope="col">{int(group)}</th>' for group in columns
    ) + '</tr>'
    for i, group in enumerate(columns):
        cells = []
        for j, other in enumerate(columns):
            if i == j:
                cells.append('<td class="self">·</td>')
                continue
            pair = cross.get((group, other)) if i < j else cross.get((other, group))
            value = pair["distance"] if pair else None
            if value is None:
                cells.append('<td>–</td>')
            else:
                shade = round(8 + value * 82)
                hint = f"S{group} and S{other} distance {value:.3f}"
                representative = pair.get("representative_distance")
                alternate = "" if representative is None else f"{representative:.3f}"
                cells.append(f'<td style="--shade:{shade}%"><button type="button" tabindex="-1" '
                             f'title="{hint}" aria-label="{hint}" data-pair="{hint}" '
                             f'data-left="{group}" data-right="{other}" data-full="{value:.3f}" '
                             f'data-representative="{alternate}"></button></td>')
        matrix += f'<tr><th scope="row">S{int(group)}</th>{"".join(cells)}</tr>'
    flags = [
        ("usual_range", "Within peer range"),
        ("unusual_profile", "Seasonal deviation"),
        ("insufficient_observation", "Insufficient season coverage"),
        ("insufficient_peers", "Too few named peers"),
        ("unnamed_group", "Outside named groups"),
        ("slice_budget_exceeded", "Raw only (slice limit)"),
    ]
    counts = "".join(f"<li><strong>{assessment.get(k, 0):,}</strong> {escape(label)}</li>"
                     for k, label in flags if assessment.get(k, 0) or k != "slice_budget_exceeded")
    options = "".join(f'<option value="{k}">S{k}</option>' for k in columns)
    comparable = sorted((entry for entry in comparison["cross_group"]
                         if entry["distance"] is not None), key=lambda entry: entry["distance"])
    extremes = ""
    if comparable:
        closest, farthest = comparable[0], comparable[-1]
        extremes = (
            f"<p><small>All profiles · Closest S{closest['left']} and S{closest['right']} "
            f"({closest['distance']:.2f}) · Most different S{farthest['left']} and "
            f"S{farthest['right']} ({farthest['distance']:.2f})</small></p>"
        )
    retained = capture["retained_steps"] / max(1, capture["executed_steps"])
    mate_counts = comparison.get("mate_diagnostics", {}).get("instruction_counts", {})
    expired = sum(count for label, count in mate_counts.items() if label.startswith("expired-"))
    mate_note = (
        f"<p><small>{expired:,} mate preference settings expired before a viable launch. "
        "Their preference settings add no weight to the impact profiles.</small></p>"
        if expired else ""
    )
    return f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{{color-scheme:light dark}}
body{{margin:0;color:inherit;font:14px system-ui,sans-serif}}
main{{max-width:780px;padding:5px 8px 8px;margin:auto}}
p{{margin:5px 0 9px}} h3{{margin:5px 0;font-size:14px}}
ul{{display:flex;flex-wrap:wrap;gap:4px 14px;list-style:none;margin:5px 0 10px;padding:0}}
strong,table{{font-variant-numeric:tabular-nums}}
.grid{{overflow-x:auto}}table{{width:100%;border-spacing:2px;table-layout:fixed}}
th{{font-size:10px;white-space:nowrap}}th:first-child{{width:33px}}
td{{height:11px;text-align:center;font-size:8px;background:color-mix(in srgb,#378acf var(--shade,0%),transparent)}}
td.self{{background:color-mix(in srgb,currentColor 8%,transparent)}}
td:has(button){{padding:0}}
button{{display:block;width:100%;height:100%;min-height:11px;background:transparent;border:0;
padding:0;cursor:pointer;color:inherit}}
button:hover,button:focus-visible{{outline:1px solid currentColor}}
small{{opacity:.82}}
</style><main>
<p><strong>{capture["resident_count"]:,} opening residents</strong> · {capture["resident_vm_ticks"]:,} observed VM ticks · {retained:.1%} of {capture["executed_steps"]:,} steps retained</p>
<ul>{counts}</ul>
<h3>Execution profile distance between named groups</h3>
<p><small>Stronger blue indicates a larger difference in retained operations. Distances range from 0 (identical profiles) to 1 (no overlap). Select a cell for its value.</small></p>
<div class="grid"><table aria-label="Pairwise execution profile distance"><tbody>{matrix}</tbody></table></div>
<p><label>Compare <select id="left">{options}</select></label>
<label>with <select id="right">{options}</select></label>
<label>Profiles <select id="view"><option value="full">All observed</option>
<option value="representative">Representative</option></select></label>
<small id="pair" role="status"></small></p>
{extremes}
<p><small>{capture["zero_vm_ticks"]:,} residents had no observed VM execution. The matrix keeps all eligible profiles; the separate representative view excludes only {comparison.get("severe_residents", 0):,} severe cases. Rare confirmed actions stay visible.</small></p>
{mate_note}
</main><script>
const left = document.querySelector("#left");
const right = document.querySelector("#right");
const view = document.querySelector("#view");
const pairText = document.querySelector("#pair");
const cells = [...document.querySelectorAll("[data-pair]")];
function updateMatrix() {{
  for (const cell of cells) {{
    const value = cell.dataset[view.value];
    const hint = value ? `S${{cell.dataset.left}} and S${{cell.dataset.right}} distance ${{value}}`
      : "No comparable observations";
    cell.title = hint;
    cell.setAttribute("aria-label", hint);
    cell.parentElement.style.setProperty("--shade", value ? `${{Math.round(8 + 82 * value)}}%` : "0%");
  }}
}}
function updatePair() {{
  const pair = cells.find(
    (cell) => cell.dataset.left === left.value && cell.dataset.right === right.value
  );
  pairText.textContent = pair?.title ??
    (left.value === right.value ? "Same group" : "No comparable observations");
}}
document.querySelector("table").addEventListener("click", (event) => {{
  const pair = event.target.closest("[data-pair]");
  if (pair) {{
    left.value = pair.dataset.left;
    right.value = pair.dataset.right;
    updatePair();
  }}
}});
left.addEventListener("change", updatePair);
right.addEventListener("change", updatePair);
view.addEventListener("change", () => {{
  updateMatrix();
  updatePair();
}});
if (right.options.length > 1) right.selectedIndex = 1;
updatePair();
</script></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    folder = args.directory
    capture = json.loads((folder / "capture.json").read_text(encoding="utf-8"))
    comparison = json.loads((folder / "comparison.json").read_text(encoding="utf-8"))
    (folder / "population-impact.html").write_text(render(capture, comparison), encoding="utf-8")


if __name__ == "__main__":
    main()
