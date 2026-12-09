"""
Celery tasks of the offline content application, run by the CMS workers.
"""
from celery import shared_task
from opaque_keys.edx.keys import CourseKey, UsageKey

from . import api


@shared_task
def generate_for_course(course_key_str: str) -> None:
    """
    Generate the offline content of one course: the pass, which enqueues a block task per leaf to render.
    """
    api.generate_queued_course(CourseKey.from_string(course_key_str))


@shared_task
def generate_for_block(usage_key_str: str) -> None:
    """
    Generate the offline archive of one block.
    """
    api.generate_block(UsageKey.from_string(usage_key_str))
