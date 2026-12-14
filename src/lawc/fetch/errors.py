"""Exceptions the fetch layer raises. Ordinary HTTP failures are results, not exceptions."""


class FetchError(Exception):
    """Base class for fetch-layer exceptions."""


class HostNotAllowedError(FetchError):
    """The URL's host has no HostPolicy, so the fetch layer will not contact it."""


class HashMismatchError(FetchError):
    """The downloaded bytes do not match the hash the source declared for them."""

    def __init__(self, url: str, algorithm: str, expected: str, actual: str) -> None:
        self.url = url
        self.algorithm = algorithm
        self.expected = expected
        self.actual = actual
        super().__init__(f"{algorithm} mismatch for {url}: declared {expected}, got {actual}")
