"""Where a webhook may be sent: a guard against server-side request forgery.

A watch's URL is the client's choice, so a delivery must never reach law-collector's own
network. Two checks (docs/webhooks.md §6):

- `check_url`, when a watch is created and again before each request: `https://` (plain
  `http://` only where the caller allows it, LAWC_ENV=local), a host DNS can carry
  (labels of 1 to 63 characters, 253 in all), no user name or password, no fragment, a
  port in range, at most 2,048 characters, no NUL; and no host that is plainly internal:
  an address literal that is not global, `localhost`, or a name under `.localhost`,
  `.local` or `.internal`.
- `pin`, before each request: resolve the host and refuse when **any** address it gives
  is not a global unicast address. 6to4 (`2002::/16`) and IPv4-compatible (`::/96`)
  addresses are refused whatever IPv4 address they carry: a relay or an old stack may
  deliver them to it. The request then goes to the checked address, with
  the original `Host` header and TLS server name (`PinnedTarget`), so a DNS answer that
  changes between the check and the connection cannot move it.

Both work on the host's ASCII form (`ascii_host`): an internationalised name is checked,
resolved and sent (`Host`, TLS server name) as `xn--...`, so the check and the request
never see two different names, and nothing non-ASCII reaches a header.

Both also refuse the deployment's own hosts (`RefusedHosts`, W18): its public hostname
and the home's public address are global, so they pass the address check, but a request
to them goes out and comes back in through the tunnel to law-collector itself (hairpin
NAT). `LAWC_WEBHOOK_REFUSED_HOSTS` lists them: names (a name covers the names under it)
and IP addresses or CIDR networks. A caller that passes no list gets the process's.
"""

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache

import httpx2

MAX_URL_LENGTH = 2048
MAX_LABEL_LENGTH = 63
MAX_NAME_LENGTH = 253
RESOLVE_TIMEOUT_SECONDS = 5.0
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal")
# NAT64 (RFC 6052): the IPv4 address is in the last 32 bits.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
# IPv4-compatible addresses (RFC 4291 §2.5.5.1, deprecated): `::a.b.c.d`. Python counts
# most of them global, and a dual stack may route them to the IPv4 address inside.
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")

# `await resolver(host, port)`: the addresses `host` resolves to, as text.
Resolver = Callable[[str, int], Awaitable[list[str]]]

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network
# A refused name, in ASCII: labels of letters, digits and hyphens (underscores too, as
# some real names have them), separated by dots.
_REFUSED_NAME = re.compile(r"^[a-z0-9_-]+(\.[a-z0-9_-]+)*$")


class TargetRefusedError(Exception):
    """A URL or an address law-collector will not send a webhook to; the message says why."""


def _embedded_ipv4(address: Address) -> ipaddress.IPv4Address | None:
    if isinstance(address, ipaddress.IPv4Address):
        return None
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def _tunnels_ipv4(address: Address) -> bool:
    """6to4 or IPv4-compatible: an IPv6 address a relay or a dual stack turns into the
    IPv4 address it carries."""
    return isinstance(address, ipaddress.IPv6Address) and (
        address.sixtofour is not None or address in _IPV4_COMPATIBLE
    )


def is_public_address(text: str) -> bool:
    """Whether `text` is a global unicast address: not private, loopback, link-local
    (cloud metadata), shared, reserved, documentation, multicast or unspecified, not such
    an IPv4 address inside IPv6, and not 6to4 or IPv4-compatible at all."""
    try:
        address: Address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if _tunnels_ipv4(address):
        return False
    inner = _embedded_ipv4(address)
    if inner is not None:
        return is_public_address(str(inner))
    return address.is_global and not address.is_multicast


def _address_literal(host: str) -> Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def ascii_host(url: httpx2.URL) -> str:
    """The URL's host as it goes on the wire: an internationalised name in its ASCII
    (`xn--`) form, an address as written. `URL.host` gives the Unicode form instead."""
    return url.raw_host.decode("ascii")


def _dns_name_problem(name: str) -> str | None:
    """Why DNS cannot carry `name` (ASCII form), or None when it can."""
    bare = name.removesuffix(".")
    if len(bare) > MAX_NAME_LENGTH:
        return f"is {len(bare)} characters long; a DNS name has at most {MAX_NAME_LENGTH}"
    for label in bare.split("."):
        if not label:
            return "has an empty label (two dots in a row, or a leading dot)"
        if len(label) > MAX_LABEL_LENGTH:
            return (
                f"has a label of {len(label)} characters; a DNS label has at most "
                f"{MAX_LABEL_LENGTH} characters"
            )
    return None


