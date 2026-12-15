"""The address guard: which webhook URLs are accepted, and where a request may go (SSRF)."""

from typing import TYPE_CHECKING

import pytest

from lawc.webhooks.targets import (
    MAX_URL_LENGTH,
    TargetRefusedError,
    check_url,
    is_public_address,
    pin,
)

if TYPE_CHECKING:
    from tests.webhooks.conftest import FakeResolver


@pytest.mark.parametrize(
    "address",
    ["93.184.215.14", "8.8.8.8", "2606:4700:4700::1111"],
)
def test_public_addresses_pass(address: str) -> None:
    assert is_public_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",  # private
        "172.16.3.4",
        "192.168.1.10",
        "127.0.0.1",  # loopback
        "169.254.169.254",  # link-local: the cloud metadata address
        "100.100.100.200",  # shared (100.64/10): another cloud's metadata address
        "0.0.0.0",  # unspecified
        "224.0.0.1",  # multicast
        "240.0.0.1",  # reserved
        "203.0.113.7",  # documentation
        "::1",
        "fe80::1",
        "fd00:ec2::254",  # unique local: AWS's IPv6 metadata address
        "::ffff:127.0.0.1",  # IPv4 inside IPv6
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "::",
        "ff02::1",
    ],
)
def test_internal_addresses_are_refused(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.example.com/law",
        "https://hooks.example.com:8443/law?team=7",
        "https://93.184.215.14/hook",
    ],
)
def test_a_public_https_url_is_accepted(url: str) -> None:
    assert check_url(url, allow_http=False) == url


