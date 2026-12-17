"""
Every read and write of the offline content manifest (``models.py``).

Every write to a course's archive rows runs in a transaction that has taken the course's lock (:func:`lock_course`)
first, before any archive row: writers of one course run one at a time, never wait on each other's rows in opposite
orders, and what a writer reads after taking the lock is what it writes against. A block task renders before it
takes the lock and reads its row again under it.
"""
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from datetime import datetime
from itertools import batched
from typing import NamedTuple
from uuid import uuid4

from django.db.models import QuerySet, Sum
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey, UsageKey

from .data import CourseCoverage, CourseDownloads, GeneratedArchive, SharedArchive
from .models import OfflineArchive, OfflineCourse, OfflineSharedArchive

# Rows per statement of the row operations, and course keys per page when courses are listed
BATCH_SIZE = 1000

#: The fields of a row without an archive.
NO_ARCHIVE = {
    "path": "",
    "content_hash": "",
    "size": 0,
    "generated_at": None,
    "skipped_assets": [],
    "shared_archive_id": None,
}
# The fields of a bare row, the row of a block whose type has no ``content_view``: no reason, no build, no archive.
_BARE = {
    "status": OfflineArchive.Status.UNSUPPORTED,
    "detail": "",
    "built_on": None,
    "built_with_inherited_settings": "",
    **NO_ARCHIVE,
}


class ArchiveRow(NamedTuple):
    """
    An archive row as a pass reads it: only the fields it compares.

    Attributes:
        pk: the row's id.
        usage_key: the block.
        status: where the block stands.
        detail: why the block is unsupported or failed.
        path: the archive's name in the offline content storage.
        built_on: the latest publish time of the block and the blocks it inherits from, in the version the archive
            was built from or declined.
        built_with_inherited_settings: the hash of the settings the archive was built (or declined) with.
    """
    pk: int
    usage_key: UsageKey
    status: str
    detail: str
    path: str
    built_on: datetime | None
    built_with_inherited_settings: str

    @property
    def bare(self) -> bool:
        """
        Whether the row is bare (:data:`_BARE`): unsupported, with no reason and no build.
        """
        return (self.status, self.detail, self.built_on) == (_BARE["status"], _BARE["detail"], _BARE["built_on"])


def move_version(course_id: int) -> None:
    """
    Give a course a new random version.

    Arguments:
        course_id: the id of the course's row.
    """
    OfflineCourse.objects.filter(pk=course_id).update(version=uuid4().hex)