@dataclass(frozen=True, slots=True)
class RefusedHosts:
    """Hosts a webhook is never sent to: the deployment's own (`LAWC_WEBHOOK_REFUSED_HOSTS`).

    `names` are lowercase ASCII names without a trailing dot; each also covers the names
    under it (`hooks.laws.example.org` is under `laws.example.org`). `networks` hold the
    addresses: an address as a one-address network.
    """

    names: frozenset[str] = frozenset()
    networks: tuple[Network, ...] = ()

    def covers_name(self, host: str) -> bool:
        """Whether `host` (ASCII form) is a listed name or under one."""
        name = host.lower().rstrip(".")
        return any(name == listed or name.endswith(f".{listed}") for listed in self.names)

    def covers_address(self, text: str) -> bool:
        """Whether the address `text`, or the IPv4 address inside it, is in a listed network."""
        try:
            address: Address = ipaddress.ip_address(text.strip("[]"))
        except ValueError:
            return False
        candidates: list[Address] = [address]
        inner = _embedded_ipv4(address)
        if inner is not None:
            candidates.append(inner)
        return any(
            candidate.version == network.version and candidate in network
            for candidate in candidates
            for network in self.networks
        )


@lru_cache(maxsize=16)
def parse_refused_hosts(value: str) -> RefusedHosts:
    """`LAWC_WEBHOOK_REFUSED_HOSTS`: names and IP addresses or CIDR networks, separated by
    commas; blanks are skipped. ValueError names an entry that is neither."""
    names: set[str] = set()
    networks: list[Network] = []
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry.strip("[]"), strict=False))
            continue
        except ValueError:
            pass
        name = entry.lower().rstrip(".")
        if "/" in entry or not _REFUSED_NAME.match(name) or _dns_name_problem(name):
            msg = (
                f"LAWC_WEBHOOK_REFUSED_HOSTS: {entry!r} is neither a host name (ASCII, such "
                "as laws.example.org; a name covers the names under it) nor an IP address "
                "or CIDR network"
            )
            raise ValueError(msg)
        names.add(name)
    return RefusedHosts(names=frozenset(names), networks=tuple(networks))


def _process_refused_hosts() -> RefusedHosts:
    """The process's list, from its settings (`LAWC_WEBHOOK_REFUSED_HOSTS`)."""
    # Imported here: lawc.config checks the setting with `parse_refused_hosts`.
    from lawc.config import get_settings

    return parse_refused_hosts(get_settings().webhook_refused_hosts)


def _own_host_refusal(host: str) -> TargetRefusedError:
    msg = (
        f"The webhook URL's host {host!r} is law-collector's own: a webhook to it would loop "
        "back to this server. Use a receiver on another host."
    )
    return TargetRefusedError(msg)


