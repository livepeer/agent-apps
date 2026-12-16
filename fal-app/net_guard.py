"""Refuse to fetch internal addresses on behalf of a caller (SSRF guard).

The SDK fetches caller-supplied http(s) URLs in one place: the `url_to_base64` input
transform. Since the SDK container may reach the VM's metadata server (it needs the VM's
token to sign result URLs, livepeer/simple-infra#388), that fetch must never be pointable at
the metadata server, loopback, the Docker network or any private range.

Checked: the host's addresses (every A/AAAA record) and every redirect hop. Not covered: a DNS
answer that changes between this check and the connection (rebinding); the metadata server
additionally demands a `Metadata-Flavor` header that a plain fetch never sends.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.request
from typing import Optional
from urllib.parse import urlsplit

_BLOCKED_NAMES = ("localhost",)
_BLOCKED_SUFFIXES = (".internal", ".local", ".localhost")


class BlockedAddress(ValueError):
    """The URL points somewhere a caller may not make the service fetch from."""


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def check_public_http_url(url: str, resolve=socket.getaddrinfo) -> None:
    """Raise BlockedAddress unless `url` is http(s) and every address of its host is public."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise BlockedAddress(f"not an http(s) URL: {url!r}")
    if parts.username or parts.password:
        raise BlockedAddress("credentials in a URL are not accepted")
    if host in _BLOCKED_NAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise BlockedAddress(f"host {host!r} is internal")
    try:
        literal: Optional[str] = str(ipaddress.ip_address(host))
    except ValueError:
        literal = None
        if "." not in host:
            # A bare name ("metadata") is resolved through the VM's search domains.
            raise BlockedAddress(f"host {host!r} is not a public name")
    if literal is not None:
        addresses = [literal]
    else:
        try:
            infos = resolve(host, parts.port or (443 if parts.scheme == "https" else 80))
        except OSError as error:
            raise BlockedAddress(f"host {host!r} does not resolve: {error}") from error
        addresses = [str(info[4][0]) for info in infos]
    if not addresses:
        raise BlockedAddress(f"host {host!r} has no address")
    for address in addresses:
        if not _is_public(address):
            raise BlockedAddress(f"host {host!r} resolves to a non-public address")


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        check_public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_public_url(url: str, timeout: float, headers: dict | None = None):
    """urlopen() for a caller-supplied URL: checks the URL and every redirect hop. `headers` are sent with the
    first request (e.g. a Range header)."""
    check_public_http_url(url)
    opener = urllib.request.build_opener(_GuardedRedirect)
    target = urllib.request.Request(url, headers=headers) if headers else url
    return opener.open(target, timeout=timeout)  # noqa: S310 - scheme and host checked above
