"""Classify a response into a FetchOutcome.

The order matters. A bot challenge is `blocked` whatever its status code, because a WAF
can answer 200, 202 or 403 (F1, F2). So is a portal that asks for a login or payment. Then
only 200, or a status the host declares, is success, and only with a document: a web page that
nobody asked for is an error, or `blocked` when it is a login page (W80). A
valid-looking body under any other status is no success (the BWB SRU 406, F13). A
204 the host does not declare is `no_content`: an empty answer, neither a success nor
an error to retry (plan §10).
"""

import re

import httpx2

from lawc.fetch.policy import HostPolicy
from lawc.fetch.result import FetchOutcome

# Interstitial pages, matched in an HTML <title> only, so a law text that happens to say
# "even geduld" is not mistaken for one. Lowercase.
CHALLENGE_TITLES = ("even geduld",)  # wetten.overheid.nl (F2)
_TITLE = re.compile(rb"<title[^<>]*>\s*([^<]{0,200})", re.IGNORECASE)
SNIFF_BYTES = 64 * 1024
REFUSALS = {
    401: "HTTP 401: the portal asks for a login",
    402: "HTTP 402: the portal asks for payment",
    403: "HTTP 403 Forbidden",
}
"""The statuses that refuse a request, with their reasons."""
REFUSED_BY = "a bot check, a login page, or HTTP 401, 402 or 403"
"""Every kind of `blocked` answer, for a message."""
_WEB_PAGE_BYTES = 1024 * 1024  # how much of a page is searched for a form
_INPUT = re.compile(rb"<input(?=[\s/>])", re.IGNORECASE)
_FORM = re.compile(rb"<(?:form|input)(?=[\s/>])", re.IGNORECASE)
_ATTRIBUTE = re.compile(
    rb"""[\s/]*+(?P<name>[^\s/>][^\s/>=]*+)
    (?:\s*+=\s*+(?:"(?P<double>[^"]*+)"|'(?P<single>[^']*+)'|(?P<open>["'])|(?P<bare>[^\s>]++))?+)?+""",
    re.VERBOSE,
)
_DECLARATION = re.compile(rb"\s*+<\?[^>]*+>")
_ROOT = re.compile(rb"\s*+<(?:!doctype\s++)?([a-z_][^\s<>/]*+)", re.IGNORECASE)
_OPENS_A_PAGE = frozenset(
    b"html head title base link meta style script noscript body header main div center p span br "
    b"hr h1 h2 h3 h4 h5 h6 font b strong pre img iframe table form".split()
)
"""The elements that a page starts with when it leaves out `<html>`; no XML of a source does."""
_MARKUP = re.compile(rb"<!--|<(?P<end>/?)(?P<name>script|style|title|textarea)\b", re.IGNORECASE)
_COMMENT_END = re.compile(rb"--!?>")  # `<!-->` is a whole comment: its end can share the dashes
_IN_PLACE = "in place of a document"
_IS_WEB_PAGE = re.compile(r"HTTP \d{3} with a web page \(")
MAX_TITLE = 80


def _challenge_header(headers: httpx2.Headers) -> str | None:
    if "x-amzn-waf-action" in headers:
        return f"AWS WAF challenge (x-amzn-waf-action: {headers['x-amzn-waf-action']})"
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare challenge (cf-mitigated: challenge)"
    return None


def refuses(status: int, headers: httpx2.Headers) -> bool:
    """Whether the status and headers alone say `blocked`, before any of the body is read."""
    return status in REFUSALS or _challenge_header(headers) is not None


def _readable(headers: httpx2.Headers, body: bytes) -> bytes:
    """A body as the patterns here read it: UTF-16 as UTF-8, by its first two bytes or by its
    headers. Any other encoding of a page writes tags as ASCII does."""
    named = re.search(r"utf-16(?:le|be)?", headers.get("content-type", "").lower())
    if body.startswith((b"\xff\xfe", b"\xfe\xff")):
        return body.decode("utf-16", errors="replace").encode()
    if named is not None and b"\0" in body[:4]:
        return body.decode(named[0], errors="replace").encode()
    return body.removeprefix(b"\xef\xbb\xbf")


def _uncommented(page: bytes) -> bytes:
    """The page without its comments, so that a form in one is no form. What may not be a comment
    in a browser stays, or it could hide a login: a `<!--` in a script, in a title or in a tag,
    and one that never ends. Each byte is read a fixed number of times."""
    kept, copied, at = [], 0, 0
    raw, in_tag = None, False  # the element whose text is no markup, and whether a tag is open
    while (found := _MARKUP.search(page, at)) is not None:
        start, name = found.start(), found["name"]
        opened, closed = page.rfind(b"<", at, start), page.rfind(b">", at, start)
        in_tag = opened > closed if opened != closed else in_tag
        at = found.end()
        if name is not None:
            if raw is None and not found["end"]:
                raw = name.lower()
            elif found["end"] and raw == name.lower():
                raw = None
            in_tag = True
        elif raw is None and not in_tag:
            end = _COMMENT_END.search(page, start + 2)
            if end is None:
                break
            kept.append(page[copied:start])
            copied = at = end.end()
    return b"".join([*kept, page[copied:]])


