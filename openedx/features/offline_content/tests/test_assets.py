"""
Tests of the collection of the files of a block's archive.
"""
import hashlib
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import override_settings
from web_fragments.fragment import Fragment
from xblock.core import XBlock

from openedx.core.djangoapps.site_configuration.tests.factories import SiteConfigurationFactory
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory

from ..assets import (
    ARCHIVE_FULL,
    CODE_LIBRARY,
    EXTERNAL,
    NOT_FOUND,
    OTHER_COURSE,
    TOO_LARGE,
    UNRESOLVED,
    AssetCollector,
)

PNG = b"\x89PNG\r\n\x1a\n"
#: The size caps of the tests' collector: a course file and the whole archive.
MAX_FILE, MAX_ARCHIVE = 200, 300


def member(data: bytes, extension: str) -> str:
    """
    The member name of ``data`` in an archive.
    """
    return f"assets/{hashlib.sha256(data).hexdigest()}.{extension}"


def skipped(url: str, reason: str) -> dict:
    """
    The record of a reference left out.
    """
    return {"url": url, "reason": reason}


def online(url: str) -> str:
    """
    The URL on the tests' LMS of the course file whose asset URL is ``url``, as the LMS page has it.
    """
    return settings.LMS_ROOT_URL + url.replace("+block@", "+block/")


class PackageBlock(XBlock):
    """
    A block whose package files are in a directory of the test.
    """


with_package_block = XBlock.register_temp_plugin(PackageBlock, "package_block")


