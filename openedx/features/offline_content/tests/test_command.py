"""
Tests of the ``generate_offline_content`` management command.
"""
from io import StringIO
from unittest import mock
from uuid import uuid4

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from edx_django_utils.cache import RequestCache
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey
from xblock.core import XBlock

from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

from .. import api, manifest
from ..data import Outcome, PassResult
from ..models import OfflineArchive, OfflineCourse
from ..tasks import generate_for_block
from ..toggles import ENABLE_OFFLINE_CONTENT
from . import add_archive
from .test_api import OfflineCapableBlock
from .utils import OfflineContentTestCase

REPORTED = CourseKey.from_string("course-v1:Org+Reported+Run")


def add_row(block_type, status, size=1000, detail="", skipped=(), course_key=REPORTED):
    """
    Record a row of ``status`` for a new block of ``block_type`` in ``course_key``, with ``detail`` and a reference
    left out of its archive for each reason of ``skipped``.
    """
    row = add_archive(course_key.make_usage_key(block_type, uuid4().hex), size=size, status=status)
    references = [{"url": f"/static/{number}.png", "reason": reason} for number, reason in enumerate(skipped)]
    OfflineArchive.objects.filter(pk=row.pk).update(detail=detail, skipped_assets=references)


@override_settings(SERVICE_VARIANT="cms")
class GenerateOfflineContentCommandTest(OfflineContentTestCase):
    """
    The command generates or prunes the courses it is given, or all of them.
    """

    def run_command(self, *args):
        """
        Run the command and return what it printed.
        """
        out = StringIO()
        call_command("generate_offline_content", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_generates_the_given_course(self):
        output = self.run_command("--course", str(self.course_key))

        assert len(self.rows()) == 3
        assert f"{self.course_key}: 0 supported, 3 unsupported, 0 removed, 0 to render" in output

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_rebuild_renders_every_supported_leaf_whatever_its_row_says(self):
        BlockFactory.create(parent=self.vertical, category="offline_capable")
        self.run_command("--course", str(self.course_key))
        published = api._published_course(self.course_key)  # pylint: disable=protected-access
        leaf = next(leaf for leaf in published.leaves if leaf.supported)
        OfflineArchive.objects.filter(usage_key=leaf.usage_key).update(  # declined by a render of this version
            status=OfflineArchive.Status.UNSUPPORTED, detail="declined", built_on=leaf.published_on,
            built_with_inherited_settings=leaf.settings_hash,
        )

        with mock.patch.object(generate_for_block, "apply_async") as enqueue:
            output = self.commit(self.run_command, "--course", str(self.course_key))
            rebuilt = self.commit(self.run_command, "--course", str(self.course_key), "--rebuild")

        assert output.endswith(": 1 supported, 3 unsupported, 0 removed, 0 to render\n")
        assert rebuilt.endswith(": 1 supported, 3 unsupported, 0 removed, 1 to render\n")
        enqueue.assert_called_once_with([str(leaf.usage_key)], countdown=0)

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_reports_a_course_that_is_not_found(self):
        output = self.run_command("--course", "course-v1:Org+Missing+Run")

        assert "course-v1:Org+Missing+Run: not found, removed 0 row(s)" in output
        assert not OfflineCourse.objects.exists()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_all_takes_the_courses_in_key_order_a_page_at_a_time_and_resumes_after_one(self):
        keys = sorted([self.course_key, *(CourseFactory.create(mobile_available=True).id for _ in range(2))], key=str)

        def courses(output):
            return [CourseKey.from_string(line.split(": ")[0]) for line in output.splitlines()]

        with mock.patch.object(manifest, "BATCH_SIZE", 1):
            generated = self.run_command("--all")
            resumed = self.run_command("--all", "--start-after", str(keys[0]))
            CourseFactory.create(mobile_available=True)  # in the course index, not in the manifest
            pruned = self.run_command("--all", "--prune", "--start-after", str(keys[0]))

        assert f"{self.course_key}: 0 supported, 3 unsupported, 0 removed, 0 to render" in generated
        assert (courses(generated), courses(resumed), courses(pruned)) == (keys, keys[1:], keys[1:])

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_a_failing_course_is_reported_and_the_next_one_processed(self):
        other_key = CourseFactory.create(mobile_available=True).id
        generate = api.generate_course

        def fail_the_other(course_key, rebuild):
            if course_key == other_key:
                raise OSError("storage")
            return generate(course_key, rebuild)

        with mock.patch.object(api, "generate_course", side_effect=fail_the_other), \
                pytest.raises(CommandError) as error:
            self.run_command("--course", str(other_key), "--course", str(self.course_key))

        assert str(error.value) == f"Offline content failed for 1 course(s): {other_key}"
        assert len(self.rows()) == 3

    def test_the_final_error_counts_the_failed_courses_and_names_the_first_ten(self):
        keys = [CourseKey.from_string(f"course-v1:Org+Course{number:02}+Run") for number in range(11)]

        with mock.patch.object(api, "iter_course_keys", return_value=iter(keys)), \
                mock.patch.object(api, "generate_course", side_effect=OSError("storage")), \
                pytest.raises(CommandError) as error:
            self.run_command("--all")

        assert str(error.value) == f"Offline content failed for 11 course(s): {', '.join(map(str, keys[:10]))}, ..."

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_clears_the_request_cache_after_each_course(self):
        other_key = CourseFactory.create(mobile_available=True).id

        with mock.patch.object(RequestCache, "clear_all_namespaces") as clear:
            self.run_command("--course", str(self.course_key), "--course", str(other_key))

        assert clear.call_count == 2

    def test_prune_of_a_course_never_generated_leaves_no_course_row(self):
        for enabled, line in ((True, "removed 0 row(s)"), (False, "offline content is disabled, removed 0 row(s)")):
            with self.subTest(enabled=enabled), override_waffle_flag(ENABLE_OFFLINE_CONTENT, enabled):
                output = self.run_command("--course", str(self.course_key), "--prune")

            assert output == f"{self.course_key}: {line}\n"
            assert not OfflineCourse.objects.exists()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_prune_reports_why_a_course_lost_all_its_rows(self):
        self.run_command("--course", str(self.course_key))
        self.make_unavailable_on_mobile()

        output = self.run_command("--course", str(self.course_key), "--prune")

        assert f"{self.course_key}: not available on mobile, removed 3 row(s)" in output

    def test_prints_one_line_per_outcome_of_a_pass_and_of_a_prune(self):
        lines = [
            (Outcome.DONE, "4 supported, 3 unsupported, 2 removed, 1 to render", "removed 2 row(s)"),
            (Outcome.DISABLED, "offline content is disabled, skipped", "offline content is disabled, removed 2 row(s)"),
            (Outcome.NOT_FOUND, "not found, removed 2 row(s)", "not found, removed 2 row(s)"),
            (Outcome.NOT_AVAILABLE_ON_MOBILE, "not available on mobile, skipped",
             "not available on mobile, removed 2 row(s)"),
            (Outcome.PUBLISHED_AGAIN, "published again since this pass read it; left to the next pass",
             "published again since this prune read it; nothing removed, run the prune again"),
        ]
        for outcome, generated, pruned in lines:
            with self.subTest(outcome):
                result = PassResult(self.course_key, outcome, supported=4, unsupported=3, removed=2, to_render=1)
                with mock.patch.object(api, "generate_course", return_value=result), \
                        mock.patch.object(api, "prune_course", return_value=result):
                    output = self.run_command("--course", str(self.course_key))
                    output += self.run_command("--course", str(self.course_key), "--prune")

                assert output == f"{self.course_key}: {generated}\n{self.course_key}: {pruned}\n"

    @override_settings(SERVICE_VARIANT="lms")
    def test_refuses_to_run_outside_the_cms(self):
        with pytest.raises(CommandError, match="Run generate_offline_content in the CMS"):
            self.run_command("--all")

    def test_rejects_an_invalid_course_key(self):
        with pytest.raises(CommandError):
            self.run_command("--course", "not-a-key")
        with pytest.raises(CommandError):
            self.run_command("--all", "--start-after", "not-a-key")

    def test_start_after_goes_with_all(self):
        with pytest.raises(CommandError, match="--start-after goes with --all"):
            self.run_command("--course", str(self.course_key), "--start-after", str(self.course_key))

    def test_report_prints_the_coverage_of_each_course_in_one_query_and_changes_nothing(self):
        add_row("html", "pending")
        add_row("html", "generated", size=1000, skipped=("too-large",))  # inserted before the reason it sorts after
        add_row("html", "generated", size=2500, skipped=("external", "external"))  # one archive, counted once
        add_row("video", "unsupported")
        add_row("video", "unsupported")
        add_row("problem", "unsupported", detail='Randomization other than\n    "Never".')
        add_row("html", "failed", detail="OSError: the storage is unavailable")
        add_row("html", "failed", detail="OSError: The storage is unavailable")  # differs only in case
        unknown = "course-v1:Org+Unknown+Run"

        with self.assertNumQueries(2):  # one read per course: no row written, no course read from the modulestore
            output = self.run_command("--course", str(REPORTED), "--course", unknown, "--report")

        assert output == (
            f"{REPORTED}: 1 pending, 2 generated, 3 unsupported, 2 failed; 3,500 bytes of archives\n"
            "  1 failed html: OSError: The storage is unavailable\n"
            "  1 failed html: OSError: the storage is unavailable\n"
            '  1 unsupported problem: Randomization other than "Never".\n'
            "  2 unsupported video: no content_view\n"
            "  1 generated left out external references\n"
            "  1 generated left out too-large references\n"
            f"{unknown}: no offline content\n"
        )

    def test_report_of_all_takes_the_courses_with_rows_after_start_after_and_ends_with_their_totals(self):
        first, second, third, fourth = (CourseKey.from_string(f"course-v1:Org+C{number}+Run") for number in range(4))
        add_row("html", "generated", course_key=first)
        add_row("html", "generated", size=500, course_key=second)
        add_row("video", "unsupported", course_key=second)
        manifest.ensure_course(third)  # a course row without rows, as a prune leaves it
        add_row("html", "generated", size=1000, course_key=fourth)
        add_row("html", "failed", detail="ValueError: no content", course_key=fourth)

        with mock.patch.object(manifest, "BATCH_SIZE", 1):  # the fixture's course is in the modulestore only
            output = self.run_command("--all", "--report", "--start-after", str(first))

        assert output == (
            f"{second}: 0 pending, 1 generated, 1 unsupported, 0 failed; 500 bytes of archives\n"
            "  1 unsupported video: no content_view\n"
            f"{fourth}: 0 pending, 1 generated, 0 unsupported, 1 failed; 1,000 bytes of archives\n"
            "  1 failed html: ValueError: no content\n"
            "total of 2 course(s): 0 pending, 2 generated, 1 unsupported, 1 failed; 1,500 bytes of archives\n"
        )

    def test_report_excludes_prune_and_rebuild(self):
        for other in ("--prune", "--rebuild"):
            with pytest.raises(CommandError, match="not allowed with argument --report"):
                self.run_command("--all", "--report", other)