@pytest.mark.parametrize(
    ("url", "says"),
    [
        ("http://hooks.example.com/law", "https://"),
        ("ftp://hooks.example.com/law", "https://"),
        ("hooks.example.com/law", "https://"),
        ("https:///law", "host"),
        ("https://user:pass@hooks.example.com/law", "user name or password"),
        ("https://hooks.example.com/law#frag", "fragment"),
        ("https://localhost/law", "localhost"),
        ("https://api.localhost/law", "localhost"),
        ("https://printer.local/law", ".local"),
        ("https://metadata.google.internal/law", ".internal"),
        ("https://127.0.0.1/law", "127.0.0.1"),
        ("https://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("https://[::1]/law", "::1"),
        ("https://10.1.2.3:8080/law", "10.1.2.3"),
        ("https://hooks.example.com/" + "a" * MAX_URL_LENGTH, "2048"),
        ("https://hooks.example.com/la\x00w", "NUL"),
        ("https://hooks.example.com:99999/law", "port"),
        (f"https://{'a' * 64}.example.com/law", "63"),
        ("https://hooks..example.com/law", "empty"),
        ("https://" + ".".join(["a" * 50] * 5) + ".com/law", "253"),
    ],
)
def test_a_url_that_could_reach_inside_is_refused_with_a_reason(url: str, says: str) -> None:
    with pytest.raises(TargetRefusedError) as refused:
        check_url(url, allow_http=False)
    assert says in str(refused.value)


def test_an_internationalised_name_is_checked_in_its_ascii_form() -> None:
    assert check_url("https://müller.de/hook", allow_http=False) == "https://müller.de/hook"
    # A name whose ASCII form is internal is refused, however it is written.
    with pytest.raises(TargetRefusedError, match="localhost"):
        check_url("https://bücher.localhost/hook", allow_http=False)


def test_http_is_accepted_only_when_allowed() -> None:
    assert check_url("http://hooks.example.com/law", allow_http=True)


async def test_the_request_is_pinned_to_the_checked_address(resolver: "FakeResolver") -> None:
    target = await pin(
        "https://hooks.example.com:8443/law?x=1", resolver=resolver, allow_private=False
    )
    assert target.address == "93.184.215.14"
    assert str(target.url) == "https://93.184.215.14:8443/law?x=1"
    assert target.host_header == "hooks.example.com:8443"
    assert target.server_name == "hooks.example.com"


async def test_a_name_that_resolves_to_any_internal_address_is_refused(
    resolver: "FakeResolver",
) -> None:
    resolver.answers["rebind.example.com"] = ["93.184.215.14", "10.0.0.7"]
    with pytest.raises(TargetRefusedError, match=r"10\.0\.0\.7"):
        await pin("https://rebind.example.com/x", resolver=resolver, allow_private=False)


async def test_a_name_that_does_not_resolve_is_refused(resolver: "FakeResolver") -> None:
    with pytest.raises(TargetRefusedError, match=r"could not resolve nowhere\.example\.com"):
        await pin("https://nowhere.example.com/x", resolver=resolver, allow_private=False)


async def test_private_addresses_pass_only_when_allowed(resolver: "FakeResolver") -> None:
    resolver.answers["box.example.com"] = ["192.168.1.20"]
    with pytest.raises(TargetRefusedError):
        await pin("https://box.example.com/x", resolver=resolver, allow_private=False)
    target = await pin("https://box.example.com/x", resolver=resolver, allow_private=True)
    assert target.address == "192.168.1.20"


async def test_an_ipv6_literal_is_pinned_in_brackets(resolver: "FakeResolver") -> None:
    target = await pin("https://[2606:4700:4700::1111]/x", resolver=resolver, allow_private=False)
    assert str(target.url) == "https://[2606:4700:4700::1111]/x"
    assert target.host_header == "[2606:4700:4700::1111]"
    assert resolver.asked == []


async def test_an_internationalised_name_is_resolved_and_sent_in_its_ascii_form(
    resolver: "FakeResolver",
) -> None:
    resolver.answers["xn--mller-kva.de"] = ["93.184.215.14"]
    target = await pin("https://müller.de:8443/hook", resolver=resolver, allow_private=False)
    assert resolver.asked == ["xn--mller-kva.de"]
    assert target.host_header == "xn--mller-kva.de:8443"
    assert target.server_name == "xn--mller-kva.de"
    assert str(target.url) == "https://93.184.215.14:8443/hook"


async def test_a_name_the_resolver_cannot_encode_is_refused_not_raised() -> None:
    async def strict(host: str, port: int) -> list[str]:
        return [host.encode("idna").decode()]  # raises UnicodeError, as getaddrinfo does

    with pytest.raises(TargetRefusedError, match="could not resolve"):
        await pin(f"https://{'a' * 64}.example.com/x", resolver=strict, allow_private=False)


# 6to4 (2002::/16) and IPv4-compatible (::/96) addresses carry an IPv4 address that a
# relay or an old stack may deliver to; both ranges are refused whatever they carry.
SIXTOFOUR_AND_IPV4_COMPATIBLE = [
    "2002:808:808::1",  # 6to4 of 8.8.8.8, a public address
    "2002:a00:1::1",  # 6to4 of 10.0.0.1
    "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254, the metadata address
    "::808:808",  # IPv4-compatible 8.8.8.8
    "::a00:1",  # IPv4-compatible 10.0.0.1
    "::7f00:1",  # IPv4-compatible 127.0.0.1
    "::a9fe:a9fe",  # IPv4-compatible 169.254.169.254
]


@pytest.mark.parametrize("address", SIXTOFOUR_AND_IPV4_COMPATIBLE)
def test_6to4_and_ipv4_compatible_addresses_are_refused(address: str) -> None:
    assert not is_public_address(address)
    with pytest.raises(TargetRefusedError, match="not a public internet address"):
        check_url(f"https://[{address}]/hook", allow_http=False)


@pytest.mark.parametrize("address", SIXTOFOUR_AND_IPV4_COMPATIBLE)
async def test_a_name_that_resolves_to_6to4_or_ipv4_compatible_is_refused(
    resolver: "FakeResolver", address: str
) -> None:
    resolver.answers["tunnel.example.com"] = [address]
    with pytest.raises(TargetRefusedError, match="not a public internet address"):
        await pin("https://tunnel.example.com/x", resolver=resolver, allow_private=False)
