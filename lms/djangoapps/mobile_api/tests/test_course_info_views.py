"""
Tests for course_info
"""
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import ddt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from edx_toggles.toggles.testutils import override_waffle_flag
from milestones.tests.utils import MilestonesTestCaseMixin
from pytz import utc
from rest_framework import status

from common.djangoapps.course_modes.tests.factories import CourseModeFactory
from common.djangoapps.student.tests.factories import UserFactory  # pylint: disable=unused-import
from common.djangoapps.util.course import get_link_for_about_page
from lms.djangoapps.course_api.blocks.api import get_blocks
from lms.djangoapps.course_api.blocks.tests.test_views import TestBlocksInCourseView
from lms.djangoapps.mobile_api.course_info.views import BlocksInfoInCourseView
from lms.djangoapps.mobile_api.testutils import MobileAPITestCase, MobileAuthTestMixin, MobileCourseAccessTestMixin
from lms.djangoapps.mobile_api.utils import API_V05, API_V1, API_V4
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.lib.gating import api as gating_api
from openedx.features.content_type_gating.helpers import CONTENT_GATING_PARTITION_ID, CONTENT_TYPE_GATE_GROUP_IDS
from openedx.features.content_type_gating.models import ContentTypeGatingConfig
from openedx.features.course_experience import COURSE_ENABLE_UNENROLLED_ACCESS_FLAG, ENABLE_COURSE_GOALS
from openedx.features.offline_content import api as offline_content_api
from openedx.features.offline_content.tests import ENABLE_OFFLINE_CONTENT, SHARED_ARCHIVE_SIZE, add_archive
from xmodule.course_block import COURSE_VISIBILITY_PUBLIC  # pylint: disable=wrong-import-order
from xmodule.html_block import CourseInfoBlock  # pylint: disable=wrong-import-order
from xmodule.modulestore import ModuleStoreEnum  # pylint: disable=wrong-import-order
from xmodule.modulestore.django import modulestore  # pylint: disable=wrong-import-order
from xmodule.modulestore.tests.django_utils import (
    SharedModuleStoreTestCase,  # pylint: disable=wrong-import-order
)
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory
from xmodule.modulestore.xml_importer import import_course_from_xml  # pylint: disable=wrong-import-order

User = get_user_model()


@ddt.ddt
class TestUpdates(MobileAPITestCase, MobileAuthTestMixin, MobileCourseAccessTestMixin, MilestonesTestCaseMixin):
    """
    Tests for /api/mobile/{api_version}/course_info/{course_id}/updates
    """
    REVERSE_INFO = {'name': 'course-updates-list', 'params': ['course_id', 'api_version']}

    def verify_success(self, response):
        super().verify_success(response)
        assert response.data == []

    @ddt.data(
        (True, API_V05),
        (True, API_V1),
        (False, API_V05),
        (False, API_V1),
    )
    @ddt.unpack
    def test_updates(self, new_format, api_version):
        """
        Tests updates endpoint with /static in the content.
        Tests both new updates format (using "items") and old format (using "data").
        """
        self.login_and_enroll()

        # create course Updates item in modulestore
        updates_usage_key = self.course.id.make_usage_key('course_info', 'updates')
        course_updates = modulestore().create_item(
            self.user.id,
            updates_usage_key.course_key,
            updates_usage_key.block_type,
            block_id=updates_usage_key.block_id
        )

        # store content in Updates item (either new or old format)
        num_updates = 3
        if new_format:
            for num in range(1, num_updates + 1):
                course_updates.items.append(
                    {
                        "id": num,
                        "date": "Date" + str(num),
                        "content": "<a href=\"/static/\">Update" + str(num) + "</a>",
                        "status": CourseInfoBlock.STATUS_VISIBLE
                    }
                )
        else:
            update_data = ""
            # old format stores the updates with the newest first
            for num in range(num_updates, 0, -1):
                update_data += "<li><h2>Date" + str(num) + "</h2><a href=\"/static/\">Update" + str(num) + "</a></li>"
            course_updates.data = "<ol>" + update_data + "</ol>"
        modulestore().update_item(course_updates, self.user.id)

        # call API
        response = self.api_response(api_version=api_version)

        # verify static URLs are replaced in the content returned by the API
        self.assertNotContains(response, "\"/static/")

        # verify static URLs remain in the underlying content
        underlying_updates = modulestore().get_item(updates_usage_key)
        underlying_content = underlying_updates.items[0]['content'] if new_format else underlying_updates.data
        assert '"/static/' in underlying_content

        # verify content and sort order of updates (most recent first)
        for num in range(1, num_updates + 1):
            update_data = response.data[num_updates - num]
            assert num == update_data['id']
            assert 'Date' + str(num) == update_data['date']
            assert 'Update' + str(num) in update_data['content']


