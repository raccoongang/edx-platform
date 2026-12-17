"""
The files of one block's archive, collected from its rendered fragment.

A file is read from the course's contentstore, the platform's static files or a block's package and never fetched: a
reference to another host stays as it is and is recorded. Every file is stored as ``assets/<content hash>.<extension>``
and the references to it are rewritten to that name.
"""
import hashlib
import mimetypes
import os
import posixpath
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import staticfiles_storage
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import AssetKey, CourseKey
from web_fragments.fragment import Fragment
from xblock.core import XBlock
from xblock.exceptions import DisallowedFileError
from xblock.plugin import AmbiguousPluginError, PluginMissingError

from openedx.core.lib.xblock_pipeline.finder import XBlockPipelineFinder
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.util.sandboxing import course_code_library_asset_name

from .rendering import lms_root_url

#: Why a reference was left out of an archive.
EXTERNAL = "external"
NOT_FOUND = "not-found"
TOO_LARGE = "too-large"
ARCHIVE_FULL = "archive-full"
OTHER_COURSE = "other-course"
CODE_LIBRARY = "code-library"
#: A reference relative to the page, which has no counterpart in the archive, or one that cannot be read.
UNRESOLVED = "unresolved"

_ASSETS = "assets/"
_URL_ATTRIBUTES = ("src", "href", "poster", "data", "data-src")
#: Tags whose references are links to pages, never recorded as missing files.
_LINK_TAGS = ("a", "area")
#: Schemes of references that name no file, left alone without a record.
_LEFT_ALONE = ("data", "blob", "javascript", "mailto", "tel", "about")
_COURSE_ASSET_URLS = ("/asset-v1:", "/c4x/")
#: The path of the platform's resource view, one form of ``runtime.local_resource_url``.
_RESOURCE_VIEW = "/xblock/resource/"
#: The URL of a ``srcset`` candidate: whitespace ends it, and the commas before that separate it from the next one.
_SRCSET_URL = re.compile(r"(?P<head>(?:^|,)\s*)(?P<url>[^\s,]\S*(?<!,))")
#: A stylesheet reference, ``url(...)`` or ``@import "..."``: a quoted one ends at its quote, another at ``)``.
_CSS_URL = re.compile(
    r"""(?P<head>(?:url\(|@import)\s*(?P<quote>['"])?)(?P<url>(?(quote)(?:(?!(?P=quote)).)*|[^\s()'"]+))"""
    r"""(?=(?(quote)(?P=quote)|\s*\)))""",
    re.IGNORECASE,
)
_PLAIN_EXTENSION = re.compile(r"\.[a-zA-Z0-9]{1,8}")


