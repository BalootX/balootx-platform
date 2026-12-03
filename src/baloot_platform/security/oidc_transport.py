from __future__ import annotations

import ipaddress
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from socket import SOCK_STREAM, getaddrinfo
from threading import BoundedSemaphore
from time import monotonic

import httpcore
import httpx


_DNS_WORKERS = 4
_PROCESSING_WORKERS = 4
_POOL_CONNECTIONS = 10
_MAX_RESPONSE_BYTES = 1024 * 1024
_resolver = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="oidc-dns")
_resolver_slots = BoundedSemaphore(_DNS_WORKERS)
_processor = ThreadPoolExecutor(max_workers=_PROCESSING_WORKERS, thread_name_prefix="oidc-parse")
_processor_slots = BoundedSemaphore(_PROCESSING_WORKERS)
_io_deadline: ContextVar[float | None] = ContextVar("oidc_io_deadline", default=None)

_IPV6_TRANSLATION_AND_DOCUMENTATION = tuple(map(ipaddress.IPv6Network, (
    "::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/32", "2001:db8::/32", "2002::/16", "3fff::/20",
)))


@contextmanager
def oidc_io_budget(timeout: float):
    deadline = monotonic() + timeout
    existing = _io_deadline.get()
    if existing is not None:
        deadline = min(existing, deadline)
    token = _io_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _io_deadline.reset(token)


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise httpcore.ConnectTimeout("OIDC provider connection deadline expired")
    return seconds


def oidc_remaining() -> float:
    deadline = _io_deadline.get()
    if deadline is None:
        raise RuntimeError("OIDC provider operations require a deadline")
    return _remaining(deadline)


def _io_timeout(timeout: float | None) -> float | None:
    deadline = _io_deadline.get()
    if deadline is None:
        return timeout
    remaining = _remaining(deadline)
    return remaining if timeout is None else min(timeout, remaining)


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_private or ip.is_reserved or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return not ip.is_site_local and not any(ip in network for network in _IPV6_TRANSLATION_AND_DOCUMENTATION)
    return True


def _bounded_work(executor, slots, work, deadline, timeout_error):
    if not slots.acquire(timeout=_remaining(deadline)):
        raise timeout_error
    try:
        answer = executor.submit(copy_context().run, work)
    except BaseException:
        slots.release()
        raise
    answer.add_done_callback(lambda _: slots.release())
    try:
        result = answer.result(timeout=_remaining(deadline))
    except TimeoutError:
        raise timeout_error from None
    _remaining(deadline)
    return result


def _resolve(host: str, port: int, deadline: float):
    return _bounded_work(
        _resolver, _resolver_slots, lambda: getaddrinfo(host, port, type=SOCK_STREAM), deadline,
        httpcore.ConnectTimeout("OIDC provider name resolution deadline expired"),
    )


def process_oidc_response(work):
    deadline = _io_deadline.get()
    if deadline is None:
        raise RuntimeError("OIDC provider operations require a deadline")
    return _bounded_work(
        _processor, _processor_slots, work, deadline,
        httpcore.ReadTimeout("OIDC provider response processing deadline expired"),
    )


def _decode_response(body: bytes, encodings: list[bytes]) -> bytes:
    for encoding in reversed(encodings):
        if encoding in {b"", b"identity"}:
            continue
        if encoding not in {b"gzip", b"deflate"}:
            raise ValueError("Unsupported OIDC provider response encoding")
        modes = (16 + zlib.MAX_WBITS,) if encoding == b"gzip" else (zlib.MAX_WBITS, -zlib.MAX_WBITS)
        for mode in modes:
            decoder = zlib.decompressobj(mode)
            try:
                decoded = decoder.decompress(body, _MAX_RESPONSE_BYTES + 1)
                break
            except zlib.error:
                if mode == modes[-1]:
                    raise ValueError("Invalid OIDC provider response encoding") from None
        if len(decoded) > _MAX_RESPONSE_BYTES or decoder.unconsumed_tail:
            raise ValueError("OIDC provider response exceeds the byte limit")
        if not decoder.eof:
            raise ValueError("Incomplete OIDC provider response encoding")
        body = decoded
    return body


def _public_addresses(host: str, port: int, deadline: float) -> tuple[str, ...]:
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


def require_public_oidc_host(url: httpx.URL, timeout: float) -> None:
    try:
        with oidc_io_budget(timeout) as deadline:
            _public_addresses(url.raw_host.decode("ascii"), url.port or 443, deadline)
            _remaining(deadline)
    except httpcore.ConnectTimeout:
        raise OidcResolutionDeadline("host resolution exceeded the provider timeout") from None


class _OidcDialStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, deadline: float | None):
        self._stream = stream
        self._deadline = deadline

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        try:
            remaining = _remaining(self._deadline) if self._deadline is not None else _io_timeout(timeout)
            stream = self._stream.start_tls(ssl_context, server_hostname, remaining)
            return _OidcDialStream(stream, None)
        except BaseException:
            self._stream.close()
            raise

    def read(self, max_bytes, timeout=None):
        return self._stream.read(max_bytes, _io_timeout(timeout))

    def write(self, buffer, timeout=None):
        self._stream.write(buffer, _io_timeout(timeout))

    def close(self):
        self._stream.close()

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)


class _OidcNetworkBackend(httpcore.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if timeout is None:
            raise httpcore.ConnectTimeout("OIDC provider connections require a deadline")
        with oidc_io_budget(timeout) as deadline:
            try:
                addresses = _public_addresses(host, port, deadline)
            except ValueError as exc:
                raise httpcore.ConnectError(str(exc)) from exc
            # Keep the original origin and TLS name. Only the TCP dial uses the checked address.
            for address in addresses:
                try:
                    stream = super().connect_tcp(
                        address, port, _remaining(deadline), local_address, socket_options,
                    )
                except (httpcore.ConnectError, httpcore.ConnectTimeout):
                    if address == addresses[-1]:
                        raise
                else:
                    return _OidcDialStream(stream, deadline)


class _OidcTransport(httpx.BaseTransport):
    def __init__(self):
        self._slots = BoundedSemaphore(_POOL_CONNECTIONS)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_OidcNetworkBackend(),
            max_connections=_POOL_CONNECTIONS,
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
                if not self._slots.acquire(timeout=_remaining(deadline)):
                    raise httpcore.PoolTimeout("OIDC provider connection pool deadline expired")
                try:
                    remaining = _remaining(deadline)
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
                        headers=[*headers, (b"accept-encoding", b"gzip, deflate")],
                        content=request.stream, extensions={**request.extensions, "timeout": timeouts},
                    ) as response:
                        body = bytearray()
                        for chunk in response.iter_stream():
                            if len(chunk) > _MAX_RESPONSE_BYTES - len(body):
                                raise httpx.DecodingError("OIDC provider response exceeds the byte limit", request=request)
                            body.extend(chunk)
                        encodings = [
                            encoding.strip().lower() for key, value in response.headers
                            if key.lower() == b"content-encoding" for encoding in value.split(b",")
                        ]
                        content = bytes(body)
                        if encodings:
                            try:
                                content = process_oidc_response(lambda: _decode_response(content, encodings))
                            except ValueError as exc:
                                raise httpx.DecodingError(str(exc), request=request) from None
                        result = httpx.Response(
                            response.status, headers=[
                                (key, value) for key, value in response.headers
                                if key.lower() not in {b"set-cookie", b"set-cookie2", b"content-encoding", b"content-length"}
                            ],
                            content=content, extensions=response.extensions,
                        )
                        _remaining(deadline)
                        return result
                finally:
                    self._slots.release()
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
