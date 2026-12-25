import sys
import unittest
from pathlib import Path
from datetime import datetime,timedelta
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from sichere_solaredge_kiosk import merge_capture,endpoint

DAY='2026-12-25'
STAMP='2026-12-25T19:30:00+00:00'

def base():
    return {'site':{'name':'synthetic','peakPower':5},'source':{'energyEndpoint':'https://monitoring.solaredge.com/example','requestHeader':{'X-SE-Guid':'fixture'}},
            'dailyEnergy':[{'day':'2026-12-23','energyWh':3,'energyKWh':.003,'status':'intraday_provisional'}],
            'plantObservations':[{'day':'2026-12-23','condition':'snow_on_modules'}],
            'captures':[]}

def capture():
    rows=[{'measurementTime':(datetime.fromisoformat(DAY+'T00:00:00+01:00')+timedelta(minutes=15*i)).isoformat(),'production':None} for i in range(96)]
    return {'siteVerification':{'status':'ok','response':{'name':'synthetic','peakPower':5}},
            'energy':{'status':'ok','retrieval':{'capturedAtUtc':STAMP},'response':{'todayEnergy':0,
                       'lastWeekEnergy':[{'measurementTime':'2026-12-23T00:00:00+01:00','production':4},
                                         {'measurementTime':'2026-12-24T00:00:00+01:00','production':0}]}},
            'power':{'status':'ok','retrieval':{'capturedAtUtc':STAMP},'response':{'todayPowerMeasurements':rows}}}

class KioskTests(unittest.TestCase):
    def test_update_keeps_previous_revision_and_zero_values(self):
        old=base();c=capture();j,s=merge_capture(old,c)
        self.assertEqual(s['status'],'ok')
        self.assertEqual(len(j['dailyEnergy']),3)
        self.assertEqual(j['dailyEnergy'][0]['energyWh'],4)
        self.assertEqual(j['dailyEnergyRevisions'][0]['previousEnergyWh'],3)
        self.assertEqual(j['dailyEnergy'][1]['energyWh'],0)
        self.assertEqual(j['dailyEnergy'][2]['status'],'evening_reported_value_not_final')
        self.assertEqual(j['plantObservations'],old['plantObservations'])
        self.assertEqual(old['dailyEnergy'][0]['energyWh'],3)
        self.assertEqual(s['nonNullPowerPoints'],0)

    def test_wrong_site_or_host_rejected(self):
        c=capture();c['siteVerification']['response']['name']='other'
        with self.assertRaises(ValueError): merge_capture(base(),c)
        old=base();old['source']['energyEndpoint']='https://monitoring.solaredge.com.example.org/'
        with self.assertRaises(ValueError):endpoint(old,'energyEndpoint')

    def test_bad_energy_preserves_raw_capture_and_prior_data(self):
        c=capture();c['energy']['response']['todayEnergy']=-1
        j,s=merge_capture(base(),c)
        self.assertEqual(j['dailyEnergy'],base()['dailyEnergy'])
        self.assertEqual(s['status'],'partial')
        self.assertEqual(len(j['captures']),1)

    def test_final_value_not_overwritten(self):
        old=base();old['dailyEnergy'][0]['status']='final'
        j,s=merge_capture(old,capture())
        self.assertEqual(j['dailyEnergy'][0]['energyWh'],3)
        self.assertIn('explicit_final_value_conflict',s['issues'])

    def test_power_outage_does_not_delete_energy(self):
        c=capture();c['power']={'status':'unavailable'}
        j,s=merge_capture(base(),c)
        self.assertEqual(len(j['dailyEnergy']),3)
        self.assertEqual(s['status'],'partial')

if __name__=='__main__':unittest.main()
