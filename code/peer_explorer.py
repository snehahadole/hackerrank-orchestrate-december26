#!/usr/bin/env python3
"""Build a local, clickable catalog of peer-brand evidence from the kickoff data.

Peer groups are discovery aids only. This report does not transfer a peer's
performance to a new brand or change the scored allocation CSV.
"""
from __future__ import annotations

import argparse
from datetime import date
import html
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Product-family vocabulary, intentionally brand-agnostic and visible to users.
# Multiple matches are retained so broad retailers can appear in more than one
# group; a group's records still need metric/scope review before benchmarking.
CATEGORIES = {
    "Skincare & beauty": ["skincare", "skin care", "moisturizer", "moisturiser", "serum", "sunscreen", "beauty", "cosmetic", "makeup", "face wash"],
    "Phones & mobile": ["smartphone", "smart phone", "iphone", "android phone", "galaxy", "pixel phone", "mobile phone", "four lines", "unlimited plan"],
    "Consumer electronics & wearables": ["smartwatch", "smart watch", "laptop", "tablet", "garmin fenix", "electronics"],
    "Audio & headphones": ["headphone", "earbud", "earbuds", "open-ear", "open ear", "speaker", "audio"],
    "Shoes & apparel": ["shoe", "shoes", "trainer", "sneaker", "apparel", "clothing", "sportswear", "footwear"],
    "Food & grocery": ["grocery", "groceries", "food order", "grocery order", "chocolate", "chocolate bar", "ice cream", "drink", "beverage", "tea", "coffee", "multipack", "basket"],
    "Toys & playsets": ["playset", "toy", "toys", "calico critters"],
    "Home & furniture": ["furniture", "dresser", "chest of drawers", "home furnishing", "anchoring kit", "home decor"],
    "Business & developer software": ["software", "developer", "api", "workflow", "campaign manager", "cross-post", "cross post", "agent change", "payment link", "token spend management", "copilot app"],
    "Automotive & mobility": ["vehicle", "fleet", "test drive", "electric", "kangoo", "car"],
}


