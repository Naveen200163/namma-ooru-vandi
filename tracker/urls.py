"""HTTP URL routes for the tracker app."""

from django.urls import path

from . import views

app_name = "tracker"

urlpatterns = [
    path("", views.index, name="index"),
    path("api/routes/", views.route_list, name="route_list"),
    path("api/routes/search/", views.route_search, name="route_search"),
    path("api/route/<str:route_number>/", views.route_info, name="route_detail"),
    path("api/routes/<str:route_number>/", views.route_info, name="route_info"),
]
