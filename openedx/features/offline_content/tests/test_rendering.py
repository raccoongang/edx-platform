"""
Tests of the render of a published block's ``content_view`` with no user.
"""
from html import escape
from unittest import mock

import pytest
from django.conf import settings
from django.utils import translation
from web_fragments.fragment import Fragment
from xblock.core import XBlock, XBlockAside
from xblock.exceptions import ViewDeclined
from xblock.fields import Integer, Scope, String

from common.djangoapps.xblock_django.user_service import ATTR_KEY_USER_ID
from openedx.core.djangoapps.site_configuration.tests.factories import SiteConfigurationFactory
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.tests.factories import BlockFactory, check_mongo_calls_range

from .. import api
from ..blocks import STAFF_ONLY
from ..rendering import DECLINED, RUNTIME_CLASS, UserDependentView, render_content_view
from .utils import OfflineContentTestCase, canonical

#: The services of Studio's preview that a render gives, and the two it does not.
SERVICES = (
    "i18n", "mako", "settings", "user", "sandbox", "cache", "replace_urls", "xqueue", "teams_configuration",
    "video_config", "discussion_config_service",
)
NOT_GIVEN = ("partitions", "studio_user_permissions")
#: The MongoDB reads a render may make: one bulk operation reads the course a few times.
FEW_READS = 3


@XBlock.wants(*SERVICES, *NOT_GIVEN)
class ProbeBlock(XBlock):
    """
    A block whose ``content_view`` shows its ``data`` and what the runtime gave it, after doing what :meth:`act` does.
    """
    data = String(scope=Scope.content, default="")
    state = Integer(scope=Scope.user_state)
    summary = Integer(scope=Scope.user_state_summary)
    preference = Integer(scope=Scope.preferences)
    info = Integer(scope=Scope.user_info)

    def act(self):
        """
        What a test makes the view do first: nothing unless patched.
        """

    def content_view(self, context=None):  # pylint: disable=unused-argument
        """
        Render ``data`` as markup and, built through ``replace_urls``, in an attribute for a script, with the language
        and the user's id; a missing service shows as such.
        """
        self.act()
        user, urls = self.runtime.service(self, "user"), self.runtime.service(self, "replace_urls")
        user_id = user.get_current_user().opt_attrs.get(ATTR_KEY_USER_ID) if user else "no service"
        built = urls.replace_urls(self.data) if urls else "no service"
        fragment = Fragment(
            f'<p data-lang="{translation.get_language()}" data-user="{user_id}" data-content="{escape(built)}">'
            f'{self.data}</p>'
        )
        fragment.initialize_js("ProbeInit")
        return fragment


class ProbeAside(XBlockAside):
    """
    An aside of every block's ``content_view``.
    """

    @XBlockAside.aside_for("content_view")
    def content_aside(self, block, context=None):  # pylint: disable=unused-argument
        """
        Render the aside.
        """
        return Fragment("<p>aside</p>")


def lookup(block, path):  # pylint: disable=unused-argument
    """
    An asset lookup that places every file under ``assets/``.
    """
    return f"assets/{path}"


with_probe = XBlock.register_temp_plugin(ProbeBlock, "probe")


