"""Build the sign-off page for researched background facts.

Reads results/*.jsonl (the research), the matching *.verified.jsonl (verify_enrichment.py) and
the context file with what the database already holds, and writes one self-contained HTML
page: a card per person, each verified fact with its exact quote and source link, and a tick
box per fact. Ticks persist in the browser; Export downloads the decisions as JSON.

Only facts that passed verification can be ticked. Unverified facts are listed, greyed out,
so nothing is hidden. Nothing here writes to PocketBase.

Usage:
    python scripts/build_signoff.py var/enrich_202610 [--results p3-part1 p3-part2 ...]
Output (personal data, git-ignored): <dir>/signoff.html
"""
import argparse
import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.jev import hold_reason

FIELD_LABEL = {"age": "Age", "gender": "Gender", "nationality": "Nationality", "education": "Education",
               "qualifications": "Qualification", "date_of_appointment": "Appointed", "career_history": "Past role"}
FIELD_ORDER = list(FIELD_LABEL)
LIKELY = 0.8
STATUS_ORDER = {"found": 0, "partial": 1, "ambiguous": 2, "not_found": 3}


def esc(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def fact_text(field, fact):
    if field == "career_history":
        years = "–".join(str(y) for y in (fact.get("year_from"), fact.get("year_to")) if y)
        return f"{fact.get('role_title', '')} · {fact.get('organization', '')}" + (f" ({years})" if years else "")
    value = fact.get("value")
    if field == "age":
        return f"{value}" + (f" (as at {fact['as_of']})" if fact.get("as_of") else " (date not given)")
    return str(value)


def check_reason(person, check):
    if check.get('rules_verified') is False:
        return check.get('rule_reason') or check.get('reason') or 'source_rules_not_verified'
    reason = hold_reason(person, check['field'], check['fact'], check.get('verification'))
    return reason or (None if check.get('rules_verified') is True else 'source_rules_not_verified')


def load(results_dir, names):
    people, context = {}, {}
    ctx_path = results_dir / "p3_context.json"
    if ctx_path.exists():
        context = {c["person_id"]: c for c in json.loads(ctx_path.read_text(encoding="utf-8"))}
    for batch_file in sorted((results_dir / "batches").glob("batch-*.json")):   # what we hold today, from the worklist
        for company in json.loads(batch_file.read_text(encoding="utf-8"))["companies"]:
            for person in company["people"]:
                context.setdefault(person["person_id"], {"roles": [
                    {"role_title": r["role_title"], "organization": r["organization"], "is_current": True}
                    for r in person["current_roles"]]})
    for name in names:
        research = {}
        for raw in (results_dir / "results" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
            if raw.strip():
                line = json.loads(raw)
                research[line["person_id"]] = line
        verified = {}
        vpath = results_dir / "results" / f"{name}.verified.jsonl"
        for raw in vpath.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                line = json.loads(raw)
                verified[line["person_id"]] = line
        for pid, line in research.items():
            checks = verified.get(pid, {}).get("checks", [])
            for c in checks:
                # Legacy person/index scores may belong to an edited or reordered fact.
                receipt = c.get('verification') or {}
                c['jev'] = receipt.get('score')
                reason = check_reason(line, c)
                c['verified'] = c.get('rules_verified') is True and not reason
                if reason: c['reason'] = reason
            people[pid] = {"research": line, "checks": checks, "context": context.get(pid, {})}
    return people


def render_person(pid, p):
    r, ctx = p["research"], p["context"]
    checks = sorted(p["checks"], key=lambda c: (FIELD_ORDER.index(c["field"]), fact_text(c["field"], c["fact"])))
    good = [c for c in checks if c['verified'] and not check_reason(r, c)]
    bad = [{**c, 'reason': check_reason(r, c) or c['reason']}
           for c in checks if c not in good]

    def fact_row(c, i, enabled):
        f = c["fact"]
        src = f.get("source_url", "")
        where = ", ".join(x for x in (f"p.{f['page']}" if f.get("page") else "", f.get("source_date") or "") if x)
        payload = esc(json.dumps({**f, "field": c["field"], "verification": c.get('verification')}, ensure_ascii=False))
        tick = (f'<input type="checkbox" class="tick" data-key="{esc(pid)}|{i}" data-fact="{payload}" aria-label="Approve">' if enabled
                else '<span class="no" title="Not verified">✗</span>')
        why = "" if enabled else f'<div class="why">Not verified: {esc(c["reason"])}</div>'
        jev = c.get("jev")
        if jev is not None:
            level = "hi" if jev >= LIKELY else "lo" if jev <= 0.2 else "mid"
            chip = f'<span class="jev {level}" title="Jev: chance the source text ties this fact to this person">Jev {round(jev * 100)}%</span>'
        else:
            chip = ""
        return (f'<li class="fact{"" if enabled else " off"}" data-jev="{"" if jev is None else round(jev, 3)}">{tick}<div><b>{esc(FIELD_LABEL[c["field"]])}</b> '
                f'{esc(fact_text(c["field"], f))} {chip}<blockquote>“{esc(f.get("quote", ""))}”</blockquote>'
                f'<div class="src"><a href="{esc(src)}" target="_blank" rel="noopener noreferrer">source</a>'
                f'{" · " + esc(where) if where else ""}</div>{why}</div></li>')

    roles = "".join(f"<li>{esc(x.get('role_title'))} · {esc(x.get('organization'))}"
                    f"{' (current)' if x.get('is_current') else ''}"
                    f"{' ' + esc(x.get('year_from') or '') + '–' + esc(x.get('year_to') or '') if x.get('year_from') or x.get('year_to') else ''}</li>"
                    for x in (ctx.get("roles") or [])[:8])
    flags = f'<div class="note">{esc(r.get("notes"))}</div>' if r.get("notes") else ""
    body = ("".join(fact_row(c, i, True) for i, c in enumerate(good)) +
            "".join(fact_row(c, len(good) + i, False) for i, c in enumerate(bad)))
    scope = esc(json.dumps({k: r[k] for k in ('org_id', 'stock_code', 'company') if k in r}))
    return (f'<article class="person" data-scope="{scope}" data-status="{esc(r["status"])}" data-id="{esc(pid)}" data-name="{esc(r.get("full_name"))}" data-n="{len(good)}">'
            f'<header><h2>{esc(r.get("full_name"))}</h2><span class="badge {esc(r["status"])}">{esc(r["status"].replace("_", " "))}</span>'
            f'<span class="count">{len(good)} verified, {len(bad)} held</span>'
            f'{"<button type=button class=all>Approve all verified</button>" if good else ""}</header>'
            f'<details class="held"><summary>Already in our records</summary><ul>{roles or "<li>no roles recorded</li>"}</ul></details>'
            f'{flags}<ul class="facts">{body or "<li class=empty>No facts found.</li>"}</ul></article>')


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Background research sign-off</title><style>
:root{--navy:#123a6b;--blue:#2f5f93;--line:#dbe3ea;--bg:#eef3f7;--ok:#1f6b43;--warn:#92400e}
*{box-sizing:border-box}body{margin:0;background:var(--bg);font:14px/1.5 system-ui,sans-serif;color:#1c2b3d}
.bar{position:sticky;top:0;z-index:5;background:#dcebf8;border-bottom:1px solid #c9dcef;padding:10px 20px;display:flex;flex-wrap:wrap;gap:10px 16px;align-items:center}
.bar h1{font:400 20px Georgia,serif;color:var(--navy);margin:0 auto 0 0}.bar button,.bar select{font:inherit;padding:6px 12px;border:1px solid #c9dcef;background:#fff;border-radius:8px;cursor:pointer}
.bar .primary{background:var(--navy);color:#fff;border-color:var(--navy)}.sum{color:#4a5a6d}
main{max-width:940px;margin:0 auto;padding:16px 20px 60px}.intro{background:#fff;border-left:3px solid #7fb0e0;padding:12px 16px;margin-bottom:16px;color:#33445a}
.person{background:#fff;border:1px solid var(--line);border-left:3px solid #7fb0e0;border-radius:4px;padding:14px 16px;margin-bottom:14px}
.person.done{opacity:.55}.person header{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.person h2{font:400 18px Georgia,serif;color:var(--navy);margin:0}
.badge{font-size:11px;padding:2px 9px;border-radius:10px;background:#e4eef8;color:var(--navy);text-transform:uppercase;letter-spacing:.5px}
.badge.found{background:#e3f3ea;color:var(--ok)}.badge.ambiguous{background:#fef3c7;color:var(--warn)}.badge.not_found{background:#f1f5f9;color:#64748b}
.count{color:#64748b;font-size:12px}.all{margin-left:auto;font:inherit;font-size:12px;padding:4px 10px;border:1px solid #c9dcef;background:#fff;border-radius:8px;cursor:pointer;color:var(--blue)}
.held{margin:8px 0;font-size:12.5px;color:#4a5a6d}.held summary{cursor:pointer}.held ul{margin:6px 0 0 18px;padding:0}
.note{background:#fef3c7;color:var(--warn);border-radius:6px;padding:6px 10px;margin:6px 0;font-size:12.5px}
.facts{list-style:none;margin:8px 0 0;padding:0}.fact{display:flex;gap:10px;padding:8px 0;border-top:1px solid #f0f3f7}
.fact input{margin-top:4px;width:16px;height:16px;accent-color:var(--navy);flex:none}.fact .no{color:#b91c1c;width:16px;flex:none;text-align:center}.fact.off{opacity:.55}
blockquote{margin:3px 0;padding:0 0 0 10px;border-left:2px solid #c9dcef;color:#33445a;font-size:13px}.src{font-size:12px;color:#64748b}.src a{color:var(--blue)}.why{font-size:12px;color:#b91c1c}.empty{color:#94a3b8}
.jev{display:inline-block;font-size:11px;padding:1px 8px;border-radius:9px;margin-left:6px;font-weight:600}.jev.hi{background:#e3f3ea;color:var(--ok)}.jev.mid{background:#fef3c7;color:var(--warn)}.jev.lo{background:#fee2e2;color:#b91c1c}.jev.resc{background:#e4eef8;color:var(--navy)}
.bar label{font-size:13px;color:#33445a;display:flex;align-items:center;gap:5px}.fact.hide{display:none}
</style></head><body>
<div class="bar"><h1>Background research sign-off</h1><span class="sum" id="sum"></span>
<select id="filter"><option value="todo">Not yet decided</option><option value="all">All people</option><option value="found">Found</option><option value="partial">Partial</option><option value="ambiguous">Ambiguous</option><option value="not_found">Not found</option></select>
<label id="doubtWrap" hidden><input type="checkbox" id="doubt"> Only doubtful facts</label><button id="approveLikely" hidden>Approve likely-right (Jev 80%+)</button><button id="approveAll">Approve every verified fact on screen</button><button id="clear">Clear ticks on screen</button><button class="primary" id="export">Export decisions</button></div>
<main><div class="intro">Tick a fact to approve it. <b>Only facts passing source checks and Jev at 80% or higher can be ticked.</b> Flagged or unscored facts are held for review. Correct their source evidence and rerun verification before export. Ticks are saved in this browser; <b>Export decisions</b> downloads them as a file. Nothing is written to the database from here. Every source link opens the original page.</div>
__PEOPLE__</main>
<script>
const KEY='signoff_jev_v1___BATCH__',data=JSON.parse(localStorage.getItem(KEY)||'{}');
const ticks=[...document.querySelectorAll('.tick')],people=[...document.querySelectorAll('.person')];
ticks.forEach(t=>{t.checked=!!data[t.dataset.key];t.onchange=()=>{t.checked?data[t.dataset.key]=1:delete data[t.dataset.key];save();}});
function save(){localStorage.setItem(KEY,JSON.stringify(data));refresh();}
function decided(p){return p.querySelectorAll('.tick:checked').length>0;}
function refresh(){const f=document.getElementById('filter').value;let shown=0;
 people.forEach(p=>{const s=p.dataset.status,d=decided(p);p.classList.toggle('done',d);
  const show=f==='all'||(f==='todo'?!d:s===f);p.style.display=show?'':'none';shown+=show;});
 const n=ticks.filter(t=>t.checked).length;document.getElementById('sum').textContent=n+' of '+ticks.length+' verified facts approved · '+shown+' people shown';}
document.querySelectorAll('.all').forEach(b=>b.onclick=()=>{b.closest('.person').querySelectorAll('.tick:not(.rescue)').forEach(t=>{t.checked=true;data[t.dataset.key]=1});save();});
document.getElementById('filter').onchange=refresh;
const facts=[...document.querySelectorAll('.fact')],scored=facts.filter(f=>f.dataset.jev!=='');
if(scored.length){document.getElementById('doubtWrap').hidden=false;document.getElementById('approveLikely').hidden=false;}
document.getElementById('doubt').onchange=e=>{facts.forEach(f=>{const hi=f.dataset.jev!==''&&+f.dataset.jev>=0.8&&!f.querySelector('.rescue');f.classList.toggle('hide',e.target.checked&&hi);});};
document.getElementById('approveLikely').onclick=()=>{const t=ticks.filter(x=>!x.classList.contains('rescue')&&x.closest('.fact').dataset.jev!==''&&+x.closest('.fact').dataset.jev>=0.8);
 if(confirm('Approve '+t.length+' verified facts that Jev reads as supported (80% or higher)? Rescued facts and doubtful ones stay unticked.')){t.forEach(x=>{x.checked=true;data[x.dataset.key]=1});save();}};
const vis=()=>ticks.filter(t=>t.closest('.person').style.display!=='none'&&!t.classList.contains('rescue'));
document.getElementById('approveAll').onclick=()=>{if(confirm('Approve every verified fact for the '+people.filter(p=>p.style.display!=='none').length+' people shown?')){vis().forEach(t=>{t.checked=true;data[t.dataset.key]=1});save();}};
document.getElementById('clear').onclick=()=>{ticks.filter(t=>t.closest('.person').style.display!=='none').forEach(t=>{t.checked=false;delete data[t.dataset.key]});save();};
document.getElementById('export').onclick=()=>{const out=[];people.forEach(p=>{const items=[...p.querySelectorAll('.fact')].map(li=>({li,t:li.querySelector('.tick')}));
 const approved=items.filter(x=>x.t&&x.t.checked);if(approved.length)out.push({...JSON.parse(p.dataset.scope),person_id:p.dataset.id,full_name:p.dataset.name,status:p.dataset.status,approved_fact_indexes:approved.map(x=>+x.t.dataset.key.split('|')[1]),approved_facts:approved.map(x=>JSON.parse(x.t.dataset.fact))});});
 const blob=new Blob([JSON.stringify({batch:'__BATCH__',exported_at:new Date().toISOString(),people:out},null,1)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='signoff-decisions.json';a.click();};
refresh();
</script></body></html>"""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--results", nargs="+", default=["p3-part1", "p3-part2", "p3-part3", "p3-part4"])
    ap.add_argument("--out", default="signoff.html", help="file name inside the folder")
    ap.add_argument("--only-doubtful", action="store_true",
                    help="keep only held facts, including source failures and missing or low Jev scores; "
                         "people left with none are dropped")
    args = ap.parse_args(argv)
    people = load(args.dir, args.results)
    if args.only_doubtful:
        def doubtful(c):
            return not c['verified']
        for p in people.values():
            p["checks"] = [c for c in p["checks"] if doubtful(c)]
        people = {pid: p for pid, p in people.items() if p["checks"]}
    order = sorted(people.items(), key=lambda kv: (STATUS_ORDER.get(kv[1]["research"]["status"], 9),
                                                   -sum(c["verified"] for c in kv[1]["checks"]),
                                                   kv[1]["research"].get("full_name", "")))
    out = args.dir / args.out
    page = PAGE.replace("__PEOPLE__", "\n".join(render_person(pid, p) for pid, p in order)).replace("__BATCH__", f"{args.dir.name}:{out.stem}")
    out.write_text(page, encoding="utf-8")
    verified = sum(c["verified"] for _, p in order for c in p["checks"])
    print(f"{len(order)} people, {verified} verified facts -> {out}")


if __name__ == "__main__":
    sys.exit(main())
