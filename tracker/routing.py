"""WebSocket URL routes for Django Channels."""

from django.urls import re_path

from . import consumers

websocket_urlpatterns = [
    re_path(
        r"^ws/bus/(?P<route_number>[A-Za-z0-9_-]{1,20})/$",
        consumers.BusTrackingConsumer.as_asgi(),
    ),
]
