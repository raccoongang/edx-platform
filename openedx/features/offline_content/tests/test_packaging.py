"""
Tests of the archives of offline content.
"""
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings
from web_fragments.fragment import Fragment

from openedx.core.djangoapps.dark_lang.models import DarkLangConfig
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory

from ..assets import EXTERNAL, AssetCollector
from ..packaging import INDEX, Archive, build_archive, build_shared_archive
from ..rendering import RUNTIME_CLASS, Rendering
from .test_assets import PNG, member, skipped
from .utils import forget_the_shared_archive

#: The scripts a page loads from the shared archive after its catalogue, in order. The last is the application's own.
PAGE_SCRIPTS = (
    "common/js/vendor/jquery.js",
    "common/js/vendor/underscore.js",
    "edx-ui-toolkit/js/utils/global-loader.js",
    "edx-ui-toolkit/js/utils/string-utils.js",
    "js/src/jquery.immediateDescendents.js",
    "common/js/xblock/core.js",
    "common/js/xblock/runtime.v1.js",
    "offline_content/js/runtime.js",
)
CATALOGUE = "js/i18n/{}/djangojs.js"
MATHJAX = "common/js/vendor/mathjax/offline-mathjax.js"


def rendering(fragment, **values):
    """
    A render of a block whose fragment is ``fragment``.
    """
    return Rendering(**{
        "display_name": "Volts & <amps>", "language": "fr", "built_on": None, "settings_hash": "hash",
        "course_wide_css": (), "course_wide_js": (), "mobile_available": True, "fragment": fragment, **values,
    })


