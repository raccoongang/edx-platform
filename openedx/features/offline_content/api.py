"""
Python API of the offline content application: the only module other code imports, besides ``data.py``.

The read functions make one query of the manifest each, :func:`get_course_downloads` two; a key with a branch or a
version stands for the key without them.
"""
import logging
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from typing import NamedTuple

from attrs import evolve
from celery import Task
from django.conf import settings
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.core.cache import cache
from django.db import transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey, UsageKey
from xblock.core import XBlock

from common.djangoapps.split_modulestore_django.models import SplitModulestoreCourseIndex
from openedx.core.lib.graph_traversals import get_children, traverse_pre_order
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore

from . import blocks as _blocks
from . import manifest as _manifest
from .assets import AssetCollector as _AssetCollector
from .data import CourseCoverage, CourseDownloads, GeneratedArchive, Outcome, PassResult, SharedArchive
from .models import OfflineArchive as _OfflineArchive
from .packaging import Archive as _Archive
from .packaging import build_archive as _build_archive
from .packaging import build_shared_archive as _build_shared_archive
from .rendering import Rendering as _Rendering
from .rendering import render_content_view as _render_content_view
from .storage import archive_path as _archive_path
from .storage import delete_archive as _delete_archive
from .storage import save_archive as _save_archive
from .storage import shared_archive_path as _shared_archive_path
from .toggles import is_offline_content_enabled as _is_offline_content_enabled

log = logging.getLogger(__name__)

#: Seconds the cache key of a queued task outlives its countdown. Shorter, a backlog lets each publish add a pass and
#: a block task per pending render; longer, a task the broker lost holds back the next one for its course or block.
_QUEUE_WAIT = 60 * 60


class _Leaf(NamedTuple):
    """
    What a pass needs to know about one block of the published branch that has a row: a leaf, or the course's handouts
    or updates.

    Attributes:
        usage_key: the block's key, without branch and version.
        supported: whether its type has ``content_view``.
        published_on: its publish time.
        settings_hash: the hash of the settings its archive is built with (:func:`.blocks.settings_hash`).
    """
    usage_key: UsageKey
    supported: bool
    published_on: datetime | None
    settings_hash: str


class _Course(NamedTuple):
    """
    What generation needs to know about the published course.

    Attributes:
        mobile_available: whether it is available on mobile.
        leaves: its handouts and updates, then its leaf blocks (:func:`_iter_leaf_blocks`).
        version: the version of its published branch that was read.
    """
    mobile_available: bool
    leaves: list[_Leaf]
    version: str


class _CourseKeys(NamedTuple):
    """
    What a prune needs to know about the published course.

    Attributes:
        mobile_available: whether it is available on mobile.
        keys: the keys of its handouts and updates and of its leaf blocks, without branch and version.
        version: the version of its published branch that was read.
    """
    mobile_available: bool
    keys: set[UsageKey]
    version: str


