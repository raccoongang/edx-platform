"""
Generate, prune or report offline content from the command line.

Invoke it from the Studio (CMS) process::

    python manage.py cms generate_offline_content --course course-v1:Org+Course+Run [--course ...] [--rebuild]
    python manage.py cms generate_offline_content --all [--start-after course-v1:Org+Course+Run]
    python manage.py cms generate_offline_content --all --prune
    python manage.py cms generate_offline_content --all --report [--start-after course-v1:Org+Course+Run]

The generation pass of each course runs in this process and prints one line per course; the renders of the
course's blocks it enqueues run on the CMS workers. Courses with offline content disabled or not available on mobile
are skipped. Generation does not go through the platform's ``simulate_publish``, which only sends the publish signal
for tasks to pick up: this command reports each course and exits with an error when one fails, resumes with
``--start-after``, and never lists the whole catalogue with ``get_course_summaries``.

``--rebuild`` renders every block whose type has ``content_view`` again, whatever its row says: after an upgrade
of the platform or of a block package, which changes archives without a publish.
``--prune`` removes manifest rows and archives instead of generating: all of a course's rows when offline
content is disabled for it, it is not available on mobile or it no longer exists, otherwise those of blocks
that are no longer published.
``--report`` prints each course's offline coverage from the manifest instead of generating and changes nothing. Its
first line counts the course's rows by status and the bytes of its generated archives, or says the course has no
offline content. A line follows for each block type and reason of its unsupported and failed rows, with how many:
an unsupported row without a reason is a block type without ``content_view``. Then a line for each reason
(``external``, ``too-large``, ``archive-full``, ...) says how many generated archives left references out for it.
With ``--all`` it takes the courses that have rows in the manifest and ends with a line of their totals.
``--all`` takes the courses in key order, a page at a time.
``--start-after`` resumes an interrupted run after the last course it printed.

A course that fails is logged and reported, the others go on, and the command then exits with an error
that counts the failed courses and names the first ten.
"""
import logging
from collections import Counter
from collections.abc import Iterable, Mapping

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from edx_django_utils.cache import RequestCache
from opaque_keys.edx.keys import CourseKey

from openedx.core.lib.command_utils import parse_course_keys

from ... import api
from ...data import Outcome

log = logging.getLogger(__name__)


class Command(BaseCommand):
    """
    Generate offline content for courses, prune what must no longer exist, or report their offline coverage.
    """
    help = (
        "Generate offline content for courses, prune what must no longer exist (--prune), "
        "or report their offline coverage (--report)."
    )

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--course", action="append", dest="courses", metavar="COURSE_KEY",
            help="Course to process; repeat the option for several courses.",
        )
        target.add_argument(
            "--all", action="store_true",
            help=(
                "Every course with a published branch, in key order "
                "(with --prune: every course in the manifest; with --report: every course with rows in it)."
            ),
        )
        parser.add_argument(
            "--start-after", metavar="COURSE_KEY",
            help="With --all: begin after this course, the last one an interrupted run printed.",
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--rebuild", action="store_true",
            help="Render every block whose type has content_view again, whatever its row says.",
        )
        mode.add_argument(
            "--prune", action="store_true",
            help="Remove manifest rows and archives that must no longer exist instead of generating.",
        )
        mode.add_argument(
            "--report", action="store_true",
            help="Print the offline coverage of the courses from the manifest instead of generating; changes nothing.",
        )

    def handle(self, *args, **options):
        if settings.SERVICE_VARIANT != "cms":
            raise CommandError("Run generate_offline_content in the CMS: python manage.py cms generate_offline_content")

        if options["start_after"] and not options["all"]:
            raise CommandError("--start-after goes with --all.")

        if options["report"]:
            self._report(self._course_keys(options), every=options["all"])
            return

        failed, first_failed = 0, []
        for course_key in self._course_keys(options):
            try:
                self.stdout.write(f"{course_key}: {self._process(course_key, options['prune'], options['rebuild'])}")
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Offline content for %s: failed.", course_key)
                self.stderr.write(f"{course_key}: failed")
                failed += 1
                if len(first_failed) < 10:  # the final error names the first ten
                    first_failed.append(str(course_key))
            finally:
                # The modulestore keeps every course it loads in the request cache, which no request ends here.
                RequestCache.clear_all_namespaces()

        if failed:
            keys = ", ".join(first_failed) + (", ..." if failed > len(first_failed) else "")

            raise CommandError(f"Offline content failed for {failed} course(s): {keys}")

    @staticmethod
    def _process(course_key: CourseKey, prune: bool, rebuild: bool) -> str:
        """
        Generate or prune ``course_key`` and return what to print for it.
        """
        result = api.prune_course(course_key) if prune else api.generate_course(course_key, rebuild)
        removed = f"removed {result.removed} row(s)"
        skipped = removed if prune else "skipped"  # what a prune removes, a generation pass skips

        return {
            Outcome.DONE: removed if prune else (
                f"{result.supported} supported, {result.unsupported} unsupported, {result.removed} removed, "
                f"{result.to_render} to render"
            ),
            Outcome.DISABLED: f"offline content is disabled, {skipped}",
            Outcome.NOT_FOUND: f"not found, {removed}",
            Outcome.NOT_AVAILABLE_ON_MOBILE: f"not available on mobile, {skipped}",
            Outcome.PUBLISHED_AGAIN: (
                "published again since this prune read it; nothing removed, run the prune again" if prune
                else "published again since this pass read it; left to the next pass"
            ),
        }[result.outcome]

    def _report(self, course_keys: Iterable[CourseKey], every: bool) -> None:
        """
        Print the offline coverage of each of ``course_keys``. With ``every``, the keys of every course in the manifest,
        a course without rows is left out and a line of the totals ends the report.
        """
        courses, rows, size = 0, Counter(), 0

        for course_key in course_keys:
            coverage = api.get_course_coverage(course_key)

            if every and not any(coverage.rows.values()):  # a prune, or a pass over a course not found, left its key
                continue

            self.stdout.write(f"{course_key}: {_summary(coverage.rows, coverage.size)}")

            for (status, block_type, detail), count in coverage.reasons.items():  # a detail may span lines
                self.stdout.write(f"  {count} {status} {block_type}: {' '.join(detail.split()) or 'no content_view'}")
            for reason, count in coverage.skipped.items():
                self.stdout.write(f"  {count} generated left out {reason} references")

            courses, size = courses + 1, size + coverage.size
            rows.update(coverage.rows)

        if every:
            self.stdout.write(f"total of {courses} course(s): {_summary(rows, size)}")

    @staticmethod
    def _course_keys(options: dict):
        """
        Return the course keys to process: the ones given, else all of them, lazily and in key order.
        """
        if options["courses"]:
            return parse_course_keys(options["courses"])

        start_after = parse_course_keys([options["start_after"]])[0] if options["start_after"] else None

        if options["prune"] or options["report"]:
            return api.iter_offline_course_keys(start_after)

        return api.iter_course_keys(start_after)


def _summary(rows: Mapping[str, int], size: int) -> str:
    """
    Return the line of ``rows``, counted by status, and of ``size``, the bytes of their generated archives.
    """
    if not any(rows.values()):
        return "no offline content"

    return ", ".join(f"{count} {status}" for status, count in rows.items()) + f"; {size:,} bytes of archives"