@ddt.ddt
class TestHandouts(MobileAPITestCase, MobileAuthTestMixin, MobileCourseAccessTestMixin, MilestonesTestCaseMixin):
    """
    Tests for /api/mobile/{api_version}/course_info/{course_id}/handouts
    """
    REVERSE_INFO = {'name': 'course-handouts-list', 'params': ['course_id', 'api_version']}

    @ddt.data(API_V05, API_V1)
    def test_handouts(self, api_version):
        self.add_mobile_available_toy_course()
        response = self.api_response(expected_response_code=200, api_version=api_version)
        assert 'Sample' in response.data['handouts_html']

    @ddt.data(API_V05, API_V1)
    def test_no_handouts(self, api_version):
        self.add_mobile_available_toy_course()

        # delete handouts in course
        handouts_usage_key = self.course.id.make_usage_key('course_info', 'handouts')
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course.id):
            self.store.delete_item(handouts_usage_key, self.user.id)

        response = self.api_response(expected_response_code=200, api_version=api_version)
        assert response.data['handouts_html'] is None

    @ddt.data(API_V05, API_V1)
    def test_empty_handouts(self, api_version):
        self.add_mobile_available_toy_course()

        # set handouts to empty tags
        handouts_usage_key = self.course.id.make_usage_key('course_info', 'handouts')
        underlying_handouts = self.store.get_item(handouts_usage_key)
        underlying_handouts.data = "<ol></ol>"
        self.store.update_item(underlying_handouts, self.user.id)
        response = self.api_response(expected_response_code=200, api_version=api_version)
        assert response.data['handouts_html'] is None

    @ddt.data(API_V05, API_V1)
    def test_handouts_static_rewrites(self, api_version):
        self.add_mobile_available_toy_course()

        # check that we start with relative static assets
        handouts_usage_key = self.course.id.make_usage_key('course_info', 'handouts')
        underlying_handouts = self.store.get_item(handouts_usage_key)
        assert "'/static/" in underlying_handouts.data

        # but shouldn't finish with any
        response = self.api_response(api_version=api_version)
        assert "'/static/" not in response.data['handouts_html']

    @ddt.data(API_V05, API_V1)
    def test_jump_to_id_handout_href(self, api_version):
        self.add_mobile_available_toy_course()

        # check that we start with relative static assets
        handouts_usage_key = self.course.id.make_usage_key('course_info', 'handouts')
        underlying_handouts = self.store.get_item(handouts_usage_key)
        underlying_handouts.data = "<a href=\"/jump_to_id/identifier\">Intracourse Link</a>"
        self.store.update_item(underlying_handouts, self.user.id)

        # but shouldn't finish with any
        response = self.api_response(api_version=api_version)
        assert f'/courses/{self.course.id}/jump_to_id/' in response.data['handouts_html']

    @ddt.data(API_V05, API_V1)
    def test_course_url_handout_href(self, api_version):
        self.add_mobile_available_toy_course()

        # check that we start with relative static assets
        handouts_usage_key = self.course.id.make_usage_key('course_info', 'handouts')
        underlying_handouts = self.store.get_item(handouts_usage_key)
        underlying_handouts.data = "<a href=\"/course/identifier\">Linked Content</a>"
        self.store.update_item(underlying_handouts, self.user.id)

        # but shouldn't finish with any
        response = self.api_response(api_version=api_version)
        assert f'/courses/{self.course.id}/' in response.data['handouts_html']

    def add_mobile_available_toy_course(self):
        """ use toy course with handouts, and make it mobile_available """
        course_items = import_course_from_xml(
            self.store, self.user.id,
            settings.COMMON_TEST_DATA_ROOT, ['toy'],
            create_if_not_present=True
        )
        self.course = course_items[0]
        self.course.mobile_available = True
        self.store.update_item(self.course, self.user.id)
        self.login_and_enroll()


