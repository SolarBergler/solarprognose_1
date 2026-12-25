#!/usr/bin/env python3
"""Read-only validation of original PV archive vintages, not a forecast or backfill."""
import argparse
import hashlib
import json
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo('Europe/Berlin')
MODELS = ('mosmix', 'icon', 'ifs', 'best-match')
START_CAPTURE = date(2026, 12, 24)
REFERENCE_FROM = datetime(2026, 12, 25, 18, tzinfo=LOCAL)
ARCHIVE = Path(__file__).resolve().parents[1] / 'prognosen'


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp missing timezone')
    return dt


def finite_number(x):
    return type(x) in (int, float) and math.isfinite(x)


def valid_hash(x):
    return isinstance(x, str) and re.fullmatch(r'[a-f0-9]{64}', x) is not None


def day_bounds(day):
    return tuple(int(datetime.combine(d, time(), LOCAL).timestamp())
                 for d in (day, day + timedelta(days=1)))


def expected_grid(day, step=300, midpoints=True):
    start, end = day_bounds(day)
    return list(range(start + (step // 2 if midpoints else step),
                      end if midpoints else end + 1, step))


def capture_window(day, slot):
    start = datetime.combine(day, time(int(slot)), LOCAL)
    return start, start + timedelta(hours=2)


def in_window(value, capture_day, slot):
    begin, end = capture_window(capture_day, slot)
    return begin <= timestamp(value) < end


def target_for(capture_day, slot):
    return capture_day + timedelta(days=slot == '18')


def input_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                           ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def curve_energy(rows, day):
    if not isinstance(rows, list) or len(rows) != len(expected_grid(day)):
        raise ValueError('wrong interval count')
    if any(not isinstance(row, list) or len(row) < 2 or not finite_number(row[0])
           or not finite_number(row[1]) or row[1] < 0 for row in rows):
        raise ValueError('invalid power row')
    if [row[0] for row in rows] != expected_grid(day):
        raise ValueError('incorrect or duplicate 5-minute timestamp')
    return math.fsum(row[1] / 12 for row in rows)


def validate_curve(rows, energy, day, tolerance=1e-6):
    calculated = curve_energy(rows, day)
    if not finite_number(energy) or energy < 0 or abs(calculated-energy) > tolerance:
        raise ValueError('daily energy differs from power integral')
    return calculated


def validate_candidate(model, key, capture_day, slot):
    if not isinstance(model, dict) or model.get('status') != 'ok':
        raise ValueError('model missing or unavailable')
    target = target_for(capture_day, slot)
    validate_curve(model.get('rows'), model.get('powerKWh'), target)
    retrieval = timestamp(model['retrievedAtUtc'])
    begin, end = capture_window(capture_day, slot)
    if not begin - timedelta(hours=2) <= retrieval < end:
        raise ValueError('retrieval outside capture period')
    issued = model.get('issuedAtUtc')
    if issued is None:
        if key != 'best-match':
            raise ValueError('missing issue time')
    else:
        age = retrieval - timestamp(issued)
        if not timedelta(0) <= age <= timedelta(hours=8 if key == 'mosmix' else 24):
            raise ValueError('weather run future or stale')
    if not valid_hash(model.get('responseSha256')):
        raise ValueError('missing response hash')
    weather = model['weather']
    for name, step, required in (
            ('hourly', 3600, ('shortwave_radiation', 'diffuse_radiation',
                              'direct_normal_irradiance', 'temperature_2m', 'cloud_cover')),
            ('minutely_15', 900, ('shortwave_radiation', 'diffuse_radiation',
                               'direct_normal_irradiance', 'temperature_2m'))):
        if name == 'minutely_15' and key == 'mosmix':
            continue
        data = weather[name]
        grid = expected_grid(target, step, midpoints=False)
        if data.get('time') != grid:
            raise ValueError(f'{name} weather timestamp grid invalid')
        for field in required:
            vals = data.get(field)
            if not isinstance(vals, list) or len(vals) != len(grid):
                raise ValueError(f'{name} weather field {field} incomplete')
            if any(v is not None and (not finite_number(v) or
                   (field.endswith('radiation') or field.endswith('irradiance')) and v < 0)
                   for v in vals):
                raise ValueError(f'{name} weather field {field} invalid')
    return True


def comparison_metadata(doc, capture_day, slot):
    if (doc.get('schema') != 1 or doc.get('captureDay') != capture_day.isoformat()
            or doc.get('targetDay') != target_for(capture_day, slot).isoformat()
            or doc.get('slot') != slot or doc.get('timezone') != str(LOCAL)
            or not in_window(doc['capturedAtUtc'], capture_day, slot)):
        raise ValueError('comparison date, target, slot or capture window invalid')
    if not valid_hash(doc.get('physicalHash')) or not valid_hash(doc.get('configurationHash')):
        raise ValueError('comparison missing physical or configuration hash')
    if not isinstance(doc.get('modelVersion'), str) or not doc['modelVersion']:
        raise ValueError('comparison missing model version')
    if capture_window(capture_day,slot)[0]>=REFERENCE_FROM and not re.fullmatch('[a-f0-9]{40}', doc.get('replayCommit') or ''):
        raise ValueError('comparison missing checkout commit')
    profiles = doc.get('profiles', {})
    if not all(valid_hash(profiles.get(key, {}).get('sha256')) for key in ('horizon','near')):
        raise ValueError('missing shading profile hashes')


def production_metadata(doc, capture_day, slot):
    if (doc.get('day') != capture_day.isoformat() or doc.get('slot') != slot
            or not in_window(doc['recordedAt'], capture_day, slot)
            or not in_window(doc['capturedAtLocal'], capture_day, slot)):
        raise ValueError('production date, slot or capture window invalid')
    central = doc.get('centralConfiguration', {})
    if not (central.get('online') is True and valid_hash(central.get('physicalHash'))
            and valid_hash(central.get('configurationHash')) and doc.get('modelVersion')
            and doc.get('modelHash')):
        raise ValueError('invalid production model identity')
    if doc.get('weatherDiagnostics', {}).get('notLive') is not False:
        raise ValueError('non-live production weather')
    validate_curve(doc.get('progressiveCurrent'), doc.get('powerKWh'), capture_day, .2)


def validate_benchmark(doc, capture_day, slot):
    ref = doc.get('benchmarkReference', {})
    if ref.get('status') != 'ok' or ref.get('schema') != 1:
        raise ValueError('no certified independent production reference')
    target = target_for(capture_day, slot)
    if ref.get('targetDay') != target.isoformat() or ref.get('slot') != slot:
        raise ValueError('reference target/slot mismatch')
    if ref.get('capturedAtUtc') != doc.get('recordedAt'):
        raise ValueError('reference capture time mismatch')
    central = doc['centralConfiguration']
    if (ref.get('physicalHash') != central['physicalHash']
            or ref.get('configurationHash') != central['configurationHash']
            or ref.get('modelVersion') != doc.get('modelVersion')):
        raise ValueError('reference model mismatch')
    if not re.fullmatch('[a-f0-9]{40}', ref.get('replayCommit', '')):
        raise ValueError('missing reproducible replay commit')
    if not finite_number(ref.get('maxBrowserReplayDifferenceKW')) or not 0 <= ref['maxBrowserReplayDifferenceKW'] <= 1e-7:
        raise ValueError('browser/replay parity failed')
    snap = doc['forecastWeatherSnapshot']
    if input_hash(snap['weather']) != ref.get('weatherInputSha256'):
        raise ValueError('reference weather input hash mismatch')
    validate_curve(ref.get('rows'), ref.get('powerKWh'), target)
    return ref


def checked_json(path):
    if not path.is_file():
        raise ValueError('file missing')
    try:
        obj = json.loads(path.read_bytes())
    except (ValueError, OSError):
        raise ValueError('invalid JSON or unreadable file') from None
    if not isinstance(obj, dict):
        raise ValueError('archive not an object')
    return obj


def check_slot(archive, capture_day, slot, runs=None):
    target = target_for(capture_day, slot)
    infos = {'captureDay':capture_day.isoformat(), 'targetDay':target.isoformat(),
             'slot':slot,'expectedIntervals':len(expected_grid(target)),
             'issues':[], 'models':{}, 'production':{}, 'snow':{}}
    def problem(code, exc):
        infos['issues'].append({'code':code, 'detail':str(exc)})
    directory = archive / capture_day.isoformat()
    try:
        comp = checked_json(directory / f'wettervergleich-{slot}.json')
        comparison_metadata(comp, capture_day, slot)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        problem('comparison_archive', exc)
        comp = None
    if comp:
        infos['comparisonVersion'] = comp['modelVersion']
        infos['physicalHash'] = comp['physicalHash']
        infos['configurationHash'] = comp['configurationHash']
        for key in MODELS:
            model = comp.get('models',{}).get(key,{})
            try:
                validate_candidate(model, key, capture_day, slot)
                infos['models'][key] = {'status':'ok','powerKWh':model['powerKWh'],
                     'issuedAtUtc':model.get('issuedAtUtc'),'retrievedAtUtc':model['retrievedAtUtc']}
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                infos['models'][key] = {'status':'unavailable_or_invalid'}
                problem('model_'+key, exc)
        snow = comp.get('snowForecast',{})
        infos['snow']={'status':snow.get('status','missing'),'rule':snow.get('rule')}
        if snow.get('status') != 'ok' or not isinstance(snow.get('expectedSnowOnModules'),bool):
            problem('snow', 'snow forecast missing or unavailable')
        if comp.get('archiveRevision') == 'continuous-v3-snow-shadow' or 'snowShadow' in comp:
            shadow = comp.get('snowShadow') or {}
            try:
                if shadow.get('status') != 'ok' or shadow.get('rule') != 'schnee-v2-shadow-1':
                    raise ValueError('snow shadow missing or unavailable')
                if shadow.get('slot') != slot or shadow.get('targetDay') != target.isoformat():
                    raise ValueError('incorrect snow shadow slot or target')
                fields = shadow['fields']
                if not fields or set(fields) != set(shadow['carryState']['fields']):
                    raise ValueError('incomplete snow shadow fields')
                start, _ = day_bounds(target)
                finish = int(datetime.combine(target,time(18),LOCAL).timestamp())
                for field in fields.values():
                    rows = field['rows']
                    if [r[0] for r in rows] != list(range(start+3600,finish+1,3600)):
                        raise ValueError('incomplete snow shadow hourly series')
                    if any(len(r)!=4 or not all(finite_number(v) for v in r[1:3])
                           or not 0 <= r[1] <= r[2] or r[3] not in
                           ('snow_in_both_scenarios','snow_in_slow_scenario','no_tracked_snow') for r in rows):
                        raise ValueError('invalid snow shadow scenario')
                rain = shadow['rainCoverage']
                infos['snow']['shadow'] = {'status':'ok','rule':shadow['rule'],
                     'missingRainHours':rain['missingHours'],'carriedPrevious':shadow['carriedPrevious']}
                if rain['missingHours']:
                    problem('snow_shadow_rain', 'liquid precipitation unavailable for some hours; dry-conditional scenarios only')
            except (ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
                infos['snow']['shadow'] = {'status':'unavailable_or_invalid'}
                problem('snow_shadow',exc)

    else:
        infos['models']={key:{'status':'missing'} for key in MODELS}
    try:
        prod = checked_json(directory / f'{slot}.json')
        production_metadata(prod, capture_day, slot)
        infos['production']={'status':'ok','modelVersion':prod['modelVersion'],
              'powerKWhProgressive':prod['powerKWh']}
        central=prod['centralConfiguration']
        if comp and (comp['physicalHash'] != central['physicalHash'] or
                comp['configurationHash'] != central['configurationHash'] or
                comp['modelVersion'] != prod['modelVersion']):
            problem('model_identity', 'production and candidate model version/hash differ')
        if prod.get('benchmarkReference') or capture_window(capture_day,slot)[0] >= REFERENCE_FROM:
            try:
                ref = validate_benchmark(prod,capture_day,slot)
                if comp and comp.get('replayCommit')!=ref['replayCommit']:
                    problem('replay_commit','production and weather comparison checkout commits differ')
                infos['production']['reference']={'status':'ok','powerKWh':ref['powerKWh'],
                                                     'replayCommit':ref['replayCommit']}
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                infos['production']['reference']={'status':'unavailable_or_invalid'}
                problem('reference',exc)
        else:
            infos['production']['reference']={'status':'legacy_no_certified_reference'}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        infos['production']={'status':'missing_or_invalid'}
        problem('production_archive',exc)
    if runs is not None:
        matching=[]
        begin,end=capture_window(capture_day,slot)
        for run in runs:
            try:
                if run.get('event')=='schedule' and begin <= timestamp(run['created_at']) < end:
                    matching.append(run)
            except (ValueError,TypeError,KeyError,AttributeError):
                continue
        matching.sort(key=lambda r:r.get('created_at',''))
        infos['workflowRuns']=[{key:r.get(key) for key in ('id','status','conclusion','html_url')} for r in matching]
        if not matching or matching[-1].get('status')!='completed' or matching[-1].get('conclusion')!='success':
            problem('workflow_run','scheduled production workflow missing or not successful')
    infos['ok']=not infos['issues']
    return infos


def due_slots(now, count):
    # Allow the original 2-hour capture window plus 20-minute runner timeout.
    due=[]
    for offset in range(0, count+2):
        day=now.astimezone(LOCAL).date()-timedelta(days=offset)
        if day<START_CAPTURE: continue
        for slot in ('18','06'):
            if now >= capture_window(day,slot)[1]+timedelta(minutes=20):
                due.append((day,slot))
    return list(reversed(due[:count]))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path,default=ARCHIVE)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--runs',type=Path,help='GitHub Actions workflow runs API JSON')
    parser.add_argument('--count',type=int,default=2)
    parser.add_argument('--from-day',type=date.fromisoformat)
    parser.add_argument('--through-day',type=date.fromisoformat)
    parser.add_argument('--now',type=timestamp)
    args=parser.parse_args()
    now=args.now or datetime.now(timezone.utc)
    if args.count<1: parser.error('count must be >=1')
    if (args.from_day is None) != (args.through_day is None):
        parser.error('provide both dates for explicit historical inspection')
    if args.from_day:
        if args.through_day<args.from_day:parser.error('bad range')
        slots=[(args.from_day+timedelta(days=n),slot)
               for n in range((args.through_day-args.from_day).days+1)
               for slot in ('06','18')
               if now >= capture_window(args.from_day+timedelta(days=n),slot)[1]+timedelta(minutes=20)]
    else:
        slots=due_slots(now,args.count)
    issues=[]
    runs=None
    if args.runs:
        try:
            runs=checked_json(args.runs)['workflow_runs']
            if not isinstance(runs,list): raise ValueError('bad run list')
        except (ValueError,KeyError,TypeError) as exc:
            issues.append({'code':'workflow_api','detail':str(exc)})
    report={'schema':1,'checkedAtUtc':now.astimezone(timezone.utc).isoformat(),
            'slots':[check_slot(args.archive,day,slot,runs) for day,slot in slots],
            'issues':issues}
    if not slots and not args.from_day:issues.append({'code':'no_slots','detail':'No expected due slots'})
    report['ok']=bool(not issues and all(s['ok'] for s in report['slots']))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+'\n')
    print(f"PV quality: {sum(s['ok'] for s in report['slots'])}/{len(report['slots'])} slots complete")
    for s in report['slots']:
        print(s['captureDay'],s['slot'], 'OK' if s['ok'] else 'FAIL',
              ', '.join(i['code'] for i in s['issues']))
    for i in issues: print(i['code'],i['detail'])
    return 0 if report['ok'] else 1


if __name__=='__main__':
    raise SystemExit(main())