class RenderContentViewTest(OfflineContentTestCase):
    """
    ``render_content_view`` renders the published block in the course's language, with no user, or says why the
    block is unsupported.
    """

    def probe(self, **fields):
        """
        Create a published probe in the fixture's unit; return its usage key.
        """
        return canonical(BlockFactory.create(parent=self.vertical, category="probe", **fields))

    def update(self, location, **fields):
        """
        Save ``fields`` on the draft of the block at ``location``; a course, a section and a subsection publish at
        once.
        """
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):
            block = self.store.get_item(location)
            for name, value in fields.items():
                setattr(block, name, value)
            self.store.update_item(block, self.user.id)

    def pass_leaves(self):
        """
        The leaves of the published course as the course pass reads them, by usage key.
        """
        published = api._published_course(self.course_key)  # pylint: disable=protected-access
        return {leaf.usage_key: leaf for leaf in published.leaves}

    @with_probe
    def test_a_render_gives_the_wrapped_fragment_and_what_its_page_needs(self):
        self.update(self.course.location, course_wide_css=["/static/course.css"], course_wide_js=["/static/course.js"])
        key = self.probe(display_name="Probe", data='<img src="/static/pic.png">')

        result = render_content_view(key, lookup)

        content = result.fragment.content
        assert f'data-runtime-class="{RUNTIME_CLASS}"' in content
        assert f'data-request-token="{result.request_token}"' in content
        assert 'src="assets/pic.png"' in content
        assert escape('src="assets/pic.png"') in content
        assert 'data-user="None"' in content
        assert (result.display_name, result.language, result.unsupported) == ("Probe", settings.LANGUAGE_CODE, "")
        assert (result.course_wide_css, result.course_wide_js) == (("/static/course.css",), ("/static/course.js",))
        assert result.built_on == self.store.get_item(key).published_on
        assert result.mobile_available
        self.make_unavailable_on_mobile()
        assert not render_content_view(key, lookup).mobile_available

    @with_probe
    def test_course_and_jump_to_id_links_point_at_the_lms_of_the_course_site(self):
        SiteConfigurationFactory.create(site_values={
            "course_org_filter": self.course_key.org, "LMS_ROOT_URL": "https://learn.example.org",
        })
        key = self.probe(data='<a href="/course/info">i</a><a href="/jump_to_id/unit">u</a>')

        content = render_content_view(key, lookup).fragment.content

        for link in (f'href="/courses/{self.course_key}/info"',
                     f'href="https://learn.example.org/courses/{self.course_key}/jump_to_id/unit"'):
            assert link in content
            assert escape(link) in content

    @with_probe
    def test_the_runtime_gives_the_services_of_studio_preview_without_the_request(self):
        given = set()

        def ask(block):
            given.update(name for name in (*SERVICES, *NOT_GIVEN) if block.runtime.service(block, name) is not None)

        with mock.patch.object(ProbeBlock, "act", ask):
            render_content_view(self.probe(), lookup)

        assert given == set(SERVICES)

    @with_probe
    def test_unchanged_content_renders_the_same_twice(self):
        key = self.probe()

        first, second = render_content_view(key, lookup), render_content_view(key, lookup)

        assert first.fragment.to_dict() == second.fragment.to_dict()

    @with_probe
    def test_a_change_saved_in_the_draft_is_not_rendered(self):
        key = self.probe(data="published")
        self.update(key, data="draft")

        assert ">published</p>" in render_content_view(key, lookup).fragment.content

    @with_probe
    def test_a_key_with_a_branch_stands_for_the_published_block(self):
        key = self.probe(data="published")
        self.update(key, data="draft")

        result = render_content_view(key.for_branch(ModuleStoreEnum.BranchName.draft), lookup)

        assert result.fragment.to_dict() == render_content_view(key, lookup).fragment.to_dict()

    @with_probe
    def test_a_render_makes_few_mongodb_reads(self):
        key = self.probe()

        with check_mongo_calls_range(max_finds=FEW_READS):
            render_content_view(key, lookup)

    @with_probe
    def test_the_settings_hash_is_the_one_the_pass_computes_also_for_a_leaf_in_two_units(self):
        self.update(self.course.location, showanswer="never", course_wide_css=["/static/course.css"])
        key = self.probe()
        chapter = BlockFactory.create(parent=self.course, category="chapter")
        sequential = BlockFactory.create(parent=chapter, category="sequential", is_time_limited=True)
        timed = BlockFactory.create(parent=sequential, category="vertical")
        self.update(timed.location, children=[key])  # as hand-written OLX can
        self.store.publish(timed.location, self.user.id)

        result = render_content_view(key, lookup)

        assert result.settings_hash == self.pass_leaves()[key].settings_hash

    @with_probe
    def test_the_view_renders_in_the_course_language_whatever_the_process_language(self):
        key = self.probe()

        for course_language, language in (("fr", "fr"), (None, settings.LANGUAGE_CODE)):
            with self.subTest(course_language=course_language):
                self.update(self.course.location, language=course_language)

                with translation.override("de"):
                    result = render_content_view(key, lookup)

                assert result.language == language
                assert f'data-lang="{language}"' in result.fragment.content

    @with_probe
    def test_a_field_of_a_user_scope_fails_the_render(self):
        key = self.probe()

        def write(block):
            block.state = 1

        uses = [
            (lambda block: block.state, "read 'state'"),
            (lambda block: block.summary, "read 'summary'"),
            (lambda block: block.preference, "read 'preference'"),
            (lambda block: block.info, "read 'info'"),
            (write, "wrote 'state'"),
        ]

        for use, message in uses:
            with self.subTest(message), mock.patch.object(ProbeBlock, "act", use), \
                    pytest.raises(UserDependentView, match=message):
                render_content_view(key, lookup)

    @with_probe
    def test_a_handler_url_fails_the_render(self):
        key = self.probe()

        with mock.patch.object(ProbeBlock, "act", lambda block: block.runtime.handler_url(block, "submit")), \
                pytest.raises(UserDependentView, match="'submit'"):
            render_content_view(key, lookup)

    @with_probe
    def test_a_rule_the_view_swallows_still_fails_the_render(self):
        def swallow(block):
            try:
                _ = block.state
            except Exception:  # pylint: disable=broad-exception-caught
                pass

        with mock.patch.object(ProbeBlock, "act", swallow), pytest.raises(UserDependentView, match="read 'state'"):
            render_content_view(self.probe(), lookup)

    @with_probe
    def test_a_block_that_declines_is_unsupported_with_its_reason(self):
        key = self.probe()

        for declined, reason in ((ViewDeclined("Randomized per learner."), "Randomized per learner."),
                                 (ViewDeclined(), DECLINED)):
            with self.subTest(reason):
                with mock.patch.object(ProbeBlock, "act", side_effect=declined):
                    result = render_content_view(key, lookup)

                assert (result.unsupported, result.fragment) == (reason, None)

    @with_probe
    def test_any_other_error_of_the_view_propagates(self):
        key = self.probe()

        with mock.patch.object(ProbeBlock, "act", side_effect=ValueError("broken")), \
                pytest.raises(ValueError, match="broken"):
            render_content_view(key, lookup)

    @with_probe
    def test_a_block_not_every_learner_may_see_is_unsupported_and_not_rendered(self):
        with mock.patch.object(ProbeBlock, "act") as act:
            result = render_content_view(self.probe(visible_to_staff_only=True), lookup)

        assert (result.unsupported, result.fragment) == (STAFF_ONLY, None)
        act.assert_not_called()

    @with_probe
    def test_an_unsupported_block_still_gets_its_publish_time_and_settings_hash(self):
        hidden, declining = self.probe(visible_to_staff_only=True), self.probe()

        with mock.patch.object(ProbeBlock, "act", side_effect=ViewDeclined()):
            results = {hidden: render_content_view(hidden, lookup), declining: render_content_view(declining, lookup)}

        leaves = self.pass_leaves()
        for key, result in results.items():
            with self.subTest(result.unsupported):
                assert (result.built_on, result.settings_hash) == (leaves[key].published_on, leaves[key].settings_hash)

    @with_probe
    def test_the_runtime_the_modulestore_shares_is_left_as_it_was(self):
        key = self.probe()
        with self.store.branch_setting(ModuleStoreEnum.Branch.published_only, self.course_key):
            shared = self.store.get_item(key).runtime
        services = shared._services  # pylint: disable=protected-access
        before = (list(shared.wrappers), dict(services), getattr(shared, "handler_url_override", None))

        render_content_view(key, lookup)

        with self.store.branch_setting(ModuleStoreEnum.Branch.published_only, self.course_key):
            assert self.store.get_item(key).runtime is shared
        assert (shared.wrappers, services, getattr(shared, "handler_url_override", None)) == before

    @with_probe
    @XBlockAside.register_temp_plugin(ProbeAside, "probe_aside")
    def test_no_aside_is_rendered(self):
        assert "<p>aside</p>" not in render_content_view(self.probe(), lookup).fragment.content
