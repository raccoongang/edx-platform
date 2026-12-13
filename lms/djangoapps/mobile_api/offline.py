"""
Offline content in the mobile API's responses.
"""
from openedx.features.offline_content import api as offline_content_api


def shared_archive_entries(shared_archives, request):
    """
    Return the ``shared_archives`` field of a response: for each shared archive, its id, the URL to download it from and
    its size in bytes.
    """
    return [
        {
            'id': shared.id,
            'file_url': offline_content_api.shared_archive_url(shared.id, request),
            'file_size': shared.size,
        }
        for shared in shared_archives
    ]
