Offline content
===============

Archives of course blocks that the Open edX mobile applications download and render offline. The CMS generates
them when a course is published and the LMS announces them through the mobile API; the design is in `ADR-003`_.
What exists today is the manifest of the archives and its lifecycle; the generation of the archives: the render of one
block's ``content_view``, the collection of the files it references, the packaging of its archive and its storage; and
in the LMS, the endpoints that serve the archives and the mobile API's fields and downloads page that announce them.

Other code imports only ``api.py`` and the data classes of ``data.py``. The manifest's models are in ``models.py``,
every read and write of them is in ``manifest.py``, and the Django admin shows them read-only under *Offline
Content* (``admin.py``). ``storage.py`` says where the archives are kept and how they are named. ``blocks.py`` holds
the rules about one block of the published course: whether its type has ``content_view``, whether every learner may
see it, and the hash of the settings its archive is built with. ``rendering.py`` renders a published block with no
user, ``assets.py`` collects the files of its archive, and ``packaging.py`` builds the archive and the shared
archive of the platform's scripts that its page loads, the archive runtime
(``static/offline_content/js/runtime.js``) among them, and MathJax, which ``scripts/copy-node-modules.sh`` builds
from ``mathjax/`` when the platform's npm packages are installed.

Enabling it
-----------

Offline content is off until the course waffle flag ``offline_content.enable_offline_content`` is on for a course,
site-wide or by an organisation or course override; ``toggles.py`` says which of the flag's settings count. A course
also needs its *Mobile Course Available* setting. A publish of an enabled course then queues one generation task on
the CMS workers ``OFFLINE_CONTENT_PUBLISH_DELAY`` seconds later, unless one for the course is queued and has not
started (a key in the default cache says so); that task queues one task per block to render, under the same rule.
``OFFLINE_CONTENT_MAX_FILE_SIZE`` and ``OFFLINE_CONTENT_MAX_ARCHIVE_SIZE`` (CMS settings) cap the course files an
archive collects; a file left out is linked to on the LMS of the course's site, where it opens with a connection.

Serving the archives
--------------------

A user may open a block now when they have an active enrollment in the course or are its staff, may load the course on
mobile, and have the block among their course blocks as the course blocks API transforms them, with gated subsections
and special exams left out, without an authorization denial (``access.py``). The LMS serves a block's archive at
``/api/offline_content/v1/archives/<usage key>`` only then, and while offline content is enabled for the course. Any
authenticated user gets a shared archive at ``/api/offline_content/v1/shared_archives/<id>``. Every refusal is a 404
(``views.py``).

The mobile course blocks API v4 (``/api/mobile/v4/course_info/blocks/``) announces them: the course's
``offline_content_version`` and ``shared_archives`` and, on each block with an archive that the requested user may
open, ``offline_download {file_url, last_modified, file_size}``, where ``file_url`` is the download endpoint. The
downloads page (``/api/mobile/v1/download_courses/<username>``) lists the user's courses with their
``offline_content_version``, ``total_size`` and the same ``shared_archives``. Both read the manifest through
``api.py``, the version before the archives, so that an archive that changes meanwhile comes with the older version
and the application looks again.

The course's handouts and updates have archives like its leaf blocks but are outside the course tree: a user may open
them with an active enrollment or as staff and with mobile access to the course. The blocks response announces them
next to ``course_handouts`` and ``course_updates``, the URLs of their online form, as
``course_handouts_offline_download`` and ``course_updates_offline_download``, each with the three fields of
``offline_download`` and absent while there is no archive the user may open. The archive of the updates is one page of
the visible updates, newest first.

A deployment keeps the archives private with a private bucket in ``STORAGES["offline_content"]`` whose URLs are signed
for a few minutes (S3's query-string authentication with a short ``querystring_expire``, as the platform's report
storage is configured): the LMS redirects a download there. With a file system storage the LMS streams the file. The
default storage serves its files as the platform's other media are served.

Running the command
-------------------

``generate_offline_content`` generates the offline content of courses outside of a publish, prunes what must no
longer exist, or reports what of a course is offline. It runs in the CMS::

    python manage.py cms generate_offline_content --all
    python manage.py cms generate_offline_content --all --prune
    python manage.py cms generate_offline_content --course course-v1:Org+Course+Run --report

After an upgrade of the platform or of a block package, which changes archives without a publish, run it with
``--all --rebuild`` to render every block again.
``--report`` reads the manifest and changes nothing. For each course it prints the rows by status and the bytes of the
generated archives, the unsupported and failed rows counted by block type and reason, and how many generated archives
left references out (an image on another host, a course file over the size caps), by reason. With ``--all`` it takes
the courses that have rows in the manifest and ends with their totals.
Its docstring, in ``management/commands/generate_offline_content.py``, describes the options and the output.

.. _ADR-003: docs/003-offline-content-generation-architecture.rst
