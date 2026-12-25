#!/usr/bin/env python3
"""Compare the archived PV forecast vintages with locally recorded SolarEdge totals."""
import argparse
import json
import math
from datetime import date, datetime, timedelta
from itertools import combinations
from pathlib import Path
from statistics import mean, median

from archiviere_wettervergleich import DATA, FIRST_DAY, LOCAL, MODELS, forecast_window, parse_timestamp
from pruefe_prognosearchive import (
    checked_json, comparison_metadata, validate_candidate, production_metadata,
    validate_benchmark, curve_energy, capture_window,
)
from collections import defaultdict

IDS = tuple(MODELS)
MIXES = {
    'mean:' + '+'.join(models): models
    for count in range(2, len(IDS) + 1)
    for models in combinations(IDS, count)
}


def score(rows, key):
    errors = [row['forecasts'][key] - row['actualKWh'] for row in rows]
    if not errors:
        return None
    actual = sum(row['actualKWh'] for row in rows)
    return {'days': len(errors), 'MAE': mean(map(abs, errors)),
            'RMSE': math.sqrt(mean(e * e for e in errors)), 'bias': mean(errors),
            'WAPE': 100 * sum(map(abs, errors)) / actual if actual else None,
            'cumulativeErrorKWh': sum(errors)}


def predicted_regime(indicators):
    clouds = median(indicators[key]['meanCloudCoverPct'] for key in IDS)
    beam = median(indicators[key]['horizontalBeamShare'] for key in IDS)
    if clouds >= 80 and beam <= .15:
        return 'overcastForecast'
    if beam >= .35:
        return 'substantialDirectForecast'
    return 'otherForecast'


def read_archive(day, slot, archive):
    capture = day - timedelta(days=slot == '18')
    path = archive / capture.isoformat() / f'wettervergleich-{slot}.json'
    if not path.exists():
        return None
    obj = json.loads(path.read_bytes())
    observed = parse_timestamp(obj['capturedAtUtc']).astimezone(LOCAL)
    if (obj['schema'] != 1 or obj['targetDay'] != day.isoformat() or obj['slot'] != slot
            or forecast_window(slot, observed) != (capture, day)):
        raise ValueError(f'Archivstand passt nicht zum Zieltag: {path}')
    comparison_metadata(obj,capture,slot)
    # Keep per-model validation separate; a malformed model must not hide valid candidates.
    problems={}
    for key in IDS:
        try:
            validate_candidate(obj.get('models',{}).get(key),key,capture,slot)
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            problems[key]=str(exc)
    obj['validationProblems']=problems
    return obj


def snow_state(observations):
    covered=any(row.get('condition')=='snow_on_modules' for row in observations)
    # A spot check or clear observation of a subset is not a full-day label.
    full_clear=any(row.get('condition')=='no_snow_on_modules'
                   and row.get('coverage')=='full_day' for row in observations)
    if covered and full_clear: return 'conflicting'
    if covered: return 'snow'
    if full_clear: return 'clear_full_day'
    return 'unknown'


ACTUAL_STATUSES={'reported','final','final_reported_value','historical_reported_value',
                 'historical_reported_value_not_final','historical_reported_rechecked_not_declared_final'}


def valid_actual(actual):
    value=actual.get('energyKWh')
    return (actual.get('status') in ACTUAL_STATUSES and type(value) in (int,float)
            and math.isfinite(value) and value>=0
            and ('energyWh' not in actual or type(actual['energyWh']) in (int,float)
                 and math.isfinite(actual['energyWh']) and abs(actual['energyWh']/1000-value)<=.00051))


def read_benchmark(day,slot,archive):
    capture=day-timedelta(days=slot=='18')
    path=archive/capture.isoformat()/f'{slot}.json'
    if not path.exists(): return None
    doc=checked_json(path)
    production_metadata(doc,capture,slot)
    if doc.get('benchmarkReference'):
        ref=validate_benchmark(doc,capture,slot)
        return {'kind':'certified_unfrozen','powerKWh':ref['powerKWh'],
                'modelVersion':ref['modelVersion'],'physicalHash':ref['physicalHash'],
                'configurationHash':ref['configurationHash'],'replayCommit':ref['replayCommit']}
    # A legacy morning progressive curve contains old forecast intervals. It
    # is intentionally NOT scored as a pure morning vintage.
    if slot!='18':return None
    next_path=archive/day.isoformat()/'06.json'
    if not next_path.exists():return None
    next_doc=checked_json(next_path)
    production_metadata(next_doc,day,'06')
    original=next_doc.get('original',{})
    start,end=capture_window(capture,'18')
    at=original.get('at')
    identity=doc['centralConfiguration']
    if (original.get('kind')!='Vorabend' or original.get('sourceModelVersion')
            or type(at) not in (int,float) or not start.timestamp()*1000<=at<end.timestamp()*1000
            or original.get('configurationHash')!=identity['configurationHash']
            or next_doc['centralConfiguration']['physicalHash']!=identity['physicalHash']
            or next_doc.get('modelVersion')!=doc['modelVersion']):
        return None
    return {'kind':'legacy_stored_vorabend','powerKWh':curve_energy(original['values'],day),
            'modelVersion':doc['modelVersion'],'physicalHash':identity['physicalHash'],
            'configurationHash':identity['configurationHash']}


