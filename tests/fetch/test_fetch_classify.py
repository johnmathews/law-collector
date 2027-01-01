"""Tests for response classification: what a status, its headers and its body mean.

The rule: only 200, or a status the host explicitly declares, is success. A WAF or bot
challenge is `blocked`, never `gone` or `ok` (F1, F2), whatever its status code.
"""

import time

import httpx2
import pytest

from lawc.fetch import FetchOutcome, HostPolicy
from lawc.fetch.classify import challenge, classify, is_web_page, refuses

POLICY = HostPolicy(accept="application/xml")
SRU_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<sru:searchRetrieveResponse xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse">'
    b"<sru:version>2.0</sru:version><sru:numberOfRecords>63</sru:numberOfRecords>"
    b"</sru:searchRetrieveResponse>"
)
EVEN_GEDULD = (
    b"<!DOCTYPE html><html><head><title>Even geduld - Wettenbank</title></head>"
    b"<body><script>/* challenge */</script></body></html>"
)


def _classify(
    status: int,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    policy: HostPolicy = POLICY,
    *,
    conditional: bool = False,
) -> FetchOutcome:
    outcome, _ = classify(
        status, httpx2.Headers(headers or {}), body, policy, conditional=conditional
    )
    return outcome


def test_200_is_ok() -> None:
    assert _classify(200, {"content-type": "application/xml"}, SRU_BODY) is FetchOutcome.OK


def test_406_with_a_valid_sru_body_is_not_success_by_default() -> None:
    outcome, reason = classify(
        406, httpx2.Headers({"content-type": "text/xml"}), SRU_BODY, POLICY, conditional=False
    )
    assert outcome is FetchOutcome.ERROR
    assert "406" in reason
    assert "Accept" in reason


def test_406_is_success_when_the_host_declares_it() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({406}))
    assert _classify(406, {"content-type": "text/xml"}, SRU_BODY, policy) is FetchOutcome.OK


def test_eur_lex_waf_202_is_blocked() -> None:
    # The exact response discovery recorded from https://eur-lex.europa.eu/robots.txt (F1).
    outcome, reason = classify(
        202,
        httpx2.Headers({"content-length": "0", "x-amzn-waf-action": "challenge"}),
        b"",
        POLICY,
        conditional=False,
    )
    assert outcome is FetchOutcome.BLOCKED
    assert "x-amzn-waf-action" in reason


@pytest.mark.parametrize("status", [200, 403, 405, 503])
def test_a_waf_action_header_blocks_whatever_the_status(status: int) -> None:
    assert _classify(status, {"x-amzn-waf-action": "captcha"}) is FetchOutcome.BLOCKED


def test_cloudflare_challenge_header_is_blocked() -> None:
    assert _classify(403, {"cf-mitigated": "challenge"}) is FetchOutcome.BLOCKED


@pytest.mark.parametrize("status", [200, 202, 503])
def test_the_even_geduld_interstitial_is_blocked(status: int) -> None:
    # F2: wetten.overheid.nl's challenge page. A 200 here must never count as content.
    outcome = _classify(status, {"content-type": "text/html; charset=utf-8"}, EVEN_GEDULD)
    assert outcome is FetchOutcome.BLOCKED


def test_the_interstitial_is_detected_without_a_content_type() -> None:
    assert _classify(200, {}, b"\n  " + EVEN_GEDULD) is FetchOutcome.BLOCKED


def test_dutch_law_text_saying_even_geduld_is_not_a_challenge() -> None:
    body = b"<?xml version='1.0'?><al>Even geduld is geen rechtsgrond.</al>"
    assert _classify(200, {"content-type": "application/xml"}, body) is FetchOutcome.OK


def test_403_is_blocked_not_gone() -> None:
    assert _classify(403) is FetchOutcome.BLOCKED


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, FetchOutcome.NOT_FOUND),
        (410, FetchOutcome.GONE),
        (429, FetchOutcome.THROTTLED),
        (500, FetchOutcome.ERROR),
        (503, FetchOutcome.ERROR),
        (201, FetchOutcome.ERROR),
        (202, FetchOutcome.ERROR),
        (204, FetchOutcome.NO_CONTENT),
        (301, FetchOutcome.ERROR),
    ],
)
def test_other_statuses(status: int, expected: FetchOutcome) -> None:
    assert _classify(status) is expected


def test_304_is_not_modified_only_for_a_conditional_request() -> None:
    assert _classify(304, conditional=True) is FetchOutcome.NOT_MODIFIED
    assert _classify(304, conditional=False) is FetchOutcome.ERROR