class PackagingTest(ModuleStoreTestCase):
    """
    A block's archive is its page and the files the page references; the page loads the platform's scripts from the
    shared archive.
    """

    def setUp(self):
        super().setUp()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.static = directory / "static"
        self.enterContext(override_settings(STATICFILES_DIRS=[str(self.static)], STATIC_ROOT=str(directory / "root")))
        for name in (*PAGE_SCRIPTS[:-1], MATHJAX, *map(CATALOGUE.format, ("en", "fr", "de-de"))):
            self.write(name, f"/* {name} */".encode())
        DarkLangConfig.objects.create(released_languages="fr,de-de", enabled=True)
        self.course_key = CourseFactory.create().id
        self.collector = AssetCollector(self.course_key, max_file_size=100, max_archive_size=100)
        forget_the_shared_archive()
        self.shared = build_shared_archive()

    def write(self, name, data):
        """
        Write the platform's static file ``name``.
        """
        (self.static / name).parent.mkdir(parents=True, exist_ok=True)
        (self.static / name).write_bytes(data)

    def asset(self, name, data, content_type):
        """
        Save a file in the contentstore of the test course; return its URL.
        """
        key = StaticContent.compute_location(self.course_key, name)
        contentstore().save(StaticContent(key, name, content_type, data))
        return f"/{key}"

    def test_the_page_has_the_block_its_files_and_the_course_files_as_the_lms_adds_them(self):
        self.write("offline/block.css", b"b {}")
        self.write("offline/block.js", b"block();")
        self.write("offline/a.png", PNG)
        course_css = self.asset("course.css", b"c {}", "text/css")
        course_js = self.asset("course.js", b"course();", "application/javascript") + "#v2"
        fragment = Fragment('<div class="xblock"><img src="/static/offline/a.png"/></div>')
        fragment.add_css_url("/static/offline/block.css")
        fragment.add_javascript_url("/static/offline/block.js")
        fragment.add_css("p { background: url(/static/offline/a.png) }")
        fragment.add_resource("head();", "application/javascript", placement="head")
        fragment.add_javascript("foot();")
        rendered = rendering(fragment, course_wide_css=(course_css,), course_wide_js=(course_js,))

        archive = build_archive(rendered, self.collector, self.shared)

        png, shared = member(PNG, "png"), f"../shared/{self.shared.content_hash}"
        files = {
            "block_css": member(b"b {}", "css"), "block_js": member(b"block();", "js"),
            "course_css": member(b"c {}", "css"), "course_js": member(b"course();", "js"),
        }
        assert archive.files[INDEX].decode() == (
            '<!DOCTYPE html>\n<html lang="fr" dir="ltr">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>Volts &amp; &lt;amps&gt;</title>\n"
            + "".join(f'<script src="{shared}/{name}"></script>\n' for name in (CATALOGUE.format("fr"), *PAGE_SCRIPTS))
            + f"<link rel='stylesheet' href='{files['block_css']}' type='text/css'>\n"
            f"<style type='text/css'>\np {{ background: url({png}) }}\n</style>\n<script>\nhead();\n</script>\n"
            f"<link rel='stylesheet' href='{files['course_css']}' type='text/css'>\n"
            f'</head>\n<body>\n<div class="xblock"><img src="{png}"/></div>\n'
            f"<script src='{files['block_js']}' type='application/javascript'></script>\n<script>\nfoot();\n</script>\n"
            f"<script src='{files['course_js']}#v2' type='application/javascript'></script>\n"
            "<script>XBlock.initializeBlocks(document.body);</script>\n</body>\n</html>\n"
        )
        assert set(archive.files) == {INDEX, png, *files.values()}

    def test_a_resource_the_page_cannot_use_is_left_out_and_only_a_file_reference_is_recorded(self):
        fragment = Fragment("<p>Block</p>")
        fragment.add_javascript_url("https://cdn.example.com/lib.js")
        fragment.add_resource("<template></template>", "text/html")  # not a file reference: not a skipped asset

        archive = build_archive(
            rendering(fragment, course_wide_css=("https://cdn.example.com/c.css",)), self.collector, self.shared,
        )

        alone = AssetCollector(self.course_key, max_file_size=100, max_archive_size=100)
        assert archive.files == build_archive(rendering(Fragment("<p>Block</p>")), alone, self.shared).files
        assert self.collector.skipped == [
            skipped("https://cdn.example.com/lib.js", EXTERNAL), skipped("https://cdn.example.com/c.css", EXTERNAL),
        ]

    def test_a_page_loads_the_catalogue_of_the_closest_released_language_and_has_its_direction(self):
        cases = [
            ("az", 'lang="az" dir="ltr"', "en"),
            ("fr", 'lang="fr" dir="ltr"', "fr"),
            ("de", 'lang="de" dir="ltr"', "de-de"),
            ("ar", 'lang="ar" dir="rtl"', "en"),
            ('x"y', 'lang="x&quot;y" dir="ltr"', "en"),
        ]

        for language, attributes, catalogue in cases:
            with self.subTest(language=language):
                archive = build_archive(rendering(Fragment(), language=language), self.collector, self.shared)

                page = archive.files[INDEX].decode()
                assert f"<html {attributes}>" in page
                assert f'<script src="../shared/{self.shared.content_hash}/{CATALOGUE.format(catalogue)}">' in page

    def test_the_shared_archive_is_built_once_and_again_when_the_released_languages_change(self):
        assert build_shared_archive() is self.shared

        DarkLangConfig.objects.create(released_languages="fr", enabled=True)

        assert set(self.shared.files) - set(build_shared_archive().files) == {CATALOGUE.format("de-de")}

    def test_the_shared_archive_has_the_catalogue_a_page_falls_back_to(self):
        self.write(CATALOGUE.format("es"), b"/* es */")

        for default, catalogue in (("es", "es"), ("de", "de-de")):  # neither is released, "de-de" is
            with self.subTest(default=default), override_settings(LANGUAGE_CODE=default):
                shared = build_shared_archive()
                page = build_archive(rendering(Fragment(), language="pt"), self.collector, shared).files[INDEX]

                assert f'<script src="../shared/{shared.content_hash}/{CATALOGUE.format(catalogue)}">' in page.decode()
                assert CATALOGUE.format(catalogue) in shared.files

    def test_a_page_loads_mathjax_only_when_the_block_has_math_outside_pre_code_and_script(self):
        cases = [
            (r"<p>\(x\)</p>", True),
            ("<p>[mathjaxinline]x[/mathjaxinline]</p>", True),
            (r"<p>\[x\]</p>", True),
            ("<p>[mathjax]x[/mathjax]</p>", True),
            (r'<div data-content="&lt;p&gt;\(x\)&lt;/p&gt;"></div>', True),  # markup the block's script inserts
            (r"<pre>a</pre><p>\(x\)</p><pre>b</pre>", True),
            (r"<pre-example>\(x\)</pre-example><pre>b</pre>", True),  # not a pre element
            (r"<!-- <pre> --><p>\(x\)</p><!-- </pre> -->", True),
            (r"<style>/* <pre> */</style><p>\(x\)</p>", True),  # a pre not closed
            (r"<p>\begin{align}a &= b\end{align}</p>", True),
            ("<p>`sqrt(x)`</p>", True),
            ("<p>$x$ and $$y$$</p>", False),
            (r"<p>\)x\(</p>", False),
            (r"<p>\(x\]</p>", False),
            ("<pre>\n\\(x\\)\n</pre>", False),
            (r'<code class="tex">\[x\]</code>', False),
            (r'<script type="text/template">\(x\)</script>', False),
        ]

        for content, has_math in cases:
            with self.subTest(content=content):
                page = build_archive(rendering(Fragment(content)), self.collector, self.shared).files[INDEX].decode()

                assert (MATHJAX in page, "window.MathJax" in page) == (has_math, has_math)

    def test_a_page_with_math_configures_mathjax_like_the_lms_before_loading_it(self):
        page = build_archive(rendering(Fragment(r"<p>\(x\)</p>")), self.collector, self.shared).files[INDEX].decode()

        head, mathjax = page.partition("</head>")[0], f'<script src="../shared/{self.shared.content_hash}/{MATHJAX}">'
        assert json.loads(re.search(r"window\.MathJax = (.*);", head)[1]) == {
            "tex": {
                "inlineMath": [["\\(", "\\)"], ["[mathjaxinline]", "[/mathjaxinline]"]],
                "displayMath": [["\\[", "\\]"], ["[mathjax]", "[/mathjax]"]],
            },
            "asciimath": {"delimiters": [["`", "`"]]},
            "options": {"ignoreHtmlClass": "tex2jax_ignore", "processHtmlClass": "tex2jax_process"},
            "output": {"displayOverflow": "linebreak"},
        }
        assert 'mjx-container[display="true"] { overflow-x: auto; overflow-y: hidden; }' in head
        assert 'window.addEventListener("resize"' in head
        assert "MathJax.startup.document.rerenderPromise(MathJax._.core.MathItem.STATE.METRICS);" in head
        assert head.index("window.MathJax") < head.index(mathjax)

    def test_the_archive_runtime_defines_the_class_the_render_names(self):
        assert f"window.{RUNTIME_CLASS} = {{v1: v1}};" in self.shared.files[PAGE_SCRIPTS[-1]].decode()


