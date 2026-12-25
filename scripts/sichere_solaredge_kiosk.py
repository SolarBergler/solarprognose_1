#!/usr/bin/env python3
"""Read only the existing authorized kiosk endpoints from a private ledger.

No secrets in this code, arguments, or stdout. Never run against a public GitHub
checkout containing the user's ledger; the output stays private. Library version
checks and uploads are the calling automation's responsibility.
"""
import argparse
import concurrent.futures
import copy
import hashlib
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

LOCAL=ZoneInfo('Europe/Berlin')
HOST='monitoring.solaredge.com'
HISTORICAL={'historical_reported_value','historical_reported_value_not_final',
            'historical_reported_rechecked_not_declared_final','reported','final','final_reported_value'}
FINAL={'final','final_reported_value'}


def utc():return datetime.now(timezone.utc).isoformat()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def endpoint(ledger,key):
    url=ledger['source'][key]
    parsed=urllib.parse.urlparse(url)
    if (parsed.scheme!='https' or parsed.hostname!=HOST or parsed.username or parsed.password
            or parsed.port not in (None,443)):
        raise ValueError('Kiosk endpoint not on the approved HTTPS host')
    header=ledger['source']['requestHeader']
    if not isinstance(header,dict) or set(header)!={'X-SE-Guid'} or not isinstance(header['X-SE-Guid'],str) or not header['X-SE-Guid']:
        raise ValueError('Missing authorized kiosk header')
    return url,header


def fetch(ledger,key):
    url,header=endpoint(ledger,key)
    started=utc()
    req=urllib.request.Request(url,headers={**header,'Accept':'application/json','User-Agent':'Mozilla/5.0'})
    with urllib.request.build_opener(NoRedirect()).open(req,timeout=25) as response:
        raw=response.read(8_000_001)
        if len(raw)>8_000_000:raise ValueError('Kiosk response exceeds limit')
        result=json.loads(raw)
        if not isinstance(result,dict):raise ValueError('Kiosk response is not an object')
        return {'retrieval':{'requestUrl':url,'requestStartedAtUtc':started,'capturedAtUtc':utc(),
                             'httpStatus':response.status,'httpDate':response.headers.get('Date'),
                             'bodySha256':hashlib.sha256(raw).hexdigest()},
                'rawBodyText':raw.decode('utf-8'),'response':result,'status':'ok'}


def verify_site(ledger,site):
    if (site.get('status')!='ok' or site['response']['name']!=ledger['site']['name']
            or not math.isclose(float(site['response']['peakPower']),float(ledger['site']['peakPower']),abs_tol=.001)):
        raise ValueError('Kiosk site identity mismatch')


def collect(ledger):
    site=fetch(ledger,'siteDetailsEndpoint')
    verify_site(ledger,site)
    def safe(key):
        try:return fetch(ledger,key)
        except Exception as exc:
            return {'status':'unavailable','errorType':type(exc).__name__,'attemptedAtUtc':utc()}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        e=pool.submit(safe,'energyEndpoint')
        p=pool.submit(safe,'powerEndpoint')
        return {'siteVerification':site,'energy':e.result(),'power':p.result()}


def finite_wh(value):
    return type(value) in (float,int) and math.isfinite(value) and value>=0


def parse_local_day(value):
    ts=datetime.fromisoformat(value.replace('Z','+00:00'))
    if ts.tzinfo is None:raise ValueError('ambiguous kiosk timestamp')
    return ts.astimezone(LOCAL).date().isoformat()