def test_ok_and_not_modified_are_the_only_successes() -> None:
    assert {o for o in FetchOutcome if o.is_success} == {FetchOutcome.OK, FetchOutcome.NOT_MODIFIED}


# --- a login, a payment or another web page in place of a document (W80) ----------------- #

HTML = {"content-type": "text/html; charset=utf-8"}
XHTML = {"content-type": "application/xhtml+xml;charset=UTF-8"}
LOGIN = (
    b"<!DOCTYPE html><html><head><title>Sign in</title></head><body><form>"
    b'<input name="user"/><input class="x" type="password"/></form></body></html>'
)
PAY = b"<html><head><title>\n Subscribe\n now </title></head><body>For subscribers.</body></html>"


@pytest.mark.parametrize(
    ("status", "asks"), [(401, "the portal asks for a login"), (402, "the portal asks for payment")]
)
def test_a_portal_that_asks_for_a_login_or_payment_refuses(status: int, asks: str) -> None:
    outcome, reason = classify(status, httpx2.Headers(HTML), LOGIN, POLICY, conditional=False)
    assert outcome is FetchOutcome.BLOCKED
    assert reason == f"HTTP {status}: {asks}"
    assert refuses(status, httpx2.Headers())


@pytest.mark.parametrize("headers", [HTML, XHTML, {}], ids=["html", "xhtml", "no type"])
@pytest.mark.parametrize("field", [b'type="password"', b"type = 'password'", b"TYPE=Password"])
def test_a_page_with_a_password_field_is_a_login_page(
    headers: dict[str, str], field: bytes
) -> None:
    page = LOGIN.replace(b'type="password"', field)
    outcome, reason = classify(200, httpx2.Headers(headers), page, POLICY, conditional=False)
    assert outcome is FetchOutcome.BLOCKED
    assert reason == "HTTP 200 with a login page"  # it closes the portal, so no words of a page


@pytest.mark.parametrize("headers", [HTML, {}, {"content-type": "application/xml"}])
def test_a_web_page_without_a_password_field_is_an_error_that_names_its_title(
    headers: dict[str, str],
) -> None:
    outcome, reason = classify(200, httpx2.Headers(headers), PAY, POLICY, conditional=False)
    assert outcome is FetchOutcome.ERROR
    assert reason == "HTTP 200 with a web page (title 'Subscribe now') in place of a document"
    assert is_web_page(reason)


@pytest.mark.parametrize("tag", [b'<form action="/">', b"<input name='q'/>", b"<INPUT>"])
def test_an_xhtml_page_with_a_form_is_a_web_page(tag: bytes) -> None:
    page = b"<html><head/><body>" + tag + b"</body></html>"
    outcome, reason = classify(
        200, httpx2.Headers(XHTML), page, POLICY, conditional=False, accept="application/xhtml+xml"
    )
    assert outcome is FetchOutcome.ERROR
    assert reason == "HTTP 200 with a web page (no title) in place of a document"
    assert is_web_page(reason)


@pytest.mark.parametrize("comment", [b"", b'<!-- <form><input type="password"/></form> -->'])
@pytest.mark.parametrize("start", [b"", b'<?xml version="1.0"?>\n<!DOCTYPE html>\n'])
@pytest.mark.parametrize("headers", [XHTML, {"content-type": "application/xml"}, {}])
def test_an_xhtml_page_without_a_form_is_for_the_collector_to_judge(
    headers: dict[str, str], start: bytes, comment: bytes
) -> None:
    text = b"<html><head><title>L_2026</title></head><body><p>form, password</p></body></html>"
    page = start + text.replace(b"<body>", b"<body>" + comment)
    asked = HostPolicy(accept="application/xhtml+xml")
    assert _classify(200, headers, page, asked) is FetchOutcome.OK
    # To a request for another format it is no answer.
    assert _classify(200, headers, page) is FetchOutcome.ERROR


@pytest.mark.parametrize(
    "start",
    [
        b'<?xml version="1.0"?>',
        b'\n<?xml version="1.0"?><!-- a -->',
        b"",
        b"<!-- a -->\n",
        b"\xef\xbb\xbf",
        b'<!DOCTYPE toestand SYSTEM "a.dtd">\n',
    ],
)
def test_xml_that_is_sent_as_html_is_no_web_page(start: bytes) -> None:
    body = start + b"<toestand><form>Formulier</form></toestand>"
    assert _classify(200, HTML, body) is FetchOutcome.OK


