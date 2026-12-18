import csv
import json
import math
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from django.conf import settings

CA_PROVINCES = frozenset({'AB', 'BC', 'MB', 'NB', 'NS', 'ON', 'QC', 'SK', 'YT'})
GRID_DEG = 0.25

_ABBREV_RE = [
    (re.compile(r'\bst\.?(?=\s|$)'), 'saint'),
    (re.compile(r'\bft\.?(?=\s|$)'), 'fort'),
    (re.compile(r'\bmt\.?(?=\s|$)'), 'mount'),
]


def normalize_city_name(city: str) -> str:
    """Normalize a US city name for matching (lowercase, whitespace, St./Ft./Mt.)."""
    cleaned = ' '.join(city.strip().lower().split())
    for pattern, repl in _ABBREV_RE:
        cleaned = pattern.sub(repl, cleaned)
    return ' '.join(cleaned.split())


def load_and_clean_csv(csv_path: Path) -> List[dict]:
    """Read fuel CSV, strip whitespace, exclude CA provinces, dedup by OPIS ID keeping lowest price."""
    deduped: Dict[str, dict] = {}
    with open(csv_path, mode='r', encoding='utf-8-sig', errors='replace', newline='') as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            opis_id = (row.get('OPIS Truckstop ID') or '').strip()
            name = (row.get('Truckstop Name') or '').strip()
            address = (row.get('Address') or '').strip()
            city = (row.get('City') or '').strip()
            state = (row.get('State') or '').strip().upper()
            rack_id = (row.get('Rack ID') or '').strip()
            price_raw = (row.get('Retail Price') or '').strip()

            if not opis_id or not city or not state or state in CA_PROVINCES:
                continue
            try:
                retail_price = float(price_raw)
            except ValueError:
                continue
            if retail_price <= 0:
                continue

            existing = deduped.get(opis_id)
            if existing is None or retail_price < existing['retail_price']:
                deduped[opis_id] = {
                    'opis_id': opis_id,
                    'name': name,
                    'address': address,
                    'city': city,
                    'state': state,
                    'rack_id': rack_id,
                    'retail_price': round(retail_price, 4),
                }
    return list(deduped.values())


class StationStore:
    """In-memory station store with 0.25-degree spatial grid and local US city lookup."""

    def __init__(
        self,
        stations: List[dict],
        us_cities: Optional[Dict[Tuple[str, str], Tuple[float, float]]] = None,
    ):
        self.stations: List[dict] = stations
        self.grid: Dict[Tuple[int, int], List[dict]] = defaultdict(list)
        city_coords: Dict[Tuple[str, str], List[Tuple[float, float]]] = defaultdict(list)

        for st in stations:
            lat = st['lat']
            lon = st['lon']
            cell = (math.floor(lat / GRID_DEG), math.floor(lon / GRID_DEG))
            self.grid[cell].append(st)
            key = (normalize_city_name(st['city']), st['state'].upper())
            city_coords[key].append((lat, lon))

        self.city_index: Dict[Tuple[str, str], Tuple[float, float]] = {}
        for key, pts in city_coords.items():
            avg_lat = sum(p[0] for p in pts) / len(pts)
            avg_lon = sum(p[1] for p in pts) / len(pts)
            self.city_index[key] = (avg_lat, avg_lon)

        self.us_city_index: Dict[Tuple[str, str], Tuple[float, float]] = (
            dict(us_cities) if us_cities is not None else {}
        )

    def lookup_city(self, city: str, state: str) -> Optional[Tuple[float, float]]:
        key = (normalize_city_name(city), state.strip().upper())
        return self.city_index.get(key) or self.us_city_index.get(key)

    def query_radius(self, lat: float, lon: float, radius_miles: float) -> List[dict]:
        """Return stations from grid cells overlapping the bounding box of radius_miles."""
        lat_deg = radius_miles / 69.0
        cos_lat = max(0.1, math.cos(math.radians(lat)))
        lon_deg = radius_miles / (69.0 * cos_lat)

        min_cx = math.floor((lat - lat_deg) / GRID_DEG)
        max_cx = math.floor((lat + lat_deg) / GRID_DEG)
        min_cy = math.floor((lon - lon_deg) / GRID_DEG)
        max_cy = math.floor((lon + lon_deg) / GRID_DEG)

        candidates: List[dict] = []
        for cx in range(min_cx, max_cx + 1):
            for cy in range(min_cy, max_cy + 1):
                candidates.extend(self.grid.get((cx, cy), ()))
        return candidates


_store_lock = threading.Lock()
_store_instance: Optional[StationStore] = None


def _load_us_cities_file(path: Path) -> Dict[Tuple[str, str], Tuple[float, float]]:
    if not path.exists():
        return {}
    with open(path, mode='r', encoding='utf-8') as fh:
        raw = json.load(fh)
    result: Dict[Tuple[str, str], Tuple[float, float]] = {}
    for key_str, coords in raw.items():
        if '|' not in key_str or len(coords) != 2:
            continue
        city, state = key_str.rsplit('|', 1)
        result[(city, state)] = (float(coords[0]), float(coords[1]))
    return result


def get_station_store() -> StationStore:
    """Lazy-load geocoded stations and US city lookup from disk once into memory."""
    global _store_instance
    if _store_instance is not None:
        return _store_instance
    with _store_lock:
        if _store_instance is not None:
            return _store_instance
        path = Path(settings.STATIONS_JSON_PATH)
        if not path.exists():
            data = []
        else:
            with open(path, mode='r', encoding='utf-8') as fh:
                data = json.load(fh)
        us_cities = _load_us_cities_file(path.parent / 'us_cities.json')
        _store_instance = StationStore(data, us_cities=us_cities)
        return _store_instance


def reset_station_store(
    stations: Optional[List[dict]] = None,
    us_cities: Optional[Dict[Tuple[str, str], Tuple[float, float]]] = None,
) -> None:
    """Reset the in-memory store (used by management command or tests)."""
    global _store_instance
    with _store_lock:
        _store_instance = (
            StationStore(stations, us_cities=us_cities) if stations is not None else None
        )