def merge_capture(ledger,capture):
    verify_site(ledger,capture['siteVerification'])
    updated=copy.deepcopy(ledger)
    e,p=capture['energy'],capture['power']
    if e['status']!='ok' and p['status']!='ok':raise ValueError('Neither energy nor power available')
    now=max(v['retrieval']['capturedAtUtc'] for v in (e,p) if v['status']=='ok')
    local=datetime.fromisoformat(now).astimezone(LOCAL)
    today=local.date().isoformat()
    days=updated['dailyEnergy']
    by_day={r['day']:r for r in days}
    if len(days)!=len(by_day):raise ValueError('Duplicate existing daily entries')
    prior_latest=max((r['day'] for r in days if r.get('status') in HISTORICAL and r['day']<today),default=None)
    new_days=[];changes=[];final_conflicts=[];observed=[];errors=[]
    revisions=updated.setdefault('dailyEnergyRevisions',[])
    new_capture=copy.deepcopy(capture)
    def remember(day,wh,source,source_ts,historical,observed_at):
        if not finite_wh(wh): raise ValueError('invalid energy value')
        prev=by_day.get(day)
        desired='historical_reported_value_not_final' if historical else ('evening_reported_value_not_final' if local.hour>=18 else 'intraday_provisional')
        if prev is None:
            entry={'day':day,'firstObservedAtUtc':observed_at,'energyWh':wh,'energyKWh':wh/1000,
                   'observedAtUtc':observed_at,'sourceMeasurementTime':source_ts,
                   'sourceMeasurementTimeMeaning':'Local day bucket label, not a measurement update timestamp' if historical else 'No energy-response update timestamp',
                   'status':desired,'source':source}
            days.append(entry);by_day[day]=entry;new_days.append(day);return
        old_wh=prev.get('energyWh')
        if not finite_wh(old_wh):raise ValueError('invalid existing energy record')
        if prev.get('status') in FINAL:
            if old_wh!=wh:final_conflicts.append(day)
            return
        if prev.get('status') in HISTORICAL and not historical:
            return
        if old_wh!=wh:
            revisions.append({'day':day,'previousEnergyWh':old_wh,'newEnergyWh':wh,'changeWh':wh-old_wh,
                              'previousObservedAtUtc':prev.get('observedAtUtc'),'observedAtUtc':observed_at,
                              'kind':'kiosk_recheck','previousEntry':copy.deepcopy(prev),'source':source})
            prev.update(energyWh=wh,energyKWh=wh/1000,observedAtUtc=observed_at,
                        sourceMeasurementTime=source_ts,source=source)
            changes.append(day)
        prev['lastRecheckedAtUtc']=observed_at;prev['lastRecheckSource']=source
        if historical:
            prev['status']='historical_reported_rechecked_not_declared_final'
            prev['sourceMeasurementTime']=source_ts
            prev['sourceMeasurementTimeMeaning']='Local day bucket label, not a measurement update timestamp'
        else:prev['status']=desired
    if e['status']=='ok':
        try:
            energy_at=e['retrieval']['capturedAtUtc']
            if parse_local_day(energy_at)!=today:raise ValueError('day changed during capture')
            data=e['response'];candidates={};lastweek=data['lastWeekEnergy']
            if not isinstance(lastweek,list):raise ValueError('invalid weekly list')
            for item in lastweek:
                ts=item['measurementTime'];d=parse_local_day(ts)
                if d in candidates or d>today or not finite_wh(item['production']):
                    raise ValueError('invalid or duplicate weekly energy day')
                candidates[d]=(ts,item['production'])
            today_wh=data['todayEnergy']
            if not finite_wh(today_wh):raise ValueError('invalid current energy')
            for d,(ts,wh) in sorted(candidates.items()):
                if d<today:remember(d,wh,'energy.lastWeekEnergy.production',ts,True,energy_at);observed.append(d)
            remember(today,today_wh,'energy.todayEnergy',None,False,energy_at)
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            # Do not accept a structurally invalid energy response, but keep the raw capture.
            updated['dailyEnergy']=copy.deepcopy(ledger['dailyEnergy'])
            updated['dailyEnergyRevisions']=copy.deepcopy(ledger.get('dailyEnergyRevisions',[]))
            by_day={r['day']:r for r in updated['dailyEnergy']}
            changes=[];new_days=[];observed=[];final_conflicts=[]
            errors.append('energy_schema_or_timestamp')
    else:errors.append('energy_unavailable')
    power_points=None;non_null=None;power_grid='unavailable';latest=None
    if p['status']=='ok':
        try:
            rows=p['response']['todayPowerMeasurements']
            if not isinstance(rows,list):raise ValueError('invalid power list')
            values=[r['production'] for r in rows]
            times=[datetime.fromisoformat(r['measurementTime'].replace('Z','+00:00')) for r in rows]
            valid=all(t.tzinfo is not None and t.astimezone(LOCAL).date().isoformat()==today for t in times)
            valid=valid and all(v is None or finite_wh(v) for v in values)
            valid=valid and all((b.astimezone(timezone.utc)-a.astimezone(timezone.utc)).total_seconds()==900 for a,b in zip(times,times[1:]))
            day_date=local.date()
            start=datetime.combine(day_date,datetime.min.time(),LOCAL)
            end=datetime.combine(day_date+timedelta(days=1),datetime.min.time(),LOCAL)
            expected=int((end.timestamp()-start.timestamp())/900)
            valid=valid and len(times)==expected and bool(times) and times[0].timestamp()==start.timestamp()
            power_points=len(rows);non_null=sum(v is not None for v in values)
            power_grid='complete_15_minute_timestamp_grid' if valid else 'unverified_grid'
            latest=p['response'].get('currentPower',{}).get('lastUpdateTime')
            if not valid:errors.append('power_grid_unverified')
        except (ValueError,KeyError,TypeError,AttributeError):
            errors.append('power_schema_invalid')
    else:errors.append('power_unavailable')
    if final_conflicts:errors.append('explicit_final_value_conflict')
    latest_historical=max((d for d,r in by_day.items() if d<today and r.get('status') in HISTORICAL),default=None)
    gaps=[]
    if prior_latest:
        d=datetime.fromisoformat(prior_latest).date()+timedelta(days=1)
        while d<local.date():
            if d.isoformat() not in by_day or by_day[d.isoformat()].get('status') not in HISTORICAL:gaps.append(d.isoformat())
            d+=timedelta(days=1)
    if gaps:errors.append('historical_energy_gap')
    result={'status':'ok' if not errors else 'partial','captureUtc':now,'localDay':today,
            'historicalDaysObserved':observed,'newDays':new_days,'revisedDays':changes,
            'latestHistoricalDay':latest_historical,'missingSinceLastHistorical':gaps,
            'powerPoints':power_points,'nonNullPowerPoints':non_null,'powerGridStatus':power_grid,
            'finalConflicts':final_conflicts,'issues':errors}
    new_capture.update(captureId='solaredge-kiosk-'+now,captureKind='scheduled_or_manual_private_capture',
        interpretation={**result,'rawNullsPreserved':True,'powerSourceLastUpdateTime':latest,
                        'powerValueSemantics':'Not independently verified as interval-average AC power.'})
    updated.setdefault('captures',[]).append(new_capture)
    updated['lastUpdatedAtUtc']=now
    return updated,result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ledger',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if args.output.exists() or args.output.resolve()==args.ledger.resolve():
        parser.error('output must be a new private file')
    try:
        ledger=json.loads(args.ledger.read_bytes())
        updated,summary=merge_capture(ledger,collect(ledger))
        content=json.dumps(updated,ensure_ascii=False,indent=2,allow_nan=False)+'\n'
        # O_EXCL and private permission: never replace an existing file.
        fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as fp:fp.write(content)
        print(json.dumps(summary,ensure_ascii=False,allow_nan=False))
        return 0 if summary['status']=='ok' else 2
    except Exception as exc:
        # Never print an exception containing a secret request URL or header.
        print(json.dumps({'status':'failed','errorType':type(exc).__name__}))
        return 1


if __name__=='__main__':raise SystemExit(main())