@pytest.mark.parametrize(
    "body",
    [
        b"<title>Error</title>",
        b"<body>Back soon",
        b"<nav>a</nav>",
        b"<section>a</section>",
        b"<a href='/'>a</a>",
        b"<svg/>",
        b"<ul><li>a</li></ul>",
        b"\n<H1>Error</H1>",
        b"Back soon",
        b"",
    ],
)
def test_html_without_its_first_tag_is_a_web_page_too(body: bytes) -> None:
    """The tag `<html>` can be left out. No law starts with these, or has no tag at all."""
    assert _classify(200, HTML, body) is FetchOutcome.ERROR


@pytest.mark.parametrize(
    "page",
    [
        LOGIN.decode().encode("utf-16"),
        b"\xef\xbb\xbf" + LOGIN,
        b'<?xml version="1.0" encoding="UTF-8"?>\n' + LOGIN,
        b"<!-- served by 12 -->\n<!-- <act/> -->" + LOGIN,
        b"<!-- a comment without an end " + LOGIN + b" --> " + LOGIN,
    ],
    ids=["utf-16", "bom", "declaration", "comments", "form after a comment"],
)
def test_a_login_page_is_known_whatever_stands_before_it(page: bytes) -> None:
    assert _classify(200, {}, page) is FetchOutcome.BLOCKED
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED


def test_utf_16_that_only_its_headers_name_is_read_too() -> None:
    headers = {"content-type": "text/html; charset=UTF-16LE"}
    assert _classify(200, headers, LOGIN.decode().encode("utf-16-le")) is FetchOutcome.BLOCKED
    page = EVEN_GEDULD.decode().encode("utf-16-le")
    assert challenge(httpx2.Headers(headers), page) is not None


@pytest.mark.parametrize(
    "before",
    [
        b"<!-->",
        b"<!--->",
        b"<!-- a --!>",
        b'<script>var a = "<!--";</script>',
        b"<STYLE>a { content: '<!--' }</STYLE>",
        b"<title>a <!-- b</title>",
        b'<a title="<!--">a</a>',
        b'<a title="<!-- <!--">a</a>',
    ],
)
def test_nothing_that_a_browser_shows_is_taken_for_a_comment(before: bytes) -> None:
    """The end of a later comment must not hide the password field between them."""
    page = b"<html><body>" + before + b'<input type="password"/><!-- a --></body></html>'
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED
    assert _classify(200, XHTML, page) is FetchOutcome.BLOCKED


def test_a_comment_that_never_ends_hides_nothing() -> None:
    page = b'<html><body><!-- a <input type="password"/></body></html>'
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED


@pytest.mark.parametrize(
    "tag",
    [
        b'<input onkeyup="if (a > b) go()" type="password">',
        b"<input title='a > b' value=x/y type=password>",
        b'<input value="<" type="password">',
        b"<input/type=password/>",
        b"<input required\n type\n=\n'PassWord'>",
        b'<input a="1"type="password">',
        b'<input type="text"><input value=\'"\' type=password>',
    ],
)
def test_a_password_field_is_found_as_a_browser_finds_it(tag: bytes) -> None:
    page = b"<html><body>" + tag + b"</body></html>"
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED


@pytest.mark.parametrize(
    "tag",
    [
        b'<input type="text" data-type="password">',
        b'<input placeholder="type=password">',
        b"<input type=text title=' type=\"password\" '>",
        b"<input type=text type=password>",  # the first one counts
        b'<input type="text" name="password">',
        b"<input-field type=password>",
        b"<input type=>password",
    ],
)
def test_a_field_that_only_mentions_a_password_closes_no_portal(tag: bytes) -> None:
    page = b"<html><body>" + tag + b"</body></html>"
    assert _classify(200, HTML, page) is FetchOutcome.ERROR


@pytest.mark.parametrize(
    "before",
    [
        b"<script>var a = '<input a=\"';</script>",
        b"<style>/* <input a=' */</style>",
        b'<title><input a="</title>',
        b"<textarea><b title='</textarea>",
        b'<p>it\'s <b title="a > b">5" wide</b></p>',
        b"<script>",  # it never ends
        b'<b title="',  # nor does this quote
    ],
)
def test_nothing_before_a_password_field_hides_it(before: bytes) -> None:
    page = b"<html><body>" + before + b"<input type=password></body></html>"
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED


@pytest.mark.parametrize("root", [b"login-page", b"toestand", b"nav"])
def test_a_password_field_closes_the_portal_whatever_the_root_of_the_html(root: bytes) -> None:
    page = b"<" + root + b"><input type=password></" + root + b">"
    assert _classify(200, HTML, page) is FetchOutcome.BLOCKED


