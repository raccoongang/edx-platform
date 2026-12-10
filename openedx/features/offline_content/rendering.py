"""
The render of a published block's ``content_view`` with no user and no request.

The runtime is prepared like Studio's preview runtime minus everything that comes from a request: no user, no session,
no Studio wrappers, no asides. A view that depends on the learner or on a handler URL fails the render; a block that
declines, or that not every learner of the course may see, is unsupported.
"""
import re
import uuid
from collections.abc import Callable
from copy import copy
from datetime import datetime
from functools import partial

from attrs import evolve, frozen
from django.conf import settings
from django.core.cache import cache
from django.utils import translation
from opaque_keys.edx.keys import CourseKey, UsageKey
from web_fragments.fragment import Fragment
from xblock.core import XBlock
from xblock.exceptions import ViewDeclined
from xblock.field_data import FieldData

from common.djangoapps.edxmako.services import MakoService
from common.djangoapps.static_replace import replace_course_urls, replace_jump_to_id_urls
from common.djangoapps.static_replace.services import ReplaceURLService
from common.djangoapps.static_replace.wrapper import replace_urls_wrapper
from common.djangoapps.xblock_django.user_service import DjangoXBlockUserService
from lms.djangoapps.lms_xblock.field_data import LmsFieldData
from openedx.core.djangoapps.discussions.services import DiscussionConfigService
from openedx.core.djangoapps.site_configuration import helpers as configuration_helpers
from openedx.core.djangoapps.video_config.services import VideoConfigService
from openedx.core.lib.cache_utils import CacheService
from openedx.core.lib.xblock_utils import wrap_xblock
from xmodule.contentstore.django import contentstore
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import XBlockI18nService, modulestore
from xmodule.services import SettingsService, TeamsConfigurationService, XQueueService
from xmodule.util.sandboxing import SandboxService

from .blocks import CONTENT_VIEW, audience, canonical, latest_publish, settings_hash

#: The JavaScript runtime class named in the wrapper of a rendered block; the archive page defines it.
RUNTIME_CLASS = "OfflineRuntime"
DECLINED = "The block declined to render without a learner."

LookupAssetUrl = Callable[[XBlock, str], str | None]


class UserDependentView(Exception):
    """
    ``content_view`` read or wrote a field of a user scope, or asked for a handler URL: a failure, not a decline.
    """


@frozen
class Rendering:
    """
    A render of a published block: its fragment, or why the block is unsupported.

    ``built_on`` and ``settings_hash`` say what was rendered, also for an unsupported block.

    Attributes:
        display_name: the block's display name.
        language: the language it was rendered in.
        built_on: the latest publish of the block and the blocks it inherits from (:func:`.blocks.latest_publish`).
        settings_hash: the hash of the settings it was rendered with (:func:`.blocks.settings_hash`).
        course_wide_css: the URLs of the course's custom CSS (Advanced Settings), which the archive page adds.
        course_wide_js: the URLs of the course's custom JavaScript (Advanced Settings), which the archive page adds.
        mobile_available: whether the course is available on mobile.
        fragment: the rendered fragment, None when the block is unsupported.
        unsupported: why the block is unsupported, empty when it was rendered.
    """
    display_name: str
    language: str
    built_on: datetime | None
    settings_hash: str
    course_wide_css: tuple[str, ...]
    course_wide_js: tuple[str, ...]
    mobile_available: bool
    fragment: Fragment | None = None
    unsupported: str = ""


def render_content_view(usage_key: UsageKey, lookup_asset_url: LookupAssetUrl) -> Rendering:
    """
    Render ``content_view`` of the published block ``usage_key`` with no user, in the course's language.

    Arguments:
        lookup_asset_url: called as ``lookup_asset_url(block, path)``, returns the URL of each ``/static/<path>``
            reference in the block's markup, or None to leave it alone.

    Raises:
        UserDependentView: when the view depends on the learner, even when it catches the error; any other error of
            the view propagates.
    """
    usage_key = canonical(usage_key)
    course_key = usage_key.course_key
    store = modulestore()

    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        course, block = store.get_course(course_key), store.get_item(usage_key)
        rendering = Rendering(
            display_name=block.display_name_with_default,
            language=course.language or settings.LANGUAGE_CODE,
            built_on=latest_publish(block),
            settings_hash=settings_hash(block, course),
            course_wide_css=tuple(course.course_wide_css),
            course_wide_js=tuple(course.course_wide_js),
            mobile_available=course.mobile_available,
        )

        if reason := audience(block):
            return evolve(rendering, unsupported=reason)

        request_token = uuid.uuid5(uuid.NAMESPACE_URL, str(usage_key)).hex  # stable token for a block
        guard = _prepare_runtime(block, lookup_asset_url, request_token)

        with translation.override(rendering.language):
            try:
                fragment = block.render(CONTENT_VIEW)
            except ViewDeclined as declined:
                return evolve(rendering, unsupported=str(declined) or DECLINED)

    if guard.violation:  # the view caught it
        raise guard.violation

    return evolve(rendering, fragment=fragment)


