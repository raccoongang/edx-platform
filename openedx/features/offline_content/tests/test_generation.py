"""
Tests of the generation of one block's archive: the render, the storage and the write of the block's row.

Generation runs in the CMS only, where its settings are defined.
"""
import io
import tempfile
import zipfile
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest import mock

from django.core.files.base import ContentFile
from django.test import override_settings
from edx_toggles.toggles.testutils import override_waffle_flag
from web_fragments.fragment import Fragment
from xblock.core import XBlock
from xblock.exceptions import ViewDeclined
from xblock.fields import Scope, String

from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.tests.factories import BlockFactory

from .. import api, manifest
from ..assets import EXTERNAL, TOO_LARGE, AssetCollector
from ..blocks import STAFF_ONLY
from ..models import OfflineArchive, OfflineSharedArchive
from ..packaging import CATALOGUE, INDEX, MATHJAX, PAGE_SCRIPTS, Archive, build_shared_archive
from ..storage import archive_path, get_archive_storage, shared_archive_path
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import OfflineContentTestCase, canonical, forget_the_shared_archive

#: The content that makes the view of :class:`ArchivedBlock` decline, and the one that makes it fail.
DECLINE, FAIL = "decline", "fail"
EXTERNAL_IMAGE = "https://example.com/a.png"
PENDING, GENERATED = OfflineArchive.Status.PENDING, OfflineArchive.Status.GENERATED
UNSUPPORTED, FAILED = OfflineArchive.Status.UNSUPPORTED, OfflineArchive.Status.FAILED


class ArchivedBlock(XBlock):
    """
    A block type with ``content_view``: it shows its ``data``, or declines or fails when the data says so.
    """
    data = String(scope=Scope.content, default="")

    def content_view(self, context=None):  # pylint: disable=unused-argument
        """
        Render ``data``.
        """
        if self.data == DECLINE:
            raise ViewDeclined("Varies per learner.")
        if self.data == FAIL:
            raise ValueError("broken")
        return Fragment(f"<p>{self.data}</p>")


