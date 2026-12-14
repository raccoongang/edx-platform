"""
Tests of the endpoints that serve the offline archives: their two answers, and a refusal for each condition of a
download.
"""
import tempfile
from datetime import datetime, timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_flag
from milestones.tests.utils import MilestonesTestCaseMixin
from opaque_keys.edx.keys import CourseKey

from common.djangoapps.course_modes.tests.factories import CourseModeFactory
from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.tests.factories import StaffFactory, UserFactory
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangolib.testing.utils import skip_unless_lms
from openedx.core.lib.gating import api as gating_api
from openedx.features.content_type_gating.helpers import CONTENT_GATING_PARTITION_ID, CONTENT_TYPE_GATE_GROUP_IDS
from openedx.features.content_type_gating.models import ContentTypeGatingConfig
from openedx.features.course_experience import COURSE_ENABLE_UNENROLLED_ACCESS_FLAG
from xmodule.course_block import COURSE_VISIBILITY_PUBLIC
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

from ..models import OfflineArchive, OfflineSharedArchive
from ..storage import get_archive_storage, shared_archive_path
from . import ENABLE_OFFLINE_CONTENT, add_archive
from .utils import canonical

#: An empty ZIP archive.
ZIP = b"PK\x05\x06" + bytes(18)


class SigningStorage(InMemoryStorage):
    """
    A storage whose URLs are signed, as S3's query-string authentication signs them.
    """

    def url(self, name):
        return f"https://storage.example.com/{name}?signature=fake"


def archive_storage(backend: str, **options):
    """
    Make ``backend`` the offline content storage.
    """
    return override_settings(
        STORAGES={**settings.STORAGES, "offline_content": {"BACKEND": backend, "OPTIONS": options}}
    )


