from django.urls import path

from routing.views import health_view, route_map_view, route_view

urlpatterns = [
    path('health/', health_view, name='health'),
    path('route/', route_view, name='route'),
    path('route/map/', route_map_view, name='route_map'),
]
