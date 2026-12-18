# Spotter Fuel Route Optimization API

A Django backend API that accepts US start and finish locations, fetches the driving route via **OSRM**, computes the **minimum-cost fuel stops** along the corridor (500-mile max tank range, 10 MPG), returns GeoJSON route data with fuel cost totals, and renders an interactive Leaflet route map.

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
- Leaflet (interactive HTML route map)

## Quick Start (Windows PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# Precomputed data/stations_geocoded.json is included.
# To rebuild it from the CSV and GeoNames US.zip:
.venv\Scripts\python.exe manage.py load_fuel_stations

# Run unit & API tests
.venv\Scripts\python.exe manage.py test

# Start the development server
.venv\Scripts\python.exe manage.py runserver
```

## API Endpoints

### `GET /api/health/`
```json
{
  "status": "ok",
  "loaded_stations": 6618
}
```

### `POST /api/route/`
Request body:
```json
{
  "start": "Los Angeles, CA",
  "finish": "New York, NY"
}
```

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

Returns GeoJSON (`route_map`) plus ordered `fuel_stops` with station name, OPIS ID, coordinates, retail price, mile marker, distance off route, gallons bought, cost, and remaining tank. Non-US inputs (e.g., `Toronto, ON`) return HTTP `400`.

### `GET /api/route/map/?start=...&finish=...`
Returns a self-contained Leaflet HTML map plotting the route, start/finish markers, and clickable fuel-stop popups.

## Optimization Logic & Assumptions

- **Vehicle:** `500 mi` max range, `10 MPG`, `50 gal` tank, starting full at mile `0`.
- **Spatial lookup:** `0.25°` grid index over the `6,618` geocoded US stations (`15 mi` corridor radius).
- **Refueling algorithm:** Exact lookahead greedy — buy just enough fuel to reach the nearest cheaper station within `500 mi`; otherwise fill up and continue. Every leg stays `<= 500 mi`.
- **Cost fields:** `total_fuel_cost_usd` is the sum of en-route purchases. `estimated_total_trip_fuel_cost_usd` also prices the starting `50 gal` tank using local CSV station pricing (falling back to `$3.43/gal` when no CSV station is near `start`, such as Los Angeles where CA rows are in desert border towns).

## Postman Collection

Import `postman_collection.json` into Postman to test health checks, short/cross-country routes, cache hits, non-US validation (`HTTP 400`), and the Leaflet map endpoint.

## Verification Results

- `manage.py test`: **6 tests passed** in `0.036s` (0 system check issues).
- `Dallas, TX` -> `Houston, TX`: `239.39 mi`, `0` stops, `$0` en-route, `$65.97` estimated total (`2` external calls).
- `Los Angeles, CA` -> `New York, NY`: `2,789.22 mi`, `16` stops, max leg `398.75 mi`, avg `$3.02/gal` (`$93.98` below US mean `$3.4324/gal`), `3` external calls cold; **`0` calls / `29.02 ms`** on cache hit.
- `Toronto, ON` -> `Dallas, TX`: HTTP `400` validation error.

