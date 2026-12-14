# Evidence Ledger Campaign Planner

## Reproduce the scored run

Requires Python 3.10 or newer. The agent and evaluator use only the Python standard library; no API key, model endpoint, network access, or paid service is needed.

From the repository root:

```powershell
python code/main.py
python code/evaluation/main.py
```

To explore category-based peer brands from the supplied records, generate a separate clickable HTML report:

```powershell
python code/peer_explorer.py --brand "Dot & Key" --category "Skincare & beauty" --as-of 2026-12-12
```

Open `code/peer_report.html` in a browser. Select a product group and click a listed brand to inspect its ads, delivery scope, spend, outcome reports, and secondary-metric reports with source IDs. The category vocabulary is a transparent, brand-agnostic keyword list in `peer_explorer.py`. A brand that is absent from the data is not added to the evidence. If a category has no matching dataset brands, the report says so. A brand with more records is only *more evidence-complete*; it is not necessarily a stronger performer.

The first command reads `dataset/marketing_requests.csv`, campaign briefs, local creative catalog/asset paths, and the SQLite reports. It writes the required root `output.csv` and one structured decision trace per request to `code/traces/scored_run.jsonl`. The second command audits that output and writes `code/evaluation/evaluation.md`.

Optional paths are supported:

```powershell
python code/main.py --input dataset/marketing_requests.csv --output output.csv --traces code/traces/scored_run.jsonl
python code/evaluation/main.py --output output.csv --traces code/traces/scored_run.jsonl --report code/evaluation/evaluation.md
```

## Method

For each request, the planner reads the shared campaign brief and finds eligible request scopes. It joins each scope to historical observations only when all delivery dimensions match (country, region, audience, platform, channel, device, operating system, language, and age band). This lets a future request use a prior archived scope without borrowing results from a merely similar city or audience.

It selects the latest report published by `as_of` for each delivery and required event/metric. Pending and missing records are excluded from calculated values and make the measure `partial_window` when some cohorts have settled. A settled zero outcome is reported as numeric zero while cost per outcome remains undefined (`null`). Secondary rates are pooled by adding counts, not by averaging percentages. Funding requires settled primary evidence and a demonstrated pass on the stated secondary limit. The cost-per-outcome objective ranks by settled spend per qualifying outcome; net-value requests use signed contribution less offer credit and media spend; volume requests prioritize confirmed outcome counts. Full-budget reservation questions project whole outcomes from settled historical outcomes per ad dollar, apply the signed value and incentive, and fund at most one positive-value option. Spend is bounded by request budget, eligible scope caps, the latest effective ad-specific limit, and any current shared cap stated in the request. Remaining budget stays unallocated when these checks do not support more spend.

The output includes a compact evidence ledger: report, delivery, scope, limit, comparison, creative catalog, and segment source IDs are cited with a note describing their use. Peer or reference deliveries named in a request are assessed for exact scope and measurement compatibility before being treated as performance benchmarks. Placement approval language is checked against catalog copy and asset paths before an ad can be funded. Completed tests are reported only when available by the cutoff. Proposed tests isolate a creative change, hold audience and placement fixed, state the switch rule, and include priced media, setup costs, test balance, and historical reporting-lag timing when the request asks for it. A test is a future plan and is not added to rollout allocations. Video segment recommendations use timestamped engagement rates from the supplied segment records; other creative references point to catalog copy, CTA, and supplied asset path rather than claiming image details that are not established by a report.

## Evaluator

`evaluation/main.py` independently checks row/header/case coverage, JSON shape, budget arithmetic, request eligibility, campaign membership, aggregate scope caps, effective ad limits, evidence source IDs, cutoff dates, metric reconstruction from delivery and report records, secondary-limit checks, comparison availability, and whether funded pairs have settled compliant evidence. It emits one verdict per scored request. PASS means the listed deterministic checks passed; it is not a forecast guarantee.

## Reproducibility and usage

The run is deterministic for an unchanged input pack and Python version. It makes **zero model/API calls**; no model output or sampling randomness affects the CSV. `evaluation/usage_report.md` reports zero provider tokens and zero estimated API cost for the full 500-request run. Campaign data are synthetic. The evaluator does not estimate causal lift from non-randomized delivery history, and it deliberately leaves unsupported spending unallocated.

The scored evidence traces are in `traces/scored_run.jsonl`. They record scope retrieval, delivery IDs, reconstructed metrics, candidate eligibility, allocations, and leftover budget for all scored requests.

## Peer discovery and new brands

The challenge CSV has a fixed schema and is not an interactive interface, so peer discovery is provided as a separate local HTML report. It does not affect allocation decisions in `output.csv`. Product-group matches are suggestions for which brands to inspect. To treat a peer as a numeric benchmark, independently confirm comparable goal, audience, placement, qualifying-event definition, reporting window, and secondary metric. Peer results are never copied over as a new brand's expected results. The kickoff pack contains no Dot & Key or Foxtale data and no skincare group, so the example query correctly reports that no skincare alternative is supported by the supplied dataset.
