"""Experimental snow persistence, exclusively a shadow signal (no AC derating).

The two trajectories are scenario indices, NOT actual roof snow depth, probabilities,
or calibrated bounds. A missing prior state never establishes a snow-free roof.
"""
from datetime import datetime, time, timedelta
from math import isfinite, sin, radians
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo('Europe/Berlin')
RULE_ID = 'schnee-v2-shadow-1'
# Broad trial assumptions, deliberately not optimized on the local two events.
PARAMETERS = {
    'fast': {'degreeHour': .20, 'ghiKWhM2': 1.0, 'rainMm': .35, 'tiltExponent': 3},
    'slow': {'degreeHour': .035, 'ghiKWhM2': .15, 'rainMm': .08, 'tiltExponent': 3},
    'referenceTiltDeg': 30, 'snowSignalThreshold': .5,
}
SCENARIOS = ('fast', 'slow')


def _number(x):
    return type(x) in (float, int) and isfinite(x)


def _hour(day, hour):
    return int(datetime.combine(day, time(hour), LOCAL).timestamp())


def _fields(config):
    fields = {}
    for panel in config['panels']:
        identity, tilt = panel['id'], panel['tilt']
        if identity in fields or not _number(tilt) or not 0 <= tilt <= 90:
            raise ValueError('Ungültige Dachfeldkonfiguration')
        fields[identity] = {'tiltDeg': tilt, 'name': panel['name']}
    if not fields:
        raise ValueError('Keine Dachfelder')
    return fields


def _risk(values):
    wet = PARAMETERS['snowSignalThreshold']
    if values['fast'] >= wet:
        return 'snow_in_both_scenarios'
    if values['slow'] >= wet:
        return 'snow_in_slow_scenario'
    return 'no_tracked_snow'


def estimate_shadow(target_day, slot, config, snow, previous=None):
    if slot not in ('06', '18'):
        raise ValueError('Unbekannter Archivslot')
    if snow.get('status') != 'ok':
        return {'rule': RULE_ID, 'status': 'unavailable', 'reason': 'Schneewetter nicht verfügbar'}
    fields = _fields(config)
    handoff = _hour(target_day - timedelta(days=1), 13)
    next_handoff = _hour(target_day, 13)
    day_start, day_end = _hour(target_day, 0), _hour(target_day, 18)
    carry = (previous or {}).get('carryState') or {}
    compatible = ((previous or {}).get('rule') == RULE_ID
                  and (previous or {}).get('slot') == slot
                  and (previous or {}).get('parameters') == PARAMETERS
                  and carry.get('hourEndUtc') in (handoff, _hour(target_day - timedelta(days=2), 13))
                  and carry.get('fields') == fields)
    indices = carry.get('indices', {}) if compatible else {}
    if compatible:
        if set(indices) != set(fields):
            raise ValueError('Unvollständiger Schneeübertrag')
        for val in indices.values():
            if set(val) != set(SCENARIOS) or not all(_number(v) and v >= 0 for v in val.values()) or val['fast'] > val['slow']:
                raise ValueError('Ungültiger Schneeübertrag')
    else:
        indices = {key: {s: 0. for s in SCENARIOS} for key in fields}
    # Keep a conservative explicit provenance flag. Neither a model gap nor a
    # zero calculated index can establish real-world snow clearance.
    history = carry.get('historyStartUtc') if compatible else None
    data = snow['inputs']
    if data['columns'] != ['hourEndUtc', 'snowfallCm', 'airC', 'ghiWm2', 'issuedAtUtc']:
        raise ValueError('Unbekannte Schneewetterspalten')
    extras = snow.get('weatherExtras', {})
    rain = {r[0]: r[1] for r in extras.get('rows', [])} if extras.get('columns') == ['hourEndUtc','liquidPrecipitationMm'] else {}
    rows = data['rows']
    if not rows or any(len(row) != 5 for row in rows):
        raise ValueError('Keine vollständigen Schneewetterzeilen')
    if any(b[0] - a[0] != 3600 for a,b in zip(rows, rows[1:])):
        raise ValueError('Lücke in den Schneewetterstunden')
    used = [row for row in rows if not compatible or row[0] > carry['hourEndUtc']]
    if not used or (compatible and used[0][0] != carry['hourEndUtc'] + 3600) or used[-1][0] != day_end or used[0][0] > day_start + 3600:
        raise ValueError('Fehlende vollständige Schneewetterabdeckung')
    history = history if compatible else used[0][0] - 3600
    histories = {key: [] for key in fields}
    next_state = None
    missing_rain = 0
    for t, snowfall, air, ghi, _issue in used:
        if not all(_number(x) for x in (t, snowfall, air, ghi)) or snowfall < 0 or ghi < 0:
            raise ValueError('Ungültiges Schneewetter')
        liquid = rain.get(t)
        if not _number(liquid) or liquid < 0:
            liquid = None
            missing_rain += 1
        for key, field in fields.items():
            previous_values = indices[key]
            # Fresh forecast snowfall is an input index, not measured roof depth.
            # Do not erase existing snow just because precipitation ended.
            if snowfall > 0:
                values = {s: previous_values[s] + snowfall for s in SCENARIOS}
            else:
                values = {}
                for s in SCENARIOS:
                    p = PARAMETERS[s]
                    # Slope affects sliding potential, but thermal/rain melt
                    # remains possible on flat roofs. No instantaneous reset.
                    factor = .35 + .65 * (sin(radians(field['tiltDeg'])) / sin(radians(PARAMETERS['referenceTiltDeg']))) ** p['tiltExponent']
                    thaw = (p['degreeHour'] * max(0., air)
                            + p['ghiKWhM2'] * ghi / 1000 if air >= 0 else 0.)
                    if air > 0 and liquid is not None:
                        thaw += p['rainMm'] * liquid
                    values[s] = max(0., previous_values[s] - factor * thaw)
            indices[key] = values
            if day_start < t <= day_end:
                histories[key].append([t, round(values['fast'], 4), round(values['slow'], 4), _risk(values)])
        if t == next_handoff:
            next_state = {'hourEndUtc': t, 'fields': fields, 'historyStartUtc': history,
                          'prehistoryUnknown': True,
                          'indices': {key: dict(v) for key,v in indices.items()}}
    if next_state is None:
        raise ValueError('Fehlender Schneeübertrag')
    return {
        'rule': RULE_ID, 'status': 'ok', 'slot': slot, 'parameters': PARAMETERS,
        'targetDay': target_day.isoformat(), 'carriedPrevious': bool(compatible),
        'bridgedMissingSlot': bool(compatible and carry['hourEndUtc'] != handoff),
        'prehistoryUnknown': True, 'historyStartUtc': history,
        'rainCoverage': {'knownHours': len(used)-missing_rain, 'missingHours': missing_rain,
                         'interpretation': 'dry-conditional where liquid precipitation is missing'},
        'interpretation': 'Uncalibrated scenario indices only; no verified clearance, coverage fraction, probability or energy correction.',
        'columns': ['hourEndUtc','fastIndex','slowIndex','trackedSnowSignal'],
        'fields': {key: {**v, 'rows': histories[key]} for key,v in fields.items()},
        'carryState': next_state,
    }
