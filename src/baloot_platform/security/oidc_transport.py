from __future__ import annotations

import gzip
import ipaddress
import json
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from io import BytesIO
from socket import SOCK_STREAM, getaddrinfo
from threading import BoundedSemaphore
from time import monotonic

import httpcore
import httpx


_DNS_WORKERS = 4
_POOL_CONNECTIONS = 10
_KEEPALIVE_SECONDS = 5
_MAX_RESPONSE_BYTES = 128 * 1024
_resolver = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="oidc-dns")
_resolver_slots = BoundedSemaphore(_DNS_WORKERS)

_IPV6_TRANSLATION_AND_DOCUMENTATION = tuple(map(ipaddress.IPv6Network, (
    "::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/32", "2001:db8::/32", "2002::/16", "3fff::/20",
)))


@dataclass(frozen=True, slots=True)
class OidcDeadline:
    expires_at: float

    def remaining(self) -> float:
        seconds = self.expires_at - monotonic()
        if seconds <= 0:
            raise httpcore.ConnectTimeout("OIDC provider deadline expired")
        return seconds

    @contextmanager
    def locked(self, lock, timeout_error):
        if not lock.acquire(timeout=self.remaining()):
            raise timeout_error
        try:
            self.remaining()
            yield
        finally:
            lock.release()

    def checked(self, operation, *args, **kwargs):
        self.remaining()
        result = operation(*args, **kwargs)
        self.remaining()
        return result


_io_deadline: ContextVar[OidcDeadline | None] = ContextVar("oidc_io_deadline", default=None)


@contextmanager
def oidc_io_budget(timeout: float):
    existing = _io_deadline.get()
    if existing is not None:
        yield existing
        return
    deadline = OidcDeadline(monotonic() + timeout)
    token = _io_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _io_deadline.reset(token)


def current_oidc_deadline() -> OidcDeadline:
    deadline = _io_deadline.get()
    if deadline is None:
        raise RuntimeError("OIDC provider operations require a deadline")
    return deadline


def _io_timeout(timeout: float | None) -> float:
    remaining = current_oidc_deadline().remaining()
    return remaining if timeout is None else min(timeout, remaining)


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_private or ip.is_reserved or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return not ip.is_site_local and not any(ip in network for network in _IPV6_TRANSLATION_AND_DOCUMENTATION)
    return True


def require_public_oidc_literal(host: str) -> None:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    if not _is_public_address(host):
        raise ValueError("host must use a public IP address")


def _resolve(host: str, port: int, deadline: OidcDeadline):
    if not _resolver_slots.acquire(timeout=deadline.remaining()):
        raise httpcore.ConnectTimeout("OIDC provider name resolution deadline expired")
    try:
        deadline.remaining()
        answer = _resolver.submit(getaddrinfo, host, port, type=SOCK_STREAM)
    except BaseException:
        _resolver_slots.release()
        raise
    answer.add_done_callback(lambda _: _resolver_slots.release())
    try:
        result = answer.result(timeout=deadline.remaining())
    except httpcore.TimeoutException:
        answer.cancel()
        raise
    except TimeoutError:
        answer.cancel()
        raise httpcore.ConnectTimeout("OIDC provider name resolution deadline expired") from None
    deadline.remaining()
    return result


def read_oidc_json(body: bytes):
    if len(body) > _MAX_RESPONSE_BYTES:
        raise ValueError("OIDC provider response exceeds the byte limit")
    try:
        return json.loads(body.decode("utf-8-sig"))
    except RecursionError:
        raise ValueError("OIDC response JSON is too deeply nested") from None


def _decode_response(body: bytes, encodings: list[bytes]) -> bytes:
    if not encodings or encodings == [b"identity"]:
        return body
    if encodings != [b"gzip"]:
        raise ValueError("Unsupported OIDC provider response encoding")
    try:
        with gzip.GzipFile(fileobj=BytesIO(body)) as decoded:
            content = decoded.read(_MAX_RESPONSE_BYTES + 1)
    except (OSError, EOFError, zlib.error):
        raise ValueError("Invalid OIDC provider gzip response") from None
    if not body:
        raise ValueError("Invalid OIDC provider gzip response")
    if len(content) > _MAX_RESPONSE_BYTES:
        raise ValueError("OIDC provider response exceeds the byte limit")
    return content


def _public_addresses(host: str, port: int, deadline: OidcDeadline) -> tuple[str, ...]:
    error = "host must resolve to public IP addresses"
    try:
        answers = _resolve(host, port, deadline)
    except OSError:
        raise ValueError(error) from None
    addresses = tuple(dict.fromkeys(answer[4][0] for answer in answers))
    if not addresses or any(not _is_public_address(address) for address in addresses):
        raise ValueError(error)
    return addresses


