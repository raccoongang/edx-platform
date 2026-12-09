"""
Tests of the publish receiver, reached through the signal, and of the generation tasks.

This module does not import the receiver: ``apps.py`` connects it, and an import here would connect it too.
"""
from unittest import mock

import pytest
from django.test import override_settings
from edx_toggles.toggles.testutils import override_waffle_flag
from freezegun import freeze_time
from opaque_keys.edx.locator import LibraryLocator

from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.modulestore.django import SignalHandler
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory

from .. import api
from ..tasks import generate_for_block, generate_for_course
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import OfflineContentTestCase, canonical

API_LOG = "openedx.features.offline_content.api"


@skip_unless_cms
@override_settings(SERVICE_VARIANT="cms")
@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class PublishReceiverTest(ModuleStoreTestCase):
    """
    One generation task per published, enabled course, after the publish commits and the delay, in the CMS only.

    The delay is a CMS setting, so the receiver is tested in the CMS.
    """
    ENABLED_SIGNALS = ["course_published"]

    def setUp(self):
        super().setUp()
        self.course_key = CourseFactory.create().id
        patcher = mock.patch.object(generate_for_course, "apply_async")
        self.apply_async = patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self, course_key):
        """
        Send the publish signal for ``course_key`` and run what its receivers left for the commit.
        """
        with self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send(sender=None, course_key=course_key)

    def enqueued(self):
        """
        The course of each task enqueued, in order.
        """
        return [call.args[0][0] for call in self.apply_async.call_args_list]

    def test_publish_enqueues_one_task_after_the_commit_and_the_delay(self):
        with self.assertLogs(API_LOG, "INFO") as logs, self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send(sender=None, course_key=self.course_key)
            self.apply_async.assert_not_called()

        self.apply_async.assert_called_once_with([str(self.course_key)], countdown=30)  # cms/envs/common.py's default
        assert [record.getMessage() for record in logs.records] == [
            f"Offline content for {self.course_key}: published; generation enqueued in 30 s."
        ]

    @override_settings(OFFLINE_CONTENT_PUBLISH_DELAY=5)
    def test_one_task_is_queued_per_course(self):
        other = CourseFactory.create().id
        self.publish(self.course_key)

        with self.assertLogs(API_LOG, "INFO") as logs:
            self.publish(self.course_key)
            self.publish(other)

        assert self.apply_async.call_args_list == [
            mock.call([str(self.course_key)], countdown=5), mock.call([str(other)], countdown=5)
        ]
        assert logs.records[0].getMessage() == (
            f"Offline content for {self.course_key}: published; the queued generation covers it."
        )

    def test_the_key_expires_an_hour_after_the_delay(self):
        with freeze_time() as clock:
            self.publish(self.course_key)
            clock.tick(30 + 60 * 60 - 1)
            self.publish(self.course_key)
            assert self.apply_async.call_count == 1  # the task is still queued

            clock.tick(2)
            self.publish(self.course_key)
            assert self.apply_async.call_count == 2  # the broker lost it

    def test_a_publish_once_the_task_started_enqueues_again(self):
        self.publish(self.course_key)

        with mock.patch.object(api, "generate_course", side_effect=self.publish):  # a publish as the pass reads
            generate_for_course.apply(args=[str(self.course_key)])

        assert self.enqueued() == [str(self.course_key)] * 2

    def test_an_unavailable_cache_enqueues_every_publish(self):
        raising = {"add.side_effect": ConnectionError("cache"), "get.side_effect": ConnectionError("cache")}
        silent = {"add.return_value": False, "get.return_value": None}  # pymemcache with ignore_exc

        for name, cache in (("raising", raising), ("silent", silent)):
            with self.subTest(name), mock.patch.object(api, "cache", **cache):
                self.apply_async.reset_mock()
                self.publish(self.course_key)
                self.publish(self.course_key)

                assert self.enqueued() == [str(self.course_key)] * 2

    def test_a_failed_enqueue_logs_no_enqueue_and_leaves_the_course_unqueued(self):
        self.apply_async.side_effect = OSError("broker")

        with self.assertNoLogs(API_LOG, "INFO"), pytest.raises(OSError, match="broker"):
            self.publish(self.course_key)

        self.apply_async.side_effect = None
        self.publish(self.course_key)

        assert self.apply_async.call_count == 2

    def test_course_not_available_on_mobile_is_enqueued(self):
        course_key = CourseFactory.create(mobile_available=False).id

        self.publish(course_key)

        assert self.enqueued() == [str(course_key)]

    @override_settings(SERVICE_VARIANT="lms")
    def test_nothing_is_enqueued_outside_the_cms(self):
        self.publish(self.course_key)

        self.apply_async.assert_not_called()

    def test_disabled_course_is_ignored(self):
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, False):
            self.publish(self.course_key)

        self.apply_async.assert_not_called()

    def test_library_is_ignored(self):
        # Sent robustly: other receivers of the platform fail on a key that is not a course.
        with self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send_robust(sender=None, course_key=LibraryLocator("TestOrg", "lib"))

        self.apply_async.assert_not_called()


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class GenerationTaskTest(OfflineContentTestCase):
    """
    The course task runs the pass for its course, the block task the generation of its block.
    """

    def test_task_runs_the_pass_for_its_course_even_when_the_cache_fails(self):
        with mock.patch.object(api, "cache", **{"delete.side_effect": ConnectionError("cache")}):
            result = generate_for_course.apply(args=[str(self.course_key)])

        assert result.successful()
        assert set(self.rows()) == {canonical(leaf) for leaf in self.leaves}

    def test_block_task_generates_its_block(self):
        with mock.patch.object(api, "generate_block") as generate:
            generate_for_block.apply(args=[str(self.first.location)])

        generate.assert_called_once_with(self.first.location)