def check_url(url: str, *, allow_http: bool, refused: RefusedHosts | None = None) -> str:
    """`url` unchanged when a webhook may be sent to it; TargetRefusedError saying why not.

    `refused`: the deployment's own hosts; None reads them from the process's settings.
    """
    own = _process_refused_hosts() if refused is None else refused
    if "\x00" in url:
        msg = "The webhook URL contains a NUL character. Send the URL as plain text."
        raise TargetRefusedError(msg)
    if len(url) > MAX_URL_LENGTH:
        msg = f"The webhook URL is {len(url)} characters long; the limit is {MAX_URL_LENGTH}."
        raise TargetRefusedError(msg)
    schemes = ("https", "http") if allow_http else ("https",)
    try:
        parsed = httpx2.URL(url)
    except (httpx2.InvalidURL, ValueError, TypeError):
        msg = f"The webhook URL {url!r} is not a URL. Send an absolute https:// URL."
        raise TargetRefusedError(msg) from None
    if parsed.scheme not in schemes:
        allowed = "https:// (or http:// on a local stack)" if allow_http else "https://"
        msg = (
            f"The webhook URL must start with {allowed}: law-collector only sends webhooks "
            "over TLS, so nobody between it and you can read them."
        )
        raise TargetRefusedError(msg)
    host = ascii_host(parsed)
    if not host:
        msg = "The webhook URL has no host. Send an absolute URL such as https://hooks.example.com/law."
        raise TargetRefusedError(msg)
    if parsed.userinfo:
        msg = (
            "The webhook URL must not contain a user name or password: URLs are stored and "
            "shown back. Check the webhook's signature instead (docs: webhooks)."
        )
        raise TargetRefusedError(msg)
    if parsed.fragment or "#" in url:
        msg = "The webhook URL must not contain a fragment (#...): it is never sent. Remove it."
        raise TargetRefusedError(msg)
    port = parsed.port
    if port is not None and not 1 <= port <= 65535:
        msg = f"The webhook URL's port {port} is not a valid port (1 to 65535)."
        raise TargetRefusedError(msg)
    literal = _address_literal(host)
    if literal is not None:
        if not is_public_address(str(literal)):
            msg = (
                f"The webhook URL points at {literal}, which is not a public internet address "
                "(private, loopback, link-local or reserved). law-collector only sends webhooks "
                "to the public internet."
            )
            raise TargetRefusedError(msg)
        if own.covers_address(str(literal)):
            raise _own_host_refusal(str(literal))
        return url
    problem = _dns_name_problem(host)
    if problem is not None:
        msg = f"The webhook URL's host {parsed.host!r} {problem}. Use a host name that resolves."
        raise TargetRefusedError(msg)
    name = host.lower().rstrip(".")
    if name == "localhost" or name.endswith(_INTERNAL_SUFFIXES):
        suffix = next((s for s in _INTERNAL_SUFFIXES if name.endswith(s)), "localhost")
        msg = (
            f"The webhook URL's host {host!r} is an internal name ({suffix}). law-collector "
            "only sends webhooks to the public internet; use a public host name."
        )
        raise TargetRefusedError(msg)
    if own.covers_name(host):
        raise _own_host_refusal(host)
    return url


async def system_resolver(host: str, port: int) -> list[str]:
    """The addresses `host` resolves to, through the operating system's resolver."""
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), RESOLVE_TIMEOUT_SECONDS
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


@dataclass(frozen=True, slots=True)
class PinnedTarget:
    """A request's destination: the URL with the checked address as its host, plus the
    `Host` header and TLS server name of the original URL."""

    url: httpx2.URL
    address: str
    host_header: str
    server_name: str


def _host_header(url: httpx2.URL) -> str:
    host = ascii_host(url)
    if ":" in host:  # an IPv6 literal
        host = f"[{host}]"
    default = 443 if url.scheme == "https" else 80
    return host if url.port in (None, default) else f"{host}:{url.port}"


async def pin(
    url: str, *, resolver: Resolver, allow_private: bool, refused: RefusedHosts | None = None
) -> PinnedTarget:
    """Resolve `url`'s host and pin the request to an address the guard accepts.

    Every address the name resolves to must be public (unless `allow_private`): a name
    with one internal address among public ones is refused, so an attacker cannot mix
    them. None may be one of the deployment's own (`refused`; None reads them from the
    process's settings), whatever `allow_private` says. TargetRefusedError says which
    address or name was refused.
    """
    own = _process_refused_hosts() if refused is None else refused
    parsed = httpx2.URL(url)
    host = ascii_host(parsed)
    if own.covers_name(host):
        raise _own_host_refusal(host)
    literal = _address_literal(host)
    if literal is not None:
        addresses = [str(literal)]
    else:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addresses = await resolver(host, port)
        # UnicodeError (a ValueError): the system resolver's `idna` encoding refuses a
        # name DNS cannot carry; `check_url` refuses those first, so this is a backstop.
        except (OSError, TimeoutError, ValueError) as error:
            msg = (
                f"law-collector could not resolve {host} ({type(error).__name__}). Check that "
                "the name exists in public DNS."
            )
            raise TargetRefusedError(msg) from None
        if not addresses:
            msg = f"law-collector could not resolve {host}: DNS gave no address."
            raise TargetRefusedError(msg)
    if not allow_private:
        for address in addresses:
            if not is_public_address(address):
                msg = (
                    f"law-collector refused to send to {host}: it resolves to {address}, which "
                    "is not a public internet address. Webhook URLs must reach the public "
                    "internet."
                )
                raise TargetRefusedError(msg)
    for address in addresses:
        if own.covers_address(address):
            msg = (
                f"law-collector refused to send to {host}: it resolves to {address}, which is "
                "law-collector's own address, so the request would loop back to this server. "
                "Use a receiver on another host."
            )
            raise TargetRefusedError(msg)
    address = addresses[0]
    return PinnedTarget(
        url=parsed.copy_with(host=address),
        address=address,
        host_header=_host_header(parsed),
        server_name=host,
    )
