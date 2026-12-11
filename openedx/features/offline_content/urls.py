"""
URLs of the offline archive downloads, which the LMS includes under ``api/offline_content/``.
"""
from django.urls import path

from . import views

app_name = "offline_content"

urlpatterns = [
    path("v1/archives/<str:usage_key>", views.archive, name="archive"),
    path("v1/shared_archives/<str:shared_archive_id>", views.shared_archive, name="shared_archive"),
]