class OidcResolutionDeadline(ValueError):
    pass


class _OidcDialStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream):
        self._stream = stream

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = self._stream
        try:
            stream = stream.start_tls(ssl_context, server_hostname, _io_timeout(timeout))
            current_oidc_deadline().remaining()
            return _OidcDialStream(stream)
        except BaseException:
            stream.close()
            raise

    def read(self, max_bytes, timeout=None):
        data = self._stream.read(max_bytes, _io_timeout(timeout))
        current_oidc_deadline().remaining()
        return data

    def write(self, buffer, timeout=None):
        self._stream.write(buffer, _io_timeout(timeout))
        current_oidc_deadline().remaining()

    def close(self):
        self._stream.close()

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)


class _OidcNetworkBackend(httpcore.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        deadline = current_oidc_deadline()
        try:
            addresses = _public_addresses(host, port, deadline)
        except ValueError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        # Keep the original origin and TLS name. Only the TCP dial uses the checked address.
        for index, address in enumerate(addresses):
            allowance = deadline.remaining() / (len(addresses) - index)
            try:
                stream = super().connect_tcp(address, port, allowance, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
            else:
                try:
                    deadline.remaining()
                except httpcore.TimeoutException:
                    stream.close()
                    raise
                return _OidcDialStream(stream)


class _OidcTransport(httpx.BaseTransport):
    def __init__(self):
        self._slots = BoundedSemaphore(_POOL_CONNECTIONS)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_OidcNetworkBackend(),
            max_connections=_POOL_CONNECTIONS,
            keepalive_expiry=_KEEPALIVE_SECONDS,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise httpx.UnsupportedProtocol("OIDC provider requests require HTTPS", request=request)
        url = httpcore.URL(
            scheme=request.url.raw_scheme, host=request.url.raw_host,
            port=request.url.port, target=request.url.raw_path,
        )
        timeout = request.extensions.get("timeout", {}).get("connect")
        if timeout is None:
            raise httpx.ConnectTimeout("OIDC provider requests require a deadline", request=request)
        try:
            with oidc_io_budget(timeout) as deadline:
                # Admit one request per available HTTP/1.1 connection before entering HTTPcore's queue.
                with deadline.locked(self._slots, httpcore.PoolTimeout("OIDC provider connection pool deadline expired")):
                    remaining = deadline.remaining()
                    timeouts = {
                        phase: remaining if value is None else min(value, remaining)
                        for phase, value in request.extensions["timeout"].items()
                    }
                    headers = [
                        (key, value) for key, value in request.headers.raw
                        if key.lower() not in {b"cookie", b"accept-encoding"}
                    ]
                    with self._pool.stream(
                        request.method, url,
                        headers=[*headers, (b"accept-encoding", b"gzip")],
                        content=request.stream, extensions={**request.extensions, "timeout": timeouts},
                    ) as response:
                        body = bytearray()
                        for chunk in response.iter_stream():
                            if len(chunk) > _MAX_RESPONSE_BYTES - len(body):
                                raise httpx.DecodingError("OIDC provider response exceeds the byte limit", request=request)
                            body.extend(chunk)
                encodings = [
                    value.strip().lower() for key, value in response.headers
                    if key.lower() == b"content-encoding"
                ]
                try:
                    content = deadline.checked(_decode_response, bytes(body), encodings)
                except ValueError as exc:
                    raise httpx.DecodingError(str(exc), request=request) from None
                return httpx.Response(
                    response.status, headers=[
                        (key, value) for key, value in response.headers
                        if key.lower() not in {b"set-cookie", b"set-cookie2", b"content-encoding", b"content-length"}
                    ],
                    content=content, extensions=response.extensions,
                )
        except httpcore.PoolTimeout as exc:
            raise httpx.PoolTimeout(str(exc), request=request) from exc
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise httpx.RequestError(str(exc), request=request) from exc

    def close(self) -> None:
        self._pool.close()


class OidcHttpClient:
    """Send provider requests directly through the pool without cookies or URL logging."""

    def __init__(self):
        self._transport = _OidcTransport()

    def __enter__(self) -> OidcHttpClient:
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._transport.close()

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> httpx.Response:
        return self._request("POST", url, **kwargs)

    def _request(
        self, method: str, url: str, *, timeout: float = 5, follow_redirects: bool = False,
        data=None, headers=None,
    ) -> httpx.Response:
        if follow_redirects:
            raise ValueError("OIDC provider requests cannot follow redirects")
        request = httpx.Request(
            method, url, data=data, headers=headers,
            extensions={"timeout": httpx.Timeout(timeout).as_dict()},
        )
        response = self._transport.handle_request(request)
        response.request = request
        return response


def oidc_http_client() -> OidcHttpClient:
    return OidcHttpClient()