class AssetCollector:
    """
    Collects the files of one archive of a course and rewrites the references to them.

    Course files are capped in size, each file and all of them in the archive; the platform's static files and block
    resources are not. A reference to a course file left out becomes its URL on the LMS of the course's site.

    Attributes:
        files: the archive's files by member name.
        skipped: the references left out, as ``{"url": ..., "reason": ...}``, the form of
            ``OfflineArchive.skipped_assets``.
    """

    def __init__(self, course_key: CourseKey, *, max_file_size: int, max_archive_size: int):
        self.course_key = course_key
        self.max_file_size = max_file_size
        self._room = max_archive_size  # what course files may still add to the archive
        self.files: dict[str, bytes] = {}
        self.skipped: list[dict] = []
        self._lms_root = lms_root_url(self.course_key)
        self._members: dict[str | AssetKey, str | None] = {}  # by URL, and by course asset for its other URLs
        self._linked: set[str] = set()  # the LMS URLs of the course files left out

    def lookup_asset_url(self, _block: XBlock, path: str) -> str | None:
        """
        Collect the file of the reference ``/static/<path>``: the render's ``lookup_asset_url``.

        Returns:
            The file's member name, its URL on the LMS when it is a course file left out, or None to leave it alone.
        """
        return self._rewrite(f"/static/{path}")

    def collect(self, fragment: Fragment) -> Fragment:
        """
        Collect the files ``fragment`` references and return it with the references rewritten to them.
        """
        pods = fragment.to_dict()
        pods["content"] = self._rewrite_html(pods["content"])
        pods["resources"] = [self._rewrite_resource(resource) for resource in pods["resources"]]

        return Fragment.from_dict(pods)

    def _rewrite_resource(self, resource: dict) -> dict:
        """
        Rewrite a URL resource, or the references of a stylesheet given as text.
        """
        if resource["kind"] == "url":
            return {**resource, "data": self._rewrite(resource["data"]) or resource["data"]}

        if resource["mimetype"] == "text/css":
            return {**resource, "data": self._rewrite_urls(resource["data"], _CSS_URL)}

        return resource

    def _rewrite_html(self, html: str) -> str:
        """
        Rewrite the references in the URL attributes, ``srcset`` lists and inline CSS of ``html``.

        Markup in other attributes, which a block's script inserts (the problem's ``data-content``), is not parsed.
        """
        soup = BeautifulSoup(html, "html.parser")

        for tag in soup.find_all(True):
            for name in _URL_ATTRIBUTES:
                if isinstance(value := tag.get(name), str):
                    tag[name] = self._rewrite(value, link=tag.name in _LINK_TAGS) or value

            if isinstance(srcset := tag.get("srcset"), str):
                tag["srcset"] = self._rewrite_urls(srcset, _SRCSET_URL)

            if isinstance(style := tag.get("style"), str):
                tag["style"] = self._rewrite_urls(style, _CSS_URL)

            if tag.name == "style" and tag.string:
                tag.string = self._rewrite_urls(tag.string, _CSS_URL)

        return str(soup)

    def _rewrite_urls(self, text: str, pattern: re.Pattern, base: str = "") -> str:
        """
        Rewrite the references ``pattern`` finds in ``text``, relative to ``base``, a collected stylesheet's URL.

        A collected stylesheet is in ``assets/`` with the files it references, so it names them without the folder.
        """
        def rewrite(match: re.Match) -> str:
            if (rewritten := self._rewrite(match["url"], base=base)) is None:
                return match[0]
            return match["head"] + (rewritten.removeprefix(_ASSETS) if base else rewritten)

        return pattern.sub(rewrite, text)

    def _rewrite(self, ref: str, *, link: bool = False, base: str = "") -> str | None:
        """
        Return what the reference ``ref`` becomes in the archive, collecting its file, or None to leave it alone.

        A root-relative reference to anything but a file, or to a course file left out, becomes an absolute URL on the
        LMS of the course's site; a malformed one, or one naming another file no file system holds, is left alone and
        recorded.

        Arguments:
            link: whether ``ref`` links to a page, which is never recorded as missing.
            base: the URL ``ref`` is relative to, a collected stylesheet's; empty for the page.
        """
        try:
            parts = urlsplit(ref)
            if parts.scheme in _LEFT_ALONE or not (parts.netloc or parts.path) or parts.path in self.files:
                return None  # names no file, or is a member already
            if ref.partition("#")[0] in self._linked:
                return None  # a course file left out, already linked to on the LMS

            resolved = urljoin(base, ref)
            parts = urlsplit(resolved)
        except ValueError:  # malformed
            self._skip(ref, UNRESOLVED)
            return None

        url = urlunsplit(parts._replace(query="", fragment=""))

        if _static_name(url) is not None or url.startswith((_RESOURCE_VIEW, *_COURSE_ASSET_URLS)):
            rewritten = self._once(url, self._collect_file, url)
            return rewritten and rewritten + (f"#{parts.fragment}" if parts.fragment else "")

        if parts.scheme or parts.netloc:
            rewritten, reason = None, EXTERNAL
        elif url.startswith("/"):
            resolved = self._lms_root + resolved  # recorded as the absolute URL it becomes
            rewritten, reason = resolved, EXTERNAL
        else:
            rewritten, reason = None, UNRESOLVED

        if not link:
            self._skip(resolved, reason)

        return rewritten

    def _collect_file(self, url: str) -> str | None:
        """
        Collect the file behind ``url`` and return its member name, or what a reference to it becomes if it is left out.

        A static URL names a platform static file, else a course asset: the order in which the LMS resolves ``/static/``
        references.
        """
        if url.startswith(_RESOURCE_VIEW):
            block_type, _, uri = url.removeprefix(_RESOURCE_VIEW).partition("/")
            return self._block_resource(url, block_type, uri)

        if (name := _static_name(url)) is None:
            return self._course_asset(url, url)

        if (path := _normalised(unquote(name))) and (data := read_static(path)) is not None:
            return self._store(url, data, _extension(path))

        return self._course_asset(name, url)

    def _block_resource(self, url: str, block_type: str, uri: str) -> str | None:
        """
        Collect a resource of the block type as the platform's resource view reads it: from the block's package, public
        files only.
        """
        uri = _normalised(unquote(uri)) or ""
        try:
            with XBlock.load_class(block_type).open_local_resource(uri) as file:
                data = file.read()
        except (PluginMissingError, AmbiguousPluginError, DisallowedFileError, OSError):
            return self._skip(url, NOT_FOUND)

        return self._store(url, data, _extension(uri))

    def _course_asset(self, path: str, url: str) -> str | None:
        """
        Collect the course's asset ``path``, a name or an asset URL, under the size caps.
        """
        try:
            key = StaticContent.get_asset_key_from_path(self.course_key, path.replace("+block/", "+block@", 1))
        except InvalidKeyError:
            return self._skip(url, NOT_FOUND)

        return self._once(key, self._read_course_asset, key, url)

    def _read_course_asset(self, key: AssetKey, url: str) -> str | None:
        """
        Collect the asset ``key`` when it is one of the course's files that may be, else link to it on the LMS.
        """
        if key.course_key != self.course_key:
            return self._leave_out(key, url, OTHER_COURSE)

        if key.block_id == course_code_library_asset_name():
            return self._leave_out(key, url, CODE_LIBRARY)

        if (content := contentstore().find(key, throw_on_not_found=False, as_stream=True)) is None:
            # a name with whitespace may be a srcset list the render's lookup was handed whole: left to the DOM pass
            return self._skip(url, NOT_FOUND) if re.search(r"\s", url) else self._leave_out(key, url, NOT_FOUND)

        if content.length > self.max_file_size:
            return self._leave_out(key, url, TOO_LARGE)

        data = content.copy_to_in_mem().data

        return self._store(url, data, _extension(key.block_id, content.content_type), asset=key)

    def _store(self, url: str, data: bytes, extension: str, *, asset: AssetKey | None = None) -> str:
        """
        Add the file read from ``url`` to the archive, a stylesheet with its references rewritten; return its name.

        A course file (``asset``) that would take the archive over its size cap is left out and linked to on the LMS.
        """
        if extension == "css":
            css = self._rewrite_urls(data.decode(errors="surrogateescape"), _CSS_URL, base=url)
            data = css.encode(errors="surrogateescape")

        member = f"{_ASSETS}{hashlib.sha256(data).hexdigest()}.{extension}"

        if asset is not None and member not in self.files:
            if len(data) > self._room:
                return self._leave_out(asset, url, ARCHIVE_FULL)

            self._room -= len(data)

        self.files[member] = data

        return member

    def _once(self, key: str | AssetKey, collect: Callable[..., str | None], *args) -> str | None:
        """
        Return ``collect(*args)``, called once for ``key``: None while it runs, for a stylesheet that names itself.
        """
        if key not in self._members:
            self._members[key] = None
            self._members[key] = collect(*args)

        return self._members[key]

    def _leave_out(self, key: AssetKey, url: str, reason: str) -> str:
        """
        Record the course file ``key`` left out for ``reason``; return its asset URL on the LMS, as the LMS page has it.
        """
        self._skip(url, reason)
        linked = self._lms_root + StaticContent.serialize_asset_key_with_slash(key).replace("+block@", "+block/", 1)
        self._linked.add(linked)

        return linked

    def _skip(self, url: str, reason: str) -> None:
        """
        Record that ``url`` was left out for ``reason``, once.
        """
        if (record := {"url": url, "reason": reason}) not in self.skipped:
            self.skipped.append(record)


