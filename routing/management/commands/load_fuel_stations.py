import io
import json
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Dict, Tuple

from django.conf import settings
from django.core.management.base import BaseCommand

from routing.stations import load_and_clean_csv, normalize_city_name, reset_station_store

GEONAMES_US_ZIP_URL = 'https://download.geonames.org/export/zip/US.zip'


def fetch_geonames_us_index(url: str = GEONAMES_US_ZIP_URL) -> Dict[Tuple[str, str], Tuple[float, float]]:
    """Download GeoNames US postal archive once and build (norm_city, state) -> (lat, lon) index."""
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'SpotterFuelRouteAPI/1.0'},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        archive_bytes = resp.read()

    accum: Dict[Tuple[str, str], list] = defaultdict(lambda: [0.0, 0.0, 0])
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        txt_names = [n for n in zf.namelist() if n.endswith('.txt') and 'readme' not in n.lower()]
        target = 'US.txt' if 'US.txt' in zf.namelist() else txt_names[0]
        with zf.open(target) as fh:
            for raw_line in fh:
                line = raw_line.decode('utf-8', errors='replace').rstrip('\r\n')
                if not line:
                    continue
                parts = line.split('\t')
                if len(parts) < 11:
                    continue
                place = parts[2].strip()
                state = parts[4].strip().upper()
                if not place or not state:
                    continue
                try:
                    lat = float(parts[9])
                    lon = float(parts[10])
                except ValueError:
                    continue
                key = (normalize_city_name(place), state)
                bucket = accum[key]
                bucket[0] += lat
                bucket[1] += lon
                bucket[2] += 1

    return {
        key: (round(vals[0] / vals[2], 6), round(vals[1] / vals[2], 6))
        for key, vals in accum.items()
        if vals[2] > 0
    }


class Command(BaseCommand):
    help = 'Clean, deduplicate, and bulk-geocode US fuel stations plus local US city lookup.'

    def handle(self, *args, **options):
        csv_path = Path(settings.FUEL_CSV_PATH)
        out_path = Path(settings.STATIONS_JSON_PATH)
        cities_path = out_path.parent / 'us_cities.json'
        out_path.parent.mkdir(parents=True, exist_ok=True)

        stations = load_and_clean_csv(csv_path)
        self.stdout.write(f'Cleaned & deduplicated US stations: {len(stations)}')

        self.stdout.write('Downloading GeoNames US coordinate archive...')
        geo_index = fetch_geonames_us_index()
        self.stdout.write(f'Loaded {len(geo_index)} unique US city/state entries.')

        geocoded = []
        unmatched = 0
        for st in stations:
            key = (normalize_city_name(st['city']), st['state'])
            coords = geo_index.get(key)
            if coords is None:
                unmatched += 1
                continue
            st_copy = dict(st)
            st_copy['lat'] = coords[0]
            st_copy['lon'] = coords[1]
            geocoded.append(st_copy)

        with open(out_path, mode='w', encoding='utf-8') as fh:
            json.dump(geocoded, fh)

        serializable_cities = {
            f'{city}|{state}': [coords[0], coords[1]]
            for (city, state), coords in geo_index.items()
        }
        with open(cities_path, mode='w', encoding='utf-8') as fh:
            json.dump(serializable_cities, fh)

        reset_station_store(geocoded, us_cities=geo_index)
        self.stdout.write(
            self.style.SUCCESS(
                f'Saved {len(geocoded)} matched stations to {out_path} (unmatched skipped: {unmatched}) '
                f'and {len(serializable_cities)} US cities to {cities_path}.'
            )
        )
