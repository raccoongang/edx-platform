"""
Tests of the archive storage configuration, the archives' names and their writes and deletion.
"""
import os
import posixpath
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage, default_storage
from django.test import SimpleTestCase, override_settings
from opaque_keys.edx.keys import CourseKey

from ..storage import archive_path, delete_archive, get_archive_storage, save_archive, shared_archive_path


class ArchiveStorageTest(SimpleTestCase):
    """
    The storage is ``STORAGES["offline_content"]`` when it is configured, else the default storage.
    """

    def test_default_is_the_default_storage(self):
        assert get_archive_storage() is default_storage

    @override_settings(STORAGES={
        **settings.STORAGES, "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    })
    def test_configured_storage_is_returned(self):
        assert isinstance(get_archive_storage(), InMemoryStorage)


@override_settings(STORAGES={
    **settings.STORAGES, "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
})
class DeleteArchiveTest(SimpleTestCase):
    """
    Deleting an archive under an empty path asks the archive storage to delete nothing.
    """

    def test_an_empty_path_deletes_nothing(self):
        with mock.patch.object(get_archive_storage(), "delete") as delete:
            delete_archive("")

        delete.assert_not_called()


class ArchiveNamesTest(SimpleTestCase):
    """
    An archive's name derives from hashes of its course and block and from its content hash, never from the keys.
    """

    def test_a_block_archive_is_named_by_hashes_under_a_folder_of_its_course(self):
        course_key = CourseKey.from_string("course-v1:Org+Course+Run")
        key, sibling = (course_key.make_usage_key("html", block_id) for block_id in ("intro", "outro"))
        other_course = CourseKey.from_string("course-v1:Org+Other+Run").make_usage_key("html", "intro")
        content_hash = "c" * 64

        path = archive_path(key, content_hash)

        assert not any(part in path for part in ("Org", "Course", "Run", "html", "intro"))
        assert path.endswith(f"-{content_hash}.zip")
        assert posixpath.dirname(archive_path(sibling, content_hash)) == posixpath.dirname(path)
        assert len({path, archive_path(sibling, content_hash), archive_path(other_course, content_hash)}) == 3
        assert shared_archive_path(content_hash) == f"offline_content/shared/{content_hash}.zip"


class SaveArchiveTest(SimpleTestCase):
    """
    An archive appears whole under its name or not at all, and a file already there is kept, never rewritten.
    """

    @override_settings(STORAGES={
        **settings.STORAGES, "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    })
    def test_a_file_another_writer_stored_first_is_kept_and_its_size_returned(self):
        storage = get_archive_storage()
        save = storage.save
        save("stored.zip", ContentFile(b"theirs"))

        def theirs_first(name, content):  # another writer's upload lands between the check and this one
            save(name, ContentFile(b"theirs"))
            return save(name, content)

        with mock.patch.object(storage, "save", side_effect=theirs_first):
            sizes = [save_archive(name, b"ours") for name in ("stored.zip", "raced.zip")]

        assert sizes == [6, 6]
        assert sorted(storage.listdir("")[1]) == ["raced.zip", "stored.zip"]
        assert {storage.open(name).read() for name in ("stored.zip", "raced.zip")} == {b"theirs"}

    def test_a_local_file_is_written_under_a_temporary_name_and_linked_to_its_own(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        local = {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": directory}}
        self.enterContext(override_settings(STORAGES={**settings.STORAGES, "offline_content": local}))
        link = os.link

        def theirs_first(source, target):  # another writer's file lands while this one writes
            Path(target).write_bytes(b"theirs")
            link(source, target)

        size = save_archive("course/a.zip", b"ours")
        with mock.patch.object(os, "link", side_effect=theirs_first):
            raced = save_archive("course/b.zip", b"ours")

        assert (size, raced) == (4, 6)
        assert sorted(path.name for path in (directory / "course").iterdir()) == ["a.zip", "b.zip"]
        assert ((directory / "course/a.zip").read_bytes(), (directory / "course/b.zip").read_bytes()) == (
            b"ours", b"theirs"
        )
