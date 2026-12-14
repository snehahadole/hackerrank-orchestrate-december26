#!/usr/bin/env python3
"""Independent structural, cutoff, evidence, metric, eligibility and budget audit."""
import argparse,csv,json,math,sqlite3,re
from datetime import date,timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
HEADER=['case_id','allocations_json','unallocated_budget_usd','decision_metrics_json','creative_recommendations_json','comparisons_json','evidence_refs_json','rationale']
def db(name):
 c=sqlite3.connect(f'file:{ROOT / "dataset" / (name+".sqlite")}?mode=ro',uri=True);c.row_factory=sqlite3.Row;return c
def load(path):return list(csv.DictReader(open(path,encoding='utf-8-sig',newline='')))
def array(s):
 x=json.loads(s)
 if not isinstance(x,list) or any(not isinstance(y,dict) for y in x):raise ValueError('JSON value must be an array of objects')
 return x

def main():
 ap=argparse.ArgumentParser();ap.add_argument('--output',default=str(ROOT/'output.csv'));ap.add_argument('--traces',default=str(ROOT/'code/traces/scored_run.jsonl'));ap.add_argument('--report',default=str(ROOT/'code/evaluation/evaluation.md'));args=ap.parse_args()
 reqs=load(ROOT/'dataset/marketing_requests.csv'); plans=load(args.output); trace_map={}
 for line in open(args.traces,encoding='utf-8'):
  t=json.loads(line);trace_map[t['case_id']]=t
 scopes=db('case_scopes'); ads=db('ads'); delivery=db('delivery_report'); out=db('outcome_reports'); sec=db('secondary_reports'); limits=db('ad_limits'); tests=db('ab_tests')
 scope_rows=[dict(x) for x in scopes.execute('select * from case_scopes')]; scope_map={x['scope_id']:x for x in scope_rows}
 ad_map={x['ad_id']:dict(x) for x in ads.execute('select * from ads')}
 dv={x['delivery_id']:dict(x) for x in delivery.execute('select * from delivery_report')}
 out_rows=[dict(x) for x in out.execute('select * from outcome_reports')]; sec_rows=[dict(x) for x in sec.execute('select * from secondary_reports')]
 tests_by_id={r['comparison_id']:r['reported_on'] for r in tests.execute('select comparison_id, max(reported_on) reported_on from ab_tests group by comparison_id')}
 verdicts=[]; failures=0; warnings=0
 if [*plans[0].keys()]!=HEADER: raise SystemExit('Output header mismatch')
 if len(plans)!=len(reqs): raise SystemExit(f'Expected {len(reqs)} output records, got {len(plans)}')
 byid={p['case_id']:p for p in plans}
 if set(byid)!={r['case_id'] for r in reqs}: raise SystemExit('Case ID coverage mismatch')
 for q in reqs:
  cid=q['case_id'];p=byid[cid];t=trace_map.get(cid);errors=[];notes=[]
  try:
   alloc=array(p['allocations_json']); metrics=array(p['decision_metrics_json']); creatives=array(p['creative_recommendations_json']); comps=array(p['comparisons_json']); refs=array(p['evidence_refs_json'])
  except Exception as e:
   errors.append(f'JSON/schema: {e}');alloc=[];metrics=[];creatives=[];comps=[];refs=[]
  if not t:errors.append('missing scored trace')
  budget=float(q['budget_usd']); allocated=sum(float(x.get('allocation_usd',0)) for x in alloc); unalloc=float(p['unallocated_budget_usd'])
  if abs(allocated+unalloc-budget)>0.011:errors.append(f'budget reconciliation {allocated:.2f}+{unalloc:.2f}!={budget:.2f}')
  case_scopes={s['scope_id']:s for s in scope_rows if s['case_id']==cid}; ad_scope_totals={};scope_totals={}
  for a in alloc:
   aid=a.get('ad_variant_id');sid=(a.get('scope') or {}).get('scope_id');amt=float(a.get('allocation_usd',0));ad=ad_map.get(aid);s=case_scopes.get(sid)
   if not ad or ad['campaign_id']!=q['campaign_id']:errors.append(f'allocation ad {aid} is not in requested campaign')
   if not s or s['eligible']!=1:errors.append(f'allocation scope {sid} is missing or ineligible')
   if amt<=0:errors.append(f'nonpositive allocation for {aid}/{sid}')
   if aid and sid:ad_scope_totals[(aid,sid)]=ad_scope_totals.get((aid,sid),0)+amt;scope_totals[sid]=scope_totals.get(sid,0)+amt
  approval=re.search(r'placement approval requires the shipped creative to use (.*?)(?:\.|$)',q['question'],re.I)
  if approval:
   stop={'the','a','an','to','use','for','with','creative','copy','shipped','or','and','of','collection'}
   need_groups=[set(re.findall(r'[a-z0-9]+',part.lower()))-stop for part in re.split(r'\s+or\s+',approval.group(1),flags=re.I)]
   for a in alloc:
    ad=ad_map.get(a.get('ad_variant_id'))
    if ad:
     hay=set(re.findall(r'[a-z0-9]+',((ad.get('ad_copy') or '')+' '+(ad.get('media_path') or '')).lower()))-stop
     if not any(need and len(need & hay)>=min(2,len(need)) for need in need_groups):errors.append(f"funded creative {ad['ad_id']} misses placement approval text")
  for sid,amt in scope_totals.items():
   cap=case_scopes[sid]['max_spend_usd']
   if cap is not None and amt>cap+0.011:errors.append(f'scope {sid} allocation ${amt:.2f} exceeds cap ${cap:.2f}')
  for (aid,sid),amt in ad_scope_totals.items():
   lim=[dict(x) for x in limits.execute('select max_spend_usd,effective_on,reported_on from ad_limits where scope_id=? and ad_id=? and effective_on<=? and reported_on<=?',(sid,aid,q['as_of'],q['as_of']))]
   latest=max(lim,key=lambda x:(x['effective_on'],x['reported_on'])) if lim else None
   if latest and latest['max_spend_usd'] is not None and amt>latest['max_spend_usd']+.011:errors.append(f'ad limit exceeded for {aid}/{sid}')
  shared=re.search(r'shared cap covers (.*?) together',q['question'],re.I)
  if shared:
   group=set(re.findall(r'ad_\d+',shared.group(1),re.I))
   versions=[(dt,float(v)) for dt,v in re.findall(r'published and effective on (\d{4}-\d{2}-\d{2})\s+(?:was|is)\s+\$(\d+(?:\.\d+)?)',q['question'],re.I) if dt<=q['as_of']]
   if versions:
    cap=max(versions,key=lambda x:x[0])[1];group_amount=sum(amt for (aid,_),amt in ad_scope_totals.items() if aid in group)
    if group_amount>cap+.011:errors.append(f'shared ad cap exceeded: ${group_amount:.2f} > ${cap:.2f}')
  # Rebuild report eligibility and arithmetic for every retrieved trace pair.
  t_pairs=(t or {}).get('candidate_pairs',[]);pairs={(x['ad_variant_id'],x['scope']['scope_id']):x for x in metrics if x.get('scope')}
  for pair in t_pairs:
   ids=pair.get('delivery_ids',[]);m=pair.get('metrics',{});spend=0;outs=0;out_settled=False;all_out=bool(ids);nums=0;dens=0;all_sec=bool(ids)
   for did in ids:
    d=dv.get(did)
    if not d or d['delivery_date']>q['as_of']:errors.append(f'trace cites missing/future delivery {did}');all_out=False;all_sec=False;continue
    ors=[r for r in out_rows if r['delivery_id']==did and r['event']==q['success_event'] and r['reported_on']<=q['as_of']]
    o=max(ors,key=lambda x:x['reported_on']) if ors else None
    if not o or o['count'] is None or (o['settles_on'] and o['settles_on']>q['as_of']):all_out=False
    else:outs+=o['count'];spend+=d['spend_usd'];out_settled=True
    srs=[r for r in sec_rows if r['delivery_id']==did and r['metric']==q['secondary_metric'] and r['reported_on']<=q['as_of']]
    sr=max(srs,key=lambda x:x['reported_on']) if srs else None
    if not sr or sr['numerator'] is None or not sr['denominator'] or (sr['settles_on'] and sr['settles_on']>q['as_of']):all_sec=False
    else:nums+=sr['numerator'];dens+=sr['denominator']
   calc_cost=round(spend/outs,2) if outs else (0 if all_out and outs==0 else None)
   calc_sec=round(100*nums/dens,2) if dens else None
   expect_p='confirmed' if all_out else ('partial_window' if out_settled else ('pending' if ids else 'unavailable'))
   expect_s='confirmed' if all_sec and dens else ('partial_window' if dens else ('pending' if ids else 'unavailable'))
   if m.get('primary_status') in ('confirmed','partial_window') and (m.get('primary_status')!=expect_p or m.get('outcomes')!=outs):errors.append(f"trace outcome reconstruction mismatch for {pair.get('ad_id')}")
   if m.get('secondary_status') in ('confirmed','partial_window') and (m.get('secondary_status')!=expect_s or m.get('secondary_value')!=calc_sec):errors.append(f"trace secondary reconstruction mismatch for {pair.get('ad_id')}")
   if m.get('primary_status') in ('confirmed','partial_window') and q['objective']=='cost_per_outcome' and m.get('primary_value')!=calc_cost:errors.append(f"cost per outcome mismatch for {pair.get('ad_id')}")
   if m.get('secondary_meets') is True and calc_sec is not None:
    op=q['secondary_operator'];lim=float(q['secondary_limit_pct']);passed=calc_sec<=lim if op=='<=' else calc_sec>=lim
    if not passed:errors.append(f"secondary limit falsely passed for {pair.get('ad_id')}")
   if m.get('primary_status')=='projected':
    price=m.get('reservation_price_usd');unit=m.get('unit_contribution_usd');incentive=m.get('incentive_cost_usd',0)
    projected=math.floor(price*outs/spend) if price is not None and spend>0 else None
    value=round(projected*(unit-incentive)-price,2) if projected is not None and unit is not None else None
    if projected!=m.get('projected_outcomes') or value!=m.get('primary_value'):errors.append(f"projected net-value arithmetic mismatch for {pair.get('ad_id')}")
   elif q['objective']=='net_value' and m.get('unit_contribution_usd') is not None and m.get('outcomes') is not None:
    expected=round(m['outcomes']*(m['unit_contribution_usd']-m.get('incentive_cost_usd',0))-spend,2)
    if expected!=m.get('primary_value'):errors.append(f"net-value arithmetic mismatch for {pair.get('ad_id')}")
  # A selected pair must have a settled, limit-passing trace metric.
  eligible={(x.get('ad_id'),x.get('scope_id')) for x in t_pairs if x.get('creative_approved') is not False and x.get('metrics',{}).get('historical_primary_status',x.get('metrics',{}).get('primary_status')) in ('confirmed','partial_window') and x.get('metrics',{}).get('secondary_meets') is True and (x.get('metrics',{}).get('primary_status')!='projected' or x.get('metrics',{}).get('primary_value',0)>0)}
  for a in alloc:
   if (a.get('ad_variant_id'),(a.get('scope') or {}).get('scope_id')) not in eligible:errors.append(f"funded pair lacks settled, compliant evidence: {a.get('ad_variant_id')}")
  known={cid}|{r['campaign_id'] for r in reqs}|set(scope_map)|set(ad_map)|{x['delivery_id'] for x in dv.values()}|{x['report_id'] for x in out_rows}|{x['report_id'] for x in sec_rows}|tests_by_id.keys()|{x['limit_id'] for x in limits.execute('select limit_id from ad_limits')}|{x['segment_report_id'] for x in db('video_segment_metrics').execute('select segment_report_id from video_segment_metrics')}
  for ref in refs:
   if ref.get('source_id') not in known:errors.append(f"unknown evidence source {ref.get('source_id')}")
  for c in comps:
   testid=c.get('comparison_id')
   if c.get('status')=='analyzed' and (not testid or testid not in tests_by_id or tests_by_id[testid]>q['as_of']):errors.append(f'comparison not complete by cutoff: {testid}')
   if c.get('status')=='proposed' and (not c.get('varied') or not c.get('held_fixed') or not c.get('decision_rule')):errors.append('incomplete proposed comparison')
   if c.get('status')=='proposed' and 'estimated_cost_usd' in c:
    expected=2*float(c.get('media_per_arm_usd',0))+float(c.get('one_time_fee_usd',0))
    available=budget-allocated
    if abs(float(c['estimated_cost_usd'])-expected)>.011:errors.append('proposed test cost arithmetic mismatch')
    if abs(float(c.get('available_for_test_usd',-999))-available)>.011:errors.append('proposed test balance does not follow rollout allocation')
    if bool(c.get('fits_budget'))!=(available+.001>=expected):errors.append('proposed test budget-fit flag mismatch')
   if c.get('status')=='proposed' and c.get('result_deadline'):
    estimated=c.get('estimated_test_result_date')
    if estimated and c.get('fits_deadline')!=(estimated<=c['result_deadline']):errors.append('proposed test deadline flag mismatch')
  if not metrics and not alloc:notes.append('no report pairs had complete settled compliant evidence; budget correctly remains uncommitted by agent policy')
  if errors:failures+=1;label='FAIL'
  else:label='PASS'
  if notes:warnings+=1
  verdicts.append(f"| {cid} | {label} | {len(t_pairs) if t else 0} evidence pairs; {len(alloc)} funded placements; ${allocated:.2f} allocated / ${unalloc:.2f} unallocated. {'; '.join(errors or notes or ['cutoff, metric, eligibility, limits, citations and budget checks passed'])} |")
 lines=['# Full-run evaluation','',f"Requests evaluated: **{len(reqs)}**",f"Verdicts: **{len(reqs)-failures} PASS**, **{failures} FAIL**; {warnings} cases note that no compliant settled evidence supported funding.",'','The evaluator independently checks output schema and case coverage; parses all JSON arrays; reconciles budget; checks each allocation against campaign, request eligibility, placement creative approval, aggregate scope caps, latest effective ad spend limits, and stated shared caps; verifies trace deliveries and report dates against `as_of`; reconstructs outcomes, CPA, pooled secondary rates, ordinary net value, and projected reservation economics from the underlying records; confirms every funded pair has settled primary evidence and passes the secondary rule; validates cited source IDs and completed comparison cutoff dates; and checks priced test arithmetic and test-result timing fields. A PASS means these deterministic checks passed, not that the recommendation is guaranteed to perform.','', '| Case | Verdict | Evidence and checks |','|---|---|---|',*verdicts,'','## Summary','',f"- Allocated requests: {sum(bool(array(p['allocations_json'])) for p in plans)} / {len(plans)}",f"- Total allocated: ${sum(sum(float(a['allocation_usd']) for a in array(p['allocations_json'])) for p in plans):.2f}",f"- Total unallocated: ${sum(float(p['unallocated_budget_usd']) for p in plans):.2f}",f"- Trace cases: {len(trace_map)}",f"- Evaluator failures: {failures}"]
 Path(args.report).parent.mkdir(parents=True,exist_ok=True);Path(args.report).write_text('\n'.join(lines)+'\n',encoding='utf-8',newline='\n')
 print(f'Evaluated {len(reqs)} cases: {failures} failures; report written to {args.report}')
 if failures:raise SystemExit(1)
if __name__=='__main__':main()
