from datetime import datetime, time, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import archiviere_wettervergleich as archive
import schneeprognose as snow_rule
import vergleiche_wettermodelle as comparison


class WeatherComparisonTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat('2026-11-22T18:02:00+01:00')
        self.day = archive.FIRST_DAY
        self.start, self.end = archive.day_bounds(self.day)

    def weather(self, level):
        def component(step, fields):
            times = list(range(self.start + step, self.end + 1, step))
            return {'time': times, **{k: [(
                10 if k == 'temperature_2m' else 95 if k == 'cloud_cover' else
                level if k in ('shortwave_radiation', 'diffuse_radiation') else 0
            )] * len(times) for k in fields}}
        return {'hourly': component(3600, archive.HOURLY_FIELDS),
                'minutely_15': component(900, archive.FIELDS)}

    def test_time_windows_preserve_original_forecast_lead(self):
        self.assertEqual(archive.forecast_window('18', self.now)[1], self.day)
        self.assertEqual(archive.forecast_window('06', self.now.replace(day=23, hour=6))[1], self.day)
        self.assertIsNone(archive.forecast_window('06', self.now.replace(hour=6)))
        with self.assertRaises(ValueError):
            archive.forecast_window('18', self.now.replace(hour=20))
        self.assertEqual(archive.forecast_window('18', self.now.replace(month=12, day=13))[1].isoformat(), '2026-12-14')
        self.assertEqual(archive.forecast_window('06', datetime.fromisoformat('2027-07-01T06:02:00+02:00'))[1].isoformat(), '2027-07-01')
        self.assertEqual(archive.forecast_window('18', datetime.fromisoformat('2028-12-31T18:01:00+01:00'))[1].isoformat(), '2029-01-01')

    def test_best_match_retries_tls_timeout_with_same_url_and_valid_weather(self):
        weather = self.weather(130)
        location = {'latitude': 50, 'longitude': 10}
        payload = json.dumps(weather).encode()
        with (patch.object(archive, 'urlopen', side_effect=[
                URLError(TimeoutError('TLS handshake timed out')), BytesIO(payload)]) as fetch,
              patch.object(archive, 'sleep') as sleep):
            result = archive.download_model('best-match', '06', self.day, location)

        self.assertEqual(fetch.call_count, 2)
        urls = [call.args[0] for call in fetch.call_args_list]
        self.assertEqual(urls, [result['sourceUrl']] * 2)
        self.assertTrue(urls[0].startswith('https://api.open-meteo.com/v1/forecast?'))
        self.assertIsNone(result['issuedAtUtc'])
        self.assertEqual(archive.weather_for_day(result['weather'], self.day, True), weather)
        self.assertEqual([call.kwargs['timeout'] for call in fetch.call_args_list], [18, 22])
        sleep.assert_called_once_with(2)

    def test_best_match_retries_are_bounded_and_do_not_retry_other_models(self):
        location = {'latitude': 50, 'longitude': 10}
        error = URLError(TimeoutError('TLS handshake timed out'))
        for model, attempts in [('best-match', 3), ('icon', 1)]:
            with self.subTest(model=model):
                with (patch.object(archive, 'urlopen', side_effect=error) as fetch,
                      patch.object(archive, 'sleep') as sleep):
                    with self.assertRaises(URLError):
                        archive.download_model(model, '06', self.day, location)
                self.assertEqual(fetch.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

    def test_best_match_honors_short_retry_after_and_preserves_permanent_errors(self):
        location = {'latitude': 50, 'longitude': 10}
        for status, retry_after, attempts in [(503, '6', 2), (429, '300', 1), (400, None, 1)]:
            with self.subTest(status=status):
                headers = {'Retry-After': retry_after} if retry_after else {}
                error = HTTPError('https://api.open-meteo.com', status, 'test', headers, None)
                with (patch.object(archive, 'urlopen', side_effect=[error, BytesIO(b'{}')]) as fetch,
                      patch.object(archive, 'sleep') as sleep):
                    if attempts > 1:
                        archive.download_model('best-match', '06', self.day, location)
                        sleep.assert_called_once_with(6)
                    else:
                        with self.assertRaises(HTTPError):
                            archive.download_model('best-match', '06', self.day, location)
                        sleep.assert_not_called()
                self.assertEqual(fetch.call_count, attempts)

    def test_daylight_missing_hour_is_rejected(self):
        data = self.weather(100)
        data['hourly']['diffuse_radiation'][10] = None
        with self.assertRaisesRegex(ValueError, 'diffuse_radiation'):
            archive.weather_for_day(data, self.day, True)

    def test_morning_mosmix_without_first_night_hours_is_usable(self):
        data = self.weather(100)
        for key, values in data['hourly'].items():
            data['hourly'][key] = values[4:]
        weather = archive.weather_for_day(data, self.day, False)
        hourly = weather['hourly']
        self.assertEqual(len(hourly['time']), 24)
        self.assertEqual(hourly['shortwave_radiation'][:5], [0, 0, 0, 0, 100])
        self.assertEqual(hourly['temperature_2m'][:5], [None, None, None, None, 10])
        for key, values in data['hourly'].items():
            data['hourly'][key] = values[7:]
        with self.assertRaisesRegex(ValueError, 'stündliche Abdeckung'):
            archive.weather_for_day(data, self.day, False)

    def test_one_file_contains_independent_curves_and_retains_original(self):
        def source(value):
            return {'issuedAtUtc': '2026-11-22T12:00:00+00:00', 'retrievedAtUtc':'2026-11-22T17:02:00+00:00', 'responseSha256':'a'*64, 'weather': self.weather(value)}

        cases = {'icon': 110, 'ifs': 140, 'best-match': 130}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / '2026-11-22' / 'wettervergleich-18.json'
            with (patch.object(archive, 'read_mosmix', return_value=source(80)),
                  patch.object(archive, 'download_model', side_effect=lambda model, *_: source(cases[model])) as fetch,
                  patch.object(archive, 'estimate_snow', side_effect=ValueError('Fehlende Testdaten'))):
                archive.run_comparison('18', self.now, path)
                before = path.read_bytes()
                archive.run_comparison('18', self.now.replace(minute=20), path)
                self.assertEqual(fetch.call_count, 3)
                self.assertEqual(path.read_bytes(), before)
            doc = json.loads(before)
            self.assertEqual(doc['targetDay'], self.day.isoformat())
            self.assertEqual(doc['snowForecast']['status'], 'unavailable')
            self.assertEqual(doc['snowShadow']['status'], 'unavailable')
            self.assertEqual(set(doc['models']), set(archive.MODELS))
            ordered = [doc['models'][key] for key in ('mosmix', 'icon', 'best-match', 'ifs')]
            self.assertEqual([item['status'] for item in ordered], ['ok'] * 4)
            self.assertEqual([len(item['rows']) for item in ordered], [288] * 4)
            energies = [item['powerKWh'] for item in ordered]
            self.assertEqual(energies, sorted(set(energies)))
            self.assertEqual(ordered[0]['weatherResolution'], {'quarters': 0, 'hours': 24})
            self.assertEqual(ordered[1]['weatherResolution'], {'quarters': 96, 'hours': 0})
            # The second day has three forecasts. It cannot enter the common ranking.
            partial = root / '2026-11-23' / path.name
            doc.update(targetDay='2026-11-24', captureDay='2026-11-23', capturedAtUtc='2026-11-23T17:02:00+00:00')
            doc['models']['best-match']['status'] = 'unavailable'
            for model in doc['models'].values():
                model['issuedAtUtc']='2026-11-23T12:00:00+00:00'
                model['retrievedAtUtc']='2026-11-23T17:02:00+00:00'
                for row in model['rows']: row[0]+=86400
                for series in model['weather'].values():
                    series['time']=[ts+86400 for ts in series['time']]
            archive.save_json(partial, doc)
            data = comparison.summarize({'dailyEnergy': [
                {'day': self.day.isoformat(), 'energyKWh': energies[2], 'status': 'reported'},
                {'day': '2026-11-24', 'energyKWh': 0, 'status': 'reported'}
            ], 'plantObservations': [
                {'day': self.day.isoformat(), 'condition': 'no_snow_on_modules', 'coverage':'full_day'},
                {'day': '2026-11-24', 'condition': 'no_snow_on_modules', 'coverage':'full_day'}
            ]}, root, through=self.day + timedelta(days=1))
            self.assertEqual(data['06']['actualDays'], 2)
            self.assertIsNone(data['06']['scores']['all']['mosmix'])
            self.assertEqual(data['18']['commonDays'], [self.day.isoformat()])
            scores = data['18']['scores']['all']
            self.assertEqual(len(scores), 15)
            self.assertEqual(scores['mosmix']['days'], 1)
            self.assertEqual(scores['best-match']['MAE'], 0)
            self.assertEqual(scores['best-match']['WAPE'], 0)
            self.assertEqual(scores['best-match']['cumulativeErrorKWh'], 0)
            self.assertAlmostEqual(scores['mean:mosmix+best-match']['MAE'], (energies[2] - energies[0]) / 2)
            self.assertEqual(data['18']['dailyValues'][0]['nearestSingleModels'], ['best-match'])
            self.assertEqual(data['18']['dailyValues'][1]['nearestSingleModels'], ['mosmix'])

    def test_snow_ranked_separately_and_missing_observation_is_unknown(self):
        actual = {'day': self.day.isoformat(), 'energyKWh': .616, 'status': 'reported'}
        snow_observation = {'day': self.day.isoformat(), 'condition': 'snow_on_modules'}
        record = {
            'capturedAtUtc': self.now.isoformat(), 'physicalHash': 'fixture',
            'models': {key: {'status': 'ok', 'powerKWh': 14, 'indicators': {}} for key in archive.MODELS},
            'snowForecast': {'status': 'ok', 'expectedSnowOnModules': True},
        }
        def read(day, *_):
            return record if day in (self.day, self.day + timedelta(days=1)) else None
        with patch.object(comparison, 'read_archive', side_effect=read):
            data = comparison.summarize({'dailyEnergy': [actual], 'plantObservations': [snow_observation]},
                                        through=self.day + timedelta(days=1))
        report = data['18']
        self.assertEqual(report['commonDays'], [])
        self.assertEqual(report['dailyValues'][0]['absoluteErrors']['icon'], 14 - .616)
        self.assertEqual(report['dailyValues'][0]['nearestSingleModels'], [])
        self.assertEqual(report['snowCheck']['hit'], ['2026-11-23'])
        self.assertEqual(report['snowCheck']['warningWithoutObservation'], ['2026-11-24'])
        self.assertEqual(report['snowCheck']['falseAlarm'], [])

    def test_unknown_and_provisional_days_excluded_from_comparison(self):
        day2 = self.day + timedelta(days=1)
        record = {
            'capturedAtUtc': self.now.isoformat(), 'physicalHash': 'fixture',
            'models': {key: {'status': 'ok', 'powerKWh': 14, 'indicators': {
                'meanCloudCoverPct': 90, 'horizontalBeamShare': .1}} for key in archive.MODELS},
        }
        ledger = {'dailyEnergy': [
            {'day': self.day.isoformat(), 'energyKWh': 10, 'status': 'reported'},
            {'day': day2.isoformat(), 'energyKWh': 12, 'status': 'intraday_provisional'}],
            'plantObservations': [{'day': day2.isoformat(), 'condition': 'no_snow_on_modules', 'coverage':'full_day'}]}
        with patch.object(comparison, 'read_archive', return_value=record):
            data = comparison.summarize(ledger, through=day2)['18']
        self.assertEqual(data['actualDays'], 2)
        self.assertEqual(data['commonDays'], [])
        self.assertIsNone(data['scores']['all']['mosmix'])
        self.assertEqual(data['dailyValues'][0]['nearestSingleModels'], [])

    def test_shadow_archived_independently_on_success(self):
        def source(value):
            return {'issuedAtUtc':'2026-11-22T12:00:00+00:00','retrievedAtUtc':'2026-11-22T17:02:00+00:00',
                    'responseSha256':'a'*64,'weather':self.weather(value)}
        from test_schnee_shadow import weather
        snow=weather(self.day,snow=15,temp=-2,rain=0)
        snow['expectedSnowOnModules']=True
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'shadow.json'
            with (patch.object(archive,'read_mosmix',return_value=source(80)),
                  patch.object(archive,'download_model',return_value=source(100)),
                  patch.object(archive,'estimate_snow',return_value=snow)):
                archive.run_comparison('18',self.now,path)
            doc=json.loads(path.read_bytes())
            self.assertEqual(doc['snowForecast'],snow)
            self.assertEqual(doc['snowShadow']['status'],'ok')
            self.assertEqual(doc['snowShadow']['targetDay'],self.day.isoformat())
            self.assertEqual(len(doc['snowShadow']['fields']),7)
            self.assertTrue(all(v['status']=='ok' for v in doc['models'].values()))

    def test_overnight_snow_persists_until_thaw_and_can_carry_to_next_day(self):
        location = {'latitude': 50, 'longitude': 10}
        snow_end = int(datetime.combine(self.day, time(1), archive.LOCAL).timestamp())
        warm_start = int(datetime.combine(self.day, time(12), archive.LOCAL).timestamp())

        def fetch(issued, _):
            begin = int(issued.timestamp())
            return {
                'issuedAtUtc': issued.isoformat(),
                'rows': {
                    t: (1.2 if t == snow_end else 0, 3 if t in (warm_start, warm_start + 3600) else -2, 100)
                    for t in range(begin + 3600, begin + 48 * 3600, 3600)
                },
            }

        with patch.object(snow_rule, 'fetch_icon_run', side_effect=fetch):
            snow = snow_rule.estimate_snow(self.day, '06', location)
            self.assertTrue(snow['expectedSnowOnModules'])
            self.assertEqual(snow['nearZeroWindows'][-1]['endUtc'], warm_start + 3600)
            self.assertEqual(snow['carryState']['coldSnowCm'], 0)
            snow['carryState']['coldSnowCm'] = 1.5
            following = snow_rule.estimate_snow(self.day + timedelta(days=1), '06', location, snow)
            self.assertTrue(following['expectedSnowOnModules'])
            self.assertEqual(len(following['sourceRuns']), 2)


if __name__ == '__main__':
    unittest.main()