def course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the versions of ``course_keys``, in one query.

    Returns:
        The version of each course by course key; a course without a row is left out.
    """
    return dict(OfflineCourse.objects.filter(course_key__in=course_keys).values_list("course_key", "version"))


def generated_archives(usage_keys: Iterable[UsageKey]) -> list[GeneratedArchive]:
    """
    Return the archives of the ``generated`` rows of ``usage_keys``, in one query.

    Returns:
        The archive of each key that has a ``generated`` row; a key without one is left out.
    """
    return _generated_archives(OfflineArchive.objects.filter(usage_key__in=usage_keys))


def course_generated_archives(course_key: CourseKey) -> list[GeneratedArchive]:
    """
    Return the archives of the ``generated`` rows of ``course_key``, in one query by course and status.
    """
    return _generated_archives(OfflineArchive.objects.filter(course__course_key=course_key))


def course_shared_archives(course_key: CourseKey) -> tuple[SharedArchive, ...]:
    """
    Return the shared archives that the ``generated`` rows of ``course_key`` use, in one query.
    """
    rows = OfflineSharedArchive.objects.filter(
        offlinearchive__course__course_key=course_key, offlinearchive__status=OfflineArchive.Status.GENERATED,
    )
    return tuple(SharedArchive(*row) for row in rows.distinct().values_list("content_hash", "size"))


def _generated_archives(rows: QuerySet) -> list[GeneratedArchive]:
    """
    Return the archives of the ``generated`` rows among ``rows``.
    """
    rows = rows.filter(status=OfflineArchive.Status.GENERATED)
    return [
        GeneratedArchive(usage_key=usage_key, path=path, size=size, last_modified=generated_at)
        for usage_key, path, size, generated_at in rows.values_list("usage_key", "path", "size", "generated_at")
    ]


def course_sizes(course_keys: Iterable[CourseKey]) -> dict[CourseKey, CourseDownloads]:
    """
    Return the total size and the shared archives of ``course_keys``, without a version, in one query. Every generated
    archive has a shared archive, which the total counts once per course.

    Returns:
        The offline content of each course by course key; a course without a generated archive is left out.
    """
    rows = (
        OfflineArchive.objects.filter(course__course_key__in=course_keys, status=OfflineArchive.Status.GENERATED)
        .values_list("course__course_key", "shared_archive__content_hash", "shared_archive__size")
        .annotate(Sum("size"))
    )
    sizes, shared = defaultdict(int), defaultdict(list)

    for course_key, content_hash, shared_size, size in rows:  # a row per course and shared archive
        sizes[course_key] += size + shared_size
        shared[course_key].append(SharedArchive(content_hash, shared_size))

    return {key: CourseDownloads(total_size=size, shared_archives=tuple(shared[key])) for key, size in sizes.items()}


def course_coverage(course_key: CourseKey) -> CourseCoverage:
    """
    Return the offline coverage of ``course_key`` from one read of its rows, counted here: the counts agree with each
    other, and details compare as the exact strings they are, not by the database's collation.
    """
    rows = OfflineArchive.objects.filter(course__course_key=course_key).values_list(
        "status", "block_type", "detail", "size", "skipped_assets"
    )
    counts, size, reasons, skipped = dict.fromkeys(OfflineArchive.Status.values, 0), 0, Counter(), Counter()

    for status, block_type, detail, row_size, references in rows.iterator():
        counts[status] += 1

        if status == OfflineArchive.Status.GENERATED:
            size += row_size
            skipped.update({reference["reason"] for reference in references})  # once per archive and reason
        elif status in (OfflineArchive.Status.UNSUPPORTED, OfflineArchive.Status.FAILED):
            reasons[status, block_type, detail] += 1

    return CourseCoverage(
        rows=counts, size=size, reasons=dict(sorted(reasons.items())), skipped=dict(sorted(skipped.items()))
    )


def ensure_course(course_key: CourseKey) -> int:
    """
    Return the id of the row of ``course_key``, created with a new version when it has none.

    Called before the pass's transaction, the row is committed in a transaction of its own: a pass that rolls back
    keeps it, and no first pass waits on another's uncommitted insert of its unique key.
    """
    return OfflineCourse.objects.get_or_create(course_key=course_key, defaults={"version": uuid4().hex})[0].pk


def lock_course(course_key: CourseKey) -> int | None:
    """
    Lock the row of ``course_key`` until the end of the transaction.

    Returns:
        The row's id, or None when the course has no row, and then no archive rows either.
    """
    return OfflineCourse.objects.select_for_update().filter(course_key=course_key).values_list("pk", flat=True).first()


def archive_rows(course_id: int) -> dict[UsageKey, ArchiveRow]:
    """
    Return the archive rows of a course by usage key.

    Arguments:
        course_id: the id of the course's row.
    """
    rows = OfflineArchive.objects.filter(course_id=course_id).values_list(*ArchiveRow._fields)

    return {row.usage_key: row for row in map(ArchiveRow._make, rows.iterator())}


def archive_row(usage_key: UsageKey) -> ArchiveRow | None:
    """
    Return the archive row of ``usage_key``, or None when it has none.
    """
    row = OfflineArchive.objects.filter(usage_key=usage_key).values_list(*ArchiveRow._fields).first()

    return None if row is None else ArchiveRow._make(row)


def update_archive(pk: int, **fields) -> None:
    """
    Write ``fields`` to the archive row ``pk``.

    It must run under the course's lock (:func:`lock_course`), with the row read under it.
    """
    OfflineArchive.objects.filter(pk=pk).update(modified=timezone.now(), **fields)


def points_at(usage_key: UsageKey, path: str) -> bool:
    """
    Return whether the archive row of ``usage_key`` points at ``path``.

    An archive is named after its block, so no other row can.
    """
    return OfflineArchive.objects.filter(usage_key=usage_key, path=path).exists()


def shared_archive_id(content_hash: str) -> int | None:
    """
    Return the id of the row of the shared archive ``content_hash``, or None when it has none.
    """
    return OfflineSharedArchive.objects.filter(content_hash=content_hash).values_list("pk", flat=True).first()


def stored_shared_archive_hash(content_hash: str) -> str | None:
    """
    Return the content hash of the shared archive row that ``content_hash`` matches as the row holds it, or None when
    no row matches.
    """
    return OfflineSharedArchive.objects.filter(content_hash=content_hash).values_list("content_hash", flat=True).first()


def add_shared_archive(content_hash: str, size: int) -> int:
    """
    Return the id of the row of the shared archive ``content_hash``, inserted when it has none.

    A row another task inserted meanwhile is found, not inserted again.
    """
    return OfflineSharedArchive.objects.get_or_create(content_hash=content_hash, defaults={"size": size})[0].pk


def apply_changes(
    course_id: int, *, new: Iterable[tuple[UsageKey, bool]] = (), promote: Iterable[int] = (),
    demote: Collection[ArchiveRow] = (), removals: Collection[ArchiveRow] = (),
) -> None:
    """
    Apply a pass's changes to the archive rows of a course.

    It must run under the course's lock (:func:`lock_course`), with the rows read under it.

    Arguments:
        course_id: the id of the course's row.
        new: a ``(usage_key, supported)`` pair for each block that gets a row.
        promote: the ids of bare rows that become ``pending``.
        demote: the rows that become bare.
        removals: the rows that go.
    """
    OfflineArchive.objects.bulk_create(
        [
            OfflineArchive(
                course_id=course_id, usage_key=key, block_type=key.block_type,
                **({"status": OfflineArchive.Status.PENDING} if supported else _BARE),
            )
            for key, supported in new
        ],
        batch_size=BATCH_SIZE,
    )

    for ids in batched(promote, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=ids).update(status=OfflineArchive.Status.PENDING, modified=timezone.now())

    for rows in batched(demote, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=[row.pk for row in rows]).update(modified=timezone.now(), **_BARE)

    for rows in batched(removals, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=[row.pk for row in rows]).delete()


def course_keys_after(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` course keys of the manifest, in the order of the key column.

    Arguments:
        after: the key to start after, or None to start from the first.
    """
    courses = OfflineCourse.objects.order_by("course_key")

    if after is not None:
        courses = courses.filter(course_key__gt=after)

    return list(courses.values_list("course_key", flat=True)[:BATCH_SIZE])
