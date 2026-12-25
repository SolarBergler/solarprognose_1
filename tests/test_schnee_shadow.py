import copy
import sys
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import schnee_shadow as sh
import schneeprognose as old

DAY = date(2026, 12, 1)
CONFIG = {'panels': [{'id': 'steep', 'name':'Steep', 'tilt':37}, {'id':'flat','name':'Flat','tilt':20}]}


def weather(day, snow=0, temp=0, ghi=0, rain=None, earlier=1):
    start = sh._hour(day-timedelta(days=earlier),13)
    end = sh._hour(day,18)
    rows = [[t, snow if t==start+3600 else 0, temp, ghi, '2026-11-29T12:00:00+00:00'] for t in range(start+3600,end+1,3600)]
    return {'status':'ok','inputs': {'columns':['hourEndUtc','snowfallCm','airC','ghiWm2','issuedAtUtc'],'rows':rows},
            'weatherExtras':{'columns':['hourEndUtc','liquidPrecipitationMm'],'rows':[[row[0],rain] for row in rows]}}


class SnowShadowTest(unittest.TestCase):
    def forecast(self, **kw):
        return sh.estimate_shadow(DAY,'06',CONFIG,weather(DAY,**kw))

    def test_large_snow_survives_short_thaw(self):
        w=weather(DAY,snow=20,temp=-2)
        for row in w['inputs']['rows'][-2:]: row[2]=3
        s=sh.estimate_shadow(DAY,'06',CONFIG,w)
        for f in s['fields'].values():
            self.assertEqual(f['rows'][-1][-1],'snow_in_both_scenarios')

    def test_slope_and_rain(self):
        dry=self.forecast(snow=20,temp=3,rain=0)
        wet=self.forecast(snow=20,temp=3,rain=2)
        def last(doc,field): return doc['fields'][field]['rows'][-1][2]
        self.assertLess(last(dry,'steep'),last(dry,'flat'))
        self.assertLess(last(wet,'flat'),last(dry,'flat'))
        self.assertEqual(wet['rainCoverage']['missingHours'],0)

    def test_persistence_slot_isolation_and_unknown_rain(self):
        p=self.forecast(snow=20,temp=-3)
        w=weather(DAY+timedelta(days=1),temp=0)
        q=sh.estimate_shadow(DAY+timedelta(days=1),'06',CONFIG,w,p)
        self.assertTrue(q['carriedPrevious'])
        self.assertTrue(q['prehistoryUnknown'])
        self.assertEqual(q['rainCoverage']['knownHours'],0)
        self.assertEqual(q['fields']['flat']['rows'][-1][2],20)
        q=sh.estimate_shadow(DAY+timedelta(days=1),'18',CONFIG,w,p)
        self.assertFalse(q['carriedPrevious'])
        self.assertEqual(q['fields']['flat']['rows'][-1][-1],'no_tracked_snow')
        self.assertTrue(q['prehistoryUnknown'])

    def test_bridge_only_if_complete_input(self):
        p=self.forecast(snow=20,temp=-3)
        day=DAY+timedelta(days=2)
        q=sh.estimate_shadow(day,'06',CONFIG,weather(day,earlier=2),p)
        self.assertTrue(q['bridgedMissingSlot'])
        self.assertEqual(q['fields']['flat']['rows'][-1][2],20)
        with self.assertRaises(ValueError):
            sh.estimate_shadow(day,'06',CONFIG,weather(day),p)

    def test_invalid_input_and_unavailable(self):
        w=weather(DAY)
        w['inputs']['rows'].pop(5)
        with self.assertRaises(ValueError): sh.estimate_shadow(DAY,'06',CONFIG,w)
        self.assertEqual(sh.estimate_shadow(DAY,'06',CONFIG,{'status':'unavailable'})['status'],'unavailable')

    def test_fresh_snow_adds_to_rest_and_dst(self):
        p=self.forecast(snow=20,temp=-3)
        day=DAY+timedelta(days=1)
        q=sh.estimate_shadow(day,'06',CONFIG,weather(day,snow=5,temp=-3),p)
        self.assertEqual(q['fields']['flat']['rows'][-1][2],25)
        for day,hours in ((date(2027,3,28),17),(date(2027,10,31),19)):
            q=sh.estimate_shadow(day,'06',CONFIG,weather(day))
            self.assertEqual(len(q['fields']['flat']['rows']),hours)

    def test_config_change_resets_carry(self):
        p=self.forecast(snow=20)
        c=copy.deepcopy(CONFIG);c['panels'][0]['tilt']=25
        day=DAY+timedelta(days=1)
        self.assertFalse(sh.estimate_shadow(day,'06',c,weather(day),p)['carriedPrevious'])

    def test_reference_fetch_rain_unavailable_falls_back(self):
        import json,io
        issue=datetime(2026,11,30,12,tzinfo=timezone.utc)
        d={'hourly_units':{'snowfall':'cm','temperature_2m':'°C','shortwave_radiation':'W/m²'},
           'hourly':{'time':[int(issue.timestamp())+3600],'snowfall':[1],'temperature_2m':[0],'shortwave_radiation':[50]}}
        with patch.object(old,'urlopen',side_effect=[OSError('optional unavailable'),io.BytesIO(json.dumps(d).encode())]) as mocked:
            x=old.fetch_icon_run(issue,{'latitude':50,'longitude':10})
        self.assertEqual(mocked.call_count,2);self.assertEqual(x['liquid'],{})
        self.assertEqual(next(iter(x['rows'].values())),(1,0,50))

    def test_reference_fetch_rain_and_showers(self):
        import json,io
        issue=datetime(2026,11,30,12,tzinfo=timezone.utc)
        t=int(issue.timestamp())+3600
        d={'hourly_units':{'snowfall':'cm','temperature_2m':'°C','shortwave_radiation':'W/m²','rain':'mm','showers':'mm'},
           'hourly':{'time':[t,t+3600],'snowfall':[1,0],'temperature_2m':[0,3],'shortwave_radiation':[50,0],'rain':[1,None],'showers':[2,3]}}
        with patch.object(old,'urlopen',return_value=io.BytesIO(json.dumps(d).encode())):
            x=old.fetch_icon_run(issue,{'latitude':50,'longitude':10})
        self.assertEqual(x['liquid'],{t:3})
