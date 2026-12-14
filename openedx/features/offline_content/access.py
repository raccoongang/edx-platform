"""
Which blocks of a course a user may open now: the one rule by which the LMS serves an archive and the mobile API
announces it. It runs in the LMS only.
"""
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from opaque_keys.edx.keys import CourseKey, UsageKey

from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.roles import CourseStaffRole
from lms.djangoapps.course_api.blocks.api import get_user_access_transformers
from lms.djangoapps.course_blocks.api import get_course_blocks
from lms.djangoapps.courseware.access import has_access
from openedx.core.djangoapps.content.block_structure.transformers import BlockStructureTransformers
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from xmodule.modulestore.django import modulestore

from .blocks import course_info_keys


def blocks_user_may_open(user: User, course_key: CourseKey) -> set[UsageKey]:
    """
    Return the blocks of ``course_key`` that ``user`` may open now.

    None unless the user has an active enrollment in the course or is its staff, and may load the course on mobile.
    Then the course's handouts and updates, which are outside the course tree, and the blocks of the user's course
    blocks, transformed as the course blocks API transforms them for a user with gated subsections and special exams
    left out, that carry no authorization denial. A course without an overview has none.
    """
    try:
        overview = CourseOverview.get_from_id(course_key)
    except CourseOverview.DoesNotExist:
        return set()

    enrolled = CourseEnrollment.is_enrolled(user, course_key) or has_access(user, CourseStaffRole.ROLE, course_key)

    if not enrolled or not has_access(user, "load_mobile", overview):
        return set()

    transformers = BlockStructureTransformers(get_user_access_transformers(user))
    blocks = get_course_blocks(user, modulestore().make_course_usage_key(course_key), transformers)

    may_open = {key for key in blocks if not blocks.get_xblock_field(key, "authorization_denial_reason")}

    return may_open.union(course_info_keys(course_key))
