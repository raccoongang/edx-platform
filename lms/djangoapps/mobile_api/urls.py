"""
URLs for mobile API
"""


from django.conf import settings
from django.urls import include, path, re_path

from .users.views import UserDownloadCourses, my_user_info

urlpatterns = [
    path('users/', include('lms.djangoapps.mobile_api.users.urls')),
    path('my_user_info', my_user_info, name='user-info'),
    # The applications request it without a trailing slash.
    re_path(
        f'^download_courses/{settings.USERNAME_PATTERN}/?$', UserDownloadCourses.as_view(), name='download-courses'
    ),
    path('notifications/', include('lms.djangoapps.mobile_api.notifications.urls')),
    path('course_info/', include('lms.djangoapps.mobile_api.course_info.urls')),
]