def _root(page: bytes) -> bytes | None:
    """The name in its first tag or its DOCTYPE, after any declaration (`<?xml ...?>`); None
    for a body that starts with anything else."""
    at = 0
    while (found := _DECLARATION.match(page, at)) is not None:
        at = found.end()
    first = _ROOT.match(page, at)
    return None if first is None else first[1].lower()


def _asks_for_a_password(page: bytes) -> bool:
    """Whether it has an `<input type="password">`, read as a browser reads a tag: a quoted value
    can hold a `>` or name a password, and the first `type` counts. Each byte is read once."""
    at = 0
    while (tag := _INPUT.search(page, at)) is not None:
        at, kind = tag.end(), None
        while (found := _ATTRIBUTE.match(page, at)) is not None:
            if found["open"]:
                return False  # a quote that never ends: a browser shows nothing from here on
            at = found.end()
            if kind is None and found["name"].lower() == b"type":
                kind = found["double"] or found["single"] or (found["bare"] or b"").rstrip(b"/")
        if kind is not None and kind.lower() == b"password":
            return True
    return False


def _challenge_page(headers: httpx2.Headers, body: bytes) -> str | None:
    head = _readable(headers, body[:SNIFF_BYTES])
    if (
        "html" not in headers.get("content-type", "").lower()
        and _root(_uncommented(head)) != b"html"
    ):
        return None
    match = _TITLE.search(head)
    if match is None:
        return None
    title = match.group(1).decode("utf-8", errors="replace").strip()
    if title.lower().startswith(CHALLENGE_TITLES):
        return f"bot challenge page (title {title!r})"
    return None


def challenge(headers: httpx2.Headers, body: bytes) -> str | None:
    """The bot check that an answer is, or None. Any other refusal is about the address asked
    for: it says nothing about law-collector as a whole."""
    return _challenge_header(headers) or _challenge_page(headers, body)


def _web_page(
    status: int, headers: httpx2.Headers, body: bytes, accept: str
) -> tuple[FetchOutcome, str] | None:
    """What a web page in place of a document means, or None for anything else.

    HTML is a web page unless the request asked for it. XHTML can be the document that a request
    asked for, so it is a web page then only with a form; the collector looks at the rest. XML
    that a portal calls `text/html` is no page: its root says so."""
    accept = accept.lower()
    if "text/html" in accept or "*/*" in accept:
        return None
    as_html = headers.get("content-type", "").partition(";")[0].strip().lower() == "text/html"
    page = _uncommented(_readable(headers, body[:_WEB_PAGE_BYTES]))
    root = _root(page)
    if root != b"html" and not (as_html and (root is None or root in _OPENS_A_PAGE)):
        return None
    if "xhtml" in accept and not as_html and not _FORM.search(page):
        return None
    if _asks_for_a_password(page):
        return FetchOutcome.BLOCKED, f"HTTP {status} with a login page"
    found = _TITLE.search(page)
    title = _shown(found.group(1)) if found is not None else ""
    named = f"title {title!r}" if title else "no title"
    return FetchOutcome.ERROR, f"HTTP {status} with a web page ({named}) {_IN_PLACE}"


def _shown(title: bytes) -> str:
    """A page's title as one short line. A `;` would end a sentence of ours in a verdict
    (`lawc.health.causes`)."""
    words = " ".join(title.decode("utf-8", errors="replace").split()).replace(";", ",")
    return "".join(c for c in words if c.isprintable())[:MAX_TITLE]


def is_web_page(reason: str) -> bool:
    """Whether a reason of `classify` says so. It has to start so: a title further on in any
    other reason can hold the same words."""
    return _IS_WEB_PAGE.match(reason) is not None


def classify(
    status: int,
    headers: httpx2.Headers,
    body: bytes,
    policy: HostPolicy,
    *,
    conditional: bool,
    accept: str | None = None,
) -> tuple[FetchOutcome, str]:
    """The outcome of one response, and a short reason (empty for success). `accept` is the
    request's Accept header, when that is not the host's."""
    if (bot_check := challenge(headers, body)) is not None:
        return FetchOutcome.BLOCKED, f"HTTP {status}: {bot_check}"
    if status == 200 or status in policy.accept_statuses:
        page = _web_page(status, headers, body, policy.accept if accept is None else accept)
        return page or (FetchOutcome.OK, "")
    if status == 204:
        return FetchOutcome.NO_CONTENT, "HTTP 204 No Content"
    if status == 304:
        if conditional:
            return FetchOutcome.NOT_MODIFIED, ""
        return FetchOutcome.ERROR, "HTTP 304 to a request that sent no validators"
    if status in REFUSALS:
        return FetchOutcome.BLOCKED, REFUSALS[status]
    if status == 404:
        return FetchOutcome.NOT_FOUND, "HTTP 404 Not Found"
    if status == 410:
        return FetchOutcome.GONE, "HTTP 410 Gone"
    if status == 429:
        return FetchOutcome.THROTTLED, "HTTP 429 Too Many Requests"
    if status == 406:
        return (
            FetchOutcome.ERROR,
            f"HTTP 406 Not Acceptable for Accept {policy.accept!r}; the host does not "
            "declare 406 in accept_statuses",
        )
    return FetchOutcome.ERROR, f"HTTP {status} is not a success status for this host"
