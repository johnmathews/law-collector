"""Who every request to a portal says it is from (docs/fetch-layer.md §2.3)."""

import logging
import re
from typing import Final

from lawc import __version__
from lawc.config import Settings
from lawc.product import PRODUCT, SITE

logger = logging.getLogger("lawc.fetch")

PROJECT_URL: Final = "https://github.com/johnmathews/law-collector"
"""The contact that a portal sees when `LAWC_FETCH_CONTACT` gives none."""
_LONGEST = 200
# An e-mail or web address, without what would end or split the comment it stands in.
_CONTACT = re.compile(
    r"(?:mailto:)?[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
    r"|https?://[A-Za-z0-9\[][A-Za-z0-9._~:/?#\[\]@!$&'*+,=%-]*"
)


def user_agent(settings: Settings) -> str:
    """The product, its site, and the address where a person answers a portal.

    A contact that is no address, or is not safe in a header, is left out with a warning that
    does not repeat it: the portals still see a way to reach the project."""
    contact = settings.fetch_contact.strip()
    if contact and (len(contact) > _LONGEST or not _CONTACT.fullmatch(contact)):
        logger.warning(
            "LAWC_FETCH_CONTACT is no e-mail or web address that can go in a header, so the "
            "portals see %s. Correct it and restart",
            PROJECT_URL,
        )
        contact = ""
    return f"{PRODUCT}/{__version__} (+{SITE}; {contact or PROJECT_URL})"
