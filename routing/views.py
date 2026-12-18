import json

from django.http import HttpResponse, JsonResponse
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from routing.services import (
    CorridorGapError,
    UpstreamServiceError,
    ValidationError,
    compute_optimal_route,
)
from routing.stations import get_station_store


@require_GET
def health_view(request):
    store = get_station_store()
    return JsonResponse({
        'status': 'ok',
        'loaded_stations': len(store.stations),
    })


def _extract_start_finish(request):
    if request.method == 'POST':
        try:
            body = json.loads(request.body.decode('utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValidationError('Invalid JSON request body.')
        if not isinstance(body, dict):
            raise ValidationError('JSON body must be an object.')
        start = body.get('start')
        finish = body.get('finish') if 'finish' in body else body.get('end')
        return start, finish

    start = request.GET.get('start')
    finish = request.GET.get('finish')
    if finish is None:
        finish = request.GET.get('end')
    return start, finish


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def route_view(request):
    try:
        start, finish = _extract_start_finish(request)
        result = compute_optimal_route(start, finish)
        return JsonResponse(result, status=200)
    except ValidationError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except CorridorGapError as exc:
        return JsonResponse({'error': str(exc)}, status=422)
    except UpstreamServiceError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status_code)


@require_GET
def route_map_view(request):
    try:
        start, finish = _extract_start_finish(request)
        result = compute_optimal_route(start, finish)
    except ValidationError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except CorridorGapError as exc:
        return JsonResponse({'error': str(exc)}, status=422)
    except UpstreamServiceError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status_code)

    summary = result['summary']
    route_geojson = json.dumps(result['route_map'])
    start_label = escape(str(result['start']['input']))
    finish_label = escape(str(result['finish']['input']))

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="referrer" content="strict-origin-when-cross-origin" />
  <title>Fuel Route Map: {start_label} to {finish_label}</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    html {{ margin: 0; padding: 0; height: 100%; }}
    body {{ margin: 0; display: flex; flex-direction: column; height: 100vh; font-family: system-ui, -apple-system, sans-serif; }}
    #banner {{
      background: #0f172a; color: #f8fafc; padding: 12px 18px;
      display: flex; flex-wrap: wrap; gap: 16px; align-items: center; justify-content: space-between;
      font-size: 14px; box-shadow: 0 2px 6px rgba(0,0,0,0.2); z-index: 1000; position: relative;
    }}
    .stat {{ background: #1e293b; padding: 6px 10px; border-radius: 6px; }}
    #map {{ width: 100%; flex: 1; min-height: 0; }}
  </style>
</head>
<body>
  <div id="banner">
    <div><strong>{start_label}</strong> &rarr; <strong>{finish_label}</strong></div>
    <div style="display:flex; gap:10px; flex-wrap:wrap;">
      <span class="stat">Distance: <strong>{summary['total_distance_miles']} mi</strong></span>
      <span class="stat">Duration: <strong>{summary['estimated_duration_hours']} hr</strong></span>
      <span class="stat">Stops: <strong>{summary['number_of_stops']}</strong></span>
      <span class="stat">En-route Fuel: <strong>${summary['en_route_fuel_cost_usd']:.2f}</strong></span>
      <span class="stat">Est. Total Trip Fuel: <strong>${summary['estimated_total_trip_fuel_cost_usd']:.2f}</strong></span>
    </div>
  </div>
  <div id="map"></div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const geojson = {route_geojson};
    const map = L.map('map');
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}', {{
      attribution: 'Tiles &copy; Esri',
      maxZoom: 19
    }}).addTo(map);

    const routeLayer = L.geoJSON(geojson, {{
      style: function(feature) {{
        if (feature.geometry.type === 'LineString') {{
          return {{ color: '#2563eb', weight: 4, opacity: 0.85 }};
        }}
      }},
      pointToLayer: function(feature, latlng) {{
        const p = feature.properties || {{}};
        if (p.kind === 'start') {{
          return L.circleMarker(latlng, {{ radius: 8, color: '#16a34a', fillColor: '#22c55e', fillOpacity: 0.95 }});
        }}
        if (p.kind === 'finish') {{
          return L.circleMarker(latlng, {{ radius: 8, color: '#dc2626', fillColor: '#ef4444', fillOpacity: 0.95 }});
        }}
        return L.circleMarker(latlng, {{ radius: 7, color: '#d97706', fillColor: '#f59e0b', fillOpacity: 0.95 }});
      }},
      onEachFeature: function(feature, layer) {{
        const p = feature.properties || {{}};
        if (p.kind === 'start') {{
          layer.bindPopup('<strong>Start:</strong> ' + (p.label || ''));
        }} else if (p.kind === 'finish') {{
          layer.bindPopup('<strong>Finish:</strong> ' + (p.label || ''));
        }} else if (p.kind === 'fuel_stop') {{
          layer.bindPopup(
            '<strong>Stop #' + p.stop_number + ': ' + p.name + '</strong><br>' +
            p.city + ', ' + p.state + '<br>' +
            'Mile: ' + p.mile_marker + ' mi<br>' +
            'Price: $' + p.retail_price.toFixed(3) + '/gal<br>' +
            'Bought: ' + p.gallons_bought + ' gal ($' + p.cost_usd.toFixed(2) + ')'
          );
        }}
      }}
    }}).addTo(map);
    map.fitBounds(routeLayer.getBounds(), {{ padding: [30, 30] }});
  </script>
</body>
</html>"""
    return HttpResponse(html, content_type='text/html; charset=utf-8')
