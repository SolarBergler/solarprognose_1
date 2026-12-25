from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import pruefe_prognosearchive as q
import vergleiche_wettermodelle as cmp
from forecast_reference import build_reference

HASH='a'*64
COMMIT='b'*40
DAY=date(2027,3,28)  # 23-hour local day
SLOT='06'


def fixtures(day=DAY,slot=SLOT):
    target=q.target_for(day,slot)
    begin=q.capture_window(day,slot)[0]
    stamp=begin.astimezone(timezone.utc).isoformat()
    rows=[[t,1.] for t in q.expected_grid(target)]
    energy=len(rows)/12
    weather={}
    for name,step in [('hourly',3600),('minutely_15',900)]:
        grid=q.expected_grid(target,step,False)
        weather[name]={'time':grid,**{field:[1.]*len(grid) for field in
           ['shortwave_radiation','diffuse_radiation','direct_normal_irradiance','temperature_2m','cloud_cover']}}
    model={'status':'ok','powerKWh':energy,'rows':rows,'retrievedAtUtc':stamp,
           'issuedAtUtc':(begin-timedelta(hours=2)).isoformat(),'responseSha256':HASH,'weather':weather,
           'indicators':{'meanCloudCoverPct':90,'horizontalBeamShare':.1}}
    comp={'schema':1,'captureDay':day.isoformat(),'targetDay':target.isoformat(),
          'slot':slot,'capturedAtUtc':stamp,'timezone':'Europe/Berlin',
          'configurationHash':HASH,'physicalHash':HASH,'modelVersion':'Vtest','replayCommit':COMMIT,
          'profiles':{'horizon':{'sha256':HASH},'near':{'sha256':HASH}},
          'models':{key:json.loads(json.dumps(model)) for key in q.MODELS},
          'snowForecast':{'status':'ok','rule':'snow-test','expectedSnowOnModules':False}}
    prod={'day':day.isoformat(),'slot':slot,'recordedAt':stamp,'capturedAtLocal':stamp,
          'modelVersion':'Vtest','modelHash':'fixture','centralConfiguration':{'online':True,'physicalHash':HASH,'configurationHash':HASH},
          'weatherDiagnostics':{'notLive':False},'progressiveCurrent':[[t,1.] for t in q.expected_grid(day)],
          'powerKWh':len(q.expected_grid(day))/12,
          'forecastWeatherSnapshot':{'source':'open-meteo','weather':weather}}
    prod['benchmarkReference']={'schema':1,'status':'ok','targetDay':target.isoformat(),'slot':slot,
          'capturedAtUtc':stamp,'modelVersion':'Vtest','physicalHash':HASH,'configurationHash':HASH,
          'replayCommit':COMMIT,'weatherInputSha256':q.input_hash(weather),
          'maxBrowserReplayDifferenceKW':0,'rows':rows,'powerKWh':energy}
    return comp,prod


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.archive=Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def save(self,comp,prod,day=DAY,slot=SLOT):
        p=self.archive/day.isoformat();p.mkdir(exist_ok=True)
        for path,obj in [(p/f'wettervergleich-{slot}.json',comp),(p/f'{slot}.json',prod)]:
            if obj is not None:path.write_text(json.dumps(obj))

    def test_dst_spring_and_fall(self):
        self.assertEqual(len(q.expected_grid(DAY)),276)
        self.assertEqual(len(q.expected_grid(date(2027,10,31))),300)
        self.assertEqual(len(q.expected_grid(date(2027,3,29))),288)
        for day in (DAY,date(2027,10,31)):
            comp,prod=fixtures(day)
            self.save(comp,prod,day)
            r=q.check_slot(self.archive,day,SLOT)
            self.assertTrue(r['ok'],r['issues'])

    def test_shadow_failure_is_visible_for_new_archive_revision(self):
        a,b=fixtures();a['archiveRevision']='continuous-v3-snow-shadow'
        self.save(a,b)
        self.assertIn('snow_shadow',[x['code'] for x in q.check_slot(self.archive,DAY,SLOT)['issues']])

    def test_good_workflow_cannot_hide_missing_record(self):
        a,b=fixtures();self.save(a,None)
        runs=[{'event':'schedule','created_at':a['capturedAtUtc'],'status':'completed','conclusion':'success'}]
        self.assertIn('production_archive',[x['code'] for x in q.check_slot(self.archive,DAY,SLOT,runs)['issues']])

    def test_invalid_curve_and_missing_model(self):
        a,b=fixtures();a['models']['icon']['rows'][1][0]=a['models']['icon']['rows'][0][0]
        a['models']['ifs']['status']='unavailable';self.save(a,b)
        codes=[x['code'] for x in q.check_slot(self.archive,DAY,SLOT)['issues']]
        self.assertIn('model_icon',codes);self.assertIn('model_ifs',codes)

    def test_delayed_wrong_target_and_stale_run(self):
        a,b=fixtures();a['models']['mosmix']['issuedAtUtc']='2027-03-26T00:00:00Z';self.save(a,b)
        self.assertIn('model_mosmix',[x['code'] for x in q.check_slot(self.archive,DAY,SLOT)['issues']])
        a['targetDay']='2027-03-29';self.save(a,b)
        self.assertIn('comparison_archive',[x['code'] for x in q.check_slot(self.archive,DAY,SLOT)['issues']])
        a,b=fixtures();a['capturedAtUtc']='2027-03-28T07:00:00Z';self.save(a,b)
        self.assertIn('comparison_archive',[x['code'] for x in q.check_slot(self.archive,DAY,SLOT)['issues']])

    def test_evening_is_next_day_and_reference_not_progressive(self):
        a,b=fixtures(DAY,'18');self.save(a,b,DAY,'18')
        self.assertEqual(b['powerKWh'],23)
        self.assertEqual(b['benchmarkReference']['powerKWh'],24)
        self.assertTrue(q.check_slot(self.archive,DAY,'18')['ok'])
        b['benchmarkReference']['targetDay']=DAY.isoformat();self.save(a,b,DAY,'18')
        self.assertIn('reference',[x['code'] for x in q.check_slot(self.archive,DAY,'18')['issues']])

    def test_reference_parity_and_input_hash(self):
        a,b=fixtures();raw=b['benchmarkReference']['rows']
        response={'modelVersion':'Vtest','configurationHash':HASH,'physicalHash':HASH,
                   'forecasts':{'reference':{'rows':raw,'powerKWh':23}}}
        with patch('forecast_reference.subprocess.run') as run:
            run.return_value.stdout=json.dumps(response)
            good=build_reference(b,{'targetDay':DAY.isoformat(),'rows':raw},SLOT,COMMIT)
            b['benchmarkReference']=good
            self.assertEqual(q.validate_benchmark(b,DAY,SLOT)['powerKWh'],23)
            changed=[r[:] for r in raw];changed[3][1]+=.01
            with self.assertRaisesRegex(ValueError,'differ'):
                build_reference(b,{'targetDay':DAY.isoformat(),'rows':changed},SLOT,COMMIT)
        b['forecastWeatherSnapshot']['weather']['hourly']['temperature_2m'][3]=2
        with self.assertRaisesRegex(ValueError,'hash'):
            q.validate_benchmark(b,DAY,SLOT)

    def test_dedicated_watchdog_window(self):
        now=datetime.fromisoformat('2027-03-28T08:19:00+02:00')
        self.assertNotIn((DAY,'06'),q.due_slots(now,2))
        self.assertIn((DAY,'06'),q.due_slots(now+timedelta(minutes=1),2))

    def test_missing_and_failed_runs(self):
        a,b=fixtures();self.save(a,b)
        self.assertFalse(q.check_slot(self.archive,DAY,SLOT,[])['ok'])
        run={'event':'schedule','created_at':a['capturedAtUtc'],'status':'completed','conclusion':'failure'}
        self.assertFalse(q.check_slot(self.archive,DAY,SLOT,[run])['ok'])
        run['conclusion']='success'
        self.assertTrue(q.check_slot(self.archive,DAY,SLOT,[run])['ok'])

    def test_full_day_conflict_and_version_separation(self):
        self.assertEqual(cmp.snow_state([{'condition':'no_snow_on_modules'}]),'unknown')
        clear={'condition':'no_snow_on_modules','coverage':'full_day'}
        self.assertEqual(cmp.snow_state([clear,{'condition':'snow_on_modules'}]),'conflicting')
        a,b=fixtures();self.save(a,b)
        d2=DAY+timedelta(days=1);a2,b2=fixtures(d2)
        a2['modelVersion']=b2['modelVersion']=b2['benchmarkReference']['modelVersion']='Vnext'
        self.save(a2,b2,d2)
        ledger={'dailyEnergy':[{'day':d.isoformat(),'energyKWh':0,'status':'reported'} for d in (DAY,d2)],
                'plantObservations':[{**clear,'day':d.isoformat()} for d in (DAY,d2)]}
        r=cmp.summarize(ledger,self.archive,through=d2)['06']
        self.assertTrue(r['mixedVersionRankingSuppressed'])
        self.assertIsNone(r['scores']['all']['mosmix'])
        self.assertEqual(len(r['byVersion']),2)
        self.assertIsNone(r['byVersion'][0]['scores']['all']['mosmix']['WAPE'])
        self.assertEqual(len(r['productionReferencePairs']),2)


if __name__=='__main__':unittest.main()