def score_groups(groups,keys):
    return {name:{key:score(rows,key) for key in keys} for name,rows in groups.items()}


def snow_check(days):
    outcomes = {
        'hit': [], 'miss': [], 'falseAlarm': [], 'correctNoSnow': [],
        'warningWithoutObservation': [], 'unknownObservation': [], 'unavailableForecast': [],
    }
    for row in days:
        forecast, observed = row['snowForecast'], row['snowObserved']
        if forecast is None:
            result = 'unavailableForecast'
        elif observed is None:
            result = 'warningWithoutObservation' if forecast else 'unknownObservation'
        elif observed:
            result = 'hit' if forecast else 'miss'
        else:
            result = 'falseAlarm' if forecast else 'correctNoSnow'
        outcomes[result].append(row['day'])
    return outcomes


def summarize(ledger, archive=DATA, through=None):
    # Only completed local target days; no calendar cutoff.
    through = through or (datetime.now(LOCAL).date() - timedelta(days=1))
    observations=defaultdict(list)
    for row in ledger.get('plantObservations',[]):
        if isinstance(row,dict) and isinstance(row.get('day'),str): observations[row['day']].append(row)
    actual_lists=defaultdict(list)
    for row in ledger['dailyEnergy']:actual_lists[row['day']].append(row)
    actuals={day:rows[0] for day,rows in actual_lists.items() if len(rows)==1}
    duplicate_days={day for day,rows in actual_lists.items() if len(rows)>1}
    output = {}
    for slot in ('06', '18'):
        days = []
        for offset in range((through - FIRST_DAY).days + 1):
            day = FIRST_DAY + timedelta(days=offset)
            archive_problems={}
            try:
                record=read_archive(day,slot,archive)
            except (ValueError,TypeError,KeyError,AttributeError,OSError) as exc:
                record=None
                archive_problems['archive']=str(exc)
            if record is None: archive_problems.setdefault('archive','missing')
            actual = actuals.get(day.isoformat(), {})
            date_key = day.isoformat()
            condition=snow_state(observations[date_key])
            try:
                benchmark=read_benchmark(day,slot,archive)
            except (ValueError,TypeError,KeyError,AttributeError,OSError) as exc:
                benchmark=None
                archive_problems['benchmark']=str(exc)
            raw_actual=actual.get('energyKWh')
            safe_actual=raw_actual if type(raw_actual) in (float,int) and math.isfinite(raw_actual) and raw_actual>=0 else None
            row = {'day': day.isoformat(), 'actualKWh': safe_actual,
                   'actualStatus': actual.get('status'), 'capturedAtUtc': None,
                   'modelVersion':None,'configurationHash':None,
                   'physicalHash': None, 'forecasts': {}, 'indicators': {},
                   'benchmark':benchmark,'archiveProblems':archive_problems,
                   'actualValid':valid_actual(actual),
                   'actualDuplicate':date_key in duplicate_days,'snowState':condition,
                   'absoluteErrors': {}, 'nearestSingleModels': [], 'predictedRegime': None,
                   'snowObserved': True if condition=='snow' else False if condition=='clear_full_day' else None,
                   'snowForecast': None}
            if record:
                row['capturedAtUtc'], row['physicalHash'] = record['capturedAtUtc'], record['physicalHash']
                row['modelVersion']=record.get('modelVersion')
                row['configurationHash']=record.get('configurationHash')
                row['archiveProblems'].update(record.get('validationProblems',{}))
                snow = record.get('snowForecast') or {}
                if snow.get('status') == 'ok' and isinstance(snow.get('expectedSnowOnModules'),bool):
                    row['snowForecast'] = snow['expectedSnowOnModules']
                for key, model in record['models'].items():
                    if key in MODELS and model['status'] == 'ok' and key not in record.get('validationProblems',{}):
                        row['forecasts'][key] = model['powerKWh']
                        row['indicators'][key] = model.get('indicators',{})
            days.append(row)
        matched = [d for d in days if d['actualKWh'] is not None]
        comparable = [d for d in matched if d['snowObserved'] is False and d['actualValid']]
        common = [d for d in comparable if all(key in d['forecasts'] for key in IDS)]
        for row in common:
            try: row['predictedRegime'] = predicted_regime(row['indicators'])
            except (KeyError,TypeError,ValueError): row['predictedRegime']='unknownForecast'
            row['forecasts'].update({
                key: mean(row['forecasts'][model] for model in models)
                for key, models in MIXES.items()
            })
        for row in matched:
            actual_kwh = row['actualKWh']
            if not (type(actual_kwh) in (int,float) and math.isfinite(actual_kwh) and actual_kwh>=0): continue
            errors = {key: abs(value - actual_kwh) for key, value in row['forecasts'].items()}
            available_models = [key for key in IDS if key in errors]
            if available_models and row in comparable:
                smallest = min(errors[key] for key in available_models)
                row['nearestSingleModels'] = [
                    key for key in available_models if math.isclose(errors[key], smallest, abs_tol=1e-9)
                ]
            row['absoluteErrors'] = errors
        regimes = {
            name: [d for d in common if d['predictedRegime'] == name]
            for name in ('overcastForecast', 'substantialDirectForecast', 'otherForecast')
        }
        groups = {'all': common, **regimes,
                  'firstTwoWeeks': [d for d in common if d['day'] < (FIRST_DAY + timedelta(days=14)).isoformat()],
                  'sinceFirstTwoWeeks': [d for d in common if d['day'] >= (FIRST_DAY + timedelta(days=14)).isoformat()]}
        keys = (*IDS, *MIXES)
        versions=defaultdict(list)
        for row in common:
            versions[(row['modelVersion'],row['physicalHash'],row['configurationHash'])].append(row)
        by_version=[]
        reference_pairs=[]
        for (version,phys,config),samples in versions.items():
            samples_regimes={name:[d for d in samples if d['predictedRegime']==name]
                             for name in ('overcastForecast','substantialDirectForecast','otherForecast')}
            entry={'modelVersion':version,'physicalHash':phys,'configurationHash':config,
                   'commonDays':[d['day'] for d in samples],
                   'first30DayMilestoneReached':len(samples)>=30,
                   'scores':score_groups({'all':samples,**samples_regimes},keys)}
            by_version.append(entry)
            for kind in ('certified_unfrozen','legacy_stored_vorabend'):
                paired=[]
                for row in samples:
                    ref=row.get('benchmark')
                    if (ref and ref['kind']==kind and ref['modelVersion']==version
                            and ref['physicalHash']==phys and ref['configurationHash']==config):
                        # Copy: the four-model common set remains independent of the reference.
                        paired.append({**row,'forecasts':{**row['forecasts'],'production':ref['powerKWh']}})
                if paired:
                    reference_pairs.append({'kind':kind,'modelVersion':version,
                        'physicalHash':phys,'configurationHash':config,
                        'commonDays':[d['day'] for d in paired],
                        'scores':{key:score(paired,key) for key in (*keys,'production')}})
        production_groups=defaultdict(list)
        for row in comparable:
            ref=row.get('benchmark')
            if ref:
                group=(ref['kind'],ref['modelVersion'],ref['physicalHash'],ref['configurationHash'])
                production_groups[group].append({**row,'forecasts':{'production':ref['powerKWh']}})
        production_only=[{'kind':kind,'modelVersion':version,'physicalHash':phys,'configurationHash':config,
                          'commonDays':[r['day'] for r in samples],'score':score(samples,'production')}
                         for (kind,version,phys,config),samples in production_groups.items()]
        output[slot] = {
            'targetDays': len(days), 'actualDays': len(matched),
            'availablePerModel': {key: sum(key in d['forecasts'] for d in days) for key in IDS},
            'commonDays': [d['day'] for d in common],
            'scores':score_groups(groups,keys) if len(versions)<=1 else score_groups({k:[] for k in groups},keys),
            'mixedVersionRankingSuppressed':len(versions)>1,
            'byVersion':by_version,'productionReferencePairs':reference_pairs,'productionOnlyByVersion':production_only,
            'dataGaps':[{ 'day':d['day'],'archiveProblems':d['archiveProblems'],
                          'actualValid':d['actualValid'],'actualDuplicate':d['actualDuplicate'],
                          'snowState':d['snowState']} for d in days
                        if d['archiveProblems'] or not d['actualValid'] or d['snowState']!='clear_full_day'],
            'timeSeriesStatus':'not_scored_without_verified_actual_interval_semantics',
            'snowCheck': snow_check(days),
            'dailyValues': days,
        }
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('solar_edge_ledger', type=Path)
    parser.add_argument('--archive', type=Path, default=DATA)
    parser.add_argument('--through', type=date.fromisoformat, help='Letzter abgeschlossener Zieltag (ISO-Datum)')
    args = parser.parse_args()
    ledger = json.loads(args.solar_edge_ledger.read_bytes())
    print(json.dumps(summarize(ledger, args.archive, args.through), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