def get_course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the offline content versions of ``course_keys``.

    Returns:
        The version of each course by course key; a course without a version is left out.
    """
    return _manifest.course_versions(course_keys)


def get_generated_archives(usage_keys: Iterable[UsageKey]) -> dict[UsageKey, GeneratedArchive]:
    """
    Return the generated archives of the blocks of ``usage_keys``.

    Returns:
        The archive of each block that has a generated one, by usage key without branch and version; the other
        blocks are left out.
    """
    return {archive.usage_key: archive for archive in _manifest.generated_archives(usage_keys)}


def get_course_version(course_key: CourseKey) -> str | None:
    """
    Return the offline content version of ``course_key``, or None when offline content is disabled for the course or
    it has no row.
    """
    if not _is_offline_content_enabled(course_key):
        return None

    return get_course_versions([course_key]).get(course_key)


def get_archives_user_may_open(user: User, course_key: CourseKey) -> dict[UsageKey, GeneratedArchive]:
    """
    Return the generated archives of ``course_key`` whose blocks ``user`` may open now, by usage key.

    The caller checks that offline content is enabled for the course. The rule (:func:`.access.blocks_user_may_open`,
    LMS only) runs only when the course has archives.
    """
    from .access import blocks_user_may_open  # the LMS's modules, which the CMS does not load

    if not (archives := _manifest.course_generated_archives(course_key)):
        return {}

    may_open = blocks_user_may_open(user, course_key)

    return {archive.usage_key: archive for archive in archives if archive.usage_key in may_open}


def archive_url(usage_key: UsageKey, request: HttpRequest) -> str:
    """
    Return the absolute URL of the LMS endpoint that serves the archive of ``usage_key``.
    """
    return request.build_absolute_uri(reverse("offline_content:archive", kwargs={"usage_key": str(usage_key)}))


def get_course_shared_archives(course_key: CourseKey) -> tuple[SharedArchive, ...]:
    """
    Return the shared archives that the generated archives of ``course_key`` use.

    The caller checks that offline content is enabled for the course.
    """
    return _manifest.course_shared_archives(course_key)


def get_course_downloads(course_keys: Iterable[CourseKey]) -> dict[CourseKey, CourseDownloads]:
    """
    Return the offline content of each of ``course_keys`` as the mobile downloads page lists it, from the manifest
    alone: the version as :func:`get_course_version` gives it, then the sizes of the courses that have one.

    The flag is read only for the courses that have a row.
    """
    course_keys = list(course_keys)
    versions = {
        course_key: version for course_key, version in get_course_versions(course_keys).items()
        if _is_offline_content_enabled(course_key)
    }
    sizes = _manifest.course_sizes(versions)  # read after the versions

    return {key: evolve(sizes.get(key, CourseDownloads()), version=versions.get(key)) for key in course_keys}


def get_course_coverage(course_key: CourseKey) -> CourseCoverage:
    """
    Return the offline coverage of ``course_key`` from the manifest alone, whether offline content is enabled for the
    course or not: what of it is offline, what is not and why.
    """
    return _manifest.course_coverage(course_key)


def shared_archive_url(shared_archive_id: str, request: HttpRequest) -> str:
    """
    Return the absolute URL of the LMS endpoint that serves the shared archive ``shared_archive_id``.
    """
    return request.build_absolute_uri(reverse("offline_content:shared_archive", args=[shared_archive_id]))


def get_shared_archive_path(shared_archive_id: str) -> str | None:
    """
    Return the name in the storage of the shared archive ``shared_archive_id``, its content hash, or None when there is
    no such shared archive.

    The name derives from the hash the row holds: the database may match an id that differs in case.
    """
    if (content_hash := _manifest.stored_shared_archive_hash(shared_archive_id)) is None:
        return None

    return _shared_archive_path(content_hash)


def generate_course(course_key: CourseKey, rebuild: bool = False) -> PassResult:
    """
    Bring the manifest of ``course_key`` in line with its published branch and enqueue the renders it needs.

    A course not found loses its rows. Each leaf to render gets a block task of its own (:func:`generate_block`),
    enqueued once the pass commits unless one is queued and has not started; an out-of-date archive is served until
    rebuilt.

    Arguments:
        rebuild: whether to render every leaf whose type has ``content_view``, whatever its row says: a change of the
            platform or of a block package shows in neither publish times nor settings.
    """
    course_key = _blocks.canonical(course_key)

    if not _is_offline_content_enabled(course_key):
        log.info("Offline content for %s: disabled; nothing generated.", course_key)

        return PassResult(course_key, Outcome.DISABLED)

    course = _published_course(course_key)

    if course is None:
        return _remove_course_not_found(course_key)

    if not course.mobile_available:
        log.info("Offline content for %s: not available on mobile; nothing generated.", course_key)

        return PassResult(course_key, Outcome.NOT_AVAILABLE_ON_MOBILE)

    _manifest.ensure_course(course_key)  # the course's row, committed before the pass's transaction

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != course.version:  # read under the course's lock
            return _left_published_again(course_key, "left to the next pass")

        rows = _manifest.archive_rows(course_id)
        new, promote, demote, render = [], [], [], []

        for leaf in course.leaves:
            row = rows.pop(leaf.usage_key, None)

            if leaf.supported and (rebuild or _needs_render(leaf, row)):
                render.append(leaf.usage_key)

            if row is None:
                new.append((leaf.usage_key, leaf.supported))
                continue

            if leaf.supported and row.bare:  # the type gained content_view
                promote.append(row.pk)
            elif not leaf.supported and not row.bare:  # the type lost it
                demote.append(row)

        removed = _apply_changes(course_key, course_id, removals=rows.values(), new=new, promote=promote, demote=demote)
        transaction.on_commit(partial(_enqueue_renders, render))

    supported = sum(leaf.supported for leaf in course.leaves)
    unsupported = len(course.leaves) - supported

    log.info(
        "Offline content for %s: %d supported, %d unsupported, %d removed, %d to render.",
        course_key, supported, unsupported, removed, len(render),
    )

    return PassResult(
        course_key, Outcome.DONE, supported=supported, unsupported=unsupported, removed=removed, to_render=len(render)
    )


def enqueue_generation(course_key: CourseKey) -> None:
    """
    Enqueue the course task of ``course_key`` ``OFFLINE_CONTENT_PUBLISH_DELAY`` seconds later, unless one is queued
    and has not started (:func:`_enqueue_once`).
    """
    from .tasks import generate_for_course  # the tasks module imports this one

    delay = settings.OFFLINE_CONTENT_PUBLISH_DELAY

    if _enqueue_once(generate_for_course, course_key, delay):
        log.info("Offline content for %s: published; generation enqueued in %d s.", course_key, delay)
    else:
        log.info("Offline content for %s: published; the queued generation covers it.", course_key)


def generate_queued_course(course_key: CourseKey) -> PassResult:
    """
    Remove the key that marks ``course_key`` queued, then run its pass (:func:`generate_course`).
    """
    _unmark_queued(course_key)

    return generate_course(course_key)


def generate_block(usage_key: UsageKey) -> None:
    """
    Remove the key that marks the block task of ``usage_key`` queued, then build and store the archive of the
    published block and record it on the block's row.

    Nothing happens when offline content is disabled for the course, the block has no row (only a pass adds rows) or
    the course is not available on mobile. A block that declines, or that not every learner may see, is recorded
    unsupported with the reason. When the render, the files or the packaging fail, a row without an archive is
    recorded failed and a generated row keeps its archive. An archive whose content is the row's keeps its file, path
    and generation time, which the mobile applications compare.
    """
    usage_key = _blocks.canonical(usage_key)
    course_key = usage_key.course_key
    _unmark_queued(usage_key)

    if not _is_offline_content_enabled(course_key) or _manifest.archive_row(usage_key) is None:
        log.info("Offline content for %s: disabled or no row; nothing rendered.", usage_key)
        return

    try:
        collector = _AssetCollector(
            course_key, max_file_size=settings.OFFLINE_CONTENT_MAX_FILE_SIZE,
            max_archive_size=settings.OFFLINE_CONTENT_MAX_ARCHIVE_SIZE,
        )
        rendering = _render_content_view(usage_key, collector.lookup_asset_url)
    except Exception as error:  # pylint: disable=broad-exception-caught
        _record_failure(course_key, usage_key, error)
        return

    if not rendering.mobile_available:
        log.info("Offline content for %s: not available on mobile; nothing generated.", usage_key)
        return

    if rendering.unsupported:
        declined = {"status": _OfflineArchive.Status.UNSUPPORTED, "detail": rendering.unsupported}
        _write(course_key, usage_key, rendering, {**declined, **_manifest.NO_ARCHIVE})
        return

    try:
        shared = _build_shared_archive()
        archive = _build_archive(rendering, collector, shared)
        data = archive.to_zip()
    except Exception as error:  # pylint: disable=broad-exception-caught
        _record_failure(course_key, usage_key, error)
        return

    fields = {"skipped_assets": collector.skipped, "shared_archive_id": _store_shared_archive(shared)}
    _write(course_key, usage_key, rendering, fields, archive, data)


def prune_course(course_key: CourseKey) -> PassResult:
    """
    Remove what must no longer exist for ``course_key``.

    All of its rows go when offline content is disabled for the course, it is not found or it is not available on
    mobile, and otherwise the rows of blocks no longer published.
    """
    course_key = _blocks.canonical(course_key)

    if not _is_offline_content_enabled(course_key):  # no course is read, only its published version
        outcome, version, keep = Outcome.DISABLED, _published_version(course_key), ()
    elif (course := _published_keys(course_key)) is None:
        outcome, version, keep = Outcome.NOT_FOUND, "", ()
    else:  # a course not available on mobile comes without its keys
        outcome = Outcome.DONE if course.mobile_available else Outcome.NOT_AVAILABLE_ON_MOBILE
        version, keep = course.version, course.keys

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != version:  # read under the course's lock
            return _left_published_again(course_key, "nothing removed, run the prune again")

        removed = _remove_rows(course_key, course_id, keep)

    return PassResult(course_key, outcome, removed=removed)


def iter_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a published branch, in key order.

    The keys come from the split modulestore's course index, a page at a time along its
    unique key: no course structure is loaded and the catalogue is never held whole.

    Arguments:
        start_after: the key to start after, or None to start from the first.
    """
    return _page_through(_course_index_keys_after, start_after)


