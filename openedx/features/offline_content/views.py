"""
The endpoints the mobile applications download the offline archives from, routed in the LMS only.

Every refusal is a 404 that does not say why.
"""
from django.core.files.storage import FileSystemStorage
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.utils.cache import add_never_cache_headers
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import UsageKey
from rest_framework.decorators import api_view

from openedx.core.lib.api.view_utils import view_auth_classes

from . import api
from .access import blocks_user_may_open
from .storage import get_archive_storage
from .toggles import is_offline_content_enabled


@api_view(["GET"])
@view_auth_classes()
def archive(request, usage_key: str) -> HttpResponse:
    """
    Serve the generated archive of the block ``usage_key``, a key with a branch or a version standing for the key
    without them, when offline content is enabled for its course and the user may open the block now
    (:func:`.access.blocks_user_may_open`).
    """
    try:
        archives = api.get_generated_archives([UsageKey.from_string(usage_key)])
    except InvalidKeyError as error:
        raise Http404 from error

    if not archives:
        raise Http404

    [found] = archives.values()
    course_key = found.usage_key.course_key

    if not is_offline_content_enabled(course_key):
        raise Http404

    if found.usage_key not in blocks_user_may_open(request.user, course_key):
        raise Http404

    return _serve(found.path)


@api_view(["GET"])
@view_auth_classes()
def shared_archive(request, shared_archive_id: str) -> HttpResponse:  # pylint: disable=unused-argument
    """
    Serve the shared archive ``shared_archive_id``, the id its pages know it by, to any authenticated user: it holds
    only the platform's files.
    """
    if (path := api.get_shared_archive_path(shared_archive_id)) is None:
        raise Http404

    return _serve(path)


def _serve(path: str) -> HttpResponse:
    """
    Answer with the archive stored under ``path``: the file from a file system storage, and otherwise a redirect to
    the storage's URL for it, which the storage signs when it is configured to.

    No shared cache may keep either answer: a signed URL must not outlive its use.
    """
    storage = get_archive_storage()

    if isinstance(storage, FileSystemStorage):
        try:
            response = FileResponse(storage.open(path), content_type="application/zip")
        except FileNotFoundError as error:  # a rebuild replaced the file since its row was read
            raise Http404 from error
    else:
        response = HttpResponseRedirect(storage.url(path))

    add_never_cache_headers(response)

    return response
