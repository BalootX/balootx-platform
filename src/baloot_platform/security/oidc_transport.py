from __future__ import annotations

import ipaddress
from concurrent.futures import ThreadPoolExecutor
from socket import SOCK_STREAM, getaddrinfo
from threading import BoundedSemaphore
from time import monotonic

import httpcore
import httpx


_DNS_WORKERS = 4
_resolver = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="oidc-dns")
_resolver_slots = BoundedSemaphore(_DNS_WORKERS)


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise httpcore.ConnectTimeout("OIDC provider connection deadline expired")
    return seconds


def _resolve(host: str, port: int, deadline: float):
    if not _resolver_slots.acquire(timeout=_remaining(deadline)):
        raise httpcore.ConnectTimeout("OIDC provider name resolution deadline expired")
    try:
        answer = _resolver.submit(getaddrinfo, host, port, type=SOCK_STREAM)
    except BaseException:
        _resolver_slots.release()
        raise
    answer.add_done_callback(lambda _: _resolver_slots.release())
    try:
        return answer.result(timeout=_remaining(deadline))
    except TimeoutError:
        raise httpcore.ConnectTimeout("OIDC provider name resolution deadline expired") from None


def _public_addresses(host: str, port: int, deadline: float) -> tuple[str, ...]:
    error = "host must resolve to public IP addresses"
    try:
        answers = _resolve(host, port, deadline)
    except OSError:
        raise ValueError(error) from None
    addresses = tuple(dict.fromkeys(answer[4][0] for answer in answers))
    if not addresses:
        raise ValueError(error)
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.is_site_local:
                raise ValueError(error)
            ip = ip.ipv4_mapped or ip
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError(error)
    return addresses


def require_public_oidc_host(url: httpx.URL, timeout: float) -> None:
    try:
        _public_addresses(url.raw_host.decode("ascii"), url.port or 443, monotonic() + timeout)
    except httpcore.ConnectTimeout:
        raise ValueError("host resolution exceeded the provider timeout") from None


class _OidcDialStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, deadline: float):
        self._stream = stream
        self._deadline = deadline

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        try:
            return self._stream.start_tls(ssl_context, server_hostname, _remaining(self._deadline))
        except BaseException:
            self._stream.close()
            raise

    def read(self, max_bytes, timeout=None):
        return self._stream.read(max_bytes, timeout)

    def write(self, buffer, timeout=None):
        self._stream.write(buffer, timeout)

    def close(self):
        self._stream.close()

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)


class _OidcNetworkBackend(httpcore.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if timeout is None:
            raise httpcore.ConnectTimeout("OIDC provider connections require a deadline")
        deadline = monotonic() + timeout
        try:
            addresses = _public_addresses(host, port, deadline)
        except ValueError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        # HTTP Core keeps the original origin and TLS name. Only the TCP dial uses the checked address.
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
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_OidcNetworkBackend(),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise httpx.UnsupportedProtocol("OIDC provider requests require HTTPS", request=request)
        url = httpcore.URL(
            scheme=request.url.raw_scheme, host=request.url.raw_host,
            port=request.url.port, target=request.url.raw_path,
        )
        try:
            response = self._pool.request(
                request.method, url, headers=request.headers.raw,
                content=request.stream, extensions=request.extensions,
            )
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise httpx.RequestError(str(exc), request=request) from exc
        return httpx.Response(
            response.status, headers=response.headers,
            content=response.content, extensions=response.extensions,
        )

    def close(self) -> None:
        self._pool.close()


def oidc_http_client() -> httpx.Client:
    return httpx.Client(transport=_OidcTransport(), follow_redirects=False)
