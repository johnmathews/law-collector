"""Exceptions the fetch layer raises. Ordinary HTTP failures are results, not exceptions."""


class FetchError(Exception):
    """Base class for fetch-layer exceptions."""


class HostNotAllowedError(FetchError):
    """The URL's host has no HostPolicy, so the fetch layer will not contact it."""


class FetchStoppedError(FetchError):
    """No request to `host` may go out now, so the caller must stop. This is never the fault
    of the document that was asked for: every later request to the host would end the same."""

    def __init__(self, host: str, reason: str) -> None:
        self.host = host
        self.reason = reason
        super().__init__(reason)


class HostClosedError(FetchStoppedError):
    """The host refused a request (`classify.REFUSED_BY`) or the owner closed it. `refusal` is what
    the host answered to a request that no `FetchResult` tells of (`lawc.fetch.silence`)."""

    def __init__(self, host: str, reason: str, *, refusal: str | None = None) -> None:
        self.refusal = refusal
        super().__init__(host, reason)


class PauseTooLongError(FetchStoppedError):
    """The host asked for a pause that is longer than the caller waits."""


class NoAnswerError(FetchStoppedError):
    """The host gave no answer to `requests` requests in a row (`lawc.fetch.silence`): all those
    since its last ordinary answer."""

    def __init__(self, host: str, reason: str, requests: int) -> None:
        self.requests = requests
        super().__init__(host, reason)


class PaceUnavailableError(FetchStoppedError):
    """The database that holds the host's pace stayed away. Without it, no request goes out."""


class CallerReplacedError(FetchStoppedError):
    """The caller may not go on: something else may be doing its work now."""


class PortalKeyError(FetchStoppedError):
    """The host asks for a key (`HostPolicy.bearer_setting`), and there is none that can be sent."""


class HashMismatchError(FetchError):
    """The downloaded bytes do not match the hash the source declared for them."""

    def __init__(self, url: str, algorithm: str, expected: str, actual: str) -> None:
        self.url = url
        self.algorithm = algorithm
        self.expected = expected
        self.actual = actual
        super().__init__(f"{algorithm} mismatch for {url}: declared {expected}, got {actual}")
