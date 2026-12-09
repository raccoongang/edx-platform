"""
Signal receivers of the offline content application, connected in ``apps.py``.
"""
from functools import partial

from django.conf import settings
from django.db import transaction
from django.dispatch import receiver
from opaque_keys.edx.keys import CourseKey

from xmodule.modulestore.django import SignalHandler

from .. import api
from ..toggles import is_offline_content_enabled


@receiver(SignalHandler.course_published)
def enqueue_generation_on_publish(sender, course_key: CourseKey, **kwargs):  # pylint: disable=unused-argument
    """
    Enqueue the offline content generation of a published course after the commit (:func:`.api.enqueue_generation`).

    The receiver acts only in the CMS. The task checks that the course is available on mobile.

    Block deletions need no receiver: generation reconciles the manifest with the published branch, so a block
    removed from a unit loses its row and its archive when the unit is published.
    """
    if settings.SERVICE_VARIANT != "cms" or not course_key.is_course:
        return

    if not is_offline_content_enabled(course_key):
        return

    transaction.on_commit(partial(api.enqueue_generation, course_key))