@pytest.mark.parametrize(
    "hidden",
    [
        b"<script>show('<input type=\"password\">')</script>",
        b'<a title="<input type=password>">a</a>',
        b"<textarea><input type=password></textarea>",
    ],
)
def test_a_password_field_that_no_browser_shows_closes_no_portal(hidden: bytes) -> None:
    page = b"<html><body>" + hidden + b"</body></html>"
    assert _classify(200, HTML, page) is FetchOutcome.ERROR


def test_a_password_field_in_a_comment_closes_no_portal() -> None:
    page = b"<html><script>a</script><!-- <input type=password> --><p>Back soon</p></html>"
    assert _classify(200, HTML, page) is FetchOutcome.ERROR


def test_only_the_reason_of_a_web_page_says_so() -> None:
    """A title can hold our own words."""
    words = "HTTP 200 with a web page (no title) in place of a document"
    assert is_web_page(words)
    assert not is_web_page(f"HTTP 200: bot challenge page (title 'Even geduld {words}')")


def test_a_title_is_cut_short_and_cannot_end_a_sentence_of_ours() -> None:
    page = b"<html><title>a; b's \x00 " + b"x" * 500 + b"</title></html>"
    _, reason = classify(200, httpx2.Headers(HTML), page, POLICY, conditional=False)
    assert ";" not in reason
    assert "\x00" not in reason
    assert len(reason) < 160


@pytest.mark.parametrize(
    "part",
    [
        *(b"<input ", b"<input type ", b"<title ", b"<title>", b"<form "),
        *(
            b"<input type=" + b" " * 99,
            b'<input a="',
            b"<input a='",
            b"<input a=\"' ",
            b"<input a=b ",
            b"<input a ",
            b"<input//",
            b"<b a='c' ",
            b"<script></",
            b"<script></script>",
            b"</",
            b"<!-- ",
            b"<!-- -->",
            b"<a <!-- ",
            b"<script><!-- -->",
            b"<? ",
            b"<??>",
        ),
    ],
)
def test_a_page_made_to_be_slow_to_search_is_judged_at_once(part: bytes) -> None:
    """Tags that never close: a search from each of them to the end would take minutes."""
    many = part * (2 * 1024 * 1024 // len(part))
    started = time.process_time()
    assert _classify(200, HTML, b"<html>" + many) is FetchOutcome.ERROR
    _classify(200, HTML, many)
    assert time.process_time() - started < 2


@pytest.mark.parametrize("accept", ["text/html", "application/xml, Text/HTML;q=0.5"])
def test_html_that_was_asked_for_is_a_document(accept: str) -> None:
    outcome, _ = classify(
        200, httpx2.Headers(HTML), LOGIN, POLICY, conditional=False, accept=accept
    )
    assert outcome is FetchOutcome.OK


def test_a_web_page_under_a_status_that_the_host_declares_is_recognised_too() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({406}))
    assert _classify(406, HTML, PAY, policy) is FetchOutcome.ERROR


@pytest.mark.parametrize("status", [404, 410, 500])
def test_a_web_page_that_comes_with_an_error_keeps_the_meaning_of_its_status(status: int) -> None:
    assert _classify(status, HTML, LOGIN) is _classify(status)


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (202, {"x-amzn-waf-action": "challenge"}, b"", True),
        (200, HTML, EVEN_GEDULD, True),
        (401, {"cf-mitigated": "challenge"}, b"", True),
        (401, HTML, LOGIN, False),
        (402, HTML, PAY, False),
        (403, {}, b"", False),
        (200, HTML, LOGIN, False),
    ],
)
def test_only_a_challenge_is_a_bot_check(
    status: int, headers: dict[str, str], body: bytes, expected: bool
) -> None:
    assert _classify(status, headers, body) is FetchOutcome.BLOCKED
    assert (challenge(httpx2.Headers(headers), body) is not None) is expected


# --- 204 No Content (plan §10: the BWB repository root on a day without an event file) --- #


def test_204_is_no_content_not_an_error() -> None:
    outcome, reason = classify(204, httpx2.Headers(), b"", POLICY, conditional=False)
    assert outcome is FetchOutcome.NO_CONTENT
    assert reason == "HTTP 204 No Content"
    assert not outcome.is_success


def test_204_is_ok_when_the_host_declares_it() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({204}))
    assert _classify(204, policy=policy) is FetchOutcome.OK


def test_a_challenge_answered_with_204_is_still_blocked() -> None:
    assert _classify(204, {"cf-mitigated": "challenge"}) is FetchOutcome.BLOCKED
