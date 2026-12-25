"""Certified raw production curve for the actual capture, distinct from progressive view."""
import json
import re
import subprocess
from datetime import date
from pathlib import Path
from pruefe_prognosearchive import (
    curve_energy, validate_curve, target_for, input_hash, production_metadata,
)

ROOT=Path(__file__).resolve().parent.parent


def build_reference(doc, raw, slot, commit, root=ROOT):
    if slot not in ('06','18') or not isinstance(commit,str) or not re.fullmatch('[a-f0-9]{40}',commit):
        raise ValueError('missing scheduled slot or reproducible commit')
    capture=date.fromisoformat(doc['day'])
    target=target_for(capture,slot)
    snap=doc['forecastWeatherSnapshot']
    weather=snap['weather']
    central=doc['centralConfiguration']
    if raw.get('targetDay')!=target.isoformat():
        raise ValueError('browser raw forecast belongs to wrong target day')
    rows=raw['rows']
    energy=curve_energy(rows,target)
    p=subprocess.run(['node',str(root/'scripts/wettermodell_rechenkern.cjs')],
                    input=json.dumps({'day':target.isoformat(),'forecasts':{'reference':weather}},allow_nan=False),
                    capture_output=True,text=True,cwd=root,timeout=60,check=True)
    replay=json.loads(p.stdout)
    if (replay['modelVersion']!=doc['modelVersion'] or replay['physicalHash']!=central['physicalHash']
            or replay['configurationHash']!=central['configurationHash']):
        raise ValueError('browser and checkout identities differ')
    calc=replay['forecasts']['reference']
    validate_curve(calc['rows'],calc['powerKWh'],target)
    difference=max(abs(a[1]-b[1]) for a,b in zip(rows,calc['rows'],strict=True))
    if difference>1e-7:
        raise ValueError('raw browser and checkout replay curves differ')
    return {'schema':1,'status':'ok','slot':slot,'targetDay':target.isoformat(),
            'capturedAtUtc':doc['recordedAt'],'modelVersion':doc['modelVersion'],
            'physicalHash':central['physicalHash'],'configurationHash':central['configurationHash'],
            'replayCommit':commit,'weatherInputSha256':input_hash(weather),
            'maxBrowserReplayDifferenceKW':difference,'powerKWh':energy,
            'rows':rows,'source':snap['source'],'sourceIssuedAtMs':snap.get('sourceIssuedAtMs')}