def iter_offline_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a row in the manifest, in key order, a page at a time.

    Arguments:
        start_after: the key to start after, or None to start from the first.
    """
    return _page_through(_manifest.course_keys_after, start_after)


def _course_index_keys_after(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` keys of courses with a published branch in the course index, in key order.

    Libraries have no published branch.

    Arguments:
        after: the key to start after, or None to start from the first.
    """
    courses = SplitModulestoreCourseIndex.objects.exclude(published_version="").order_by("course_id")

    if after is not None:
        courses = courses.filter(course_id__gt=after)

    return list(courses.values_list("course_id", flat=True)[:_manifest.BATCH_SIZE])


def _page_through(
    read_page: Callable[[CourseKey | None], list[CourseKey]], after: CourseKey | None
) -> Iterator[CourseKey]:
    """
    Yield the keys of the pages ``read_page`` returns, a page at a time.

    Each page starts after the last key of the one before (keyset paging); the first page that is not full is the last.

    Arguments:
        read_page: reads the page after a key, or the first page for None.
        after: the key the first page starts after, or None.
    """
    while True:
        page = read_page(after)

        yield from page

        if len(page) < _manifest.BATCH_SIZE:
            return

        after = page[-1]


@contextmanager
def _published(course_key: CourseKey) -> Iterator[XBlock | None]:
    """
    Yield the published course ``course_key`` with every block, or None, in one bulk operation.
    """
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        yield store.get_course(course_key, depth=None)