@skip_unless_lms
@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class DownloadTest(MilestonesTestCaseMixin, ModuleStoreTestCase):
    """
    A learner enrolled in the audit track of a course available on mobile, where graded problems are gated, downloads
    the archives from a file system storage.
    """

    def setUp(self):
        super().setUp()
        location = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(archive_storage("django.core.files.storage.FileSystemStorage", location=location))
        ContentTypeGatingConfig.objects.create(enabled=True, enabled_as_of=datetime(2018, 1, 1))

        self.course = CourseFactory.create(mobile_available=True, start=timezone.now() - timedelta(days=1))
        for mode in ("audit", "verified"):
            CourseModeFactory.create(course_id=self.course.id, mode_slug=mode)
        self.chapter = BlockFactory.create(parent=self.course, category="chapter")
        self.vertical = BlockFactory.create(
            parent=BlockFactory.create(parent=self.chapter, category="sequential"), category="vertical"
        )
        self.html = canonical(BlockFactory.create(parent=self.vertical, category="html"))
        self.path = add_archive(self.html).path
        get_archive_storage().save(self.path, ContentFile(ZIP))

        self.learner = UserFactory.create()
        CourseEnrollment.enroll(self.learner, self.course.id, mode="audit")
        self.client.login(username=self.learner.username, password=self.TEST_PASSWORD)

    def download(self, usage_key):
        """
        Request the archive of ``usage_key``.
        """
        return self.client.get(reverse("offline_content:archive", kwargs={"usage_key": str(usage_key)}))

    def assert_refused(self, response):
        """
        Assert that ``response`` is the one refusal, which does not say why.
        """
        assert response.status_code == 404
        assert response.json() == {"detail": "Not found."}

    def assert_kept_by_no_shared_cache(self, response):
        """
        Assert that no shared cache may keep ``response``.
        """
        assert {"private", "no-store"} <= {value.strip() for value in response["Cache-Control"].split(",")}

    def test_a_file_system_storage_streams_the_archive(self):
        response = self.download(self.html)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/zip"
        assert b"".join(response.streaming_content) == ZIP
        self.assert_kept_by_no_shared_cache(response)

    @archive_storage(f"{__name__}.SigningStorage")
    def test_another_storage_redirects_to_its_url(self):
        response = self.download(self.html)

        assert response.status_code == 302
        assert response["Location"] == f"https://storage.example.com/{self.path}?signature=fake"
        self.assert_kept_by_no_shared_cache(response)

    def test_a_key_with_a_branch_and_a_version_is_the_key_without_them(self):
        key = self.html.map_into_course(self.html.course_key.for_branch("published-branch").for_version("0" * 24))

        assert self.download(key).status_code == 200

    def test_an_anonymous_request_is_unauthorized(self):
        self.client.logout()

        assert self.download(self.html).status_code == 401

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, False)
    def test_refused_with_the_flag_off(self):
        self.assert_refused(self.download(self.html))

    def test_refused_without_a_generated_archive(self):
        OfflineArchive.objects.filter(usage_key=self.html).update(status=OfflineArchive.Status.PENDING)

        self.assert_refused(self.download(self.html))

    def add_handouts(self):
        """
        Record and store an archive of the course's handouts, which are outside the course blocks; return their key.
        """
        handouts = self.course.id.make_usage_key("course_info", "handouts")
        get_archive_storage().save(add_archive(handouts).path, ContentFile(ZIP))
        return handouts

    def test_the_handouts_are_served_on_the_course_level_conditions_alone(self):
        handouts = self.add_handouts()

        assert self.download(handouts).status_code == 200
        self.client.login(username=UserFactory.create().username, password=self.TEST_PASSWORD)
        self.assert_refused(self.download(handouts))

    @override_settings(DISABLE_START_DATES=False)
    def test_refused_for_the_handouts_of_a_course_that_has_not_started(self):
        handouts = self.add_handouts()
        self.course.start = timezone.now() + timedelta(days=1)
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)

        self.assert_refused(self.download(handouts))

    def test_refused_to_a_user_not_enrolled(self):
        self.client.login(username=UserFactory.create().username, password=self.TEST_PASSWORD)

        self.assert_refused(self.download(self.html))

    def test_course_staff_not_enrolled_are_served(self):
        self.client.login(username=StaffFactory.create(course_key=self.course.id).username, password=self.TEST_PASSWORD)

        assert self.download(self.html).status_code == 200

    def test_refused_when_the_course_is_not_available_on_mobile(self):
        self.course.mobile_available = False
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)

        self.assert_refused(self.download(self.html))

    @override_settings(DISABLE_START_DATES=False)
    def test_refused_for_a_block_that_has_not_started(self):
        future = timezone.now() + timedelta(days=1)
        block = canonical(BlockFactory.create(parent=self.vertical, category="html", start=future))
        add_archive(block)

        self.assert_refused(self.download(block))

    def test_refused_for_a_block_with_an_authorization_denial(self):
        full_access = {CONTENT_GATING_PARTITION_ID: [CONTENT_TYPE_GATE_GROUP_IDS["full_access"]]}
        problem = canonical(
            BlockFactory.create(parent=self.vertical, category="problem", graded=True, group_access=full_access)
        )
        add_archive(problem)

        self.assert_refused(self.download(problem))

    def test_refused_in_a_subsection_whose_prerequisite_is_not_met(self):
        prerequisite = canonical(BlockFactory.create(parent=self.chapter, category="sequential"))
        gated = BlockFactory.create(parent=self.chapter, category="sequential")
        html = canonical(BlockFactory.create(
            parent=BlockFactory.create(parent=gated, category="vertical"), category="html"
        ))
        add_archive(html)
        gating_api.add_prerequisite(self.course.id, prerequisite)
        gating_api.set_required_content(self.course.id, canonical(gated), prerequisite, 100, 0)

        self.assert_refused(self.download(html))

    @override_waffle_flag(COURSE_ENABLE_UNENROLLED_ACCESS_FLAG, True)
    def test_refused_to_a_user_not_enrolled_in_a_public_course(self):
        self.course.course_visibility = COURSE_VISIBILITY_PUBLIC
        self.update_course(self.course, self.user.id)
        CourseOverview.load_from_module_store(self.course.id)
        self.client.login(username=UserFactory.create().username, password=self.TEST_PASSWORD)

        self.assert_refused(self.download(self.html))

    def test_refused_for_a_course_without_an_overview(self):
        block = CourseKey.from_string("course-v1:Gone+Course+Run").make_usage_key("html", "gone")
        add_archive(block)

        self.assert_refused(self.download(block))

    def test_refused_when_the_file_is_gone(self):
        get_archive_storage().delete(self.path)

        self.assert_refused(self.download(self.html))

    def test_refused_for_a_malformed_key(self):
        self.assert_refused(self.download("not-a-usage-key"))

    def test_the_shared_archive_is_served_to_any_authenticated_user(self):
        content_hash = "a" * 64
        OfflineSharedArchive.objects.create(content_hash=content_hash, size=len(ZIP))
        get_archive_storage().save(shared_archive_path(content_hash), ContentFile(ZIP))
        self.client.login(username=UserFactory.create().username, password=self.TEST_PASSWORD)

        response = self.client.get(reverse("offline_content:shared_archive", args=[content_hash]))

        assert response.status_code == 200
        assert b"".join(response.streaming_content) == ZIP

    def test_an_anonymous_request_for_a_shared_archive_is_unauthorized(self):
        self.client.logout()

        assert self.client.get(reverse("offline_content:shared_archive", args=["a" * 64])).status_code == 401

    def test_an_unknown_shared_archive_is_refused(self):
        url = reverse("offline_content:shared_archive", args=["b" * 64])

        self.assert_refused(self.client.get(url))
        with archive_storage(f"{__name__}.SigningStorage"):
            self.assert_refused(self.client.get(url))
