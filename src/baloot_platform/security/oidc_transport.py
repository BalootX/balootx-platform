from __future__ import annotations

import gzip
import ipaddress
import json
import zlib
from contextlib import closing, contextmanager
from contextvars import ContextVar
from io import BytesIO
from socket import SOCK_STREAM, getaddrinfo
from time import monotonic

import httpcore
import httpx

MAX_RESPONSE_BYTES = 128 * 1024
_deadline: ContextVar[float | None] = ContextVar("oidc_deadline", default=None)
_special_ipv6 = tuple(map(ipaddress.IPv6Network, (
    "::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/32", "2001:db8::/32", "2002::/16", "3fff::/20",
)))


@contextmanager
def provider_deadline(seconds: float):
    if _deadline.get() is not None:
        yield
        return
    token = _deadline.set(monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining() -> float:
    deadline = _deadline.get()
    if deadline is None:
        raise RuntimeError("OIDC provider operations require a deadline")
    interval = deadline - monotonic()
    if interval <= 0:
        raise httpx.TimeoutException("OIDC provider deadline expired")
    return interval


def require_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if (
        not address.is_global or address.is_private or address.is_reserved or address.is_multicast
        or isinstance(address, ipaddress.IPv6Address)
        and (address.is_site_local or any(address in network for network in _special_ipv6))
    ):
        raise ValueError("OIDC provider address must be public")


def oidc_http_transport(**kwargs) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(**kwargs)
    backend = transport._pool._network_backend
    connect = backend.connect_tcp

    def connect_tcp(host, port, timeout=None, local_address=None, socket_options=None):
        remaining()
        try:
            answers = getaddrinfo(host, port, type=SOCK_STREAM)
            addresses = tuple(dict.fromkeys(answer[4][0] for answer in answers))
            if not addresses:
                raise ValueError("OIDC provider returned no addresses")
            for address in addresses:
                require_public_address(ipaddress.ip_address(address))
        except (OSError, ValueError):
            raise httpcore.ConnectError("OIDC provider did not resolve to public addresses") from None
        # Keep HTTPcore's original origin, Host header, and TLS name. Only TCP uses the checked IP.
        for index, address in enumerate(addresses):
            allowance = remaining() / (len(addresses) - index)
            try:
                stream = connect(address, port, allowance, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
            else:
                try:
                    remaining()
                except httpx.TimeoutException:
                    stream.close()
                    raise
                return stream

    backend.connect_tcp = connect_tcp
    return transport


def provider_json(client: httpx.Client | httpx.HTTPTransport, method: str, url: httpx.URL, *, data=None):
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
    timeout = remaining()
    if isinstance(client, httpx.BaseTransport):
        request = httpx.Request(
            method, url, headers=headers, data=data, extensions={"timeout": httpx.Timeout(timeout).as_dict()},
        )
        response = client.handle_request(request)
        response.request = request
    else:
        request = client.build_request(method, url, headers=headers, data=data, timeout=timeout)
        response = client.send(request, stream=True, follow_redirects=False)
    with closing(response):
        response.raise_for_status()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in {"identity", "gzip"}:
            raise ValueError("Unsupported OIDC provider response encoding")
        raw = bytearray()
        for chunk in response.iter_raw() if not response.is_stream_consumed else (response.content,):
            remaining()
            if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("OIDC provider response exceeds the byte limit")
            raw.extend(chunk)
    remaining()
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
                raw = stream.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            raise ValueError("Invalid OIDC provider gzip response") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("OIDC provider response exceeds the byte limit")
    remaining()
    value = json.loads(raw)
    remaining()
    return value
