import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import Client, TestCase

from routing.services import optimize_fuel_stops
from routing.stations import load_and_clean_csv, normalize_city_name, reset_station_store


def _make_osrm_response(coords_lon_lat, distance_miles, duration_hours=10.0):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        'code': 'Ok',
        'routes': [
            {
                'distance': distance_miles * 1609.344,
                'duration': duration_hours * 3600.0,
                'geometry': {
                    'type': 'LineString',
                    'coordinates': coords_lon_lat,
                },
            }
        ],
    }
    return resp


def _build_linear_route_coords(start_lat, start_lon, end_lat, end_lon, steps=120):
    """Build [lon, lat] GeoJSON coordinates along a straight line."""
    coords = []
    for i in range(steps + 1):
        t = i / steps
        lat = start_lat + (end_lat - start_lat) * t
        lon = start_lon + (end_lon - start_lon) * t
        coords.append([round(lon, 6), round(lat, 6)])
    return coords


class CsvCleaningTests(TestCase):
    def test_csv_cleaning_dedup_and_ca_exclusion(self):
        csv_content = (
            'OPIS Truckstop ID,Truckstop Name,Address,City,State,Rack ID,Retail Price\n'
            '1001,  Pilot #1 , 123 Main ,  St. Louis , MO , 10 , 3.599\n'
            '1001,  Pilot #1 , 123 Main ,  St. Louis , MO , 10 , 3.399\n'
            '1002,  Flying J , 456 Hwy  ,  Toronto   , ON , 20 , 4.999\n'
            '1003,  Loves    , 789 Rd   ,  Ft. Worth , TX , 30 , 3.199\n'
        )
        with tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False, encoding='utf-8') as tmp:
            tmp.write(csv_content)
            tmp_path = Path(tmp.name)
        try:
            cleaned = load_and_clean_csv(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        self.assertEqual(len(cleaned), 2)
        by_id = {r['opis_id']: r for r in cleaned}
        self.assertNotIn('1002', by_id)
        self.assertAlmostEqual(by_id['1001']['retail_price'], 3.399)
        self.assertEqual(by_id['1001']['city'], 'St. Louis')
        self.assertEqual(normalize_city_name('St. Louis'), 'saint louis')
        self.assertEqual(normalize_city_name('Ft. Worth'), 'fort worth')
        self.assertEqual(normalize_city_name('Mt. Vernon'), 'mount vernon')


class RouteApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        # Straight east-west line along lat=35.0 from lon=-95.0 to lon=-80.0 (~847 miles)
        # 1 deg lon at lat=35 is ~56.6 miles
        self.stations = [
            {
                'opis_id': 'S1', 'name': 'Stop 1', 'address': 'A1',
                'city': 'Alpha', 'state': 'OK', 'rack_id': '1',
                'retail_price': 3.50, 'lat': 35.0, 'lon': -95.0,
            },
            {
                'opis_id': 'S2', 'name': 'Stop 2', 'address': 'A2',
                'city': 'Bravo', 'state': 'AR', 'rack_id': '2',
                'retail_price': 3.80, 'lat': 35.0, 'lon': -91.0,  # ~226 mi
            },
            {
                'opis_id': 'S3', 'name': 'Stop 3', 'address': 'A3',
                'city': 'Charlie', 'state': 'TN', 'rack_id': '3',
                'retail_price': 3.10, 'lat': 35.0, 'lon': -88.0,  # ~396 mi
            },
            {
                'opis_id': 'S4', 'name': 'Stop 4', 'address': 'A4',
                'city': 'Delta', 'state': 'NC', 'rack_id': '4',
                'retail_price': 3.60, 'lat': 35.0, 'lon': -83.0,  # ~679 mi
            },
            {
                'opis_id': 'S5', 'name': 'Stop 5', 'address': 'A5',
                'city': 'Echo', 'state': 'NC', 'rack_id': '5',
                'retail_price': 3.40, 'lat': 35.0, 'lon': -80.0,  # ~848 mi
            },
        ]
        reset_station_store(self.stations)

    def tearDown(self):
        reset_station_store(None)
        cache.clear()

    def test_health_endpoint(self):
        resp = self.client.get('/api/health/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['loaded_stations'], 5)

    def test_short_route_under_500_miles_zero_stops(self):
        # 35.0, -95.0 to 35.0, -88.0 (~396 miles <= 500)
        coords = _build_linear_route_coords(35.0, -95.0, 35.0, -88.0, steps=40)
        with patch('routing.services.get_http_session') as mock_sess_fn:
            mock_sess = MagicMock()
            mock_sess.get.return_value = _make_osrm_response(coords, 396.0, 6.0)
            mock_sess_fn.return_value = mock_sess

            resp = self.client.post(
                '/api/route/',
                data=json.dumps({'start': 'Alpha, OK', 'finish': 'Charlie, TN'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['summary']['number_of_stops'], 0)
        self.assertEqual(data['summary']['en_route_fuel_cost_usd'], 0.0)
        self.assertEqual(data['summary']['en_route_fuel_gallons_bought'], 0.0)
        self.assertGreater(data['summary']['estimated_total_trip_fuel_cost_usd'], 0.0)
        self.assertEqual(data['fuel_stops'], [])

    def test_multi_stop_lookahead_cheaper_than_naive_and_legs_valid(self):
        # ~848 mile route: S3 ($3.10 @ ~396 mi) is cheaper than S4 ($3.60 @ ~679 mi)
        # Lookahead fills full at S3 ($3.10) to cover the rest of the trip cheaply!
        coords = _build_linear_route_coords(35.0, -95.0, 35.0, -80.0, steps=120)
        with patch('routing.services.get_http_session') as mock_sess_fn:
            mock_sess = MagicMock()
            mock_sess.get.return_value = _make_osrm_response(coords, 848.0, 12.5)
            mock_sess_fn.return_value = mock_sess

            resp = self.client.post(
                '/api/route/',
                data=json.dumps({'start': 'Alpha, OK', 'end': 'Echo, NC'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        stops = data['fuel_stops']
        total_dist = data['summary']['total_distance_miles']
        self.assertGreaterEqual(len(stops), 1)

        # Verify every leg <= 500 miles
        prev_mile = 0.0
        for st in stops:
            self.assertLessEqual(st['mile_marker'] - prev_mile, 500.0)
            prev_mile = st['mile_marker']
        self.assertLessEqual(total_dist - prev_mile, 500.0)

        # Verify cost sum consistency
        sum_cost = round(sum(s['cost_usd'] for s in stops), 2)
        self.assertEqual(sum_cost, data['summary']['en_route_fuel_cost_usd'])
        self.assertEqual(sum_cost, data['summary']['total_fuel_cost_usd'])

        # Compare lookahead optimizer vs naive fill-at-every-station-within-range
        corridor = [
            {'opis_id': 'A', 'name': 'A', 'address': '', 'city': 'A', 'state': 'OK',
             'retail_price': 4.00, 'lat': 35.0, 'lon': -93.0, 'mile_marker': 150.0, 'distance_from_route_miles': 0.0},
            {'opis_id': 'B', 'name': 'B', 'address': '', 'city': 'B', 'state': 'AR',
             'retail_price': 3.00, 'lat': 35.0, 'lon': -90.0, 'mile_marker': 350.0, 'distance_from_route_miles': 0.0},
            {'opis_id': 'C', 'name': 'C', 'address': '', 'city': 'C', 'state': 'TN',
             'retail_price': 4.20, 'lat': 35.0, 'lon': -85.0, 'mile_marker': 700.0, 'distance_from_route_miles': 0.0},
        ]
        opt_stops = optimize_fuel_stops(corridor, total_distance_miles=800.0)
        opt_cost = sum(s['cost_usd'] for s in opt_stops)
        # Naive: stop at A (buy 15 gal @ $4.00 = $60), stop at B (buy 20 gal @ $3.00 = $60), stop at C (buy 35 gal? no, fill 50 at B? naive fill-every-time at A+B+C costs more)
        naive_cost = (150.0 / 10.0) * 4.00 + (200.0 / 10.0) * 3.00 + (350.0 / 10.0) * 4.20
        self.assertLess(opt_cost, naive_cost)

    def test_validation_400_errors(self):
        # Missing finish
        resp = self.client.post('/api/route/', data=json.dumps({'start': 'Alpha, OK'}), content_type='application/json')
        self.assertEqual(resp.status_code, 400)

        # Canadian province
        resp = self.client.get('/api/route/?start=Alpha, OK&finish=Toronto, ON')
        self.assertEqual(resp.status_code, 400)

        # Non-US coordinates (Paris)
        resp = self.client.post(
            '/api/route/',
            data=json.dumps({'start': {'lat': 35.0, 'lon': -95.0}, 'finish': {'lat': 48.8566, 'lon': 2.3522}}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

        # Invalid JSON body
        resp = self.client.post('/api/route/', data='{bad json', content_type='application/json')
        self.assertEqual(resp.status_code, 400)

        # Missing params on GET /api/route/ and /api/route/map/ return 400 JSON
        resp = self.client.get('/api/route/')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.json())

        resp = self.client.get('/api/route/map/?start=Alpha, OK')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.json())

    def test_cache_and_external_api_call_count_and_map(self):
        coords = _build_linear_route_coords(35.0, -95.0, 35.0, -88.0, steps=40)
        with patch('routing.services.get_http_session') as mock_sess_fn:
            mock_sess = MagicMock()
            mock_sess.get.return_value = _make_osrm_response(coords, 396.0, 6.0)
            mock_sess_fn.return_value = mock_sess

            # First call: 1 external call (OSRM only, cities resolved locally)
            resp1 = self.client.get('/api/route/?start=Alpha, OK&finish=Charlie, TN')
            self.assertEqual(resp1.status_code, 200)
            data1 = resp1.json()
            self.assertFalse(data1['meta']['cache_hit'])
            self.assertEqual(data1['meta']['external_api_calls'], 1)
            self.assertEqual(mock_sess.get.call_count, 1)

            # Second call: cache hit, 0 external calls
            resp2 = self.client.get('/api/route/?start=Alpha, OK&finish=Charlie, TN')
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.json()
            self.assertTrue(data2['meta']['cache_hit'])
            self.assertEqual(data2['meta']['external_api_calls'], 0)
            self.assertEqual(mock_sess.get.call_count, 1)

            # Map endpoint reuses cache: 0 extra external calls
            resp_map = self.client.get('/api/route/map/?start=Alpha, OK&finish=Charlie, TN')
            self.assertEqual(resp_map.status_code, 200)
            self.assertIn('text/html', resp_map['Content-Type'])
            html = resp_map.content.decode('utf-8')
            self.assertIn('server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map', html)
            self.assertNotIn('cartocdn.com', html)
            self.assertNotIn('tile.openstreetmap.org', html)
            self.assertIn('strict-origin-when-cross-origin', html)
            self.assertIn('flex: 1; min-height: 0;', html)
            self.assertEqual(mock_sess.get.call_count, 1)