def lms_root_url(course_key: CourseKey) -> str:
    """
    Return the root URL of the LMS of the course's site.
    """
    return configuration_helpers.get_value_for_org(course_key.org, "LMS_ROOT_URL", settings.LMS_ROOT_URL)


def _prepare_runtime(block: XBlock, lookup_asset_url: LookupAssetUrl, request_token: str) -> "_Guard":
    """
    Bind ``block`` to no user, in a runtime of its own prepared like Studio's preview runtime minus the request.

    Returns:
        The guard of its user scopes and handler URLs.
    """
    # The modulestore shares one runtime between the blocks of a course version for a whole request or task.
    runtime = block.runtime = copy(block.runtime)
    course_key, guard = block.location.course_key, _Guard()
    course_url = f"{lms_root_url(course_key)}/courses/{course_key}/"
    replace_urls = partial(_ReplaceURLs, lookup_asset_url=lookup_asset_url, course_url=course_url)

    runtime.wrappers = [
        partial(wrap_xblock, RUNTIME_CLASS, usage_id_serializer=str, request_token=request_token),
        partial(replace_urls_wrapper, replace_url_service=replace_urls),
    ]
    runtime._services = {  # pylint: disable=protected-access
        **runtime._services,  # pylint: disable=protected-access
        "i18n": XBlockI18nService,
        "mako": MakoService(namespace_prefix="lms."),
        "settings": SettingsService(),
        "user": DjangoXBlockUserService(None),
        "sandbox": SandboxService(contentstore=contentstore, course_id=course_key),
        "cache": CacheService(cache),
        "replace_urls": replace_urls,
        "xqueue": XQueueService(block),
        "teams_configuration": TeamsConfigurationService(),
        "video_config": VideoConfigService(),
        "discussion_config_service": DiscussionConfigService(),
        "partitions": None,  # the store's needs a learner to tell their group
    }
    runtime.handler_url_override = guard.handler_url
    runtime.applicable_aside_types_override = lambda block, applicable_aside_types: []

    block.bind_for_student(None, [partial(LmsFieldData, student_data=guard)])

    return guard


class _ReplaceURLs(ReplaceURLService):
    """
    The platform's URL replacement through an asset lookup, with course and jump-to-id links absolute.

    The platform's leaves both rewrites out when it has an asset lookup. Here both point at the LMS of the course's site
    (``course_url``), also in markup a block builds for its script, which the asset collector never parses.
    """

    def __init__(self, *args, course_url: str, **kwargs):
        super().__init__(*args, jump_to_id_base_url=f"{course_url}jump_to_id/", **kwargs)
        self.course_url = course_url

    def replace_urls(self, text, static_replace_only=False):
        text = super().replace_urls(text)

        if static_replace_only:
            return text

        course_key = self.xblock().scope_ids.usage_id.context_key
        # The course's links as replace_course_urls writes them, right after their opening quote
        course_links = re.compile(rf"""(?<=['"])/courses/{re.escape(str(course_key))}/""")
        text = course_links.sub(lambda _: self.course_url, replace_course_urls(text, course_key))

        return replace_jump_to_id_urls(text, course_key, self.jump_to_id_base_url)


class _Guard(FieldData):
    """
    The fields of the user scopes and the handler URLs of a block rendered with no user.

    Each use raises :class:`UserDependentView`, and the first is kept, so a view that catches it still fails.
    """

    def __init__(self):
        self.violation = None

    def get(self, block, name):
        self._refuse(f"read {name!r}, a field of a user scope")

    def set(self, block, name, value):
        self._refuse(f"wrote {name!r}, a field of a user scope")

    def delete(self, block, name):
        self._refuse(f"deleted {name!r}, a field of a user scope")

    def handler_url(self, _block, handler_name, *_):
        self._refuse(f"asked for the URL of the handler {handler_name!r}")

    def _refuse(self, use: str):
        error = UserDependentView(f"content_view {use}.")
        self.violation = self.violation or error
        raise error