@override_waffle_flag(ENABLE_COURSE_GOALS, active=True)
class TestCourseGoalsUserActivityAPI(MobileAPITestCase, SharedModuleStoreTestCase):
    """
    Testing the Course Goals User Activity API.
    """

    def setUp(self):
        super().setUp()
        self.apiUrl = reverse('record_user_activity', args=['v1'])
        self.login_and_enroll()

    def test_record_activity(self):
        '''
        Test the happy path of recording user activity
        '''
        post_data = {
            'course_key': self.course.id,
            'user_id': self.user.id,
        }

        response = self.client.post(self.apiUrl, post_data)
        assert response.status_code == 200

    def test_invalid_parameters(self):
        '''
        Ensure that we check that parameters meet the requirements
        and return a 400 otherwise.
        '''
        post_data = {
            'course_key': self.course.id,
        }

        response = self.client.post(self.apiUrl, post_data)
        assert response.status_code == 400

        post_data = {
            'user_id': self.user.id,
        }

        response = self.client.post(self.apiUrl, post_data)
        assert response.status_code == 400

        post_data = {
            'user_id': self.user.id,
            'course_key': 'invalidcoursekey',
        }

        response = self.client.post(self.apiUrl, post_data)
        assert response.status_code == 400

    @override_waffle_flag(ENABLE_COURSE_GOALS, active=False)
    @patch('lms.djangoapps.mobile_api.course_info.views.log')
    def test_flag_disabled(self, mock_logger):
        '''
        Test the API behavior when the goals flag is disabled
        '''
        post_data = {
            'user_id': self.user.id,
            'course_key': self.course.id,
        }

        response = self.client.post(self.apiUrl, post_data)
        assert response.status_code == 200
        mock_logger.warning.assert_called_with(
            'For this mobile request, user activity is not enabled for this user {} and course {}'.format(  # noqa: UP032  # pylint: disable=line-too-long
                str(self.user.id), str(self.course.id))
        )


