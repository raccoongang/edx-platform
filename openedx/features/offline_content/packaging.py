"""
The archives of offline content: a block's, and the shared archive of the platform's scripts its page loads.

A block's archive is ``index.html`` with the files it references in ``assets/``. The applications unpack the shared
archive as ``shared/<id>/`` beside the folders of the block archives, its id being the hash of its content, so a page
loads the platform's scripts from ``../shared/<id>/``. The same members give the same archive, byte for byte.
"""
import hashlib
import io
import json
import re
import zipfile
from functools import cached_property, lru_cache
from html import escape

from attrs import frozen
from django.conf import settings
from web_fragments.fragment import Fragment

from openedx.core.djangoapps.lang_pref.api import get_closest_released_language, released_languages

from .assets import AssetCollector, read_static
from .rendering import Rendering

INDEX = "index.html"
#: The scripts every page loads from the shared archive, in order, after the translation catalogue of its language:
#: jQuery, the LMS page globals that block scripts expect, what the XBlock core needs to find blocks, the XBlock core
#: and runtime, and the archive runtime.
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
#: The JavaScript translation catalogue of a language, which defines ``gettext`` and ``ngettext``.
CATALOGUE = "js/i18n/{}/djangojs.js"
#: MathJax as one file that loads nothing at run time, built from ``mathjax/`` when the platform's npm packages are
#: installed. A page whose content has math loads it.
MATHJAX = "common/js/vendor/mathjax/offline-mathjax.js"
#: The delimiters of math in course content by MathJax input, as ``common/templates/mathjax_include.html`` configures
#: them (AsciiMath's are MathJax's default).
MATH_DELIMITERS = {
    "tex": {
        "inlineMath": (("\\(", "\\)"), ("[mathjaxinline]", "[/mathjaxinline]")),
        "displayMath": (("\\[", "\\]"), ("[mathjax]", "[/mathjax]")),
    },
    "asciimath": {"delimiters": (("`", "`"),)},
}

_CSS, _JAVASCRIPT = "text/css", "application/javascript"
#: The extensions of members in formats compressed already: images, audio, video, fonts and archives, Office
#: documents among them.
_COMPRESSED = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "avif",
    "mp3", "m4a", "aac", "ogg", "oga", "opus", "flac",
    "mp4", "m4v", "mov", "webm", "ogv",
    "woff", "woff2",
    "zip", "gz", "tgz", "bz2", "xz", "7z", "docx", "xlsx", "pptx",
})
#: What MathJax typesets: an opening and then a closing delimiter of one pair, or a TeX environment.
_MATH = (*(pair for jax in MATH_DELIMITERS.values() for kind in jax.values() for pair in kind), ("\\begin{", "\\end{"))
#: The start of a comment, or of an element whose text MathJax does not typeset, in markup the collector wrote.
_NOT_TYPESET = re.compile(r"<!--|<(pre|code|script)[\s>]")
#: What a page with math has before MathJax: the LMS's configuration for course content, and displayed math broken at
#: the screen's width and typeset again when the width changes, as the LMS does; what cannot break scrolls sideways.
_MATHJAX_CONFIGURATION = "".join((
    """<style>
mjx-container[display="true"] { overflow-x: auto; overflow-y: hidden; }
</style>
<script>
window.MathJax = """,
    json.dumps({
        **MATH_DELIMITERS,
        "options": {"ignoreHtmlClass": "tex2jax_ignore", "processHtmlClass": "tex2jax_process"},
        "output": {"displayOverflow": "linebreak"},
    }),
    """;
(function () {
  var width = document.documentElement.clientWidth, timer;
  window.addEventListener("resize", function () {
    clearTimeout(timer);
    timer = setTimeout(function () {
      if (document.documentElement.clientWidth !== width) {
        width = document.documentElement.clientWidth;
        MathJax.startup.document.rerenderPromise(MathJax._.core.MathItem.STATE.METRICS);
      }
    }, 1000);
  });
})();
</script>""",
))

_PAGE = """<!DOCTYPE html>
<html lang="{language}" dir="{direction}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
{head}
</head>
<body>
{body}
{foot}
<script>XBlock.initializeBlocks(document.body);</script>
</body>
</html>
"""


class MissingPlatformFile(Exception):
    """
    A file of the shared archive is not among the platform's static files: a defect of the deployment.
    """