def _published_keys(course_key: CourseKey) -> _CourseKeys | None:
    """
    Return the published course ``course_key`` as a prune reads it: no leaf's type, no course setting.

    Returns:
        The course, or None when it has no published branch. A course that is not available on mobile comes without
        its keys.
    """
    with _published(course_key) as course:
        if course is None:
            return None

        leaves = _iter_leaf_blocks(course) if course.mobile_available else ()
        keys = {_blocks.canonical(block.usage_key) for block in leaves}

        return _CourseKeys(course.mobile_available, keys, str(course.course_version))


def _published_course(course_key: CourseKey) -> _Course | None:
    """
    Return the published course ``course_key`` with its handouts and updates, then its leaf blocks in course order.

    Returns:
        The course, or None when it has no published branch. A course that is not available on mobile comes without
        its leaves: no block below the course is loaded. A leaf whose type has no ``content_view`` is never rendered,
        so it comes without its publish time and settings hash.
    """
    with _published(course_key) as course:
        if course is None:
            return None

        if not course.mobile_available:
            return _Course(False, [], str(course.course_version))

        leaves = []

        for block in _iter_leaf_blocks(course):
            supported = _blocks.supports_offline_content(block)

            leaves.append(_Leaf(
                _blocks.canonical(block.usage_key),
                supported,
                block.published_on if supported else None,
                _blocks.settings_hash(block, course) if supported else "",
            ))

        return _Course(True, leaves, str(course.course_version))


def _needs_render(leaf: _Leaf, row: _manifest.ArchiveRow | None) -> bool:
    """
    Return whether the pass renders ``leaf``.

    Arguments:
        leaf: a leaf whose type has ``content_view``.
        row: the leaf's row as the pass read it, None when it has none.
    """
    if row is None or row.status in (_OfflineArchive.Status.PENDING, _OfflineArchive.Status.FAILED):
        return True

    if row.built_on is None or leaf.published_on is None:
        return True

    return row.built_on < leaf.published_on or row.built_with_inherited_settings != leaf.settings_hash


def _enqueue_renders(usage_keys: list[UsageKey]) -> None:
    """
    Enqueue a block task for each block of ``usage_keys`` that has none queued and not started.
    """
    from .tasks import generate_for_block  # the tasks module imports this one

    for usage_key in usage_keys:
        _enqueue_once(generate_for_block, usage_key)


