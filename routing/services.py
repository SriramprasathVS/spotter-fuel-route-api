import hashlib
import json
import math
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests
from django.core.cache import cache

from routing.stations import CA_PROVINCES, StationStore, get_station_store

MAX_RANGE_MILES = 500.0
MPG = 10.0
TANK_GAL = 50.0
DEFAULT_START_FUEL_PRICE = 3.43
SAMPLE_STEP_MILES = 2.5
CORRIDOR_PRIMARY_MILES = 15.0
CORRIDOR_EXPANDED_MILES = 35.0
EARTH_RADIUS_MILES = 3958.7613
CACHE_TTL_SECONDS = 3600
HTTP_TIMEOUT_SECONDS = 5

NOMINATIM_URL = 'https://nominatim.openstreetmap.org/search'
OSRM_BASE_URL = 'https://router.project-osrm.org/route/v1/driving'
USER_AGENT = 'SpotterFuelRouteAPI/1.0 (contact@spotter.local)'

_http_session: Optional[requests.Session] = None


def get_http_session() -> requests.Session:
    global _http_session
    if _http_session is None:
        _http_session = requests.Session()
        _http_session.headers.update({'User-Agent': USER_AGENT})
    return _http_session


class ValidationError(Exception):
    """Raised when user input is missing, invalid, or non-US (HTTP 400)."""