class ArchiveTest(SimpleTestCase):
    """
    ``Archive`` hashes its members and zips them deterministically.
    """
    files = {"index.html": b"page", "assets/a.js": b"a();"}

    def test_the_content_hash_covers_the_member_names_and_bytes_and_builds_no_zip(self):
        with mock.patch.object(zipfile, "ZipFile", side_effect=AssertionError("a ZIP was built")):
            hashes = [
                Archive(files).content_hash for files in (
                    self.files, dict(reversed(self.files.items())),
                    {"index.html": b"page", "assets/b.js": b"a();"}, {"index.html": b"page", "assets/a.js": b"b();"},
                )
            ]

        assert hashes[0] == hashes[1]
        assert len(set(hashes)) == 3

    def test_the_zip_has_the_members_sorted_with_fixed_times_and_permissions_and_compressed_by_format(self):
        files = {"assets/a.png": PNG, "assets/a.js": b"a();"}
        archive = Archive(files)

        with zipfile.ZipFile(io.BytesIO(archive.to_zip())) as zipped:
            members = [
                (info.filename, info.date_time, info.external_attr >> 16, info.compress_type, zipped.read(info))
                for info in zipped.infolist()
            ]

        assert members == [
            ("assets/a.js", (1980, 1, 1, 0, 0, 0), 0o644, zipfile.ZIP_DEFLATED, b"a();"),
            ("assets/a.png", (1980, 1, 1, 0, 0, 0), 0o644, zipfile.ZIP_STORED, PNG),
        ]
        assert Archive(dict(reversed(files.items()))).to_zip() == archive.to_zip()