def _enqueue_once(task: Task, key: CourseKey | UsageKey, countdown: int = 0) -> bool:
    """
    Enqueue ``task`` for the course or block ``key`` ``countdown`` seconds later, unless a key in the cache marks one
    queued and not started; return whether it was enqueued.

    The key is set for ``countdown`` and :data:`_QUEUE_WAIT` seconds, and the task removes it as it starts. A cache that
    fails lets every enqueue through; a failed enqueue removes the key.
    """
    queued_key = _queued_key(key)

    try:
        queued = not cache.add(queued_key, True, countdown + _QUEUE_WAIT) and cache.get(queued_key) is not None
    except Exception:  # pylint: disable=broad-exception-caught
        log.warning("Offline content for %s: the cache is unavailable.", key, exc_info=True)
        queued = False

    if queued:
        return False

    try:
        task.apply_async([str(key)], countdown=countdown)
    except Exception:
        _unmark_queued(key)
        raise

    return True


def _queued_key(key: CourseKey | UsageKey) -> str:
    """
    Return the cache key that marks a task of the course or block ``key`` queued and not started.
    """
    return f"offline_content.queued.{_blocks.canonical(key)}"


def _unmark_queued(key: CourseKey | UsageKey) -> None:
    """
    Remove the key that marks a task of the course or block ``key`` queued; a cache error is logged, not raised.
    """
    try:
        cache.delete(_queued_key(key))
    except Exception:  # pylint: disable=broad-exception-caught
        log.warning("Offline content for %s: the cache is unavailable.", key, exc_info=True)


def _store_shared_archive(shared: _Archive) -> int:
    """
    Return the id of the row of the shared archive ``shared``, storing the archive first when it has none.

    Tasks that store it at once write one file, which the first writes and the others keep, and one row.
    """
    if (shared_id := _manifest.shared_archive_id(shared.content_hash)) is None:
        size = _save_archive(_shared_archive_path(shared.content_hash), shared.to_zip())
        shared_id = _manifest.add_shared_archive(shared.content_hash, size)

    return shared_id


def _record_failure(course_key: CourseKey, usage_key: UsageKey, error: Exception) -> None:
    """
    Log that the archive of ``usage_key`` could not be built, and record ``error`` on its row when the row has no
    archive; a generated row is kept.

    It is called while ``error`` is handled, for the log to have its traceback.
    """
    with transaction.atomic():
        _manifest.lock_course(course_key)
        row = _manifest.archive_row(usage_key)

        recorded = row is not None and row.status != _OfflineArchive.Status.GENERATED

        if recorded:
            failed = {"status": _OfflineArchive.Status.FAILED, "detail": f"{type(error).__name__}: {error}"}
            _manifest.update_archive(row.pk, **failed)

    log.exception(
        "Offline content for %s: the archive could not be built%s.", usage_key, "" if recorded else "; its row is kept"
    )


def _write(
    course_key: CourseKey, usage_key: UsageKey, rendering: _Rendering, fields: dict, archive: _Archive | None = None,
    data: bytes = b"",
) -> None:
    """
    Record ``rendering`` and ``fields`` on the row of ``usage_key``, read again under the course's lock, unless the row
    is gone or holds a later build.

    A rendered ``archive`` is stored before the lock is taken, and again under it when a cleanup removed it meanwhile.
    One whose name is the row's keeps the row's name, size and generation time. The course's version moves when the
    row's archive changes, and the file the write leaves unused is deleted after the commit.
    """
    path = "" if archive is None else _archive_path(usage_key, archive.content_hash)

    if path:
        _save_archive(path, data)

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)
        row = _manifest.archive_row(usage_key)
        built_on = rendering.built_on

        if row is None or (None not in (row.built_on, built_on) and row.built_on > built_on):
            log.info("Offline content for %s: the row is gone or holds a later build; nothing written.", usage_key)
            unused = path
        else:
            fields = {**fields, "built_on": built_on, "built_with_inherited_settings": rendering.settings_hash}

            if path:
                size = _save_archive(path, data)

                if path != row.path:  # new content: the path derives from the content hash
                    fields.update(
                        status=_OfflineArchive.Status.GENERATED, detail="", path=path,
                        content_hash=archive.content_hash, size=size, generated_at=timezone.now(),
                    )

            _manifest.update_archive(row.pk, **fields)
            log.info("Offline content for %s: %s.", usage_key, fields.get("status", row.status))
            unused = ""

            if fields.get("path", row.path) != row.path:
                _manifest.move_version(course_id)
                unused = row.path

        if unused:
            transaction.on_commit(partial(_delete_archives, course_key, [(usage_key, unused)]))