def connect(name: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{ROOT / 'dataset' / (name + '.sqlite')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def normalize(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").lower()).strip()


def classify(text: str) -> list[str]:
    value = normalize(text)
    def present(term: str) -> bool:
        # Match whole words/phrases; e.g. "tea" must not match "team".
        pattern = r"(?<!\w)" + re.escape(normalize(term)) + r"(?!\w)"
        return re.search(pattern, value) is not None
    return [category for category, terms in CATEGORIES.items() if any(present(term) for term in terms)]


def load_catalog(as_of: str):
    ads_db = connect("ads")
    delivery_db = connect("delivery_report")
    outcome_db = connect("outcome_reports")
    secondary_db = connect("secondary_reports")
    scope_db = connect("case_scopes")
    try:
        ads = [dict(x) for x in ads_db.execute("select * from ads")]
        deliveries = [dict(x) for x in delivery_db.execute("select * from delivery_report")]
        outcomes = [dict(x) for x in outcome_db.execute("select * from outcome_reports")]
        secondary = [dict(x) for x in secondary_db.execute("select * from secondary_reports")]
        scopes = {r["scope_id"]: dict(r) for r in scope_db.execute("select * from case_scopes")}
    finally:
        for db in (ads_db, delivery_db, outcome_db, secondary_db, scope_db):
            db.close()

    briefs = {}
    for path in (ROOT / "dataset" / "campaign_briefs").glob("*.md"):
        text = path.read_text(encoding="utf-8")
        match = re.search(r"Campaign ID\*\*\s*`([^`]+)`", text)
        if match:
            briefs[match.group(1)] = text

    by_delivery_outcome = defaultdict(list)
    by_delivery_secondary = defaultdict(list)
    for item in outcomes:
        by_delivery_outcome[item["delivery_id"]].append(item)
    for item in secondary:
        by_delivery_secondary[item["delivery_id"]].append(item)
    ads_by_id = {a["ad_id"]: a for a in ads}
    brands = defaultdict(lambda: {"ads": {}, "categories": set(), "evidence": []})

    for ad in ads:
        profile = brands[ad["brand"]]
        profile["ads"][ad["ad_id"]] = {"ad_id": ad["ad_id"], "copy": ad["ad_copy"] or "", "cta": ad["cta"] or "", "path": ad["media_path"], "source": ad["ad_source"]}
        text_parts = [ad["ad_copy"] or "", ad["cta"] or "", ad["media_path"] or ""]
        # A brief describes the client campaign. Attach it only to campaign ads,
        # never to a peer ad placed inside another brand's campaign.
        if ad["ad_source"] == "campaign":
            text_parts.append(briefs.get(ad["campaign_id"], ""))
        profile["categories"].update(classify(" ".join(text_parts)))

    for delivery in deliveries:
        if delivery["delivery_date"] > as_of:
            continue
        ad = ads_by_id.get(delivery["ad_id"])
        if not ad:
            continue
        cutoff = max(
            [x["reported_on"] for x in by_delivery_outcome[delivery["delivery_id"]]]
            + [x["reported_on"] for x in by_delivery_secondary[delivery["delivery_id"]]]
            + [delivery["delivery_date"]]
        )
        cutoff = min(cutoff, as_of)
        settled_events = []
        for event in sorted({x["event"] for x in by_delivery_outcome[delivery["delivery_id"]]}):
            versions = [x for x in by_delivery_outcome[delivery["delivery_id"]] if x["event"] == event and x["reported_on"] <= cutoff]
            if versions:
                report = max(versions, key=lambda x: x["reported_on"])
                settled = report["count"] is not None and (not report["settles_on"] or report["settles_on"] <= cutoff)
                settled_events.append({"event": event, "count": report["count"], "status": "confirmed" if settled else "pending/unavailable", "report_id": report["report_id"], "reported_on": report["reported_on"], "definition": report["measurement_definition"] or ""})
        settled_secondary = []
        for metric in sorted({x["metric"] for x in by_delivery_secondary[delivery["delivery_id"]]}):
            versions = [x for x in by_delivery_secondary[delivery["delivery_id"]] if x["metric"] == metric and x["reported_on"] <= cutoff]
            if versions:
                report = max(versions, key=lambda x: x["reported_on"])
                settled = report["numerator"] is not None and report["denominator"] not in (None, 0) and (not report["settles_on"] or report["settles_on"] <= cutoff)
                rate = round(100 * report["numerator"] / report["denominator"], 2) if settled else None
                settled_secondary.append({"metric": metric, "rate_pct": rate, "numerator": report["numerator"], "denominator": report["denominator"], "status": "confirmed" if settled else "pending/unavailable", "report_id": report["report_id"], "window_days": report["window_days"]})
        brands[ad["brand"]]["evidence"].append({
            "ad_id": ad["ad_id"], "ad_source": ad["ad_source"], "campaign_id": ad["campaign_id"],
            "delivery_id": delivery["delivery_id"], "delivery_date": delivery["delivery_date"],
            "scope": scopes.get(delivery["scope_id"], {}), "spend_usd": delivery["spend_usd"],
            "impressions": delivery["impressions"], "clicks": delivery["clicks"],
            "events": settled_events, "secondary_metrics": settled_secondary,
        })
    return {brand: {"brand": brand, "categories": sorted(data["categories"]), "ads": list(data["ads"].values()), "evidence": data["evidence"]} for brand, data in brands.items()}


def make_report(brands: dict, query_brand: str, query_category: str, as_of: str) -> str:
    data = json.dumps({"brands": list(brands.values()), "categories": list(CATEGORIES)}, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    brand_json = json.dumps(query_brand, ensure_ascii=False)
    category_json = json.dumps(query_category, ensure_ascii=False)
    return f'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Campaign peer evidence explorer</title>
<style>
body{{font:16px/1.5 system-ui,Segoe UI,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#17212b;background:#f6f8fb}}
h1{{margin-bottom:.3rem}} .note{{background:#fff5d7;border-left:4px solid #e0a500;padding:1rem;margin:1rem 0}}
.controls,.card,.detail{{background:white;border:1px solid #dbe2ea;border-radius:10px;padding:1rem;margin:.8rem 0}}
input,select,button{{font:inherit;padding:.55rem;margin:.25rem}} button{{cursor:pointer}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:.7rem}}
.brand button{{font-weight:650}} .muted{{color:#526170}} .tag{{display:inline-block;background:#e8eef6;border-radius:1rem;padding:.1rem .55rem;margin:.15rem;font-size:.9rem}}
table{{border-collapse:collapse;width:100%;font-size:.92rem}} th,td{{border-bottom:1px solid #e0e6ed;text-align:left;padding:.45rem;vertical-align:top}} code{{overflow-wrap:anywhere}}
</style>
<h1>Peer brand evidence explorer</h1>
<p class="muted">Browse what is actually present in the supplied dataset as of {html.escape(as_of)}. This is a discovery aid, not proof that one brand will perform like another.</p>
<div class="note"><b>How to use this safely:</b> same product group suggests a possible alternative to inspect. Before using its results as a numeric benchmark, match the campaign goal, audience, placement, qualifying event, and measurement window. Never copy a peer's results as the new brand's forecast. This report cannot allocate a new brand's budget or cities without that brand's brief, budget, eligible markets, audience and limits.</div>
<div class="controls"><label>New brand <input id="brand" placeholder="e.g., Dot & Key"></label><label>Product group <select id="category"></select></label><button id="search">Find related brands</button><span id="summary"></span></div>
<div id="results" class="grid"></div><section id="detail"></section>
<script>
const DATA={data}; const preBrand={brand_json}; const preCategory={category_json};
const category=document.getElementById('category'), brand=document.getElementById('brand');
category.innerHTML='<option value="">All groups</option>'+Object.keys(DATA.categories).map(x=>`<option>${{x}}</option>`).join('');
brand.value=preBrand; category.value=preCategory;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
function find(){{const q=category.value, input=brand.value.trim().toLowerCase();const hits=DATA.brands.filter(b=>(!q||b.categories.includes(q))&&(!input||b.brand.toLowerCase()!==input));
hits.sort((a,b)=>b.evidence.filter(e=>e.events.some(x=>x.status==='confirmed')).length-a.evidence.filter(e=>e.events.some(x=>x.status==='confirmed')).length||a.brand.localeCompare(b.brand));
document.getElementById('summary').textContent=hits.length?`${{hits.length}} dataset brand(s) in this view. “Most evidence” below means more settled records, not better performance.`:`No alternative brand matches the selected group in this dataset. No peer-based ranking is supportable.`;
document.getElementById('results').innerHTML=hits.map((b,i)=>`<article class="card brand"><button data-brand="${{esc(b.brand)}}">${{esc(b.brand)}}</button> ${{i===0?'<b>(most evidence in this group)</b>':''}}<div>${{b.categories.map(x=>`<span class="tag">${{esc(x)}}</span>`).join('')}}</div><div class="muted">${{b.ads.length}} ad record(s), ${{b.evidence.length}} delivery record(s), ${{b.evidence.filter(e=>e.events.some(x=>x.status==='confirmed')).length}} delivery record(s) with a settled outcome snapshot.</div></article>`).join('');
document.querySelectorAll('[data-brand]').forEach(x=>x.onclick=()=>show(x.dataset.brand));document.getElementById('detail').innerHTML='';}}
function show(name){{const b=DATA.brands.find(x=>x.brand===name);if(!b)return;const rows=b.evidence.map(e=>`<tr><td><code>${{esc(e.ad_id)}} / ${{esc(e.delivery_id)}}</code><br>${{esc(e.delivery_date)}}<br>${{esc(e.scope.country||'Unknown country')}} · ${{esc(e.scope.region||'Unknown region')}}<br>${{esc(e.scope.audience||'Unknown audience')}}<br>${{esc(e.scope.platform||'Unknown platform')}} · ${{esc(e.scope.channel||'Unknown channel')}} · ${{esc(e.scope.device||'Unknown device')}} · ${{esc(e.scope.os||'Unknown OS')}} · ${{esc(e.scope.language||'Unknown language')}}</td><td>${{esc(e.spend_usd)}} USD<br>${{esc(e.impressions)}} impressions / ${{esc(e.clicks)}} clicks</td><td>${{e.events.map(x=>`${{esc(x.event)}}: ${{x.count===null?'pending':esc(x.count)}} (${{esc(x.status)}}${{x.status==='confirmed'&&x.count>0?`; $${{(e.spend_usd/x.count).toFixed(2)}} spend/outcome for this delivery`:x.status==='confirmed'&&x.count===0?'; cost/outcome undefined (zero outcomes)':''}}, ref ${{esc(x.report_id)}})`).join('<br>')||'No outcome report'}}</td><td>${{e.secondary_metrics.map(x=>`${{esc(x.metric)}}: ${{x.rate_pct===null?'pending':`${{x.rate_pct}}% from ${{x.numerator}}/${{x.denominator}}`}} (${{esc(x.status)}}, ${{x.window_days}} day window, ref ${{esc(x.report_id)}})`).join('<br>')||'No secondary report'}}</td></tr>`).join('');
document.getElementById('detail').innerHTML=`<div class="detail"><h2>${{esc(b.brand)}} — source evidence</h2><p>Ad copy is shown below as provided. Raw brand results are not automatically comparable to the new brand.</p>${{b.ads.map(a=>`<p><b>${{esc(a.ad_id)}} (${{esc(a.source)}}):</b> ${{esc(a.copy)}} <i>${{esc(a.cta)}}</i><br><span class="muted">Asset path: ${{esc(a.path)}}</span></p>`).join('')}}<table><thead><tr><th>Delivery and scope</th><th>Delivery</th><th>Primary event snapshots</th><th>Secondary snapshots</th></tr></thead><tbody>${{rows||'<tr><td colspan="4">No delivery records found.</td></tr>'}}</tbody></table><p class="muted">An event count from another brand is not a comparable rate by itself. Compare matching event definition, audience, placement, timeframe and secondary limit before treating it as a benchmark.</p></div>`;}}
document.getElementById('search').onclick=find;find();
</script></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand", default="", help="New brand to investigate; it is not assumed to exist in the dataset")
    parser.add_argument("--category", default="", help="Product group to filter, for example 'Skincare & beauty'")
    parser.add_argument("--as-of", default="2026-12-12", help="Evidence cutoff date (YYYY-MM-DD); reports published later are excluded")
    parser.add_argument("--output", default=str(ROOT / "code" / "peer_report.html"))
    args = parser.parse_args()
    if args.category and args.category not in CATEGORIES:
        parser.error(f"unknown category; choose one of: {', '.join(CATEGORIES)}")
    try:
        date.fromisoformat(args.as_of)
    except ValueError:
        parser.error("--as-of must be a valid date in YYYY-MM-DD form")
    brands = load_catalog(args.as_of)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(make_report(brands, args.brand, args.category, args.as_of), encoding="utf-8", newline="\n")
    matching = [b for b in brands.values() if not args.category or args.category in b["categories"]]
    print(f"Wrote {output}; {len(matching)} brand profiles match the requested view.")
    if args.brand and args.brand.lower() not in {b.lower() for b in brands}:
        print(f"{args.brand} is not in the supplied data. The report will show possible same-group brands, if any, without treating them as proven substitutes.")
    if args.category and not matching:
        print(f"No dataset brands matched category '{args.category}'. No peer alternative can be supported from this data.")


if __name__ == "__main__":
    main()