@ddt.ddt
class TestBlocksInfoInCourseView(TestBlocksInCourseView, MilestonesTestCaseMixin):  # pylint: disable=test-inherits-tests
    """
    Test class for BlocksInfoInCourseView
    """

    def setUp(self):
        super().setUp()
        self.url = reverse('blocks_info_in_course', kwargs={
            'api_version': 'v3',
        })
        self.request = RequestFactory().get(self.url)
        self.student_user = UserFactory.create(username="student_user")

    @ddt.data(
        ('anonymous', None, None),
        ('staff', 'student_user', 'student_user'),
        ('student', 'student_user', 'student_user'),
        ('student', None, 'student_user'),
        ('student', 'other_student', None),
    )
    @ddt.unpack
    @patch('lms.djangoapps.mobile_api.course_info.views.User.objects.get')
    def test_get_requested_user(self, user_role, username, expected_username, mock_get):
        """
        Test get_requested_user utility from the BlocksInfoInCourseView.

        Parameters:
        user_role: type of the user that making a request.
        username: username query parameter from the request.
        expected_username: username of the returned user.
        """
        if user_role == 'anonymous':
            request_user = AnonymousUser()
        elif user_role == 'staff':
            request_user = self.admin_user
        elif user_role == 'student':
            request_user = self.student_user

        self.request.user = request_user

        if expected_username == 'student_user':
            mock_user = self.student_user
            mock_get.return_value = mock_user

        result_user = BlocksInfoInCourseView().get_requested_user(self.request.user, username)
        if expected_username:
            self.assertEqual(result_user.username, expected_username)  # noqa: PT009
            if username and request_user.username != username:
                mock_get.assert_called_with(username=username)
        else:
            self.assertIsNone(result_user)  # noqa: PT009

    @patch('lms.djangoapps.mobile_api.course_info.utils.certificate_downloadable_status')
    def test_additional_info_response(self, mock_certificate_downloadable_status):
        certificate_url = 'https://test_certificate_url'
        mock_certificate_downloadable_status.return_value = {
            'is_downloadable': True,
            'download_url': certificate_url,
        }

        expected_image_urls = {
            'image':
                {
                    'large': '/asset-v1:edX+toy+2012_Fall+type@asset+block@just_a_test.jpg',
                    'raw': '/asset-v1:edX+toy+2012_Fall+type@asset+block@just_a_test.jpg',
                    'small': '/asset-v1:edX+toy+2012_Fall+type@asset+block@just_a_test.jpg'
                }
        }

        response = self.verify_response(url=self.url)

        assert response.status_code == 200
        assert response.data['id'] == str(self.course.id)
        assert response.data['name'] == self.course.display_name
        assert response.data['number'] == self.course.display_number_with_default
        assert response.data['org'] == self.course.display_org_with_default
        assert response.data['start'] == self.course.start.strftime('%Y-%m-%dT%H:%M:%SZ')
        assert response.data['start_display'] == 'July 17, 2015'
        assert response.data['start_type'] == 'timestamp'
        assert response.data['end'] == self.course.end
        assert response.data['media'] == expected_image_urls
        assert response.data['certificate'] == {'url': certificate_url}
        assert response.data['is_self_paced'] is False
        mock_certificate_downloadable_status.assert_called_once()

    def test_course_access_details(self):
        response = self.verify_response(url=self.url)

        expected_course_access_details = {
            'has_unmet_prerequisites': False,
            'is_too_early': False,
            'is_staff': False,
            'audit_access_expires': None,
            'courseware_access': {
                'has_access': True,
                'error_code': None,
                'developer_message': None,
                'user_message': None,
                'additional_context_user_message': None,
                'user_fragment': None
            }
        }

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertDictEqual(response.data['course_access_details'], expected_course_access_details)  # noqa: PT009

    def test_course_sharing_utm_parameters(self):
        response = self.verify_response(url=self.url)

        expected_course_sharing_utm_parameters = {
            'facebook': 'utm_medium=social&utm_campaign=social-sharing-db&utm_source=facebook',
            'twitter': 'utm_medium=social&utm_campaign=social-sharing-db&utm_source=twitter'
        }

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertDictEqual(response.data['course_sharing_utm_parameters'], expected_course_sharing_utm_parameters)  # noqa: PT009  # pylint: disable=line-too-long

    def test_course_about_url(self):
        response = self.verify_response(url=self.url)

        course_overview = CourseOverview.objects.get(id=self.course.course_id)
        expected_course_about_link = get_link_for_about_page(course_overview)

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertEqual(response.data['course_about'], expected_course_about_link)  # noqa: PT009

    def test_course_modes(self):
        response = self.verify_response(url=self.url)

        expected_course_modes = [{'slug': 'audit', 'sku': None, 'android_sku': None, 'ios_sku': None, 'min_price': 0}]

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertListEqual(response.data['course_modes'], expected_course_modes)  # noqa: PT009

    def test_extend_sequential_info_with_assignment_progress_get_only_sequential(self) -> None:
        response = self.verify_response(url=self.url, params={'block_types_filter': 'sequential'})

        expected_results = (
            {
                'assignment_type': 'Lecture Sequence',
                'num_points_earned': 0.0,
                'num_points_possible': 0.0,
                'short_label': None,
            },
            {
                'assignment_type': None,
                'num_points_earned': 0.0,
                'num_points_possible': 0.0,
                'short_label': None,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        for sequential_info, assignment_progress in zip(response.data['blocks'].values(), expected_results):  # noqa: B905  # pylint: disable=line-too-long
            self.assertDictEqual(sequential_info['assignment_progress'], assignment_progress)  # noqa: PT009

    @ddt.data('chapter', 'vertical', 'problem', 'video', 'html')
    def test_extend_sequential_info_with_assignment_progress_for_other_types(self, block_type: 'str') -> None:
        response = self.verify_response(url=self.url, params={'block_types_filter': block_type})

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        for block_info in response.data['blocks'].values():
            self.assertNotEqual('assignment_progress', block_info)  # noqa: PT009


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class TestBlocksInfoOfflineContent(MobileAPITestCase, MilestonesTestCaseMixin):
    """
    The offline content of the course blocks API v4 for a learner in the audit track, where graded problems are gated.
    """

    def setUp(self):
        super().setUp()
        ContentTypeGatingConfig.objects.create(enabled=True, enabled_as_of=datetime(2018, 1, 1))
        for mode in ('audit', 'verified'):
            CourseModeFactory.create(course_id=self.course.id, mode_slug=mode)
        self.chapter = BlockFactory.create(parent=self.course, category='chapter')
        sequential = BlockFactory.create(parent=self.chapter, category='sequential')
        self.vertical = BlockFactory.create(parent=sequential, category='vertical')
        self.html = self.add_block('html')
        self.archive = add_archive(self.html, size=4321)
        self.login_and_enroll()

    def add_block(self, category, parent=None, **fields):
        """
        Add a block to ``parent``, the course's unit by default, and return its key.
        """
        block = BlockFactory.create(parent=parent or self.vertical, category=category, **fields)
        return block.location.for_branch(None)

    def blocks_response(self, api_version=API_V4, **params):
        """
        Request the course's blocks for the learner.
        """
        response = self.client.get(
            reverse('blocks_info_in_course', kwargs={'api_version': api_version}),
            {'course_id': str(self.course.id), 'username': self.username, 'depth': 'all', **params},
        )
        assert response.status_code == 200
        return response

    def test_a_block_the_user_may_open_has_its_offline_download(self):
        response = self.blocks_response()

        assert response.data['offline_content_version'] == self.archive.course.version
        assert response.data['shared_archives'] == [{
            'id': '0' * 64,
            'file_url': f'http://testserver/api/offline_content/v1/shared_archives/{"0" * 64}',
            'file_size': SHARED_ARCHIVE_SIZE,
        }]
        assert response.data['blocks'][str(self.html)]['offline_download'] == {
            'file_url': f'http://testserver/api/offline_content/v1/archives/{self.html}',
            'last_modified': self.archive.generated_at,
            'file_size': 4321,
        }

    def test_the_handouts_and_updates_archives_are_announced_next_to_their_urls(self):
        archives = {
            field: add_archive(self.course.id.make_usage_key('course_info', name), size=size)
            for field, name, size in (
                ('course_handouts_offline_download', 'handouts', 10),
                ('course_updates_offline_download', 'updates', 20),
            )
        }

        data = self.blocks_response().data

        assert {field: data.get(field) for field in archives} == {
            field: {
                'file_url': f'http://testserver/api/offline_content/v1/archives/{archive.usage_key}',
                'last_modified': archive.generated_at,
                'file_size': archive.size,
            }
            for field, archive in archives.items()
        }

    def test_no_handouts_or_updates_offline_download_in_a_course_not_available_on_mobile(self):
        for name in ('handouts', 'updates'):
            add_archive(self.course.id.make_usage_key('course_info', name))
        self.course.mobile_available = False
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)

        data = self.blocks_response().data

        assert {'course_handouts_offline_download', 'course_updates_offline_download'}.isdisjoint(data)

    def test_the_version_is_read_before_the_blocks(self):
        calls = Mock()
        with patch.object(offline_content_api, 'get_course_version', wraps=offline_content_api.get_course_version) \
                as version, patch('lms.djangoapps.course_api.blocks.views.get_blocks', wraps=get_blocks) as blocks:
            calls.attach_mock(version, 'version')
            calls.attach_mock(blocks, 'blocks')
            self.blocks_response()

        assert [name for name, _, _ in calls.mock_calls] == ['version', 'blocks']

    def test_a_block_without_a_generated_archive_has_no_offline_download(self):
        html = self.add_block('html')

        assert 'offline_download' not in self.blocks_response().data['blocks'][str(html)]

    def test_a_block_with_an_authorization_denial_has_no_offline_download(self):
        full_access = {CONTENT_GATING_PARTITION_ID: [CONTENT_TYPE_GATE_GROUP_IDS['full_access']]}
        problem = self.add_block('problem', graded=True, group_access=full_access)
        add_archive(problem)

        block = self.blocks_response().data['blocks'][str(problem)]

        assert 'authorization_denial_reason' in block
        assert 'offline_download' not in block

    def test_a_block_left_out_of_the_response_stays_out(self):
        assert str(self.html) not in self.blocks_response(block_types_filter='problem').data['blocks']

    def test_a_block_in_a_subsection_whose_prerequisite_is_not_met_has_no_offline_download(self):
        prerequisite = self.add_block('sequential', parent=self.chapter)
        gated = BlockFactory.create(parent=self.chapter, category='sequential')
        html = self.add_block('html', parent=BlockFactory.create(parent=gated, category='vertical'))
        add_archive(html)
        gating_api.add_prerequisite(self.course.id, prerequisite)
        gating_api.set_required_content(self.course.id, gated.location.for_branch(None), prerequisite, 100, 0)

        blocks = self.blocks_response(requested_fields='show_gated_sections').data['blocks']

        assert 'offline_download' not in blocks[str(html)]

    def test_no_offline_download_in_a_course_not_available_on_mobile(self):
        self.course.mobile_available = False
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)

        assert 'offline_download' not in self.blocks_response().data['blocks'][str(self.html)]

    @override_waffle_flag(COURSE_ENABLE_UNENROLLED_ACCESS_FLAG, True)
    def test_no_offline_download_for_a_user_not_enrolled_in_a_public_course(self):
        self.course.course_visibility = COURSE_VISIBILITY_PUBLIC
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)
        self.unenroll()

        assert 'offline_download' not in self.blocks_response().data['blocks'][str(self.html)]

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, False)
    def test_nothing_with_the_flag_off(self):
        response = self.blocks_response()

        assert response.data['offline_content_version'] is None
        assert response.data['shared_archives'] == []
        assert 'offline_download' not in response.data['blocks'][str(self.html)]

    def test_v3_is_unchanged(self):
        response = self.blocks_response(api_version='v3')

        assert 'offline_content_version' not in response.data
        assert 'offline_download' not in response.data['blocks'][str(self.html)]

    def test_a_malformed_course_id_is_still_refused(self):
        url = reverse('blocks_info_in_course', kwargs={'api_version': API_V4})

        assert self.client.get(url, {'course_id': 'not-a-course', 'username': self.username}).status_code == 400

    def test_one_query_reads_the_archives_of_every_block(self):
        for _ in range(3):
            add_archive(self.add_block('html'))

        with CaptureQueriesContext(connection) as queries:
            response = self.blocks_response()

        assert len([query for query in queries if 'FROM "offline_content_offlinearchive"' in query['sql']]) == 1
        assert len([block for block in response.data['blocks'].values() if 'offline_download' in block]) == 4
        assert len(response.data['shared_archives']) == 1  # the four archives use one


