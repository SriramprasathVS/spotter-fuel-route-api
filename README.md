# Spotter Fuel Route Optimization API

A Django backend API that accepts US start and finish locations, fetches the driving route via **OSRM**, computes the **minimum-cost fuel stops** along the corridor (500-mile max tank range, 10 MPG / 50-gallon tank), returns GeoJSON route data with fuel cost totals, and renders an interactive Leaflet + **Esri World Street Map** route map.

## Dataset Cleaning Summary (`fuel-prices-for-be-assessment.csv`)

| Metric | Value |
| --- | --- |
| Raw rows | 8,151 |
| Exact duplicate rows | 26 |
| Excluded Canadian rows (`AB, BC, MB, NB, NS, ON, QC, SK, YT`) | 620 |
| Contiguous US rows (48 states) | 7,531 |
| Unique US `OPIS Truckstop ID`s (lowest price kept for 487 multi-price IDs) | 6,626 |
| Geocoded US stations (`data/stations_geocoded.json`) | **6,618 (99.88%)** |
| Unmatched skipped | 8 |
| US retail price range (min / median / mean / max) | $2.6873 / $3.399 / $3.4324 / $6.399 |

## Tech Stack

- Python + Django `6.0.3`
- `requests` `2.32.5`
- OSRM driving API (free, no API key)
- GeoNames `US.zip` (one-time offline station geocoding)
- Leaflet + Esri World Street Map (interactive HTML route map, no API key)

## Setup (Windows PowerShell)

```powershell
# 1. Create virtual environment and install dependencies
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Precomputed data/stations_geocoded.json is included.
# To rebuild it from the CSV and GeoNames US.zip:
.venv\Scripts\python.exe manage.py load_fuel_stations

# 3. Run Django checks and test suite
.venv\Scripts\python.exe manage.py check
.venv\Scripts\python.exe manage.py test

# 4. Start development server
.venv\Scripts\python.exe manage.py runserver
```

## API Endpoints

### 1. `GET /api/health/`
Returns service status and loaded station count (`6,618` geocoded US stations):
```json
{
  "status": "ok",
  "loaded_stations": 6618
}
```

### 2. `POST /api/route/` & `GET /api/route/`
- `POST /api/route/` — JSON body `{"start": "Los Angeles, CA", "finish": "New York, NY"}` (also accepts `"end"` or `{"lat": ..., "lon": ...}`).
- `GET /api/route/?start=Los%20Angeles%2C%20CA&finish=New%20York%2C%20NY` (also accepts `end`).
- Returns:
  - `start`, `finish` (resolved coordinates and method)
  - `summary` (distance, duration, stops, fuel gallons/costs, assumptions)
  - `fuel_stops` (station name, OPIS ID, coordinates, retail price, mile marker, distance off route, gallons bought, cost, tank level after refueling)
  - `route_map` (GeoJSON `FeatureCollection` with route `LineString` + start/finish/stop `Point`s)
  - `map_url` (relative link to the HTML map endpoint)
  - `meta` (`external_api_calls`, `cache_hit`, `elapsed_ms`, `routing_provider`)
- Non-US inputs (e.g., `Toronto, ON`) return HTTP `400`.

Sample verified response summary (`Los Angeles, CA` -> `New York, NY`):
```json
{
  "summary": {
    "total_distance_miles": 2789.22,
    "estimated_duration_hours": 49.81,
    "vehicle_max_range_miles": 500,
    "vehicle_mpg": 10,
    "number_of_stops": 16,
    "en_route_fuel_gallons_bought": 228.922,
    "en_route_fuel_cost_usd": 691.77,
    "total_fuel_cost_usd": 691.77,
    "total_trip_fuel_gallons_consumed": 278.922,
    "estimated_total_trip_fuel_cost_usd": 863.27,
    "assumptions": {
      "vehicle_max_range_miles": 500,
      "vehicle_mpg": 10,
      "tank_capacity_gallons": 50,
      "starts_with_full_tank": true,
      "corridor_radius_miles": 15.0,
      "starting_tank_price_per_gallon_usd": 3.43
    }
  },
  "map_url": "/api/route/map/?start=Los+Angeles%2C+CA&finish=New+York%2C+NY"
}
```

### 3. `GET /api/route/map/?start=...&finish=...`
Reuses the cached route service (`0` extra external API calls on cache hit) and returns a self-contained, responsive Leaflet + Esri World Street Map HTML map plotting the route polyline, color-coded start/finish/fuel markers, clickable stop popups, and a trip summary banner.

## Fuel & Optimization Logic

- **Station Cleaning (`load_fuel_stations`)**: Strips whitespace, excludes Canadian provinces (`AB, BC, MB, NB, NS, ON, QC, SK, YT`), deduplicates by `OPIS Truckstop ID` keeping the lowest `Retail Price`, and bulk-geocodes `(city, state)` pairs against GeoNames `US.zip` into `data/stations_geocoded.json` (lazy-loaded into an in-memory `0.25°` spatial grid index).
- **Routing & Caching**: Resolves city/state locally from the station index first, falling back to Nominatim (`countrycodes=us`) only if missing, and makes a single OSRM driving route call (`overview=full&geometries=geojson`). Responses are cached in `LocMemCache` for 1 hour (`external_api_calls`: `1–3` uncached, `0` on cache hit).
- **Corridor Search**: Samples the route every `2.5` miles with cumulative Haversine mile markers and searches stations within `15` miles (expanding once to `35` miles only if any gap exceeds `500` miles; otherwise returns HTTP `422`).
- **Greedy Exact-Lookahead Optimizer**:
  - Vehicle starts at mile `0` with a full `50`-gallon tank (`500`-mile range at `10` MPG). Trips `<= 500` miles require `0` en-route stops.
  - At each stop, looks ahead within `500` miles: if a strictly cheaper station exists, buys only the exact fuel needed to reach the first cheaper station; otherwise, if the destination is reachable within `500` miles, buys only the exact fuel needed to finish; otherwise fills to `50` gallons and proceeds to the cheapest reachable station ahead.
  - `estimated_total_trip_fuel_cost_usd` adds the starting tank's consumed fuel priced at the cheapest station within `50` miles of `start` (fallback `$3.43/gal` when no CSV station is near `start`, such as Los Angeles where CA rows are in desert border towns).

## Postman Collection

Import `postman_collection.json` (`base_url` defaults to `http://127.0.0.1:8000`) to test health checks, short/medium/cross-country routes, cache hits, non-US validation (`HTTP 400`), and the HTML map endpoint.

## Verification Results

- `manage.py check`: System check identified no issues (`0` silenced).
- `manage.py test`: **6 tests passed** in `0.019s`.
- `Dallas, TX` -> `Houston, TX`: `239.39 mi`, `0` stops, `$0` en-route, `$65.97` estimated total (`2` external calls).
- `Los Angeles, CA` -> `New York, NY`: `2,789.22 mi`, `16` stops, max leg `398.75 mi`, avg `$3.02/gal` (`$93.98` below US mean `$3.4324/gal`), `3` external calls cold; **`0` calls / `29.02 ms`** on cache hit.
- `Toronto, ON` -> `Dallas, TX`: HTTP `400` validation error.
