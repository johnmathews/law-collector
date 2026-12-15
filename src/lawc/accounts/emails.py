"""The one email normaliser, and whether an email is the local demo login.

Every comparison of emails (sign-in, sessions, the demo seed) goes through
`normalise_email`, so a setting written as ` Demo@Example.com ` means the same account
everywhere.
"""

from lawc.config import Settings


def normalise_email(email: str) -> str:
    """The email as stored and compared: without surrounding space, lowercase."""
    return email.strip().lower()


def is_demo_email(email: str, settings: Settings) -> bool:
    """Whether `email` is the demo login's (`LAWC_DEMO_EMAIL`)."""
    return normalise_email(email) == normalise_email(settings.demo_email)