class TestCourseEnrollmentDetailsView(MobileAPITestCase, MilestonesTestCaseMixin):  # pylint: disable=test-inherits-tests
    """
    Test class for CourseEnrollmentDetailsView
    """

    def setUp(self):
        super().setUp()
        self.url = reverse('course-enrollment-details', kwargs={
            'api_version': 'v1',
            'course_id': self.course.id
        })
        self.login_and_enroll()

    @patch('lms.djangoapps.mobile_api.course_info.utils.certificate_downloadable_status')
    def test_response_data(self, mock_certificate_downloadable_status):
        """ Test course enrollment detail view """

        certificate_url = 'https://test_certificate_url'
        mock_certificate_downloadable_status.return_value = {
            'is_downloadable': True,
            'download_url': certificate_url,
        }

        response = self.client.get(path=self.url)
        assert response.status_code == 200
        assert response.data['id'] == str(self.course.id)

        self.verify_course_info_overview(response)
        self.verify_certificate(response, mock_certificate_downloadable_status)
        self.verify_course_access_details(response)

    def verify_course_info_overview(self, response):
        """ Verify course info overview """

        expected_image_urls = {
            'image':
                {
                    'large': '/static/needed_for_split/images/course_image.jpg',
                    'raw': '/static/needed_for_split/images/course_image.jpg',
                    'small': '/static/needed_for_split/images/course_image.jpg'
                }
        }

        course_info = response.data['course_info_overview']
        assert course_info['name'] == self.course.display_name
        assert course_info['number'] == self.course.display_number_with_default
        assert course_info['org'] == self.course.display_org_with_default
        assert course_info['start'] == self.course.start.strftime('%Y-%m-%dT%H:%M:%SZ')
        assert course_info['start_display'] is None
        assert course_info['start_type'] == 'empty'
        assert course_info['end'] == self.course.end.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        assert course_info['media'] == expected_image_urls
        assert course_info['is_self_paced'] is False
        expected_course_sharing_utm_parameters = {
            'facebook': 'utm_medium=social&utm_campaign=social-sharing-db&utm_source=facebook',
            'twitter': 'utm_medium=social&utm_campaign=social-sharing-db&utm_source=twitter'
        }
        self.assertDictEqual(course_info['course_sharing_utm_parameters'], expected_course_sharing_utm_parameters)  # noqa: PT009  # pylint: disable=line-too-long

        expected_course_modes = [{'slug': 'audit', 'sku': None, 'android_sku': None, 'ios_sku': None, 'min_price': 0}]
        self.assertListEqual(course_info['course_modes'], expected_course_modes)  # noqa: PT009

        course_overview = CourseOverview.objects.get(id=self.course.course_id)
        expected_course_about_link = get_link_for_about_page(course_overview)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertEqual(course_info['course_about'], expected_course_about_link)  # noqa: PT009

    def verify_course_access_details(self, response):
        """ Verify access details """

        expected_course_access_details = {
            'has_unmet_prerequisites': False,
            'is_too_early': False,
            'is_staff': False,
            'audit_access_expires': None,
            'courseware_access': {
                'has_access': True,
                'error_code': None,
                'developer_message': None,
                'user_message': None,
                'additional_context_user_message': None,
                'user_fragment': None
            }
        }

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertDictEqual(response.data['course_access_details'], expected_course_access_details)  # noqa: PT009

    def verify_certificate(self, response, mock_certificate_downloadable_status):
        """ Verify certificate url """
        mock_certificate_downloadable_status.assert_called_once()
        certificate_url = 'https://test_certificate_url'
        assert response.data['certificate'] == {'url': certificate_url}

    @patch('lms.djangoapps.mobile_api.course_info.utils.certificate_downloadable_status')
    def test_course_not_started(self, mock_certificate_downloadable_status):
        """ Test course data which has not started yet """

        certificate_url = 'https://test_certificate_url'
        mock_certificate_downloadable_status.return_value = {
            'is_downloadable': True,
            'download_url': certificate_url,
        }
        now = datetime.now(utc)
        course_not_started = CourseFactory.create(
            mobile_available=True,
            static_asset_path="needed_for_split",
            start=now + timedelta(days=5),
        )

        url = reverse('course-enrollment-details', kwargs={
            'api_version': 'v1',
            'course_id': course_not_started.id
        })

        response = self.client.get(path=url)
        assert response.status_code == 200
        assert response.data['id'] == str(course_not_started.id)

        self.verify_course_access_details(response)

    @patch('lms.djangoapps.mobile_api.course_info.utils.certificate_downloadable_status')
    def test_course_closed(self, mock_certificate_downloadable_status):
        """ Test course data whose end date is in past """

        certificate_url = 'https://test_certificate_url'
        mock_certificate_downloadable_status.return_value = {
            'is_downloadable': True,
            'download_url': certificate_url,
        }
        now = datetime.now(utc)
        course_closed = CourseFactory.create(
            mobile_available=True,
            static_asset_path="needed_for_split",
            start=now - timedelta(days=250),
            end=now - timedelta(days=50),
        )

        url = reverse('course-enrollment-details', kwargs={
            'api_version': 'v1',
            'course_id': course_closed.id
        })

        response = self.client.get(path=url)
        assert response.status_code == 200
        assert response.data['id'] == str(course_closed.id)

        self.verify_course_access_details(response)

    @patch('lms.djangoapps.mobile_api.course_info.utils.certificate_downloadable_status')
    def test_invalid_course_id(self, mock_certificate_downloadable_status):
        """ Test view with invalid course id """

        certificate_url = 'https://test_certificate_url'
        mock_certificate_downloadable_status.return_value = {
            'is_downloadable': True,
            'download_url': certificate_url,
        }

        invalid_id = "invalid" + str(self.course.id)
        url = reverse('course-enrollment-details', kwargs={
            'api_version': 'v1',
            'course_id': invalid_id
        })

        response = self.client.get(path=url)
        assert response.status_code == 400
        expected_error = "'{}' is not a valid course key.".format(invalid_id)  # noqa: UP032
        assert response.data['error'] == expected_error
