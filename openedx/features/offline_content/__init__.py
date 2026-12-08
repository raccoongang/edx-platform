"""
Offline content: archives of course blocks that the Open edX mobile applications download and render offline.

In the design recorded in ``docs/003-offline-content-generation-architecture.rst``, the CMS generates the
archives when a course is published and the LMS serves them through the mobile API.
"""

# LAB ONLY, never upstream: XBlock's ViewDeclined (openedx/XBlock#977) until a release has it.
import xblock.exceptions as _xblock_exceptions  # pylint: disable=wrong-import-position

if not hasattr(_xblock_exceptions, "ViewDeclined"):
    class ViewDeclined(Exception):
        """
        Raised by a view to decline rendering the block.
        """

    _xblock_exceptions.ViewDeclined = ViewDeclined