def _published_version(course_key: CourseKey) -> str:
    """
    Return the published version of ``course_key``, empty when the course has no published branch.
    """
    index = SplitModulestoreCourseIndex.objects.filter(course_id=course_key)

    return index.values_list("published_version", flat=True).first() or ""


def _iter_leaf_blocks(course: XBlock) -> Iterator[XBlock]:
    """
    Yield the course's handouts and updates that exist, ``course_info`` blocks outside the course tree, then the
    blocks of the course tree whose type cannot have children, in course order.

    A block that is the child of two units is yielded once, at its first place: inside a bulk operation the store
    gives one object per block.
    """
    store = modulestore()

    for key in _blocks.course_info_keys(course.id):
        if store.has_item(key):
            yield store.get_item(key)

    yield from traverse_pre_order(course, get_children, filter_func=lambda block: not block.has_children)


def _remove_course_not_found(course_key: CourseKey) -> PassResult:
    """
    Remove the rows of ``course_key``, which generation did not find, and return what the pass did.
    """
    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != "":  # read under the course's lock
            return _left_published_again(course_key, "left to the next pass")

        removed = _remove_rows(course_key, course_id)
        log.info("Offline content for %s: course not found; %d row(s) removed.", course_key, removed)

    return PassResult(course_key, Outcome.NOT_FOUND, removed=removed)


def _left_published_again(course_key: CourseKey, left: str) -> PassResult:
    """
    Log that a pass found its course published again since it read it, and return the pass's result.

    A pass checks the published version before any write, so there is nothing to undo.

    Arguments:
        left: the end of the log line, what becomes of the work the pass leaves undone.
    """
    log.info("Offline content for %s: published again since this pass read it; %s.", course_key, left)

    return PassResult(course_key, Outcome.PUBLISHED_AGAIN)


def _remove_rows(course_key: CourseKey, course_id: int | None, keep: Collection[UsageKey] = ()) -> int:
    """
    Remove the archive rows of the course whose blocks are not in ``keep`` and return how many went.

    It runs under the course's lock.

    Arguments:
        course_id: the id of the course's row, or None when it has none, and then no archive rows either.
    """
    if course_id is None:
        return 0

    removals = [row for row in _manifest.archive_rows(course_id).values() if row.usage_key not in keep]

    return _apply_changes(course_key, course_id, removals=removals)


def _apply_changes(
    course_key: CourseKey, course_id: int, *, removals: Collection[_manifest.ArchiveRow],
    new: Iterable[tuple[UsageKey, bool]] = (), promote: Iterable[int] = (),
    demote: Collection[_manifest.ArchiveRow] = (),
) -> int:
    """
    Apply a pass's changes to the manifest (:func:`manifest.apply_changes`) and return how many rows were removed.

    A ``generated`` row that goes or turns bare moves the course's version.
    """
    _manifest.apply_changes(course_id, new=new, promote=promote, demote=demote, removals=removals)

    # Removal part
    generated = _OfflineArchive.Status.GENERATED
    archives = [(row.usage_key, row.path) for row in (*demote, *removals) if row.status == generated]
    if archives:
        _manifest.move_version(course_id)
        transaction.on_commit(partial(_delete_archives, course_key, archives))

    return len(removals)


def _delete_archives(course_key: CourseKey, archives: list[tuple[UsageKey, str]]) -> None:
    """
    Delete each archive, given as its block and its path, unless the block's row points at it.

    Each check and delete runs under the course's lock, so no file a row points at, or comes to (:func:`_write`), is
    deleted. One that fails is logged and left behind.
    """
    for usage_key, path in archives:
        try:
            with transaction.atomic():
                _manifest.lock_course(course_key)

                if not _manifest.points_at(usage_key, path):
                    _delete_archive(path)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception(
                "Offline content for %s: the archive %s could not be deleted and is left behind.", course_key, path
            )