@skip_unless_cms
@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class GenerateBlockTest(OfflineContentTestCase):
    """
    ``generate_block`` stores the archive of a block and records it, or why the block has none, on the block's row.
    """

    @XBlock.register_temp_plugin(ArchivedBlock, "archived")
    def run(self, result=None):
        """
        Run the test, its set-up included, with the block type registered.
        """
        return super().run(result)

    def setUp(self):
        super().setUp()
        self.static = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(STATICFILES_DIRS=[str(self.static)], STATIC_ROOT=str(self.static / "root")))
        for name in (*PAGE_SCRIPTS[:-1], MATHJAX, CATALOGUE.format("en")):  # the last page script is the application's
            (self.static / name).parent.mkdir(parents=True, exist_ok=True)
            (self.static / name).write_bytes(b"/* platform */")
        forget_the_shared_archive()
        data = f'Hi <img src="{EXTERNAL_IMAGE}">'
        self.block = BlockFactory.create(parent=self.vertical, category="archived", data=data)
        self.key = canonical(self.block)
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, True):
            api.generate_course(self.course_key)  # the block's row
        self.storage = get_archive_storage()

    def generate(self):
        """
        Generate the block's archive, run what the generation left for the commit, and return the block's row.
        """
        self.commit(api.generate_block, self.key)
        return OfflineArchive.objects.get(usage_key=self.key)

    def publish(self, data):
        """
        Publish ``data`` as the block's content.
        """
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):  # as in the CMS
            block = self.store.get_item(self.block.location)
            block.data = data
            self.store.update_item(block, self.user.id)
        self.store.publish(self.vertical.location, self.user.id)

    def members(self, path):
        """
        The members of the archive stored under ``path``, by name.
        """
        with zipfile.ZipFile(io.BytesIO(self.storage.open(path).read())) as archive:
            return {name: archive.read(name) for name in archive.namelist()}

    def reset(self, row):
        """
        Make ``row`` pending again, without an archive and a build; its file stays.
        """
        OfflineArchive.objects.filter(pk=row.pk).update(
            status=PENDING, detail="", path="", content_hash="", size=0, generated_at=None, built_on=None,
            built_with_inherited_settings="",
        )

    def before_the_lock(self, action):
        """
        Patch the course lock so that ``action`` runs right before the task first takes it, as another writer would
        while the task renders.
        """
        lock = manifest.lock_course

        def act_then_lock(course_key):
            if locks.call_count == 1:
                action()
            return lock(course_key)

        locks = mock.Mock(side_effect=act_then_lock)
        return mock.patch.object(manifest, "lock_course", locks)

    def test_a_rendered_block_gets_its_archive_and_the_shared_archive_and_the_pass_stops_listing_it(self):
        version = self.version()

        row = self.generate()

        shared = OfflineSharedArchive.objects.get()
        members = self.members(row.path)
        assert (row.status, row.detail, row.shared_archive) == (GENERATED, "", shared)
        assert row.path == archive_path(self.key, row.content_hash)
        assert Archive(members).content_hash == row.content_hash
        assert b"<p>Hi " in members[INDEX]
        assert row.size == self.storage.size(row.path)
        assert row.skipped_assets == [{"url": EXTERNAL_IMAGE, "reason": EXTERNAL}]
        assert row.generated_at is not None
        assert self.members(shared_archive_path(shared.content_hash)) == build_shared_archive().files
        assert shared.size == self.storage.size(shared_archive_path(shared.content_hash))
        assert self.version() not in (None, version)
        assert api.generate_course(self.course_key).to_render == 0

    def test_the_handouts_and_updates_get_archives_with_the_files_they_link_to(self):
        for name, mimetype in (("handout.pdf", "application/pdf"), ("update.png", "image/png")):
            location = StaticContent.compute_location(self.course_key, name)
            contentstore().save(StaticContent(location, name, mimetype, name.encode()))
        handouts = self.add_course_info("handouts", data='<a href="/static/handout.pdf">%%COURSE_ID%%</a>')
        updates = self.add_course_info("updates", items=[
            {"id": 1, "date": "January 1, 2026", "content": '<img src="/static/update.png">', "status": "visible"},
        ])
        api.generate_course(self.course_key)  # their rows

        for key in (handouts, updates):
            self.commit(api.generate_block, key)

        rows = [OfflineArchive.objects.get(usage_key=key) for key in (handouts, updates)]
        assert [(row.status, row.skipped_assets) for row in rows] == [(GENERATED, [])] * 2
        handouts_files, updates_files = (self.members(row.path) for row in rows)
        assert f">{self.course_key}</a>".encode() in handouts_files[INDEX]
        assert b"handout.pdf" in handouts_files.values()
        assert b"update.png" in updates_files.values()

    def test_the_size_caps_of_course_files_are_the_settings(self):
        contentstore().save(StaticContent(
            StaticContent.compute_location(self.course_key, "big.png"), "big.png", "image/png", b"x" * 200,
        ))
        self.publish('<img src="/static/big.png">')

        with override_settings(OFFLINE_CONTENT_MAX_FILE_SIZE=100, OFFLINE_CONTENT_MAX_ARCHIVE_SIZE=1000):
            row = self.generate()

        assert row.skipped_assets == [{"url": "/static/big.png", "reason": TOO_LARGE}]

    def test_the_caps_default_to_20_and_50_mib(self):
        with mock.patch.object(api, "_AssetCollector", wraps=AssetCollector) as collector:
            self.generate()

        assert collector.call_args.kwargs == {"max_file_size": 20 * 1024 * 1024, "max_archive_size": 50 * 1024 * 1024}

    def test_unchanged_content_keeps_its_file_path_and_time_and_records_the_rest_of_the_render(self):
        first = self.generate()
        OfflineArchive.objects.filter(pk=first.pk).update(
            built_on=first.built_on - timedelta(days=1), built_with_inherited_settings="old", skipped_assets=[],
            shared_archive=None,
        )
        version = self.version()

        row = self.generate()

        assert (row.path, row.content_hash, row.size, row.generated_at) == (
            first.path, first.content_hash, first.size, first.generated_at
        )
        assert (row.built_on, row.built_with_inherited_settings) == (
            first.built_on, first.built_with_inherited_settings
        )
        assert (row.skipped_assets, row.shared_archive) == (
            [{"url": EXTERNAL_IMAGE, "reason": EXTERNAL}], OfflineSharedArchive.objects.get()
        )
        assert self.storage.exists(row.path)
        assert self.version() == version

    def test_new_content_of_the_same_build_replaces_the_archive_whose_file_goes_after_the_commit(self):
        first = self.generate()
        version = self.version()
        (self.static / PAGE_SCRIPTS[0]).write_bytes(b"/* upgraded */")  # an upgrade: the same publish, new content
        forget_the_shared_archive()

        with self.captureOnCommitCallbacks() as callbacks:
            api.generate_block(self.key)
        calls, delete = mock.Mock(), api._delete_archive  # pylint: disable=protected-access
        with mock.patch.object(manifest, "lock_course", wraps=manifest.lock_course) as lock, \
                mock.patch.object(api, "_delete_archive", wraps=delete) as deleted:
            calls.attach_mock(lock, "lock")
            calls.attach_mock(deleted, "delete")
            assert self.storage.exists(first.path)
            for callback in callbacks:
                callback()

        row = OfflineArchive.objects.get(pk=first.pk)
        assert row.built_on == first.built_on
        assert (row.path != first.path, row.generated_at > first.generated_at) == (True, True)
        assert not self.storage.exists(first.path)
        assert [name for name, _, _ in calls.mock_calls] == ["lock", "delete"]  # the check and delete under the lock
        assert self.version() not in (None, version)

    def test_a_block_that_declines_is_unsupported_with_its_reason_and_loses_its_archive(self):
        first = self.generate()
        version = self.version()
        self.publish(DECLINE)

        row = self.generate()

        assert (row.status, row.detail) == (UNSUPPORTED, "Varies per learner.")
        assert (row.path, row.content_hash, row.size, row.generated_at, row.skipped_assets, row.shared_archive) == (
            "", "", 0, None, [], None
        )
        assert not self.storage.exists(first.path)
        assert self.version() not in (None, version)
        assert api.generate_course(self.course_key).to_render == 0

    def test_a_failure_fails_a_row_without_an_archive_and_keeps_a_generated_one(self):
        with mock.patch.object(api, "_AssetCollector", side_effect=ValueError("site")), \
                self.assertLogs(api.log, "ERROR"):
            collector = self.generate()
        (self.static / MATHJAX).unlink()
        with self.assertLogs(api.log, "ERROR"):
            missing = self.generate()
        (self.static / MATHJAX).write_bytes(b"/* platform */")
        self.publish(DECLINE)
        self.generate()
        self.publish(FAIL)
        with self.assertLogs(api.log, "ERROR"):
            declined = self.generate()
        self.publish("Hi")
        generated = self.generate()
        self.publish(FAIL)

        with self.assertLogs(api.log, "ERROR") as logs:
            kept = self.generate()

        assert (collector.status, collector.detail) == (FAILED, "ValueError: site")
        assert (missing.status, missing.detail) == (FAILED, f"MissingPlatformFile: {MATHJAX}")
        assert (declined.status, declined.detail) == (FAILED, "ValueError: broken")
        assert (kept.status, kept.path, kept.generated_at, kept.built_on) == (
            GENERATED, generated.path, generated.generated_at, generated.built_on
        )
        assert self.storage.exists(generated.path)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.key}: the archive could not be built; its row is kept."
        )

    def test_nothing_is_rendered_with_the_flag_off_or_for_a_block_without_a_row(self):
        unlisted = canonical(BlockFactory.create(parent=self.vertical, category="archived"))  # published after the pass

        with mock.patch.object(api, "_render_content_view") as render:
            with override_waffle_flag(ENABLE_OFFLINE_CONTENT, False):
                self.generate()
            self.commit(api.generate_block, unlisted)

        render.assert_not_called()
        assert not OfflineArchive.objects.filter(usage_key=unlisted).exists()

    def test_nothing_is_generated_for_a_course_made_unavailable_on_mobile_since_the_pass(self):
        version = self.version()
        self.make_unavailable_on_mobile()

        row = self.generate()

        assert (row.status, row.path) == (PENDING, "")
        assert not OfflineSharedArchive.objects.exists()
        assert self.version() == version

    def test_a_later_build_written_while_the_task_rendered_is_never_overwritten(self):
        built = self.generate()
        later = built.built_on + timedelta(days=1)
        cases = [  # what a task of a later publish wrote, and whether this task's file stays
            ("the same archive", {"status": GENERATED, "path": built.path, "built_on": later}, True),
            ("a decline", {"status": UNSUPPORTED, "detail": "No.", "path": "", "built_on": later}, False),
        ]
        for name, other, kept in cases:
            with self.subTest(name):
                self.reset(built)
                version = self.version()

                with self.before_the_lock(partial(OfflineArchive.objects.filter(pk=built.pk).update, **other)):
                    row = self.generate()

                assert {field: getattr(row, field) for field in other} == other
                assert self.storage.exists(built.path) == kept
                assert self.version() == version

    def test_a_render_from_before_a_subsection_was_made_staff_only_never_overwrites_the_row_of_that_change(self):
        def make_the_subsection_staff_only():  # a subsection publishes at once; a task of that publish writes the row
            with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):
                subsection = self.store.get_item(self.vertical.parent)
                subsection.visible_to_staff_only = True
                self.store.update_item(subsection, self.user.id)
            api.generate_block(self.key)

        with self.before_the_lock(make_the_subsection_staff_only):
            row = self.generate()

        assert (row.status, row.detail) == (UNSUPPORTED, STAFF_ONLY)

    def test_a_file_a_cleanup_deleted_after_the_task_stored_it_is_stored_again_before_the_row_points_at_it(self):
        built = self.generate()
        self.reset(built)

        with self.before_the_lock(partial(self.storage.delete, built.path)):
            row = self.generate()

        assert row.path == built.path
        assert self.storage.exists(row.path)

    def test_a_shared_archive_another_task_stored_meanwhile_is_kept_and_recorded_once(self):
        content_hash = build_shared_archive().content_hash
        self.storage.save(shared_archive_path(content_hash), ContentFile(b"theirs"))
        theirs = OfflineSharedArchive.objects.create(content_hash=content_hash, size=6)

        with mock.patch.object(manifest, "shared_archive_id", return_value=None):
            row = self.generate()

        assert row.shared_archive == theirs
        assert self.storage.open(shared_archive_path(content_hash)).read() == b"theirs"
        assert OfflineSharedArchive.objects.count() == 1