class AssetCollectorTest(ModuleStoreTestCase):
    """
    ``AssetCollector`` collects the files a rendered fragment references and rewrites the references to them.
    """

    def setUp(self):
        super().setUp()
        self.course_key = CourseFactory.create().id
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.static, self.collected, self.package = directory / "static", directory / "collected", directory / "package"
        self.enterContext(override_settings(STATICFILES_DIRS=[str(self.static)], STATIC_ROOT=str(self.collected)))
        self.enterContext(mock.patch.object(PackageBlock, "resources_dir", str(self.package)))
        self.collector = AssetCollector(self.course_key, max_file_size=MAX_FILE, max_archive_size=MAX_ARCHIVE)

    def asset(self, name, data, course_key=None, content_type="image/png", locked=False):
        """
        Save a file in the contentstore of the test course, or of ``course_key``; return its URL.
        """
        key = StaticContent.compute_location(course_key or self.course_key, name)
        contentstore().save(StaticContent(key, name, content_type, data, locked=locked))
        return f"/{key}"

    @staticmethod
    def write(directory, name, data):
        """
        Write the file ``name`` under ``directory``.
        """
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(data)

    def body(self, html):
        """
        ``html`` after the DOM pass of the collector.
        """
        return self.collector.collect(Fragment(html)).content

    def test_a_course_file_is_collected_once_under_every_form_of_its_url(self):
        url = self.asset("pic.png", PNG)
        missing = f"/{StaticContent.compute_location(self.course_key, 'gone.png')}"

        found = self.collector.lookup_asset_url(None, "pic.png")
        body = self.body(
            f'<img src="/static/pic.png"/><img src="{url}"/><img src="{url.replace("block@", "block/")}"/>'
            f'<img src="/static/gone.png"/><img src="{missing}"/>'
        )

        assert found == member(PNG, "png")
        assert body.startswith(f'<img src="{found}"/>' * 3)
        assert self.collector.files == {found: PNG}
        assert self.collector.skipped == [skipped("/static/gone.png", NOT_FOUND)]

    def test_course_files_are_collected_from_the_course_under_the_caps_and_the_rest_linked_to_on_the_lms(self):
        other = CourseFactory.create().id
        theirs, their_font = self.asset("theirs.png", PNG, other), self.asset("theirs.woff", b"f", other)
        self.asset("course.css", f"p {{ background: url({their_font}) }}".encode(), content_type="text/css")
        self.asset("locked.png", b"locked", locked=True)
        code = self.asset("python_lib.zip", b"PK", content_type="application/zip")
        big = self.asset("big.png", b"b" * (MAX_FILE + 1))
        self.asset("first.png", b"1" * 150)
        second = self.asset("second.png", b"2" * 150)
        self.asset("same.png", b"1" * 150)  # in the archive already, as first.png
        none = f"/{StaticContent.compute_location(self.course_key, 'none.png')}"
        self.write(self.static, "offline/platform.js", b"p" * MAX_ARCHIVE)  # not a course file: not counted
        c4x = f"/c4x/{self.course_key.org}/{self.course_key.course}/asset/locked.png"  # a course without a run

        self.body('<script src="/static/offline/platform.js"></script>')
        looked_up = [
            self.collector.lookup_asset_url(None, path)
            for path in ("course.css", "locked.png", "big.png#t=1", "first.png", "second.png", "same.png", "none.png")
        ]
        body = self.body(  # the DOM pass meets what the render's lookup gave too
            f'<img src="/static{theirs}"/><img src="{c4x}"/><a href="{code}">code</a><img src="{looked_up[2]}"/>'
        )

        stylesheet, first = f"p {{ background: url({online(their_font)}) }}".encode(), member(b"1" * 150, "png")
        assert set(self.collector.files) == {
            member(b"p" * MAX_ARCHIVE, "js"), member(stylesheet, "css"), member(b"locked", "png"), first,
        }
        assert looked_up == [
            member(stylesheet, "css"), member(b"locked", "png"), f"{online(big)}#t=1", first, online(second), first,
            online(none),
        ]
        assert body == (
            f'<img src="{online(theirs)}"/><img src="{online(c4x)}"/><a href="{online(code)}">code</a>'
            f'<img src="{online(big)}#t=1"/>'
        )
        assert self.collector.skipped == [
            skipped(their_font, OTHER_COURSE),
            skipped("/static/big.png", TOO_LARGE),
            skipped("/static/second.png", ARCHIVE_FULL),
            skipped("/static/none.png", NOT_FOUND),
            skipped(f"/static{theirs}", OTHER_COURSE),
            skipped(c4x, OTHER_COURSE),
            skipped(code, CODE_LIBRARY),
        ]

    @with_package_block
    def test_platform_files_and_block_resources_are_collected_without_caps(self):
        big, block, hashed = b"x" * (MAX_ARCHIVE + 1), b"block();", "xblock/resources/blocks/public/block.0a1b2c3d.js"
        self.write(self.static, "offline/big.js", big)
        self.write(self.collected, "offline/collected.js", b"collected();")
        self.write(self.collected, hashed, b"hashed();")  # local_resource_url's name, with the manifest storage
        self.write(self.package, "public/block.js", block)
        self.write(self.package, "private.js", b"private();")
        not_collected = (
            "/xblock/resource/package_block/private.js", "/xblock/resource/package_block/public/none.js",
            "/xblock/resource/no_such_block/public/block.js",
            "/static/private.js", "/static/offline/",  # a file of the block's package, not a public one; a directory
        )
        fragment = Fragment()
        for url in ("/static/offline/big.js", "/static/offline/collected.js", f"/static/{hashed}",
                    "/xblock/resource/package_block/public/js/../block.js", *not_collected):
            fragment.add_javascript_url(url)

        resources = self.collector.collect(fragment).resources

        # A /static/ name that is no platform file is a course file, as to the LMS
        missing = [f"/{StaticContent.compute_location(self.course_key, name)}" for name in ("private.js", "offline/")]
        assert [resource.data for resource in resources] == [
            member(big, "js"), member(b"collected();", "js"), member(b"hashed();", "js"), member(block, "js"),
            *not_collected[:3], *map(online, missing),
        ]
        assert self.collector.skipped == [skipped(url, NOT_FOUND) for url in not_collected]

    def test_a_static_url_under_a_static_base_of_another_host_is_collected(self):
        self.write(self.static, "offline/a.js", b"a();")

        with override_settings(STATIC_URL="https://static.example.com/static/"):
            body = self.body('<script src="https://static.example.com/static/offline/a.js"></script>'
                             '<script src="/static/offline/a.js"></script>')

        assert body == f'<script src="{member(b"a();", "js")}"></script>' * 2

    @with_package_block
    def test_paths_are_normalised_and_refused_when_they_leave_their_root_or_are_malformed(self):
        self.write(self.static, "offline/a b.js", b"a();")
        refused = (
            "/static/../outside.js", "/static//etc/hosts", "/static/offline/%2E%2E/%2E%2E/outside.js", "/static/",
            "/xblock/resource/package_block/public/../../outside.js", "/static/%00",
        )
        malformed = ("http://[example.com]/x.js",)
        urls = ("/static/offline/x/../a%20b.js?v=2", *refused, *malformed)

        body = self.body("".join(f'<script src="{url}"></script>' for url in urls))

        assert body.startswith(f'<script src="{member(b"a();", "js")}"></script>')
        assert self.collector.skipped == (
            [skipped(url, NOT_FOUND) for url in refused] + [skipped(url, UNRESOLVED) for url in malformed]
        )

    def test_the_lookup_leaves_a_srcset_list_it_is_handed_whole_to_the_dom_pass(self):
        self.asset("pic.png", PNG)

        assert self.collector.lookup_asset_url(None, "pic.png 1x, /static/pic.png 2x") is None

    def test_a_member_is_named_by_its_content_hash_and_a_plain_extension(self):
        cases = [
            ("photo.PNG", "image/png", b"1", "png"),
            ("photo", "image/jpeg", b"2", "jpg"),
            ("notes.long-ext", "application/pdf", b"3", "pdf"),
            ("blob", "application/x-unknown", b"4", "bin"),
        ]

        for name, content_type, data, extension in cases:
            with self.subTest(name=name, content_type=content_type):
                self.asset(name, data, content_type=content_type)

                assert self.collector.lookup_asset_url(None, name) == member(data, extension)

    def test_the_dom_pass_rewrites_references_and_records_what_stays_out(self):
        SiteConfigurationFactory.create(site_values={
            "course_org_filter": self.course_key.org, "LMS_ROOT_URL": "https://learn.example.org",
        })
        self.collector = AssetCollector(self.course_key, max_file_size=MAX_FILE, max_archive_size=MAX_ARCHIVE)
        self.write(self.static, "offline/a.png", PNG)
        png, lms = member(PNG, "png"), "https://learn.example.org"
        rewritten = [
            '<img src="/static/offline/a.png" srcset="data:image/png;base64,AA 1x, /static/offline/a.png 2x"/>',
            '<img srcset="/static/offline/a.png, /static/offline/a.png 2x"/>',  # a comma after a URL ends it
            '<video poster="/static/offline/a.png"></video><object data="/static/offline/a.png"></object>',
            '<div data-src="/static/offline/a.png"></div><a href="/static/offline/a.png#page=2">file</a>',
            '<a href="/courses/c/jump_to_id/u">unit</a><img src="/media/b.png"/>',
        ]
        left = [
            f'<img src="{png}"/><a href="#top">top</a><a href="mailto:a@example.com">mail</a><a href="tel:1">tel</a>',
            '<img src="data:image/png;base64,AA"/><img src="blob:x"/><a href="javascript:void(0)">js</a>',
            '<svg><use href="#icon"></use></svg><iframe src="about:blank"></iframe>',
            '<a href="https://example.com/page">page</a><a href="page.html">page</a>',
            '<area href="https://example.com/a"/><iframe src="https://video.example.com/1"></iframe>',
            '<img src="https://cdn.example.com/c.png"/><img src="https://cdn.example.com/c.png"/>',
            '<img src="//cdn.example.com/d.png"/>',
            '<img src="relative.png"/><div data-content="&lt;img src=\'/media/d.png\'&gt;"></div>',
        ]

        body = self.body("".join(rewritten + left))

        expected = "".join(rewritten).replace("/static/offline/a.png", png).replace('="/', f'="{lms}/')
        assert body == expected + "".join(left)
        assert self.collector.skipped == [
            skipped(f"{lms}/media/b.png", EXTERNAL),
            skipped("https://video.example.com/1", EXTERNAL),
            skipped("https://cdn.example.com/c.png", EXTERNAL),
            skipped("//cdn.example.com/d.png", EXTERNAL),
            skipped("relative.png", UNRESOLVED),
        ]

    def test_css_references_are_rewritten_in_stylesheets_and_inline_css(self):
        self.write(self.static, "offline/img/bg.png", PNG)
        self.write(self.static, "offline/img/a (1).png", b"a (1)")
        self.write(self.static, "offline/css/base.css", b"q {}")
        self.write(self.static, "offline/css/block.css", (
            b'/* caf\xe9 */\n@import "base.css";\n@import url("https://fonts.example.com/css?family=A");\n'
            b"p { background: url( '../img/bg.png' ) } i { mask: url(#m) } b { background: url(block.css) }\n"
            b's { background: url("../img/a (1).png") }'
        ))
        fragment = Fragment(
            '<p style="background: url(/static/offline/img/bg.png)"></p>'
            '<style>p > a { background: url("/static/offline/img/bg.png") }</style><style></style>'
        )
        fragment.add_css_url("/static/offline/css/block.css")
        fragment.add_css("u { background: URL(/static/offline/img/bg.png) }")

        collected = self.collector.collect(fragment)

        bg, base, paren = member(PNG, "png"), member(b"q {}", "css"), member(b"a (1)", "png")
        stylesheet = b"/* caf\xe9 */\n" + (  # not UTF-8, kept byte for byte
            f'@import "{base.removeprefix("assets/")}";\n@import url("https://fonts.example.com/css?family=A");\n'
            f"p {{ background: url( '{bg.removeprefix('assets/')}' ) }} i {{ mask: url(#m) }} "
            "b { background: url(block.css) }\n"  # a stylesheet that names itself keeps that reference
            f's {{ background: url("{paren.removeprefix("assets/")}") }}'
        ).encode()
        assert [resource.data for resource in collected.resources] == [
            member(stylesheet, "css"), f"u {{ background: URL({bg}) }}",
        ]
        assert self.collector.files[member(stylesheet, "css")] == stylesheet
        assert collected.content == (
            f'<p style="background: url({bg})"></p><style>p > a {{ background: url("{bg}") }}</style><style></style>'
        )
        assert self.collector.skipped == [skipped("https://fonts.example.com/css?family=A", EXTERNAL)]

    def test_the_fragment_keeps_its_initialisation(self):
        fragment = Fragment("<p></p>")
        fragment.initialize_js("BlockInit", {"key": "value"})
        fragment.js_init_version = 2

        collected = self.collector.collect(fragment)

        assert (collected.js_init_fn, collected.js_init_version, collected.json_init_args) == (
            "BlockInit", 2, {"key": "value"},
        )
