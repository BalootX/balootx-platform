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


def _io_timeout(timeout):
    budget = remaining()
    return budget if timeout is None else min(timeout, budget)


class _DeadlineStream(httpcore.NetworkStream):
    def __init__(self, stream):
        self._stream = stream

    def read(self, max_bytes, timeout=None):
        data = self._stream.read(max_bytes, _io_timeout(timeout))
        remaining()
        return data

    def write(self, buffer, timeout=None):
        self._stream.write(buffer, _io_timeout(timeout))
        remaining()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = self._stream
        try:
            stream = stream.start_tls(ssl_context, server_hostname, _io_timeout(timeout))
            remaining()
        except BaseException:
            stream.close()
            raise
        return _DeadlineStream(stream)

    def close(self):
        self._stream.close()

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)


def oidc_http_transport(**kwargs) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(**kwargs)
    backend = transport._pool._network_backend
    connect = backend.connect_tcp

    def connect_tcp(host, port, timeout=None, local_address=None, socket_options=None):
        remaining()
        try:
            # shortcut: getaddrinfo is bounded by the OS resolver timeout, not the provider deadline; move to a cancellable resolver if provider DNS stalls are observed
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
            if timeout is not None:
                allowance = min(timeout, allowance)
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
                return _DeadlineStream(stream)

    backend.connect_tcp = connect_tcp
    return transport


def provider_json(transport: httpx.BaseTransport, method: str, url: httpx.URL, *, data=None):
    request = httpx.Request(
        method, url, data=data, headers={"Accept": "application/json", "Accept-Encoding": "gzip"},
        extensions={"timeout": httpx.Timeout(remaining()).as_dict()},
    )
    response = transport.handle_request(request)
    response.request = request
    with closing(response):
        response.raise_for_status()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in {"identity", "gzip"}:
            raise ValueError("Unsupported OIDC provider response encoding")
        raw = bytearray()
        for chunk in response.iter_raw():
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