def _static_name(url: str) -> str | None:
    """
    Return the name ``url`` gives under the static files' URL or ``/static/``, or None when it is under neither.
    """
    for prefix in (settings.STATIC_URL, "/static/"):
        if url.startswith(prefix):
            return url.removeprefix(prefix)

    return None


def read_static(path: str) -> bytes | None:
    """
    Return the platform's static file ``path``, found by the staticfiles finders or in the collected static files.

    The XBlock pipeline finder is left out: it finds any file of a block's package, not only its public ones.
    """
    for finder in finders.get_finders():
        if not isinstance(finder, XBlockPipelineFinder) and (found := finder.find(path)) and os.path.isfile(found):
            return Path(found).read_bytes()

    try:
        with staticfiles_storage.open(path) as file:
            return file.read()
    except (OSError, ValueError):  # no such file, a directory, or a name no file system holds (a NUL)
        return None


def _normalised(path: str) -> str | None:
    """
    Return ``path`` normalised, or None when it is absolute or leaves its root.
    """
    path = posixpath.normpath(path)

    return None if path.startswith("/") or path.partition("/")[0] == ".." else path


def _extension(name: str, content_type: str | None = None) -> str:
    """
    Return a plain extension for a file: the one of ``name``, else one for ``content_type``, else ``bin``.
    """
    for extension in (posixpath.splitext(name)[1], mimetypes.guess_extension(content_type or "") or ""):
        if _PLAIN_EXTENSION.fullmatch(extension):
            return extension[1:].lower()

    return "bin"
