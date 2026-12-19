#!/usr/bin/env python3
"""Render a self-contained, aligned listing of observed species execution variants."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "python"))
from plantbraingrid.brain_viewer import OPCODES, format_instruction

MIN_SUPPORT = 2

def numeric(value):
    return int(value, 0) if isinstance(value, str) else int(value)


def instruction(form):
    text = form.get("text") or form.get("instruction")
    if text:
        return text
    if form.get("mnemonic") and "operands" in form:
        return " ".join(piece for piece in (form["mnemonic"], form["operands"]) if piece)
    opcode = form.get("opcode")
    if opcode is None:
        return " ".join(piece for piece in (form.get("mnemonic"), form.get("operands")) if piece)
    opcode = numeric(opcode)
    name = form.get("mnemonic") or OPCODES.get(opcode, (f"NOP[0x{opcode:02X}]",))[0]
    args = form.get("args", ())
    try:
        return format_instruction(name, list(args))
    except (IndexError, TypeError):
        return name + " " + " ".join(f"0x{byte:02X}" for byte in args)


def normalize_row(row, shared_keys):
    forms = row.get("forms") or [row]
    formatted = []
    for form in forms:
        text = instruction(form)
        support = form.get("carriers", row.get("carriers", 0))
        if text and support >= MIN_SUPPORT:
            formatted.append({"text": text, "count": form.get("retained", form.get("count")),
                              "bytes": form.get("bytes") or form.get("args"),
                              "raw_opcode": form.get("raw_opcode"),
                              "carriers": support,
                              "access": [value for value in form.get("access_examples", ())
                                         if value.get("carriers", 0) >= MIN_SUPPORT][:4]})
    out = {
        "ip": numeric(row["ip"]),
        "retained": row.get("retained", row.get("count")),
        "forms": formatted,
        "changed": len(formatted) > 1,
        "writes": row.get("changed", 0) if row.get("changed_carriers", 0) >= MIN_SUPPORT else 0,
        "roles": row.get("roles", {}),
        "flows": [],
    }
    for flow in row.get("flows", ()):
        target = flow.get("target")
        support = flow.get("carriers", 0)
        key = flow.get("target_key")
        if target is None or support < MIN_SUPPORT or (key is not None and key not in shared_keys):
            continue
        out["flows"].append({"target": numeric(target), "kind": flow["kind"],
                             "count": flow.get("count"), "skipped": flow.get("skipped"),
                             "carriers": support, "source": formatted[0]["text"] if formatted else ""})
    return out


def normalize(document):
    source = document["groups"]
    groups = []
    for key, entry in source.items():
        if key.lower() in ("none", "unassigned", "minor"):
            continue
        variants = []
        for i, variant in enumerate(entry["variants"], 1):
            if variant.get("carriers", 0) < MIN_SUPPORT:
                continue
            sites = defaultdict(list)
            supported_rows = [row for row in variant.get("rows", ())
                              if row.get("carriers", 0) >= MIN_SUPPORT
                              and row.get("retained", row.get("count", 1)) > 0]
            shared_keys = {row["key"] for row in supported_rows if "key" in row}
            shared_ips = {numeric(row["ip"]) for row in supported_rows}
            for row in supported_rows:
                item = normalize_row(row, shared_keys)
                if item["forms"]:
                    item["flows"] = [flow for flow in item["flows"] if flow["target"] in shared_ips]
                    sites[item["ip"]].append(item)
            rows = []
            for ip, matches in sorted(sites.items()):
                base = matches[0]
                for alternate in matches[1:]:
                    base["forms"].extend(alternate["forms"])
                    base["flows"].extend(alternate["flows"])
                    base["changed"] = True
                    base["writes"] += alternate["writes"]
                    if base["retained"] is not None and alternate["retained"] is not None:
                        base["retained"] += alternate["retained"]
                flows = {}
                for edge in base["flows"]:
                    edge_key = (edge["target"], edge["kind"])
                    if edge_key not in flows or (edge["count"] or 0) > (flows[edge_key]["count"] or 0):
                        flows[edge_key] = edge.copy()
                base["flows"] = sorted(flows.values(), key=lambda edge: -(edge["count"] or 0))
                rows.append(base)
            if not rows:
                continue
            variants.append({
                "id": str(variant.get("id", f"V{i}")),
                "label": str(variant.get("label", f"Variant {i}")),
                "carriers": variant.get("carriers"),
                "denominator": variant.get("denominator", entry.get("residents", entry.get("observed"))),
                "observed_ticks": variant.get("observed"),
                "exact_signature_carriers": variant.get("exact_signature_carriers"),
                "representative_ids": variant.get("representative_ids", []),
                "rows": rows,
            })
        variants.sort(key=lambda v: -v["carriers"])
        groups.append({"id": str(key), "residents": entry.get("residents"),
                       "observed": entry.get("observed"), "unlisted": entry.get("unlisted"),
                       "no_behavior": entry.get("no_behavior"), "raw_only": entry.get("raw_only"),
                       "variants": variants})
    return {"groups": groups, "tick": document.get("opening_tick", document.get("tick")),
            "description": document.get("description"), "format": document.get("format"),
            "mode": document.get("mode"), "support": document.get("support_definition")}


def render(document, *, preview=False):
    payload = json.dumps(normalize(document), separators=(",", ":")).replace("<", "\\u003c")
    return (PAGE.replace("__LISTING_HEIGHT__", "450px" if preview else "auto")
            .replace("__STANDALONE_STYLE__", "" if preview else STANDALONE_STYLE)
            .replace("__HEADING__", "" if preview else "<h1>Species execution</h1>")
            .replace("__PREVIEW__", "true" if preview else "false").replace("__PAYLOAD__", payload))


STANDALONE_STYLE = '''
html,body{height:100%;margin:0}
body{background:var(--paper);color:var(--ink)}
main{height:100%;height:100dvh;display:flex;flex-direction:column;padding:10px 12px 12px}
h1{flex:none;font-size:19px;font-weight:650;margin:0 0 8px}
main>*:not(#listing){flex:none}
#listing{flex:1 1 0;min-height:9rem}
#listing.empty{flex:0 0 auto;min-height:0}
@media(max-width:530px){main{padding:7px 6px 8px}h1{font-size:16px;margin-bottom:6px}}
'''


PAGE = r'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Species execution</title>
<style>
:root{color-scheme:light dark;--paper:#191f27;--pin:#232d38;--ink:#e2ebf5;--muted:#a4b5c7;--line:#41546778;--flow:#62b7e5;--delta:#ffd484;--select:#324b62}
@media(prefers-color-scheme:light){:root{--paper:#f7fafc;--pin:#edf3f7;--ink:#152b3d;--muted:#4c6479;--line:#52708755;--flow:#126992;--delta:#825800;--select:#d4eaf5}}
*{box-sizing:border-box}body{margin:0;font:13px/1.32 system-ui,sans-serif}
main{padding:5px 6px 8px;margin:auto}
.controls{display:flex;align-items:center;gap:5px 12px;flex-wrap:wrap;margin:0 0 6px}
.controls label{display:flex;align-items:center;gap:5px}select,input,button{font:inherit}
#jump input{width:6ch;font:12px ui-monospace,monospace}#jump button{padding:1px 5px}
#jump{display:flex;align-items:center;gap:5px}
#summary,#status,.legend{color:var(--muted);margin:4px 0 7px;font-size:12px}
#status{min-height:1.3em}.legend{display:flex;flex-wrap:wrap;gap:3px 12px}
.legend b{color:var(--delta)}.legend strong{color:var(--flow)}
#listing{height:__LISTING_HEIGHT__;min-height:300px;overflow:auto;border:1px solid var(--line);position:relative}
#listing.empty{height:auto;min-height:0}
#surface{position:relative;width:max-content;min-width:100%}
#surface.single table{width:100%}
#surface.single col.variant{width:auto}
table{border-spacing:0;table-layout:fixed;font:11px/1.24 ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--ink)}
col.ip{width:82px}col.variant{width:clamp(192px,calc((100vw - 95px)/2),340px)}
thead th{top:0;position:sticky;z-index:4;background:var(--pin);vertical-align:top;text-align:left;padding:4px 6px;font:12px/1.25 system-ui,sans-serif;border-bottom:1px solid var(--line)}
thead th small{display:block;color:var(--muted);font-size:10px}
th.ip{position:sticky;left:0;background:var(--pin);white-space:nowrap;text-align:left;padding:0 4px 0 6px;z-index:3;color:var(--ink);font-weight:500}
thead th.ip{z-index:6;padding-top:4px}
tbody tr:nth-child(odd){background:var(--paper)}
tbody tr.active,.instruction.active{background:var(--select)}
tbody tr:where(.target,.active) th.ip{background:var(--select)}
tbody tr.target{box-shadow:inset 0 1px var(--flow),inset 0 -1px var(--flow)}
tbody th,tbody td{border-bottom:1px solid color-mix(in srgb,var(--line) 45%,transparent)}
.ip button{background:none;border:0;color:inherit;text-align:left;cursor:pointer;padding:0;font:inherit}
.instruction{height:21px;position:relative;vertical-align:top;padding:3px 4px 2px 30px;border-right:1px solid var(--line)}
.instruction.empty{color:var(--muted)}.instruction.changed{box-shadow:inset 2px 0 var(--delta)}
.primary,.alternate{overflow-wrap:anywhere}
.alternate{display:block}
.op{font-weight:700;color:var(--ink)}.arg{color:var(--muted)}
.count{font-size:9px;color:var(--muted);padding-left:4px;white-space:nowrap}
.write{color:var(--delta);padding-left:4px;font-size:9px;white-space:nowrap}
.alternate{font-size:10px;color:var(--delta)}
.flow-label{display:inline-block;color:var(--flow);font:9px ui-monospace,monospace;margin-left:5px;background:none;border:0;padding:0;cursor:pointer}
.flow-label:hover{text-decoration:underline}
#flows{pointer-events:none;position:absolute;left:0;top:0;z-index:2;overflow:visible}
#flows path{stroke:var(--flow);fill:none;stroke-width:1;opacity:.68}
#flows path.fallthrough{stroke-dasharray:2 2;stroke-opacity:.6}
#flows path.focus{stroke-width:1.7;opacity:1}
.empty-state{font:13px system-ui,sans-serif;color:var(--muted);padding:8px}
@media(max-width:530px){col.ip{width:65px}col.variant{width:clamp(150px,calc((100vw - 72px)/2),226px)}.instruction{padding-left:23px}table{font-size:10px}thead th{font-size:11px}}
__STANDALONE_STYLE__
</style><main>__HEADING__
<div class="controls">
<label>Species <select id="group"></select></label>
<label>Columns <select id="columns"></select></label>
<form id="jump"><label>Go to IP <input id="ip" inputmode="text" placeholder="0x0000" aria-label="Instruction address"></label><button>Go</button></form>
</div>
<p id="summary"></p>
<p class="legend"><span><b>Amber edge</b> forms differ</span><span><strong>↳</strong> shared flow</span><span>p = plants · × = observed hits · at least two plants per line and arrow</span></p>
<p id="status" role="status">↑ / ↓ select an address. Enter follows its strongest shared transfer.</p>
<div id="listing" tabindex="0" aria-label="Aligned execution listing">
<div id="surface"><table aria-label="Observed execution variants"><colgroup></colgroup><thead></thead><tbody></tbody></table>
<svg id="flows" aria-hidden="true"></svg></div>
</div>
</main><script type="application/json" id="payload">__PAYLOAD__</script><script>
const data=JSON.parse(document.querySelector('#payload').textContent);
const preview=__PREVIEW__;
if(preview)document.body.classList.add('preview');
const el=id=>document.getElementById(id),group=el('group'),columns=el('columns'),listing=el('listing'),surface=el('surface'),svg=el('flows');
const table=surface.querySelector('table'),groups=new Map(data.groups.map(g=>[g.id,g])),number=new Intl.NumberFormat('en');
const escape=(s)=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const hex=(n)=>'0x'+n.toString(16).toUpperCase().padStart(4,'0');
const option=(a,b)=>new Option(b,a);
let selected=null, ips=[], edgeRows=[], indexed=new Map(), siteCells=new Map(), frameRequest=0;
data.groups.forEach(g=>group.add(option(g.id,g.id)));
function setColumns(){
  const current=groups.get(group.value), count=current?.variants.length||0;
  columns.replaceChildren();
  const initial=preview?Math.min(innerWidth>=980?3:2,count):count;
  columns.add(option('default',initial===count?'All listed variants':`First ${initial} variants`));
  if(initial<count)columns.add(option('all','All listed variants'));
  for(const variant of current?.variants||[])columns.add(option('one:'+variant.id,variant.label));
}
function countText(value){return value===null||value===undefined?'':number.format(value);}
function percent(n,d){return n!==null&&n!==undefined&&d ? `${n}/${d} (${(100*n/d).toFixed(1)}%)`:countText(n);}
function cell(site,column,ip,changedAcross,preceding){
  if(!site)return '<td class="instruction empty">·</td>';
  const forms=site.forms.map((form,i)=>{
    const breakAt=form.text.indexOf(' '),op=breakAt<0?form.text:form.text.slice(0,breakAt),args=breakAt<0?'':form.text.slice(breakAt);
    const fetched=form.raw_opcode===null||form.raw_opcode===undefined?'':' · fetched opcode '+hex(Number(form.raw_opcode));
    const raw=form.bytes?.length?' · raw operands '+form.bytes.map(b=>Number(b).toString(16).padStart(2,'0')).join(' '):'';
    const accesses=form.access.map(x=>`${x.kind} ${hex(x.address)} ${x.before}→${x.after} ×${x.count}`).join('\n');
    const count=site.forms.length>1?form.count:site.retained;
    const support=` · ${countText(form.carriers)} distinct plants`;
    const title=escape(form.text+support+fetched+raw+(accesses?'\n'+accesses:''));
    const identical=preceding?.forms.some(prior=>prior.text===form.text&&prior.raw_opcode===form.raw_opcode&&String(prior.bytes)===String(form.bytes));
    return `<span class="${i?'alternate':'primary'}" title="${title}">${identical?'<span class="arg">← same form</span>':'<span class="op">'+escape(op)+'</span><span class="arg">'+escape(args)+'</span>'}<span class="count">${countText(form.carriers)}p${count?' ×'+countText(count):''}</span>${i===0&&site.writes?'<span class="write" title="Changed a byte on '+countText(site.writes)+' retained observations">◆'+countText(site.writes)+'</span>':''}</span>`;
  }).join('');
  const transfers=site.flows;
  for(const flow of transfers)edgeRows.push({ip,column,...flow});
  const labels=transfers.slice(0,3).map(flow=>`<button type="button" tabindex="-1" class="flow-label" data-target="${flow.target}" title="${escape(flow.source+' · '+flow.kind)} ${hex(flow.target)} · ${countText(flow.carriers)} distinct plants${flow.count?' ×'+countText(flow.count):''}${flow.skipped?' · up to '+countText(flow.skipped)+' skipped steps':''}">${flow.target===ip?'↺':flow.target<ip?'↑':'↳'}${hex(flow.target)}</button>`).join('');
  return `<td class="instruction${(site.changed||changedAcross)?' changed':''}" data-column="${column}" data-site="${ip}">${forms}${labels}</td>`;
}
function render(){
  const current=groups.get(group.value);
  if(!current)return;
  const choice=columns.value;
  const variants=choice.startsWith('one:')?current.variants.filter(v=>'one:'+v.id===choice)
    :choice==='all'||!preview?current.variants:current.variants.slice(0,innerWidth>=980?3:2);
  surface.classList.toggle('single',variants.length===1);
  const sets=variants.map(v=>new Map(v.rows.map(row=>[row.ip,row])));
  ips=[...new Set(variants.flatMap(v=>v.rows.map(row=>row.ip)))].sort((a,b)=>a-b);
  indexed=new Map(ips.map((ip,index)=>[ip,index]));
  listing.classList.toggle('empty',!ips.length);
  selected=null;edgeRows=[];
  table.querySelector('colgroup').innerHTML='<col class="ip">'+variants.map(()=>'<col class="variant">').join('');
  table.querySelector('thead').innerHTML='<tr><th class="ip" scope="col">IP</th>'+variants.map(v=>{
    const carriers=percent(v.carriers,v.denominator);
    const representatives=v.representative_ids.map(id=>'#'+id);
    const detail=`Similar retained-effect motif; ${countText(v.exact_signature_carriers)||'–'} exact signature; ${countText(v.observed_ticks)||'–'} observed VM ticks among family members`;
    return `<th scope="col"><strong>${escape(v.label)}</strong>${carriers?'<small title="'+escape(detail)+'">Motif family '+escape(carriers)+'</small>':''}${representatives.length?'<small title="'+escape(detail)+'">Example '+escape(representatives.slice(0,2).join(' · '))+(representatives.length>2?' +'+(representatives.length-2):'')+'</small>':''}</th>`;
  }).join('')+'</tr>';
  table.querySelector('tbody').innerHTML=ips.length?ips.map(ip=>{
    const at=sets.map(set=>set.get(ip));
    const changedAcross=new Set(at.filter(Boolean).map(site=>site.forms.map(v=>v.text).join('|'))).size>1;
    return `<tr id="row-${ip}" data-ip="${ip}"><th scope="row" class="ip"><button data-ip="${ip}" tabindex="-1">${hex(ip)}</button></th>${at.map((site,column)=>cell(site,column,ip,changedAcross,at[column-1])).join('')}</tr>`;
  }).join(''):`<tr><td class="empty-state" colspan="${variants.length+1}">No exact retained instruction forms were shared by two plants in a listed variant.</td></tr>`;
  siteCells=new Map([...table.querySelectorAll('[data-site]')].map(cell=>[
    cell.dataset.column+':'+cell.dataset.site,cell
  ]));
  edgeRows.sort((a,b)=>a.column-b.column||Math.min(a.ip,a.target)-Math.min(b.ip,b.target));
  listing.scrollTop=0;listing.scrollLeft=0;
  const cohort=data.mode==='selected-newborns'?'Selected newborn probes':data.mode==='opening-residents'?'Opening residents':'Observed execution';
  el('summary').textContent=[cohort,data.tick?number.format(data.tick):'',data.description,
    current.residents!==null&&current.residents!==undefined?current.residents+' in group cohort':'',
    current.unlisted?current.unlisted+' outside listed motifs':'',current.raw_only?current.raw_only+' raw only':'',
    current.no_behavior?current.no_behavior+' with no retained behavior':''].filter(Boolean).join(' · ');
  el('status').textContent=ips.length?'↑ / ↓ select an address. Enter follows its strongest shared transfer.':'';
  scheduleDraw();
}
function node(tag,properties){const e=document.createElementNS('http://www.w3.org/2000/svg',tag);for(const [k,v] of Object.entries(properties))e.setAttribute(k,v);return e;}
function draw(){
  frameRequest=0;svg.replaceChildren();
  const origin=surface.getBoundingClientRect();
  svg.setAttribute('width',table.offsetWidth);svg.setAttribute('height',table.offsetHeight);
  const defs=node('defs',{}),marker=node('marker',{id:'arrow',viewBox:'0 0 6 6',refX:5,refY:3,markerWidth:6,markerHeight:6,orient:'auto'});
  marker.append(node('path',{d:'M 0 0 L 6 3 L 0 6',fill:'none'}));defs.append(marker);svg.append(defs);
  const occupancies=new Map();
  for(const edge of edgeRows){
    if(!indexed.has(edge.target))continue;
    const from=siteCells.get(edge.column+':'+edge.ip),to=el('row-'+edge.target);
    if(!from||!to)continue;
    const a=from.getBoundingClientRect(),b=to.getBoundingClientRect();
    const y1=a.top-origin.top+a.height/2, y2=b.top-origin.top+b.height/2;
    const low=Math.min(y1,y2),high=Math.max(y1,y2);
    const lanes=occupancies.get(edge.column)||[];
    let lane=lanes.findIndex(end=>end<low);if(lane<0)lane=lanes.length;lanes[lane]=high;
    occupancies.set(edge.column,lanes);
    const x=a.left-origin.left+19,via=x-5-Math.min(lane,3)*3;
    const cls=[/fallthrough|through-skipped/.test(edge.kind)?'fallthrough':'',selected===edge.ip?'focus':''].join(' ');
    const d=edge.target===edge.ip?`M ${x} ${y1-3} H ${via} V ${y1+3} H ${x}`
      :`M ${x} ${y1} H ${via} V ${y2} H ${x}`;
    svg.append(node('path',{d,class:cls,'marker-end':'url(#arrow)'}));
  }
}
function scheduleDraw(){if(!frameRequest)frameRequest=requestAnimationFrame(draw);}
function focus(ip,scroll=true,updateLink=true){
  const row=el('row-'+ip);if(!row)return;
  table.querySelector('tr.active')?.classList.remove('active');table.querySelectorAll('tr.target').forEach(r=>r.classList.remove('target'));
  row.classList.add('active');selected=ip;
  const flows=edgeRows.filter(e=>e.ip===ip);
  flows.forEach(edge=>el('row-'+edge.target)?.classList.add('target'));
  el('status').textContent=hex(ip)+(flows.length?' · '+[...new Set(flows.map(e=>e.kind+' '+hex(e.target)+' ('+e.carriers+' plants)'))].join(' · '):' · shared retained address');
  if(scroll){
    const head=table.querySelector('thead').getBoundingClientRect();
    const area=listing.getBoundingClientRect(),rect=row.getBoundingClientRect();
    if(rect.top<head.bottom||rect.bottom>area.bottom)listing.scrollTop+=rect.top-head.bottom-12;
  }
  if(updateLink)writeLocation(ip);
  scheduleDraw();
}
function requestedLocation(){
 const query=new URLSearchParams(location.search);
 const hash=location.hash.slice(1);
 const compact=/^(S\d+)(?::((?:0x)?[0-9a-f]+))?$/i.exec(hash);
 const hashParams=new URLSearchParams(hash);
 const fromHash=compact?.[1]??hashParams.get('species');
 const species=fromHash??query.get('species');
 const address=fromHash?(compact?.[2]??hashParams.get('ip')):query.get('ip');
 return {
   species:species?.toUpperCase(),
   ip:address&&/^(?:0x)?[0-9a-f]+$/i.test(address)?parseInt(address,16):null
 };
}
function writeLocation(ip=null){
 if(preview||!group.value)return;
 const hash='#'+group.value+(ip===null?'':':'+hex(ip));
 if(hash!==location.hash)history.replaceState(null,'',hash);
}
function applyLocation(){
 const request=preview?{}:requestedLocation();
 if(groups.has(request.species))group.value=request.species;
 else if((groups.get(group.value)?.variants.length||0)<2){
   const available=data.groups.find(g=>g.variants.length>=2)||data.groups.find(g=>g.variants.length);
   if(available)group.value=available.id;
 }
 setColumns();render();
 if(request.ip!==null&&request.ip!==undefined){
   el('ip').value=hex(request.ip);
   if(indexed.has(request.ip))focus(request.ip,true,false);
   else el('status').textContent=hex(request.ip)+' is not listed for this species.';
 }
}
el('jump').addEventListener('submit',event=>{
  event.preventDefault();
  const value=el('ip').value.trim();
  if(!/^(0x)?[0-9a-f]+$/i.test(value)){el('status').textContent='Enter a hexadecimal instruction address.';return;}
  const target=parseInt(value.replace(/^0x/i,''),16);
  if(indexed.has(target)){focus(target);return;}
  const next=ips.find(ip=>ip>target);
  if(next!==undefined){
    focus(next);
    el('status').textContent=hex(target)+' is not listed. Next retained address '+hex(next)+'.';
  }else el('status').textContent=hex(target)+' is beyond the last retained address.';
});
listing.addEventListener('keydown',event=>{
  if(event.key==='Enter'&&selected!==null){
    const edge=edgeRows.filter(e=>e.ip===selected).sort((a,b)=>b.carriers-a.carriers||(b.count||0)-(a.count||0))[0];
    if(edge){event.preventDefault();focus(edge.target);}
    return;
  }
  if(!['ArrowUp','ArrowDown','Home','End'].includes(event.key)||!ips.length)return;
  event.preventDefault();
  let i=indexed.get(selected)??-1;
  if(event.key==='Home')i=0;else if(event.key==='End')i=ips.length-1;else i+=event.key==='ArrowDown'?1:-1;
  focus(ips[Math.min(ips.length-1,Math.max(0,i))]);
});
table.addEventListener('click',event=>{
  const transfer=event.target.closest('[data-target]');
  if(transfer){focus(Number(transfer.dataset.target));return;}
  const row=event.target.closest('tr[data-ip]');if(row)focus(Number(row.dataset.ip),false);
});
group.addEventListener('change',()=>{setColumns();render();writeLocation();});columns.addEventListener('change',render);
new ResizeObserver(scheduleDraw).observe(surface);
if(!preview)addEventListener('hashchange',applyLocation);
applyLocation();
</script></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--preview", action="store_true", help="Start on at most three selected columns")
    args = parser.parse_args()
    payload = json.loads(args.data.read_text(encoding="utf-8"))
    args.output.write_text(render(payload, preview=args.preview), encoding="utf-8")


if __name__ == "__main__":
    main()
