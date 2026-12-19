#!/usr/bin/env python3
"""Render named-group instruction prevalence from exact resident impact profiles."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "python"))
from plantbraingrid.brain_viewer import OPCODES

SCOPES = ("behavior", "direct", "dependency", "uncertain", "penalty", "all")
COHORTS = ("all", "representative")
CATEGORIES = ("Cell & seed actions", "Mate search", "Control flow", "Sensing",
              "Memory & arithmetic", "No-op codes")
CONTROL = ("HALT", "JUMP", "JUMP_REL", "JUMP_IF_ZERO", "JUMP_IF_NEQ", "JUMP_GT",
           "JUMP_LT", "JUMP_EQ", "CALL", "RET")
ACTIONS = ("PLACE_CELL", "REMOVE_CELL", "TOGGLE_CELL", "ROTATE_CELL", "LAUNCH_SEED")
EXACT_FIELDS = {"all": "retained_steps", "behavior": "behavior_steps"}
ADDRESS_LIMIT = 32
HIGHLIGHT_FAMILIES = ((CATEGORIES[1], 4), (CATEGORIES[2], 3), (CATEGORIES[3], 2),
                      (CATEGORIES[0], 2))


def category(opcode):
    if opcode not in OPCODES or OPCODES[opcode][0] == "NOP":
        return CATEGORIES[5]
    name = OPCODES[opcode][0]
    if name in ACTIONS:
        return CATEGORIES[0]
    if name.startswith("MATE_BY_"):
        return CATEGORIES[1]
    if name in CONTROL:
        return CATEGORIES[2]
    if name.startswith("SENSE_"):
        return CATEGORIES[3]
    return CATEGORIES[4]


def opcode_order(opcode):
    name = OPCODES.get(opcode, ("",))[0]
    group = category(opcode)
    order = ACTIONS if group == CATEGORIES[0] else CONTROL if group == CATEGORIES[2] else ()
    return (CATEGORIES.index(group), order.index(name) if name in order else opcode)


def role_scope(role):
    if role == "instruction-penalty":
        return "penalty"
    if role == "action-unknown":
        return "uncertain"
    if role.startswith("action-") or role in ("mate-criterion", "mate-radius"):
        return "direct"
    return "dependency"


def collect(comparison):
    """A resident contributes each opcode at most once to each prevalence scope."""
    groups = {}
    labels = set()
    for row in comparison["residents"]:
        group = row["group"]
        if group is None:
            continue
        group = str(group)
        entry = groups.setdefault(group, {
            cohort: {"n": 0, "carriers": {scope: Counter() for scope in SCOPES},
                     "roles": {scope: Counter() for scope in SCOPES}}
            for cohort in COHORTS
        })
        features = {scope: Counter() for scope in SCOPES}
        for key, count in row["profile"].items():
            if not count:
                continue
            role, encoded, *_ = key.split("|")
            opcode = int(encoded, 16)
            labels.add(opcode)
            scope = role_scope(role)
            features[scope][opcode] += count
            if scope != "penalty":
                features["behavior"][opcode] += count
            features["all"][opcode] += count
        for cohort in COHORTS:
            if cohort == "representative" and row.get("representative_exclusions"):
                continue
            summary = entry[cohort]
            summary["n"] += 1
            for scope, values in features.items():
                summary["carriers"][scope].update(values.keys())
                summary["roles"][scope].update(values)
    for group, summary in groups.items():
        expected = comparison["groups"].get(group)
        if expected and expected["residents"] != summary["all"]["n"]:
            raise ValueError(f"S{group} membership differs from the comparison summary")
    highlights = []
    for family, limit in HIGHLIGHT_FAMILIES:
        criteria = []
        for opcode in sorted(labels, key=opcode_order):
            if category(opcode) != family:
                continue
            ratios = [entry["all"]["carriers"]["behavior"].get(opcode, 0) / entry["all"]["n"]
                      for entry in groups.values()]
            if ratios and max(ratios) > 0:
                criteria.append((max(ratios) - min(ratios), max(ratios), opcode))
        highlights.extend(opcode for _, _, opcode in sorted(criteria, reverse=True)[:limit])
    return {
        "groups": groups,
        "highlights": highlights,
        "opcodes": [
            {"id": op, "name": OPCODES.get(op, (f"NOP 0x{op:02X}",))[0], "category": category(op)}
            for op in sorted(labels, key=opcode_order)
        ],
        "excluded": sum(g["all"]["n"] - g["representative"]["n"] for g in groups.values()),
    }


def attach_details(data, details):
    """Attach optional replay-independent exact unique-step and IP counts."""
    source = details["groups"]
    if {key.removeprefix("S") for key in source if key != "unassigned"} != data["groups"].keys():
        raise ValueError("Exact count group inventory differs from the prevalence data")
    provided = set()
    for group, cohort in data["groups"].items():
        detail = source.get(f"S{group}", source.get(group))
        row = cohort["all"]
        if detail["residents"] != row["n"]:
            raise ValueError(f"S{group} exact count denominator differs from prevalence")
        row["steps"] = {scope: {} for scope in SCOPES}
        row["addresses"] = {}
        for opcode in detail["opcodes"]:
            code = int(opcode["opcode"], 16) if isinstance(opcode["opcode"], str) else opcode["opcode"]
            if opcode["carriers"] != row["carriers"]["all"].get(code, 0):
                raise ValueError(f"S{group} opcode 0x{code:02X} carrier count mismatch")
            if ("carriers_excluding_penalty_only" in opcode and
                    opcode["carriers_excluding_penalty_only"] !=
                    row["carriers"]["behavior"].get(code, 0)):
                raise ValueError(f"S{group} opcode 0x{code:02X} behavior carrier count mismatch")
            for scope, field in EXACT_FIELDS.items():
                if field in opcode:
                    row["steps"][scope][code] = opcode[field]
                    provided.add((group, code, scope))
            if "behavior_steps" not in opcode and "penalty_only_steps" in opcode:
                row["steps"]["behavior"][code] = opcode["retained_steps"] - opcode["penalty_only_steps"]
                provided.add((group, code, "behavior"))
        for item in detail.get("addresses", []):
            raw = item["opcode"]
            code = int(raw, 16) if isinstance(raw, str) else raw
            counts = {scope: item[field] for scope, field in EXACT_FIELDS.items() if field in item}
            if "behavior" not in counts and "penalty_only_steps" in item:
                counts["behavior"] = item["retained_steps"] - item["penalty_only_steps"]
            row["addresses"].setdefault(code, []).append({
                "ip": item["ip"], "steps": counts, "residents": item["carriers"],
            })
        for code, addresses in row["addresses"].items():
            selected = {}
            for scope in EXACT_FIELDS:
                ordered = sorted(addresses, key=lambda entry: (-entry["steps"].get(scope, 0),
                                                               entry["ip"]))
                for address in ordered[:ADDRESS_LIMIT]:
                    selected[address["ip"]] = address
            row["addresses"][code] = list(selected.values())
    data["exact_scopes"] = [
        scope for scope in SCOPES if all((group, code, scope) in provided
                                        for group, cohort in data["groups"].items()
                                        for code in cohort["all"]["carriers"][scope])
        and any(kind == scope for _, _, kind in provided)
    ]
    return data


def render(data):
    packed = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    return PAGE.replace("__PAYLOAD__", packed)


def write_png(data, path):
    """Export default non-penalty prevalence with every observed mnemonic visible."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.colors import LinearSegmentedColormap

    groups = data["groups"]
    ops = [opcode for opcode in data["opcodes"]
           if any(row["all"]["carriers"]["behavior"].get(opcode["id"]) for row in groups.values())]
    if not groups or not ops:
        raise ValueError("No named retained-behavior observations to plot")
    ids = sorted(groups, key=int)
    values = np.array([
        [100 * groups[g]["all"]["carriers"]["behavior"].get(op["id"], 0)
         / groups[g]["all"]["n"] for op in ops] for g in ids
    ])
    colors = LinearSegmentedColormap.from_list("impact_blue", ["#f1f5f7", "#79bed0", "#105778"])
    fig, ax = plt.subplots(figsize=(max(11, len(ops) * 0.29), 8), layout="constrained")
    image = ax.imshow(values, cmap=colors, vmin=0, vmax=100, aspect="auto")
    ax.set_xticks(range(len(ops)), [op["name"] for op in ops], rotation=65,
                  ha="right", fontsize=8)
    ax.set_yticks(range(len(ids)), [f"S{g}  n={groups[g]['all']['n']}" for g in ids], fontsize=9)
    for i in range(1, len(ops)):
        if ops[i]["category"] != ops[i - 1]["category"]:
            ax.axvline(i - 0.5, color="#495b62", linewidth=0.8)
    ax.set_title("Opening residents with a retained instruction", loc="left", pad=11)
    fig.colorbar(image, ax=ax, shrink=0.80, label="Residents in named group (%)")
    fig.savefig(path, dpi=180)
    plt.close(fig)


