"""The address guard: which webhook URLs are accepted, and where a request may go (SSRF)."""

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from lawc.config import Settings, get_settings
from lawc.product import PRODUCT
from lawc.webhooks.targets import (
    MAX_URL_LENGTH,
    RefusedHosts,
    TargetRefusedError,
    check_url,
    is_public_address,
    parse_refused_hosts,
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


# --- W18: the deployment's own hosts (hairpin NAT) ----------------------------------- #
#
# The server's public hostname and the home's public address are global, so they pass
# the public-address check; a webhook to them would go out and come back in through the
# tunnel to law-collector itself. LAWC_WEBHOOK_REFUSED_HOSTS lists them. The addresses
# below stand in for "the home's public address": any global address does.

OWN = parse_refused_hosts("Laws.Example.org., 8.8.4.4, 2001:4860:4860::/48")


def test_refused_hosts_are_parsed_from_a_comma_separated_list() -> None:
    assert OWN.names == frozenset({"laws.example.org"})
    assert [str(network) for network in OWN.networks] == ["8.8.4.4/32", "2001:4860:4860::/48"]
    assert parse_refused_hosts("") == RefusedHosts()
    assert parse_refused_hosts(" , ") == RefusedHosts()


@pytest.mark.parametrize(
    "value",
    [
        # Compose joins optional parts that may be empty (deploy/compose.prod.yml).
        "laws.example.org,,",
        "laws.example.org,8.8.4.4,",
        ",laws.example.org",
        "laws.example.org,, ,8.8.4.4",
        "laws.example.org,8.8.4.4,,,",
    ],
)
def test_empty_entries_and_trailing_commas_are_skipped(value: str) -> None:
    refused = parse_refused_hosts(value)
    assert refused.names == frozenset({"laws.example.org"})
    assert [str(network) for network in refused.networks] in ([], ["8.8.4.4/32"])
    assert Settings(_env_file=None, webhook_refused_hosts=value).webhook_refused_hosts == value


@pytest.mark.parametrize(
    "entry", ["https://laws.example.org", "laws example.org", "10.0.0.0/33", "*.example.org"]
)
def test_a_refused_host_that_is_neither_a_name_nor_an_address_is_an_error(entry: str) -> None:
    with pytest.raises(ValueError, match="LAWC_WEBHOOK_REFUSED_HOSTS"):
        parse_refused_hosts(f"laws.example.org,{entry}")
    with pytest.raises(ValidationError, match="LAWC_WEBHOOK_REFUSED_HOSTS"):
        Settings(_env_file=None, webhook_refused_hosts=entry)


def test_the_setting_defaults_to_no_refused_host() -> None:
    assert Settings(_env_file=None).webhook_refused_hosts == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://laws.example.org/hook",
        "https://LAWS.example.ORG./hook",
        "https://hooks.laws.example.org:8443/hook",  # under the name: the same tunnel
        "https://8.8.4.4/hook",
        "https://[2001:4860:4860::8888]/hook",
        "https://[::ffff:8.8.4.4]/hook",  # the refused IPv4 address inside IPv6
    ],
)
def test_a_url_naming_the_servers_own_host_is_refused(url: str) -> None:
    with pytest.raises(TargetRefusedError, match=f"{PRODUCT}'s own"):
        check_url(url, allow_http=False, refused=OWN)


@pytest.mark.parametrize(
    "url", ["https://notlaws.example.org/hook", "https://example.org/hook", "https://8.8.8.8/x"]
)
def test_other_hosts_pass_the_refused_list(url: str) -> None:
    assert check_url(url, allow_http=False, refused=OWN) == url


async def test_a_name_resolving_to_the_servers_own_address_is_refused(
    resolver: "FakeResolver",
) -> None:
    # A client's own name pointed at the home's public address: it passes check_url.
    resolver.answers["loop.example.com"] = ["93.184.215.14", "8.8.4.4"]
    assert check_url("https://loop.example.com/x", allow_http=False, refused=OWN)
    with pytest.raises(TargetRefusedError, match=rf"8\.8\.4\.4.*{PRODUCT}'s own"):
        await pin("https://loop.example.com/x", resolver=resolver, allow_private=False, refused=OWN)
    resolver.answers["loop6.example.com"] = ["2001:4860:4860::8844"]
    with pytest.raises(TargetRefusedError, match=f"{PRODUCT}'s own"):
        await pin("https://loop6.example.com/x", resolver=resolver, allow_private=True, refused=OWN)


async def test_pin_refuses_the_servers_own_name_before_resolving(resolver: "FakeResolver") -> None:
    resolver.answers["laws.example.org"] = ["93.184.215.14"]
    with pytest.raises(TargetRefusedError, match=f"{PRODUCT}'s own"):
        await pin("https://laws.example.org/x", resolver=resolver, allow_private=False, refused=OWN)
    assert resolver.asked == []


async def test_without_a_list_the_guard_reads_the_process_settings(
    monkeypatch: pytest.MonkeyPatch, resolver: "FakeResolver"
) -> None:
    # The callers (the watches route, each delivery attempt) pass no list: the guard
    # reads LAWC_WEBHOOK_REFUSED_HOSTS from the process's settings.
    resolver.answers["laws.example.org"] = ["93.184.215.14"]
    assert check_url("https://laws.example.org/x", allow_http=False)
    monkeypatch.setenv("LAWC_WEBHOOK_REFUSED_HOSTS", "laws.example.org,93.184.215.14")
    get_settings.cache_clear()
    with pytest.raises(TargetRefusedError, match=f"{PRODUCT}'s own"):
        check_url("https://laws.example.org/x", allow_http=False)
    resolver.answers["other.example.com"] = ["93.184.215.14"]
    with pytest.raises(TargetRefusedError, match=f"{PRODUCT}'s own"):
        await pin("https://other.example.com/x", resolver=resolver, allow_private=False)
