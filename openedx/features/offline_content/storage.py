"""
Where offline archives live.

One storage is used for every read and write: ``STORAGES["offline_content"]`` when a deployment defines it
or the default storage. The LMS and the CMS must resolve the same storage: the same
``STORAGES["offline_content"]`` in both, or a default storage they share.

The storage needs no public access. In the default storage, archives are reachable as the platform's other media,
so a deployment that keeps them private defines ``STORAGES["offline_content"]`` with a private backend.

Names derive from hashes, never from author-controlled strings: a block's archive is
``offline_content/<course>/<block>-<content hash>.zip``, where the course and the block are hashes of their keys, and a
shared archive is ``offline_content/shared/<content hash>.zip``.
"""
import hashlib
import os
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage, default_storage, storages
from opaque_keys.edx.keys import UsageKey

ROOT = "offline_content"


def get_archive_storage() -> Storage:
    """
    Return the storage that holds the offline archives.
    """
    if "offline_content" in settings.STORAGES:
        return storages["offline_content"]

    return default_storage


def archive_path(usage_key: UsageKey, content_hash: str) -> str:
    """
    Return the name of the archive ``content_hash`` of the block ``usage_key``, a key without branch and version.
    """
    course, block = (hashlib.sha256(str(key).encode()).hexdigest() for key in (usage_key.course_key, usage_key))

    return f"{ROOT}/{course}/{block}-{content_hash}.zip"


def shared_archive_path(content_hash: str) -> str:
    """
    Return the name of the shared archive ``content_hash``.
    """
    return f"{ROOT}/shared/{content_hash}.zip"


def save_archive(path: str, data: bytes) -> int:
    """
    Store ``data`` under ``path`` unless a file is there, and return the size of the file under ``path``.

    A file appears whole or not at all: written under a temporary name and linked to ``path`` in a file system storage,
    uploaded in one request to another storage. A file under ``path`` is therefore complete, and a writer
    that finds one keeps it and never rewrites it: names derive from the content.
    """
    storage = get_archive_storage()

    if storage.exists(path):
        return storage.size(path)

    if not isinstance(storage, FileSystemStorage):
        if (name := storage.save(path, ContentFile(data))) != path:  # another writer's file came first
            storage.delete(name)
        return storage.size(path)

    temporary = storage.save(f"{path}.{uuid4().hex}.part", ContentFile(data))
    try:
        os.link(storage.path(temporary), storage.path(path))
    except FileExistsError:  # another writer's file came first
        pass
    finally:
        storage.delete(temporary)

    return storage.size(path)


def delete_archive(path: str) -> None:
    """
    Delete the archive stored under ``path``.

    An empty path or a missing file is not an error.
    """
    if path:
        get_archive_storage().delete(path)