PAGE = r'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:light dark;--ink:#b8cede;--rule:#8fabc344;--heat:#36a6c7;--surface:#181f28}
@media(prefers-color-scheme:light){:root{--ink:#293d4c;--rule:#587b9840;--heat:#177b9b;--surface:#fff}}
body{margin:0;font:13px/1.38 system-ui,sans-serif;color:inherit}main{padding:5px 6px 9px}
.settings,.chooser{display:flex;gap:5px 13px;flex-wrap:wrap;align-items:center;margin:0 0 6px}
.settings label,.chooser label{display:flex;gap:5px;align-items:center} select{max-width:100%;font:inherit}
#explain,#legend{margin:4px 0 6px;color:var(--ink)}
#legend{display:flex;align-items:center;gap:5px;font-size:11px}
.swatch{width:16px;height:12px;border:1px solid var(--rule)}
#detail{min-height:36px;margin:5px 0 8px;font-size:12px}
#matrix{overflow-x:auto;max-width:100%;border-bottom:1px solid var(--rule);scrollbar-width:auto}
table{width:max-content;border-spacing:2px;table-layout:fixed;font-variant-numeric:tabular-nums}
#matrix[data-mode=highlights] table{width:100%;min-width:340px}
#matrix[data-mode=highlights] th.col{width:auto}
thead tr:first-child th:not(.group){height:15px;font-size:10px;text-align:left;color:var(--ink);border-bottom:1px solid var(--rule);padding:1px 5px}
th.col{width:26px;height:111px;text-align:center;vertical-align:bottom}
th.col span{display:inline-block;writing-mode:vertical-rl;transform:rotate(180deg);font:9px/1 ui-monospace,monospace;white-space:nowrap}
th.group{position:sticky;left:0;z-index:1;width:76px;background:var(--surface);text-align:left;white-space:nowrap;padding:0 4px}
th.group span{font:10px ui-monospace,monospace;color:var(--ink);margin-left:3px}
td{width:26px;height:14px;padding:0;text-align:center}
td button{display:block;width:100%;height:14px;line-height:1;background:none;border:0;padding:0;cursor:pointer;color:inherit;font:9px ui-monospace,monospace}
td button:hover,td button[aria-pressed=true]{outline:1px solid currentColor;outline-offset:-1px}
.heat{background:color-mix(in srgb,var(--heat) var(--level,0%),transparent)}
details{margin-top:7px;color:var(--ink)}details summary{cursor:pointer}
#addresses{margin:4px 0;max-height:130px;overflow:auto}#addresses ul{margin:3px 0;padding-left:19px}
#addresses svg{width:100%;max-width:620px;height:62px;display:block;overflow:visible}
#addresses svg rect{fill:var(--heat)}
#addresses svg text{fill:currentColor;font:9px ui-monospace,monospace}
@media(max-width:450px){th.group{width:50px}th.group span{font-size:8px;margin-left:2px}thead tr:first-child th:not(.group){font-size:9px;padding:1px 2px}}
</style><main>
<div class="settings">
<label>Show <select id="scope"><option value="behavior">Retained behavior</option><option value="direct">Direct effects</option><option value="dependency">Supporting instructions</option><option value="uncertain">Unresolved outcomes</option><option value="penalty">Instruction limit</option><option value="all">All retained roles</option></select></label>
<label>Measure <select id="metric"><option value="carriers">Resident prevalence</option><option value="roles">Share of retained roles</option></select></label>
<label>Cohort <select id="cohort"><option value="all">All named residents</option><option value="representative">Exclude severe flags</option></select></label>
<label>Instructions <select id="category"></select></label>
</div>
<p id="explain"></p><div id="legend" aria-label="Color scale"></div>
<div class="chooser"><label>Inspect group <select id="group"></select></label><label>Instruction <select id="opcode"></select></label></div>
<div id="detail" role="status"></div>
<div id="matrix"><table aria-label="Impact instruction heatmap"><thead></thead><tbody></tbody></table></div>
<details id="address-panel" hidden><summary>Observed instruction addresses</summary><div id="addresses"></div></details>
<details><summary>How to read this heatmap</summary><p>Each opening resident is counted once per instruction. Direct effects include committed actions, renewals, paid attempts, contests, and active mate scoring or search radius. Supporting instructions connect to effects through executed control flow, data reads or other dependencies. Expired or redundant mate settings have no preference effect; their opcode appears only when an independent retained role exists. The instruction-limit view counts explicit penalty roles. Role share counts every retained reason once, so one execution can contribute more than one role. A dot indicates zero.</p></details>
</main><script type="application/json" id="payload">__PAYLOAD__</script><script>
const data=JSON.parse(document.querySelector('#payload').textContent);
const el=(id)=>document.getElementById(id);
const scope=el('scope'), metric=el('metric'), cohort=el('cohort'), cat=el('category'), group=el('group'), opcode=el('opcode');
const ids=Object.keys(data.groups).sort((a,b)=>a-b), option=(value,label)=>new Option(label,value);
const categories=[...new Set(data.opcodes.map(op=>op.category))];
cat.add(option('highlights','Largest contrasts'));cat.add(option('all','All mnemonics'));
categories.forEach(c=>cat.add(option(c,c)));ids.forEach(g=>group.add(option(g,'S'+g)));
const descriptions={behavior:'Retained behavioral roles with the explicit instruction-limit penalty role omitted.',direct:'Committed actions, renewals, paid attempts, contests, and active mate preferences.',dependency:'Control flow, memory and other dependencies of an observed effect.',uncertain:'Queued actions whose outcomes were unresolved in the observed record.',penalty:'Instructions carrying the VM instruction-limit penalty role.',all:'All retained effects and dependencies including the instruction-limit penalty.'};
const lookup=new Map(data.opcodes.map(o=>[o.id,o]));
const number=new Intl.NumberFormat('en');
const percent=(v)=>v>0&&v<0.1?'<0.1%':v.toFixed(v<10?1:0)+'%';
const ink=(ratio, max)=>ratio>0?Math.round(18+70*Math.min(1,ratio/max))+'%':'0%';
const unit=()=>metric.value==='carriers'?'residents':metric.value==='steps'?'retained steps':'retained roles';
function values(g, id) {
 const row=data.groups[g][cohort.value], counts=row[metric.value][scope.value];
 const numerator=counts[id]||0;
 const denominator=metric.value==='carriers'?row.n:Object.values(counts).reduce((a,b)=>a+b,0);
 return [numerator,denominator,denominator?100*numerator/denominator:0];
}
function build(){
 const previous=metric.value;
 const allowSteps=cohort.value==='all'&&data.exact_scopes?.includes(scope.value);
 metric.replaceChildren(option('carriers','Resident prevalence'),option('roles','Share of retained roles'));
 if(allowSteps)metric.add(option('steps','Share of unique steps'));
 metric.value=previous==='steps'&&!allowSteps?'carriers':previous;
 const remembered=opcode.value;
 const source=cat.value==='highlights'?data.highlights.map(id=>lookup.get(id)):data.opcodes;
 const ops=source.filter(o=>(cat.value==='highlights'||cat.value==='all'||cat.value===o.category)&&ids.some(g=>values(g,o.id)[0]));
 if(!ops.length&&cat.value==='highlights'){
  cat.value='all';build();return;
 }
 opcode.replaceChildren(...ops.map(o=>option(o.id,o.name)));
 if(ops.some(o=>String(o.id)===remembered)) opcode.value=remembered;
 const max=metric.value==='carriers'?100:Math.max(1,...ids.flatMap(g=>ops.map(o=>values(g,o.id)[2])));
 el('legend').replaceChildren(document.createTextNode('0% '),...Array.from({length:5},(_,i)=>{
  const div=document.createElement('span');div.className='heat swatch';div.style.setProperty('--level',ink(max*i/4,max));return div;
 }),document.createTextNode(' '+percent(max)));
 el('explain').textContent=descriptions[scope.value]+' '+(metric.value==='carriers'?'Percent of opening residents.':`Percent of group ${unit()}.`)+
    (cohort.value==='representative'?' Severe flags excluded across all groups: '+number.format(data.excluded)+'.':'');
 const byCategory={};for(const op of ops)(byCategory[op.category]??=[]).push(op);
 el('matrix').dataset.mode=cat.value;
 el('matrix').querySelector('thead').innerHTML='<tr><th class="group" rowspan="2" scope="col">Group / n</th>'+
   Object.entries(byCategory).map(([name,os])=>`<th colspan="${os.length}" scope="colgroup">${name}</th>`).join('')+'</tr><tr>'+
   ops.map(o=>`<th class="col" scope="col"><span>${o.name}</span></th>`).join('')+'</tr>';
 el('matrix').querySelector('tbody').innerHTML=ids.map(g=>`<tr><th class="group" scope="row">S${g}<span>n=${data.groups[g][cohort.value].n}</span></th>`+
   ops.map(o=>{const [n,d,r]=values(g,o.id);const hint=`S${g} ${o.name}: ${number.format(n)} / ${number.format(d)} (${percent(r)})`;
   return `<td class="heat" style="--level:${ink(r,max)}"><button type="button" tabindex="-1" title="${hint}" aria-label="${hint}" aria-pressed="false" data-g="${g}" data-op="${o.id}">${r>=1?Math.round(r):r>0?'&lt;1':'·'}</button></td>`;
 }).join('')+'</tr>').join('');
 inspect();
}
function showAddresses(row,op){
 if(cohort.value!=='all'||!row.addresses?.[op.id])return;
 const addresses=row.addresses[op.id];
 const selectedScope=data.exact_scopes?.includes(scope.value)?scope.value:'all';
 const active=addresses.filter(entry=>entry.steps[selectedScope]>0);
 if(!active.length)return;
 el('address-panel').hidden=false;
 const max=Math.max(...active.map(entry=>entry.steps[selectedScope]));
 const svgNS='http://www.w3.org/2000/svg';
 const node=(tag,properties,value)=>{
  const el=document.createElementNS(svgNS,tag);
  for(const [k,v] of Object.entries(properties))el.setAttribute(k,v);
  if(value!==undefined)el.textContent=value;
  return el;
 };
 const heading=document.createElement('small');
 heading.textContent=`Top observed addresses by frequency · ${selectedScope==='all'?'all retained steps':'retained behavior steps'}`;
 const svg=node('svg',{viewBox:'0 0 620 62',role:'img','aria-label':`S${group.value} ${op.name} instruction address counts`});
 svg.append(node('path',{d:'M 12 46 H 605',stroke:'currentColor','stroke-opacity':'.45'}));
 const hex=(n)=>'0x'+n.toString(16).toUpperCase().padStart(4,'0');
 const end=Math.max(1023,...active.map(entry=>entry.ip));
 for(const entry of active){
  const count=entry.steps[selectedScope],height=4+38*count/max;
  const rect=node('rect',{x:12+entry.ip/end*592,y:46-height,width:3,height});
  rect.append(node('title',{},`${hex(entry.ip)} · ${number.format(count)} retained steps`));
  svg.append(rect);
 }
 for(let i=0;i<=4;i++){
  const x=Math.round(end*i/4);
  svg.append(node('text',{x:12+592*i/4,y:58,'text-anchor':i===0?'start':i===4?'end':'middle'},hex(x)));
 }
 const list=document.createElement('small');
 list.textContent=active.sort((a,b)=>b.steps[selectedScope]-a.steps[selectedScope]).slice(0,5)
  .map(entry=>`${hex(entry.ip)} × ${number.format(entry.steps[selectedScope])}`).join(' · ');
 el('addresses').append(heading,svg,list);
}
function inspect(scroll=false){
 const op=lookup.get(Number(opcode.value));
 el('matrix').querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed','false');
 el('addresses').replaceChildren();
 el('address-panel').hidden=true;
 if(!op||!opcode.value){el('detail').textContent='No instructions in this selection.';return;}
 const [n,d,ratio]=values(group.value,op.id);
 const row=data.groups[group.value][cohort.value];
 const direct=row.carriers.direct[op.id]||0, dep=row.carriers.dependency[op.id]||0;
 el('detail').textContent=`S${group.value} · ${op.name} · ${number.format(n)} of ${number.format(d)} ${unit()} (${percent(ratio)}). ${direct} residents had a direct role and ${dep} had a supporting role. These can overlap.`;
 const cell=el('matrix').querySelector(`[data-g="${group.value}"][data-op="${op.id}"]`);
 cell?.setAttribute('aria-pressed','true');
 if(scroll&&cell){
  const container=el('matrix'), a=container.getBoundingClientRect(), b=cell.getBoundingClientRect();
  if(b.right>a.right||b.left<a.left+76) container.scrollLeft+=b.left-a.left-105;
 }
 showAddresses(row,op);
 if(scroll&&!el('address-panel').hidden)el('address-panel').open=true;
}
[scope,metric,cohort,cat].forEach(input=>input.addEventListener('change',build));
group.addEventListener('change',()=>inspect());
opcode.addEventListener('change',()=>inspect(true));
el('matrix').addEventListener('click',event=>{
 const cell=event.target.closest('[data-op]');if(!cell)return;group.value=cell.dataset.g;opcode.value=cell.dataset.op;inspect(true);
});
build();
</script></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("comparison", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--details", type=Path,
                        help="Optional matching exact unique-step/address count JSON")
    parser.add_argument("--png", type=Path, help="Optional static prevalence figure")
    args = parser.parse_args()
    comparison = json.loads(args.comparison.read_text(encoding="utf-8"))
    data = collect(comparison)
    if args.details:
        details = json.loads(args.details.read_text(encoding="utf-8"))
        profiles = args.comparison.with_name("profiles.ndjson.gz")
        source_hash = details.get("profiles_sha256") or details.get("provenance", {}).get("profiles_sha256")
        if source_hash and profiles.is_file():
            with profiles.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != source_hash:
                    raise ValueError("Exact detail file was generated from different resident profiles")
        attach_details(data, details)
    args.output.write_text(render(data), encoding="utf-8")
    if args.png:
        write_png(data, args.png)


if __name__ == "__main__":
    main()