class UpstreamServiceError(Exception):
    """Raised when Nominatim or OSRM fails (HTTP 502/503)."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class CorridorGapError(Exception):
    """Raised when no fuel station is reachable within MAX_RANGE_MILES (HTTP 422)."""


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in miles between two (lat, lon) points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def _is_us_coords(lat: float, lon: float) -> bool:
    """Check if (lat, lon) falls within US geographic bounds (CONUS, Alaska, Hawaii)."""
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    conus = 24.0 <= lat <= 49.5 and -125.0 <= lon <= -66.5
    alaska = 51.0 <= lat <= 71.5 and -179.9 <= lon <= -129.0
    hawaii = 18.5 <= lat <= 22.5 and -161.0 <= lon <= -154.5
    return conus or alaska or hawaii


def parse_location_input(raw: Any, field_name: str) -> Tuple[str, Optional[Tuple[float, float]], Optional[str]]:
    """
    Parse start/finish input from either:
    - dict {'lat': ..., 'lon': ...}
    - JSON string '{"lat": ..., "lon": ...}'
    - 'lat,lon' string
    - 'City, ST' string
    Returns (normalized_label, coords_or_None, city_state_query_or_None).
    """
    if raw is None or raw == '':
        raise ValidationError(f"Missing required location '{field_name}'.")

    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ValidationError(f"Missing required location '{field_name}'.")
        if stripped.startswith('{'):
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"Invalid JSON for '{field_name}'.") from exc

    if isinstance(raw, dict):
        if 'lat' not in raw or 'lon' not in raw:
            raise ValidationError(f"'{field_name}' object must contain 'lat' and 'lon'.")
        try:
            lat = float(raw['lat'])
            lon = float(raw['lon'])
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Invalid numeric coordinates for '{field_name}'.") from exc
        if not _is_us_coords(lat, lon):
            raise ValidationError(f"Coordinates for '{field_name}' are outside US bounds.")
        return f'{lat:.6f},{lon:.6f}', (lat, lon), None

    if not isinstance(raw, str):
        raise ValidationError(f"Unsupported format for '{field_name}'.")

    text = raw.strip()
    parts = [p.strip() for p in text.split(',')]
    if len(parts) == 2:
        try:
            lat = float(parts[0])
            lon = float(parts[1])
            if not _is_us_coords(lat, lon):
                raise ValidationError(f"Coordinates for '{field_name}' are outside US bounds.")
            return f'{lat:.6f},{lon:.6f}', (lat, lon), None
        except ValueError:
            pass

    return text, None, text


def resolve_location(
    raw: Any,
    field_name: str,
    store: StationStore,
    session: requests.Session,
) -> Tuple[Dict[str, Any], int]:
    """Resolve a location to (lat, lon) using local city index first, then Nominatim."""
    label, coords, query_str = parse_location_input(raw, field_name)
    if coords is not None:
        return {
            'input': label,
            'lat': round(coords[0], 6),
            'lon': round(coords[1], 6),
            'resolved_via': 'coordinates',
        }, 0

    assert query_str is not None
    parts = [p.strip() for p in query_str.rsplit(',', 1)]
    if len(parts) == 2:
        city_part, state_part = parts[0], parts[1].upper()
        if state_part in CA_PROVINCES:
            raise ValidationError(f"Location '{query_str}' is in Canada; only US locations are supported.")
        if len(state_part) == 2 and city_part:
            local_coords = store.lookup_city(city_part, state_part)
            if local_coords is not None:
                return {
                    'input': query_str,
                    'lat': round(local_coords[0], 6),
                    'lon': round(local_coords[1], 6),
                    'resolved_via': 'local_station_index',
                }, 0

    # Fallback to Nominatim (US only)
    try:
        resp = session.get(
            NOMINATIM_URL,
            params={
                'q': query_str,
                'countrycodes': 'us',
                'format': 'json',
                'limit': 1,
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except requests.Timeout as exc:
        raise UpstreamServiceError('Geocoding service timed out.', status_code=503) from exc
    except requests.RequestException as exc:
        raise UpstreamServiceError('Geocoding service unavailable.', status_code=502) from exc

    if resp.status_code != 200:
        raise UpstreamServiceError(f'Geocoding service returned HTTP {resp.status_code}.', status_code=502)

    try:
        results = resp.json()
    except ValueError as exc:
        raise UpstreamServiceError('Invalid JSON from geocoding service.', status_code=502) from exc

    if not results:
        raise ValidationError(f"Could not resolve US location '{query_str}'.")

    try:
        lat = float(results[0]['lat'])
        lon = float(results[0]['lon'])
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamServiceError('Malformed geocoding response.', status_code=502) from exc

    if not _is_us_coords(lat, lon):
        raise ValidationError(f"Resolved location '{query_str}' is outside US bounds.")

    return {
        'input': query_str,
        'lat': round(lat, 6),
        'lon': round(lon, 6),
        'resolved_via': 'nominatim',
    }, 1


def fetch_osrm_route(
    start_lat: float,
    start_lon: float,
    finish_lat: float,
    finish_lon: float,
    session: requests.Session,
) -> Dict[str, Any]:
    """Call OSRM driving route API once with strict [lon, lat] coordinate ordering."""
    url = f'{OSRM_BASE_URL}/{start_lon},{start_lat};{finish_lon},{finish_lat}'
    try:
        resp = session.get(
            url,
            params={'overview': 'full', 'geometries': 'geojson'},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except requests.Timeout as exc:
        raise UpstreamServiceError('Routing service timed out.', status_code=503) from exc
    except requests.RequestException as exc:
        raise UpstreamServiceError('Routing service unavailable.', status_code=502) from exc

    if resp.status_code != 200:
        raise UpstreamServiceError(f'Routing service returned HTTP {resp.status_code}.', status_code=502)

    try:
        data = resp.json()
    except ValueError as exc:
        raise UpstreamServiceError('Invalid JSON from routing service.', status_code=502) from exc

    if data.get('code') != 'Ok' or not data.get('routes'):
        raise UpstreamServiceError('Routing service could not find a driving route.', status_code=502)

    route = data['routes'][0]
    coords = route.get('geometry', {}).get('coordinates') or []
    if len(coords) < 2:
        raise UpstreamServiceError('Routing service returned an empty geometry.', status_code=502)

    return {
        'coordinates': coords,  # GeoJSON [lon, lat]
        'duration_hours': float(route.get('duration', 0.0)) / 3600.0,
        'osrm_distance_miles': float(route.get('distance', 0.0)) / 1609.344,
    }


def sample_route_points(coords_geojson: List[List[float]], step_miles: float = SAMPLE_STEP_MILES) -> List[Tuple[float, float, float]]:
    """
    Sample GeoJSON [lon, lat] coordinates every ~step_miles.
    Returns list of (lat, lon, cumulative_haversine_mile_marker).
    """
    sampled: List[Tuple[float, float, float]] = []
    cum_miles = 0.0
    last_kept_mile = -step_miles

    prev_lat, prev_lon = coords_geojson[0][1], coords_geojson[0][0]
    sampled.append((prev_lat, prev_lon, 0.0))
    last_kept_mile = 0.0

    for lon, lat in coords_geojson[1:]:
        seg = haversine_miles(prev_lat, prev_lon, lat, lon)
        cum_miles += seg
        if cum_miles - last_kept_mile >= step_miles:
            sampled.append((lat, lon, cum_miles))
            last_kept_mile = cum_miles
        prev_lat, prev_lon = lat, lon

    end_lon, end_lat = coords_geojson[-1]
    if sampled[-1][2] < cum_miles:
        sampled.append((end_lat, end_lon, cum_miles))
    return sampled


def _has_gap_over_range(stations: List[dict], total_distance_miles: float) -> bool:
    if total_distance_miles <= MAX_RANGE_MILES:
        return False
    if not stations:
        return True
    prev_mile = 0.0
    for st in stations:
        if st['mile_marker'] - prev_mile > MAX_RANGE_MILES:
            return True
        prev_mile = st['mile_marker']
    return (total_distance_miles - prev_mile) > MAX_RANGE_MILES


def find_corridor_stations(
    sampled_points: List[Tuple[float, float, float]],
    store: StationStore,
    radius_miles: float,
) -> List[dict]:
    """Find unique stations within radius_miles of sampled route points, snapped to closest mile_marker."""
    best_by_id: Dict[str, dict] = {}
    for lat, lon, mile_marker in sampled_points:
        for st in store.query_radius(lat, lon, radius_miles):
            dist = haversine_miles(lat, lon, st['lat'], st['lon'])
            if dist <= radius_miles:
                opis_id = st['opis_id']
                existing = best_by_id.get(opis_id)
                if existing is None or dist < existing['distance_from_route_miles']:
                    best_by_id[opis_id] = {
                        **st,
                        'mile_marker': round(mile_marker, 3),
                        'distance_from_route_miles': round(dist, 2),
                    }
    return sorted(best_by_id.values(), key=lambda s: (s['mile_marker'], s['retail_price']))


def optimize_fuel_stops(
    corridor_stations: List[dict],
    total_distance_miles: float,
) -> List[dict]:
    """
    Greedy exact-lookahead refueling:
    - Start full at mile 0 (50 gal, 500 mi range, 10 MPG).
    - If total_distance_miles <= 500, 0 stops.
    - At stop i, buy just enough to reach the first cheaper reachable stop within 500 mi;
      otherwise if destination is reachable, buy just enough to finish;
      otherwise fill to 50 gal and go to the cheapest reachable stop within 500 mi.
    """
    if total_distance_miles <= MAX_RANGE_MILES:
        return []

    reachable_start = [s for s in corridor_stations if 0.0 < s['mile_marker'] <= MAX_RANGE_MILES]
    if not reachable_start:
        raise CorridorGapError('No fuel stations reachable within 500 miles of start.')

    # First stop from mile 0 (with full 50 gal tank): cheapest reachable within 500 mi
    curr_stop = min(reachable_start, key=lambda s: (s['retail_price'], -s['mile_marker']))
    curr_tank = TANK_GAL - (curr_stop['mile_marker'] / MPG)

    chosen_stops: List[dict] = []
    while True:
        curr_mile = curr_stop['mile_marker']
        curr_price = curr_stop['retail_price']

        ahead = [
            s for s in corridor_stations
            if curr_mile < s['mile_marker'] <= curr_mile + MAX_RANGE_MILES
        ]
        next_cheaper = next((s for s in ahead if s['retail_price'] < curr_price), None)

        if next_cheaper is not None:
            needed_gal = (next_cheaper['mile_marker'] - curr_mile) / MPG
            buy_gal = max(0.0, needed_gal - curr_tank)
            cost_usd = round(buy_gal * curr_price, 2)
            tank_after = curr_tank + buy_gal
            if buy_gal > 1e-6:
                chosen_stops.append({
                    'stop_number': len(chosen_stops) + 1,
                    'opis_id': curr_stop['opis_id'],
                    'name': curr_stop['name'],
                    'address': curr_stop['address'],
                    'city': curr_stop['city'],
                    'state': curr_stop['state'],
                    'lat': curr_stop['lat'],
                    'lon': curr_stop['lon'],
                    'retail_price': curr_price,
                    'mile_marker': round(curr_mile, 2),
                    'distance_from_route_miles': curr_stop['distance_from_route_miles'],
                    'gallons_bought': round(buy_gal, 3),
                    'cost_usd': cost_usd,
                    'tank_after_gallons': round(tank_after, 3),
                })
            curr_tank = tank_after - needed_gal
            curr_stop = next_cheaper
        else:
            if total_distance_miles - curr_mile <= MAX_RANGE_MILES:
                needed_gal = (total_distance_miles - curr_mile) / MPG
                buy_gal = max(0.0, needed_gal - curr_tank)
                cost_usd = round(buy_gal * curr_price, 2)
                tank_after = curr_tank + buy_gal
                if buy_gal > 1e-6:
                    chosen_stops.append({
                        'stop_number': len(chosen_stops) + 1,
                        'opis_id': curr_stop['opis_id'],
                        'name': curr_stop['name'],
                        'address': curr_stop['address'],
                        'city': curr_stop['city'],
                        'state': curr_stop['state'],
                        'lat': curr_stop['lat'],
                        'lon': curr_stop['lon'],
                        'retail_price': curr_price,
                        'mile_marker': round(curr_mile, 2),
                        'distance_from_route_miles': curr_stop['distance_from_route_miles'],
                        'gallons_bought': round(buy_gal, 3),
                        'cost_usd': cost_usd,
                        'tank_after_gallons': round(tank_after, 3),
                    })
                break

            if not ahead:
                raise CorridorGapError('No fuel station reachable within 500 miles along route.')

            next_stop = min(ahead, key=lambda s: (s['retail_price'], -s['mile_marker']))
            buy_gal = max(0.0, TANK_GAL - curr_tank)
            cost_usd = round(buy_gal * curr_price, 2)
            if buy_gal > 1e-6:
                chosen_stops.append({
                    'stop_number': len(chosen_stops) + 1,
                    'opis_id': curr_stop['opis_id'],
                    'name': curr_stop['name'],
                    'address': curr_stop['address'],
                    'city': curr_stop['city'],
                    'state': curr_stop['state'],
                    'lat': curr_stop['lat'],
                    'lon': curr_stop['lon'],
                    'retail_price': curr_price,
                    'mile_marker': round(curr_mile, 2),
                    'distance_from_route_miles': curr_stop['distance_from_route_miles'],
                    'gallons_bought': round(buy_gal, 3),
                    'cost_usd': cost_usd,
                    'tank_after_gallons': round(TANK_GAL, 3),
                })
            curr_tank = TANK_GAL - ((next_stop['mile_marker'] - curr_mile) / MPG)
            curr_stop = next_stop

    return chosen_stops


def _cheapest_near_start(start_lat: float, start_lon: float, store: StationStore) -> float:
    """Find cheapest station within 50 miles of start, fallback to DEFAULT_START_FUEL_PRICE."""
    candidates = store.query_radius(start_lat, start_lon, 50.0)
    within = [
        st['retail_price']
        for st in candidates
        if haversine_miles(start_lat, start_lon, st['lat'], st['lon']) <= 50.0
    ]
    return min(within) if within else DEFAULT_START_FUEL_PRICE


def _build_cache_key(start_raw: Any, finish_raw: Any) -> str:
    payload = json.dumps({'s': start_raw, 'f': finish_raw}, sort_keys=True)
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    return f'route_v1:{digest}'


def _build_map_url(start_raw: Any, finish_raw: Any) -> str:
    s_param = json.dumps(start_raw) if isinstance(start_raw, dict) else str(start_raw)
    f_param = json.dumps(finish_raw) if isinstance(finish_raw, dict) else str(finish_raw)
    return f'/api/route/map/?{urlencode({"start": s_param, "finish": f_param})}'


def compute_optimal_route(start_raw: Any, finish_raw: Any) -> Dict[str, Any]:
    """Compute (or return cached) optimal fuel route between start and finish."""
    t0 = time.perf_counter()

    # Validate inputs before cache check so invalid inputs always return 400
    parse_location_input(start_raw, 'start')
    parse_location_input(finish_raw, 'finish')

    cache_key = _build_cache_key(start_raw, finish_raw)
    cached = cache.get(cache_key)
    if cached is not None:
        result = json.loads(json.dumps(cached))
        result['meta']['cache_hit'] = True
        result['meta']['external_api_calls'] = 0
        result['meta']['elapsed_ms'] = round((time.perf_counter() - t0) * 1000.0, 2)
        return result

    store = get_station_store()
    session = get_http_session()
    external_calls = 0

    start_info, calls_s = resolve_location(start_raw, 'start', store, session)
    finish_info, calls_f = resolve_location(finish_raw, 'finish', store, session)
    external_calls += calls_s + calls_f

    osrm_data = fetch_osrm_route(
        start_info['lat'],
        start_info['lon'],
        finish_info['lat'],
        finish_info['lon'],
        session,
    )
    external_calls += 1

    sampled = sample_route_points(osrm_data['coordinates'])
    total_distance_miles = round(sampled[-1][2], 2)

    corridor = find_corridor_stations(sampled, store, CORRIDOR_PRIMARY_MILES)
    corridor_radius_used = CORRIDOR_PRIMARY_MILES
    if _has_gap_over_range(corridor, total_distance_miles):
        corridor = find_corridor_stations(sampled, store, CORRIDOR_EXPANDED_MILES)
        corridor_radius_used = CORRIDOR_EXPANDED_MILES
        if _has_gap_over_range(corridor, total_distance_miles):
            raise CorridorGapError('Route has a gap exceeding 500 miles with no fuel stations within 35 miles.')

    stops = optimize_fuel_stops(corridor, total_distance_miles)

    en_route_gallons = round(sum(s['gallons_bought'] for s in stops), 3)
    en_route_cost = round(sum(s['cost_usd'] for s in stops), 2)
    total_consumed = round(total_distance_miles / MPG, 3)
    start_tank_used = max(0.0, total_consumed - en_route_gallons)
    start_price = _cheapest_near_start(start_info['lat'], start_info['lon'], store)
    est_total_trip_cost = round(en_route_cost + start_tank_used * start_price, 2)

    features = [
        {
            'type': 'Feature',
            'properties': {'kind': 'route'},
            'geometry': {
                'type': 'LineString',
                'coordinates': osrm_data['coordinates'],
            },
        },
        {
            'type': 'Feature',
            'properties': {'kind': 'start', 'label': start_info['input']},
            'geometry': {
                'type': 'Point',
                'coordinates': [start_info['lon'], start_info['lat']],
            },
        },
        {
            'type': 'Feature',
            'properties': {'kind': 'finish', 'label': finish_info['input']},
            'geometry': {
                'type': 'Point',
                'coordinates': [finish_info['lon'], finish_info['lat']],
            },
        },
    ]
    for stop in stops:
        features.append({
            'type': 'Feature',
            'properties': {
                'kind': 'fuel_stop',
                'stop_number': stop['stop_number'],
                'name': stop['name'],
                'city': stop['city'],
                'state': stop['state'],
                'retail_price': stop['retail_price'],
                'gallons_bought': stop['gallons_bought'],
                'cost_usd': stop['cost_usd'],
                'mile_marker': stop['mile_marker'],
            },
            'geometry': {
                'type': 'Point',
                'coordinates': [stop['lon'], stop['lat']],
            },
        })

    result = {
        'start': start_info,
        'finish': finish_info,
        'summary': {
            'total_distance_miles': total_distance_miles,
            'estimated_duration_hours': round(osrm_data['duration_hours'], 2),
            'vehicle_max_range_miles': int(MAX_RANGE_MILES),
            'vehicle_mpg': int(MPG),
            'number_of_stops': len(stops),
            'en_route_fuel_gallons_bought': en_route_gallons,
            'en_route_fuel_cost_usd': en_route_cost,
            'total_fuel_cost_usd': en_route_cost,
            'total_trip_fuel_gallons_consumed': total_consumed,
            'estimated_total_trip_fuel_cost_usd': est_total_trip_cost,
            'assumptions': {
                'vehicle_max_range_miles': int(MAX_RANGE_MILES),
                'vehicle_mpg': int(MPG),
                'tank_capacity_gallons': int(TANK_GAL),
                'starts_with_full_tank': True,
                'corridor_radius_miles': corridor_radius_used,
                'starting_tank_price_per_gallon_usd': round(start_price, 4),
            },
        },
        'fuel_stops': stops,
        'route_map': {
            'type': 'FeatureCollection',
            'features': features,
        },
        'map_url': _build_map_url(start_raw, finish_raw),
        'meta': {
            'external_api_calls': external_calls,
            'cache_hit': False,
            'elapsed_ms': round((time.perf_counter() - t0) * 1000.0, 2),
            'routing_provider': 'osrm',
        },
    }

    cache.set(cache_key, result, CACHE_TTL_SECONDS)
    return result
