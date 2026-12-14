#!/usr/bin/env python3
"""Deterministic, evidence-led campaign allocator for the December Orchestrate task."""
from __future__ import annotations
import argparse, csv, json, math, sqlite3, re
from datetime import date
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = ['case_id','allocations_json','unallocated_budget_usd','decision_metrics_json','creative_recommendations_json','comparisons_json','evidence_refs_json','rationale']

def load_db(name):
    db=sqlite3.connect(f'file:{ROOT / "dataset" / (name + ".sqlite")}?mode=ro',uri=True); db.row_factory=sqlite3.Row; return db
def rows(db, sql, args=()): return [dict(r) for r in db.execute(sql,args)]
def json_cell(v): return json.dumps(v,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def rnd(x,n=2): return round(float(x),n) if x is not None else None
def report_at(items, cutoff):
    eligible=[r for r in items if r['reported_on']<=cutoff]
    if not eligible: return None
    return max(eligible,key=lambda r:r['reported_on'])
def status(r, cutoff):
    if r is None: return 'unavailable'
    value=r.get('count',r.get('numerator'))
    if value is None: return 'pending' if r.get('settles_on') and r['settles_on']>cutoff else 'unavailable'
    if r.get('settles_on') and r['settles_on']>cutoff: return 'pending'
    return 'confirmed'
def meets(value,op,limit):
    if value is None:return None
    return value<=limit if op=='<=' else value>=limit

class Planner:
  def __init__(self):
    self.dbs={n:load_db(n) for n in ['ads','case_scopes','delivery_report','outcome_reports','secondary_reports','ad_limits','ab_tests','video_segment_metrics']}
    self.ads={r['ad_id']:r for r in rows(self.dbs['ads'],'select * from ads')}
    self.scopes=rows(self.dbs['case_scopes'],'select * from case_scopes')
    self.scope_by_id={r['scope_id']:r for r in self.scopes}
    self.deliveries=rows(self.dbs['delivery_report'],'select * from delivery_report')
    self.deliv_by_id={r['delivery_id']:r for r in self.deliveries}
    self.outcomes=rows(self.dbs['outcome_reports'],'select * from outcome_reports')
    self.secondary=rows(self.dbs['secondary_reports'],'select * from secondary_reports')
    self.limits=rows(self.dbs['ad_limits'],'select * from ad_limits')
    self.ab=rows(self.dbs['ab_tests'],'select * from ab_tests')
    self.segments=rows(self.dbs['video_segment_metrics'],'select * from video_segment_metrics')
    self.briefs={}
    for p in (ROOT/'dataset'/'campaign_briefs').glob('*.md'): self.briefs[p.stem]=p.read_text(encoding='utf-8')
    self.brief_by_campaign={}
    for text in self.briefs.values():
      match=re.search(r'Campaign ID\*\*\s*`([^`]+)`',text)
      if match:self.brief_by_campaign[match.group(1)]=text
    self.out_by_del=defaultdict(list); self.sec_by_del=defaultdict(list)
    for r in self.outcomes:self.out_by_del[r['delivery_id']].append(r)
    for r in self.secondary:self.sec_by_del[r['delivery_id']].append(r)
  def metric(self, delivery_ids, event, secondary_name, cutoff, op, limit):
    spend=0.0; out=0; out_known=False; orefs=[]; ostates=[]; s_num=0; s_den=0; s_known=False; srefs=[]; sstates=[]; pending_out=[]; pending_sec=[]
    for did in delivery_ids:
      d=self.deliv_by_id[did]
      if d['delivery_date']>cutoff: continue
      o=report_at([r for r in self.out_by_del[did] if r['event']==event],cutoff)
      st=status(o,cutoff)
      ostates.append(st)
      if o:
        orefs.append(o['report_id'])
        if st=='confirmed' and o['count'] is not None: out+=o['count']; out_known=True; spend+=d['spend_usd']
        else: pending_out.append(did)
      s=report_at([r for r in self.sec_by_del[did] if r['metric']==secondary_name],cutoff)
      ss=status(s,cutoff)
      sstates.append(ss)
      if s:
        srefs.append(s['report_id'])
        if ss=='confirmed' and s['numerator'] is not None and s['denominator']:
          s_num+=s['numerator']; s_den+=s['denominator']; s_known=True
        else: pending_sec.append(did)
    # A settled zero-outcome cohort is a confirmed count of zero, but its cost per
    # outcome is undefined (JSON null), never a numeric zero-dollar CPA.
    pval=spend/out if out else None
    if ostates and all(x=='confirmed' for x in ostates) and len(ostates)==len(delivery_ids):pstatus='confirmed'
    elif out_known:pstatus='partial_window'
    elif 'pending' in ostates:pstatus='pending'
    else:pstatus='unavailable'
    sval=100*s_num/s_den if s_den else None
    sstatus='confirmed' if s_den and sstates and all(x=='confirmed' for x in sstates) and len(sstates)==len(delivery_ids) else ('partial_window' if s_den else ('pending' if 'pending' in sstates else 'unavailable'))
    return {'spend':spend,'outcomes':out if out_known else None,'primary_value':rnd(pval),'primary_status':pstatus,
      'secondary_value':rnd(sval),'secondary_status':sstatus,'secondary_meets':meets(sval,op,limit),
      'outcome_refs':orefs,'secondary_refs':srefs,'outcome_numerator':s_num if s_known else None,'secondary_denominator':s_den if s_known else None,'pending_outcome_delivery_ids':pending_out,'pending_secondary_delivery_ids':pending_sec}
  def plan(self, req):
    cid=req['case_id']; camp=req['campaign_id']; cutoff=req['as_of']; budget=float(req['budget_usd']); event=req['success_event']; secname=req['secondary_metric']; op=req['secondary_operator']; slimit=float(req['secondary_limit_pct']); objective=req['objective']
    scopes=[s for s in self.scopes if s['case_id']==cid]
    unit_values={adid:float(value) for value,adid in re.findall(r'\$(\d+(?:\.\d+)?)\s+(?:per\b[^.]*?\s+)?for\s+(ad_\d+)',req['question'],re.I)}
    reservation_mode='full-budget alternatives' in req['question'].lower()
    incentive=float(req['incentive_cost_usd'] or 0)
    request_value=float(req['outcome_value_usd']) if req.get('outcome_value_usd') else None
    approval=re.search(r'placement approval requires the shipped creative to use (.*?)(?:\.|$)',req['question'],re.I)
    required_creative=approval.group(1).strip() if approval else None
    def creative_approved(ad):
      if not required_creative:return True
      text=(ad.get('ad_copy') or '')+' '+(ad.get('media_path') or '')
      normalize=lambda z:set(re.findall(r'[a-z0-9]+',z.lower()))-{'the','a','an','to','use','for','with','creative','copy','shipped','or','and','of','collection'}
      hay=normalize(text)
      for alt in re.split(r'\s+or\s+',required_creative,flags=re.I):
        need=normalize(alt)
        if need and len(need & hay)>=min(2,len(need)):return True
      return False
    share=re.search(r'shared cap covers (.*?) together',req['question'],re.I)
    shared_ads=set(re.findall(r'ad_\d+',share.group(1),re.I)) if share else set()
    cap_versions=[(dt,float(v)) for dt,v in re.findall(r'published and effective on (\d{4}-\d{2}-\d{2})\s+(?:was|is)\s+\$(\d+(?:\.\d+)?)',req['question'],re.I) if dt<=cutoff]
    shared_cap=max(cap_versions,key=lambda x:x[0])[1] if cap_versions and shared_ads else math.inf
    # Scored future scopes often have no delivery history under their new scope ID.
    # Retrieve prior observations only from an exact match on all delivery dimensions.
    dims=('country','region','audience','platform','channel','device','os','language','age_band')
    histories=[]
    target_scope_ids={s['scope_id'] for s in scopes}
    for target in scopes:
      sig=tuple(target[k] for k in dims)
      matching_ids={h['scope_id'] for h in self.scopes if tuple(h[k] for k in dims)==sig}
      histories.extend(d for d in self.deliveries if d['scope_id'] in matching_ids and d['delivery_date']<=cutoff and self.ads.get(d['ad_id'],{}).get('campaign_id')==camp)
    # Exact duplicate rows recur under cloned archive scope IDs. Keep one record per
    # identical delivery cohort, preferring the request's own scope record.
    unique_histories={}
    for d in sorted(histories,key=lambda x:(x['scope_id'] not in target_scope_ids,x['delivery_id'])):
      s=self.scope_by_id[d['scope_id']]
      key=(tuple(s[k] for k in dims),d['ad_id'],d['delivery_date'],d['impressions'],d['clicks'],d['interactions'],d['video_starts'],d['spend_usd'])
      unique_histories.setdefault(key,d)
    histories=list(unique_histories.values())
    by_pair=defaultdict(list)
    for d in histories: by_pair[(d['ad_id'],d['scope_id'])].append(d['delivery_id'])
    candidates=[]; observed=[]; refs=[{'source_id':cid,'detail':f"Request objective {objective}, budget ${budget:g}, evidence cutoff {cutoff}, secondary limit {op} {slimit:g}%"}]
    brief=self.brief_by_campaign.get(camp,'')
    goal_match=re.search(r'## What the campaign is about\s*(.*?)(?=\n## |\Z)',brief,re.S)
    success_match=re.search(r'## Success criteria\s*(.*?)(?=\n## |\Z)',brief,re.S)
    brief_goal=' '.join(goal_match.group(1).split()) if goal_match else ''
    brief_success=' '.join(success_match.group(1).split()) if success_match else ''
    if brief:refs.append({'source_id':camp,'detail':f"Campaign brief goal: {brief_goal} Success criteria: {brief_success}"})
    for s in scopes:
      if not s['eligible']: continue
      # Only use matched historical deliveries for this target placement.
      sig=tuple(s[k] for k in dims)
      matching_ids={h['scope_id'] for h in self.scopes if tuple(h[k] for k in dims)==sig}
      for ad in self.ads.values():
        if ad['campaign_id']!=camp or ad['ad_source']!='campaign': continue
        ids=[d['delivery_id'] for d in histories if d['scope_id'] in matching_ids and d['ad_id']==ad['ad_id']]
        if not ids: continue
        m=self.metric(ids,event,secname,cutoff,op,slimit)
        scope_cap=float(s['max_spend_usd'] or 0)
        lims=[x for x in self.limits if x['scope_id']==s['scope_id'] and x['ad_id']==ad['ad_id'] and x['effective_on']<=cutoff and x['reported_on']<=cutoff]
        latest_limit=max(lims,key=lambda x:(x['effective_on'],x['reported_on'])) if lims else None
        adcap=float(latest_limit['max_spend_usd']) if latest_limit and latest_limit['max_spend_usd'] is not None else math.inf
        units=float(latest_limit['remaining_capacity']) if latest_limit and latest_limit['remaining_capacity'] is not None else math.inf
        capacity=units*(m['spend']/m['outcomes']) if math.isfinite(units) and m['outcomes'] else math.inf
        contribution=unit_values.get(ad['ad_id'],request_value)
        if contribution is None and latest_limit:
          match=re.search(r'contribution is \$(\d+(?:\.\d+)?) per qualifying (?:order|unit)',latest_limit['reason'],re.I)
          if match:contribution=float(match.group(1))
        m['historical_primary_status']=m['primary_status']
        if objective=='net_value' and m['outcomes'] is not None and contribution is not None:
          m['unit_contribution_usd']=contribution; m['incentive_cost_usd']=incentive
          if reservation_mode:
            price=adcap if math.isfinite(adcap) else budget
            projected=math.floor(price*m['outcomes']/m['spend']) if m['spend']>0 else 0
            m.update({'reservation_price_usd':rnd(price),'projected_outcomes':projected,'primary_value':rnd(projected*(contribution-incentive)-price),'primary_status':'projected'})
          else:m['primary_value']=rnd(m['outcomes']*(contribution-incentive)-m['spend'])
        elif objective=='net_value':m['primary_value']=None
        elif objective=='max_confirmed_outcomes':m['primary_value']=m['outcomes']
        approved=creative_approved(ad)
        option={'ad':ad,'scope':s,'ids':ids,'m':m,'cap':min(scope_cap,adcap,capacity),'capacity':capacity,'limit':latest_limit,'creative_approved':approved}
        if reservation_mode and objective=='net_value' and 'reservation_price_usd' in m:option['cap']=min(scope_cap,float(m['reservation_price_usd']))
        observed.append(option)
        # Only allocate on complete, settled primary evidence and a demonstrated secondary pass.
        evidence_status=m.get('historical_primary_status',m['primary_status'])
        if not approved or evidence_status not in ('confirmed','partial_window') or m['primary_value'] is None or m['secondary_meets'] is not True: continue
        if reservation_mode and (m['primary_value']<=0 or 'reservation_price_usd' not in m or m['reservation_price_usd']>budget):continue
        if objective=='net_value' and m['primary_value']<=0:continue
        if objective=='max_confirmed_outcomes' and not (m['outcomes'] and m['outcomes']>0):continue
        candidates.append(option)
    # Cost efficiency is primary; tie-break on more volume and then stable IDs.
    if objective=='cost_per_outcome': candidates.sort(key=lambda c:(c['m']['primary_value'],-(c['m']['outcomes'] or 0),c['ad']['ad_id'],c['scope']['scope_id']))
    elif objective=='net_value': candidates.sort(key=lambda c:(-c['m']['primary_value'],c['ad']['ad_id'],c['scope']['scope_id']))
    else: candidates.sort(key=lambda c:(-(c['m']['outcomes'] or 0),c['ad']['ad_id'],c['scope']['scope_id']))
    chosen=[]; left=budget; scope_left={s['scope_id']:(float(s['max_spend_usd']) if s['max_spend_usd'] is not None else math.inf) for s in scopes}; group_left=shared_cap
    for c in candidates:
      group_room=group_left if c['ad']['ad_id'] in shared_ads else math.inf
      amt=(float(c['m']['reservation_price_usd']) if reservation_mode else min(left,c['cap'],scope_left[c['scope']['scope_id']],group_room))
      amt=min(amt,left,c['cap'],scope_left[c['scope']['scope_id']],group_room)
      if math.isfinite(c['capacity']): amt=min(amt,c['capacity'])
      amt=math.floor(max(0,amt)*100)/100
      if amt<=0: continue
      chosen.append((c,amt)); left=round(left-amt,2)
      scope_left[c['scope']['scope_id']]-=amt
      if c['ad']['ad_id'] in shared_ads:group_left-=amt
      if left<=0 or reservation_mode:break
    # Metrics for all evidence bearing pairs support auditability, not only funded rows.
    metric_rows=[]
    for c in sorted(observed,key=lambda x:(x['ad']['ad_id'],x['scope']['scope_id'])):
      m=c['m']; metric_rows.append({'ad_variant_id':c['ad']['ad_id'],'scope':{'scope_id':c['scope']['scope_id']},'spend_usd':rnd(m['spend']),'qualifying_outcomes':m['outcomes'],
        'primary':{'name':objective,'value':m['primary_value'],'unit':'USD per outcome' if objective=='cost_per_outcome' else ('net USD' if objective=='net_value' else 'count'),'status':m['primary_status'],**{k:m[k] for k in ('unit_contribution_usd','incentive_cost_usd','reservation_price_usd','projected_outcomes') if k in m}},
        'secondary':{'name':secname,'value':m['secondary_value'],'unit':'percent','status':m['secondary_status'],'operator':op,'limit':slimit,'meets_limit':m['secondary_meets']}})
      refs.extend([{'source_id':c['scope']['scope_id'],'detail':f"Eligible {c['scope']['region']} placement; scope spend cap {('$'+format(c['scope']['max_spend_usd'],'.2f')) if c['scope']['max_spend_usd'] is not None else 'not specified'}."}])
      refs.extend({'source_id':r,'detail':'Settled qualifying outcome evidence used in the reconstructed metric.'} for r in m['outcome_refs'])
      refs.extend({'source_id':r,'detail':'Settled secondary count and denominator used to check the limit.'} for r in m['secondary_refs'])
      refs.extend({'source_id':did,'detail':'Delivery excluded from the settled primary window because its outcome report is pending or unavailable.'} for did in c['ids'] if did in m['pending_outcome_delivery_ids'])
      refs.extend({'source_id':did,'detail':'Delivery excluded from the settled secondary denominator because its secondary report is pending or unavailable.'} for did in c['ids'] if did in m['pending_secondary_delivery_ids'])
      refs.append({'source_id':c['ad']['ad_id'],'detail':f"Creative catalog record: {c['ad']['media_path'] or 'copy only'}; CTA {c['ad']['cta'] or 'unspecified'}."})
      if c.get('limit'):
        refs.append({'source_id':c['limit']['limit_id'],'detail':f"Latest ad limit effective {c['limit']['effective_on']}: max spend {c['limit']['max_spend_usd']}; {c['limit']['reason']}"})
    allocations=[{'ad_variant_id':c['ad']['ad_id'],'scope':{'scope_id':c['scope']['scope_id']},'allocation_usd':amt} for c,amt in chosen]
    # Completed tests are reported with original design notes; every delivery must be observed by cutoff.
    comparisons=[]; case_ids={d['delivery_id'] for d in histories}
    grouped=defaultdict(list)
    for a in self.ab:
      if a['delivery_id'] in case_ids and a['reported_on']<=cutoff: grouped[a['comparison_id']].append(a)
    for testid,arms in sorted(grouped.items()):
      arm_names=[]; findings=[]; arm_groups=defaultdict(list)
      for a in arms:arm_groups[a['arm_id']].append(a)
      for arm_id,entries in sorted(arm_groups.items()):
        delivery_ids=list(dict.fromkeys(x['delivery_id'] for x in entries)); ds=[self.deliv_by_id[did] for did in delivery_ids]
        arm_names.append(arm_id); ad_ids=sorted({d['ad_id'] for d in ds})
        m=self.metric(delivery_ids,event,secname,cutoff,op,slimit)
        label='cost/outcome';primary=m['primary_value']
        if objective=='max_confirmed_outcomes':label='confirmed outcomes';primary=m['outcomes']
        elif objective=='net_value':
          contribution=unit_values.get(ad_ids[0],request_value) if ad_ids else request_value
          arm_limits=[x for x in self.limits if x['scope_id']==ds[0]['scope_id'] and x['ad_id']==ad_ids[0] and x['effective_on']<=cutoff and x['reported_on']<=cutoff] if ds and ad_ids else []
          latest_arm=max(arm_limits,key=lambda x:(x['effective_on'],x['reported_on'])) if arm_limits else None
          if contribution is None and latest_arm:
            z=re.search(r'contribution is \$(\d+(?:\.\d+)?) per qualifying (?:order|unit)',latest_arm['reason'],re.I)
            if z:contribution=float(z.group(1))
          if contribution is not None and m['outcomes'] is not None:
            label='net value';primary=rnd(m['outcomes']*(contribution-incentive)-m['spend'])
          else:label='qualifying outcomes';primary=m['outcomes']
        secondary_counts=f"{m['outcome_numerator']}/{m['secondary_denominator']}" if m['secondary_denominator'] else 'counts unavailable'
        findings.append(f"{arm_id} ({', '.join(ad_ids)}; deliveries {', '.join(delivery_ids)}): spend ${m['spend']:.2f}, qualifying outcomes {m['outcomes']}, {label} {primary}, {secname} {m['secondary_value']}% from {secondary_counts} ({m['secondary_status']}; meets limit {m['secondary_meets']}; limit {op} {slimit:g}%).")
      comparisons.append({'status':'analyzed','comparison_id':testid,'arms':arm_names,'varied':[arms[0]['changed_element']],'held_fixed':[arms[0]['held_fixed']],'finding':' '.join(findings)})
      refs.extend({'source_id':testid,'detail':x} for x in [f"Completed comparison design: {arms[0]['changed_element']}.",f"Arms: {', '.join(arm_names)}."])
    benchmark_notes=[]
    for refid in dict.fromkeys(re.findall(r'\bdelivery_\d+\b',req['question'])):
      d=self.deliv_by_id.get(refid)
      if not d:
        refs.append({'source_id':refid,'detail':'Question-specified delivery reference is absent from the supplied delivery report.'});benchmark_notes.append(f"{refid} is unavailable in the supplied records.");continue
      ad=self.ads.get(d['ad_id'],{});scope=self.scope_by_id.get(d['scope_id'],{})
      outcome=report_at([x for x in self.out_by_del[refid] if x['event']==event],cutoff)
      secondary=report_at([x for x in self.sec_by_del[refid] if x['metric']==secname],cutoff)
      outcome_ok=bool(outcome and status(outcome,cutoff)=='confirmed')
      secondary_ok=bool(secondary and status(secondary,cutoff)=='confirmed' and secondary.get('denominator'))
      same_scope=any(tuple(scope.get(k) for k in dims)==tuple(s.get(k) for k in dims) for s in scopes if s['eligible'])
      usable=bool(outcome_ok and secondary_ok and same_scope)
      if usable:detail=f"{refid} is a dimension-matched peer reference with the same settled qualifying event and secondary metric; spend ${d['spend_usd']:.2f}, outcomes {outcome['count']}, {secname} {100*secondary['numerator']/secondary['denominator']:.2f}% from {secondary['numerator']}/{secondary['denominator']}. It can benchmark this decision, subject to peer-brand differences."
      else:
        gaps=[]
        if not same_scope:gaps.append('scope dimensions differ from the eligible client placement')
        if not outcome_ok:gaps.append('the request’s qualifying event is unavailable or unsettled')
        if not secondary_ok:gaps.append('the requested secondary metric is unavailable or unsettled')
        detail=f"{refid} ({ad.get('brand','unknown')} {ad.get('ad_source','unknown')} ad, {scope.get('region','unknown')}, {scope.get('channel','unknown')}) is not a quantitative benchmark because {'; '.join(gaps)}. Use its creative only as a qualitative reference."
      refs.append({'source_id':refid,'detail':detail});benchmark_notes.append(f"{refid} {'is dimension- and metric-comparable' if usable else 'is only a qualitative reference; its scope or measurement does not match'}.")
    qtext=req['question']; wants_test=bool(re.search(r'\b(test|comparison)\b',qtext,re.I))
    if (len(candidates)>=2 or (wants_test and (candidates or observed))) and (not comparisons or wants_test):
      specified=re.search(r'test slot in ([^.,;]+)',qtext,re.I)
      target_region=specified.group(1).strip() if specified else None
      base_pool=candidates or [x for x in observed if x['creative_approved']]
      test_pool=[x for x in base_pool if not target_region or target_region.lower() in x['scope']['region'].lower()]
      if not test_pool:test_pool=base_pool
      a=test_pool[0];same=[x for x in test_pool if x['scope']['scope_id']==a['scope']['scope_id'] and x['ad']['ad_id']!=a['ad']['ad_id']]
      if same:b=same[0]
      else:
        alt=next((x for x in observed if x['creative_approved'] and x['scope']['scope_id']==a['scope']['scope_id'] and x['ad']['ad_id']!=a['ad']['ad_id']),None)
        if alt:b=alt
        else:
          altad=next((ad for ad in self.ads.values() if ad['campaign_id']==camp and ad['ad_source']=='campaign' and ad['ad_id']!=a['ad']['ad_id']),None)
          b={'ad':altad,'scope':a['scope']} if altad else a
      varied='creative execution'
      if a['ad']['media_path']!=b['ad']['media_path']:varied='attached creative (image/video)'
      elif a['ad']['ad_copy']!=b['ad']['ad_copy']:varied='ad copy'
      draft=re.search(r'draft creative question is [‘\']([^’\']+)[’\']',qtext,re.I)
      if draft:varied=draft.group(1)
      else:
        action=re.search(r'(?:test|comparison) that ([^.]+)',qtext,re.I)
        if action:varied=action.group(1).strip()
      proposed={'status':'proposed','comparison_id':None,'arms':[a['ad']['ad_id'],b['ad']['ad_id']],'varied':[varied],'held_fixed':[a['scope']['region']+' audience',a['scope']['channel'],'offer and equal budget per arm'],'decision_rule':f"After both arms settle, prefer the arm with better {objective} only if {secname} remains {op} {slimit:g}%."}
      min_media=re.search(r'at least \$(\d+(?:\.\d+)?) of media per arm',req['question'],re.I)
      fee=re.search(r'plus a one-time \$(\d+(?:\.\d+)?) setup fee',req['question'],re.I)
      if min_media:
        each=float(min_media.group(1));oneoff=float(fee.group(1)) if fee else 0.0
        estimated=2*each+oneoff
        proposed.update({'estimated_cost_usd':round(estimated,2),'available_for_test_usd':round(left,2),'fits_budget':left+0.001>=estimated,'media_per_arm_usd':each,'one_time_fee_usd':oneoff})
        proposed['decision_rule']+=f" Test only if the post-rollout balance covers ${estimated:.2f} (${each:.2f} per arm plus ${oneoff:.2f} setup)."
      # A request's rollout decision deadline is not treated as a test-result deadline.
      out_lags=[];sec_lags=[]
      for d in histories:
        od=report_at([x for x in self.out_by_del[d['delivery_id']] if x['event']==event and x['count'] is not None],cutoff)
        sr=report_at([x for x in self.sec_by_del[d['delivery_id']] if x['metric']==secname and x['numerator'] is not None],cutoff)
        if od and status(od,cutoff)=='confirmed':out_lags.append((date.fromisoformat(od['reported_on'])-date.fromisoformat(d['delivery_date'])).days)
        if sr and status(sr,cutoff)=='confirmed':sec_lags.append((date.fromisoformat(sr['reported_on'])-date.fromisoformat(d['delivery_date'])).days)
      if out_lags:proposed['historical_outcome_reporting_lag_median_days']=sorted(out_lags)[len(out_lags)//2]
      if sec_lags:proposed['historical_secondary_reporting_lag_median_days']=sorted(sec_lags)[len(sec_lags)//2]
      proposed['timing_note']='Historical reporting lags are shown as planning context; allow both primary and secondary windows to settle. No separate test delivery schedule is supplied.'
      if re.search(r'(review date|deadline|timing).{0,80}(support|test|result)|(?:support|meet).{0,50}(review date|deadline)',qtext,re.I) and req.get('decision_deadline'):
        lags=[x for x in (proposed.get('historical_outcome_reporting_lag_median_days'),proposed.get('historical_secondary_reporting_lag_median_days')) if x is not None]
        if lags:
          estimated=date.fromisoformat(cutoff).toordinal()+max(lags)+1
          estimated_date=date.fromordinal(estimated).isoformat()
          proposed.update({'result_deadline':req['decision_deadline'],'assumed_delivery_days':1,'estimated_test_result_date':estimated_date,'fits_deadline':estimated_date<=req['decision_deadline'],'timing_note':'Estimated from the slower historical median reporting lag plus a one-day minimum delivery flight, assuming the test starts at the cutoff; actual delivery duration could extend the result date.'})
        else:proposed.update({'result_deadline':req['decision_deadline'],'fits_deadline':None,'timing_note':'No settled historical reporting lag was available for both metrics, so test-result timing against the review date is undetermined.'})
      comparisons.append(proposed)
    creatives=[]
    for c,amt in chosen:
      ad=c['ad']; media=ad['media_path']; elem='copy and call to action'; ref=ad['ad_copy'] or ad['cta'] or media
      if media.lower().endswith(('.mp4','.mov')):
        ss=[x for x in self.segments if x['delivery_id'] in c['ids'] and x['reported_on']<=cutoff]
        if ss:
          best=max(ss,key=lambda x:((x['cta_clicks'] or 0)/max(1,x['playbacks_at_start']),x['playbacks_at_end']/max(1,x['playbacks_at_start']))); elem='video segment'; ref=f"{best['segment_start_ms']/1000:.1f}s–{best['segment_end_ms']/1000:.1f}s; {best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} starts; {media}"
          refs.append({'source_id':best['segment_report_id'],'detail':f"Segment {ref}."})
      elif media:
        ref=f"{media}; copy: {ad['ad_copy'] or ''}; CTA: {ad['cta'] or ''}"
      change=f"Keep the evidence-supported creative in {c['scope']['region']}; test one isolated creative change in the proposed comparison where applicable."
      reason='This ad and scope have settled qualifying outcomes and the secondary metric meets the client limit.'
      if elem=='video segment':
        change=f"Test a cut that opens with the {best['segment_start_ms']/1000:.1f}s–{best['segment_end_ms']/1000:.1f}s segment; hold the offer and audience fixed."
        reason=f"The segment generated {best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} starts; this supports testing the opening position, while qualifying outcomes still determine funding."
      creatives.append({'ad_variant_id':ad['ad_id'],'element':elem,'reference':ref,'proposed_change':change,'reason':reason,'source_id':c['ids'][0]})
    for c,amt in chosen:
      d=self.deliv_by_id[c['ids'][0]]; refs.append({'source_id':d['delivery_id'],'detail':f"{c['ad']['ad_id']} delivered in {c['scope']['region']}; historical spend ${d['spend_usd']:.2f}."})
    if not candidates: rationale=('No eligible ad met the placement’s required creative specification and evidence/secondary checks; keep the budget unallocated.' if required_creative else 'No eligible ad and scope had both settled qualifying outcome evidence and a demonstrated pass on the secondary limit by the cutoff; keep the budget unallocated pending settled, compliant evidence.')
    else:
      partial=any(c['m']['primary_status']=='partial_window' or c['m']['secondary_status']=='partial_window' for c,_ in chosen)
      rationale=f"Fund {', '.join(c['ad']['ad_id']+' in '+c['scope']['region'] for c,_ in chosen)} against the brief’s goal ({brief_goal}). Use settled qualifying outcomes and secondary-rate denominators. {'Metrics cover only settled cohorts; pending reports remain excluded.' if partial else ''} {' '.join(benchmark_notes)} Allocation is capped by approved scope/ad room; ${left:.2f} stays unallocated where compliant evidence or capacity does not support more spend."
    return {'case_id':cid,'allocations':allocations,'unallocated':round(left,2),'metrics':metric_rows,'creatives':creatives,'comparisons':comparisons,'refs':refs,'rationale':rationale,'trace':{'case_id':cid,'as_of':cutoff,'objective':objective,'brief_goal':brief_goal,'brief_success':brief_success,'required_creative':required_creative,'scope_ids':[s['scope_id'] for s in scopes],'eligible_scope_ids':[s['scope_id'] for s in scopes if s['eligible']],'candidate_count':len(candidates),'candidate_pairs':[{'ad_id':c['ad']['ad_id'],'scope_id':c['scope']['scope_id'],'creative_approved':c['creative_approved'],'delivery_ids':c['ids'],'metrics':c['m'],'allocation_usd':next((v for cc,v in chosen if cc is c),0)} for c in observed],'selected':allocations,'unallocated':round(left,2)}}
  def close(self):
    for d in self.dbs.values():d.close()

def run(input_path=None,output_path=None,trace_path=None):
  input_path=Path(input_path or ROOT/'dataset'/'marketing_requests.csv'); output_path=Path(output_path or ROOT/'output.csv'); trace_path=Path(trace_path or ROOT/'code'/'traces'/'scored_run.jsonl')
  planner=Planner(); requests=list(csv.DictReader(input_path.open(encoding='utf-8-sig',newline=''))); plans=[planner.plan(r) for r in requests]
  output_path.parent.mkdir(parents=True,exist_ok=True); trace_path.parent.mkdir(parents=True,exist_ok=True)
  with output_path.open('w',encoding='utf-8',newline='') as f:
    w=csv.writer(f,lineterminator='\n');w.writerow(HEADER)
    for p in plans:w.writerow([p['case_id'],json_cell(p['allocations']),f"{p['unallocated']:.2f}",json_cell(p['metrics']),json_cell(p['creatives']),json_cell(p['comparisons']),json_cell(p['refs']),p['rationale']])
  with trace_path.open('w',encoding='utf-8',newline='\n') as f:
    for p in plans:f.write(json.dumps(p['trace'],ensure_ascii=False,separators=(',',':'))+'\n')
  planner.close(); print(f"Generated {len(plans)} plans at {output_path}; traces: {trace_path}")

if __name__=='__main__':
  ap=argparse.ArgumentParser();ap.add_argument('--input',default=None);ap.add_argument('--output',default=None);ap.add_argument('--traces',default=None);args=ap.parse_args();run(args.input,args.output,args.traces)
