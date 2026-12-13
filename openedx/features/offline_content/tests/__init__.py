"""
Tests of the offline content application, and the fixtures that other applications' tests use: outside the
application, code imports only ``api.py``, ``data.py`` and this package.
"""
from uuid import uuid4

from django.utils import timezone
from opaque_keys.edx.keys import UsageKey

from ..models import OfflineArchive, OfflineCourse, OfflineSharedArchive
from ..toggles import ENABLE_OFFLINE_CONTENT

__all__ = ["ENABLE_OFFLINE_CONTENT", "SHARED_ARCHIVE_SIZE", "add_archive"]

#: The size of a shared archive that :func:`add_archive` records.
SHARED_ARCHIVE_SIZE = 100


def add_archive(
    usage_key: UsageKey, size: int = 1000, shared_archive_id: str = "0" * 64, status: str = "generated",
) -> OfflineArchive:
    """
    Record an archive of ``size`` bytes for the block ``usage_key``, generated unless ``status`` says otherwise, and
    return its row.

    The block's course gets a row, with a version, when it has none, and the archive uses the shared archive
    ``shared_archive_id``, recorded with :data:`SHARED_ARCHIVE_SIZE` bytes when it has none.
    """
    course = OfflineCourse.objects.get_or_create(course_key=usage_key.course_key, defaults={"version": uuid4().hex})[0]
    shared = OfflineSharedArchive.objects.get_or_create(
        content_hash=shared_archive_id, defaults={"size": SHARED_ARCHIVE_SIZE}
    )[0]

    return OfflineArchive.objects.create(
        course=course, usage_key=usage_key, block_type=usage_key.block_type, status=status,
        path=f"offline_content/{uuid4().hex}.zip", size=size, generated_at=timezone.now(), shared_archive=shared,
    )
