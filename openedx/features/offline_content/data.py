"""
Public data classes of the offline content application, which ``api.py`` returns.
"""
from datetime import datetime
from enum import StrEnum

from attrs import frozen
from opaque_keys.edx.keys import CourseKey, UsageKey


@frozen
class SharedArchive:
    """
    A shared archive: the platform's scripts that the pages of block archives load.

    Attributes:
        id: its content hash, which names it: a page loads its files from ``../shared/<id>/``.
        size: its size in bytes.
    """
    id: str
    size: int


@frozen
class CourseDownloads:
    """
    The offline content of a course as the mobile downloads page lists it; empty when the course has none.

    Attributes:
        version: the version of the course's offline content, or None.
        total_size: the size in bytes of the course's generated archives and of the shared archives they use, each
            counted once.
        shared_archives: the shared archives the course's archives use.
    """
    version: str | None = None
    total_size: int = 0
    shared_archives: tuple[SharedArchive, ...] = ()


@frozen
class CourseCoverage:
    """
    The offline coverage of a course, from the manifest: what of the course is offline, what is not and why.

    Attributes:
        rows: the course's rows counted by status, every status in the order pending, generated, unsupported, failed.
        size: the size in bytes of the course's generated archives.
        reasons: the unsupported and failed rows counted by status, block type and detail, sorted by them; the detail
            of an unsupported row is empty when its block type has no ``content_view``.
        skipped: the generated archives that left references out, counted by reason, sorted by reason.
    """
    rows: dict[str, int]
    size: int
    reasons: dict[tuple[str, str, str], int]
    skipped: dict[str, int]


@frozen
class GeneratedArchive:
    """
    The offline archive of one block.

    Attributes:
        usage_key: the block.
        path: its name in the offline content storage.
        size: its size in bytes.
        last_modified: its generation time, which the mobile applications compare as an opaque value.
    """
    usage_key: UsageKey
    path: str
    size: int
    last_modified: datetime


class Outcome(StrEnum):
    """
    How a pass over a course ended: ``done``, or why it did not do all of its work.

    ``published again``: the course was published again since the pass read it, so nothing was removed; the next
    generation pass does the work, and a prune must be run again.
    """
    DONE = "done"
    DISABLED = "disabled"  # offline content is disabled for the course
    NOT_FOUND = "not found"
    NOT_AVAILABLE_ON_MOBILE = "not available on mobile"
    PUBLISHED_AGAIN = "published again"


@frozen
class PassResult:
    """
    What a generation pass or a prune did over a course.

    Only a generation pass that is done counts the published leaf blocks, the course's handouts and updates among them
    (``supported``, ``unsupported``, ``to_render``).

    Attributes:
        course_key: the course.
        outcome: how the pass ended.
        supported: how many published leaf blocks have a type with ``content_view``.
        unsupported: how many have a type without it.
        removed: how many rows were removed.
        to_render: how many supported leaf blocks the pass enqueued a render for.
    """
    course_key: CourseKey
    outcome: Outcome
    supported: int = 0
    unsupported: int = 0
    removed: int = 0
    to_render: int = 0
