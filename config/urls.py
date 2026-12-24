"""Root URL configuration for Namma Ooru Vandi."""

from django.contrib import admin
from django.urls import include, path

from tracker import views as tracker_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", tracker_views.health_check, name="health_check"),
    path("manifest.json", tracker_views.manifest_json, name="manifest_json"),
    path("sw.js", tracker_views.service_worker, name="service_worker"),
    path("", include("tracker.urls")),
]