@frozen
class Archive:
    """
    The members of an archive; its ZIP is built only when asked for.

    Attributes:
        files: the members by name.
    """
    files: dict[str, bytes]

    @cached_property
    def content_hash(self) -> str:
        """
        The hash of the member names and bytes, the id of a shared archive.

        The ZIP container is not hashed, so a different compressor does not change it.
        """
        members = {name: hashlib.sha256(data).hexdigest() for name, data in self.files.items()}

        return hashlib.sha256(json.dumps(members, sort_keys=True).encode()).hexdigest()

    def to_zip(self) -> bytes:
        """
        Return the ZIP of the members, sorted and with fixed times and permissions: the same members, the same bytes.

        A member in a compressed format is stored, the others deflated.
        """
        buffer = io.BytesIO()

        with zipfile.ZipFile(buffer, "w") as archive:
            for name in sorted(self.files):
                info = zipfile.ZipInfo(name)  # dated 1980-01-01 00:00, never now
                compressed = name.rpartition(".")[2] in _COMPRESSED
                info.compress_type = zipfile.ZIP_STORED if compressed else zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, self.files[name])

        return buffer.getvalue()


def build_shared_archive() -> Archive:
    """
    Return the shared archive: the page scripts, MathJax and the translation catalogues of the languages the platform
    offers.

    Those are its released languages and the language a page falls back to. The files are read like the platform's
    static files of a block's archive and keep their static names. The archive is built once per process for the
    languages it has, and again when they change.

    Raises:
        MissingPlatformFile: when a file is not among the platform's static files.
    """
    languages = frozenset({language.code for language in released_languages()} | {_default_language()})

    return _build_shared_archive(languages)


@lru_cache(maxsize=1)
def _build_shared_archive(languages: frozenset[str]) -> Archive:
    """
    Build the shared archive with the catalogues of ``languages``. The cache keeps the last one built.
    """
    files = {}

    for name in (*PAGE_SCRIPTS, MATHJAX, *map(CATALOGUE.format, sorted(languages))):
        if (data := read_static(name)) is None:
            raise MissingPlatformFile(name)
        files[name] = data

    return Archive(files)


def build_archive(rendering: Rendering, collector: AssetCollector, shared: Archive) -> Archive:
    """
    Build the archive of a rendered block with ``collector``, which collected the files of its render.

    The page is laid out like the LMS's block page. Its head has the shared archive's scripts, the block's resources
    placed in the head and the course's custom CSS; its body the block, the block's resources placed at the foot, the
    course's custom JavaScript and the initialisation of the blocks. It loads the translation catalogue of the released
    language closest to the block's, else of the language a page falls back to, and MathJax when the block has math. A
    resource the page cannot use is left out: a file that was not collected, or a type that is neither CSS nor
    JavaScript.
    """
    course = Fragment()

    for url in rendering.course_wide_css:
        course.add_css_url(url)

    for url in rendering.course_wide_js:
        course.add_javascript_url(url)

    block = collector.collect(rendering.fragment)

    resources = [
        resource for resource in (*block.resources, *collector.collect(course).resources)
        if resource.mimetype in (_CSS, _JAVASCRIPT)
        and (resource.kind == "text" or resource.data.partition("#")[0] in collector.files)
    ]

    catalogue = CATALOGUE.format(get_closest_released_language(rendering.language) or _default_language())
    root = f"../shared/{shared.content_hash}"
    platform = [f'<script src="{root}/{name}"></script>' for name in (catalogue, *PAGE_SCRIPTS)]

    if _has_math(block.content):
        platform += [_MATHJAX_CONFIGURATION, f'<script src="{root}/{MATHJAX}"></script>']

    page = _PAGE.format(
        language=escape(rendering.language),
        direction=_direction(rendering.language),
        title=escape(rendering.display_name),
        head="\n".join(
            [*platform, *(Fragment.resource_to_html(each) for each in resources if each.placement == "head")]
        ),
        body=block.content,
        foot="\n".join(Fragment.resource_to_html(each) for each in resources if each.placement == "foot"),
    )

    return Archive({INDEX: page.encode(), **collector.files})


def _default_language() -> str:
    """
    Return the language whose catalogue a page falls back to: the released one closest to the default language.
    """
    return get_closest_released_language(settings.LANGUAGE_CODE) or settings.LANGUAGE_CODE


def _has_math(markup: str) -> bool:
    """
    Return whether ``markup`` has math outside comments and the elements MathJax does not typeset.

    The markup is searched as text, so math in an attribute that a block's script inserts counts. A comment or element
    that is not closed is kept; a closer found missing is not searched for again, which keeps the search linear.
    """
    kept, cursor, position, missing = [], 0, 0, set()

    while start := _NOT_TYPESET.search(markup, position):
        closer = f"</{start[1]}>" if start[1] else "-->"
        end = -1 if closer in missing else markup.find(closer, start.end())

        if end < 0:  # no closer after it, nor after any later start
            missing.add(closer)
            position = start.start() + 1
        else:
            kept.append(markup[cursor:start.start()])
            cursor = position = end + len(closer)

    text = "".join(kept) + markup[cursor:]

    return any(closing in text.partition(opening)[2] for opening, closing in _MATH)


def _direction(language: str) -> str:
    """
    Return the direction of the text of ``language``, ``rtl`` or ``ltr``.
    """
    return "rtl" if language.split("-")[0] in settings.LANGUAGES_BIDI else "ltr"
