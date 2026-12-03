from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import ssl
from threading import Barrier, Thread

import httpcore
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from baloot_platform.security import OidcCallbackService, OidcProviderConfig, PkceTransactionStore
from baloot_platform.security import oidc_transport


@pytest.fixture
def oidc_tls_server(tmp_path, monkeypatch, oidc_dns):
    hosts = ("issuer.example", "token.example", "keys.example")
    key = Ed25519PrivateKey.generate()
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, hosts[0])])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts]), critical=False)
        .sign(key, None)
    )
    cert_path, key_path = tmp_path / "fixture.crt", tmp_path / "fixture.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_path, key_path)
    handshakes, requests, responses = [], [], {}

    def server_name(connection, name, _context):
        connection.fixture_name = name
        handshakes.append(name)

    context.set_servername_callback(server_name)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def dispatch(self):
            host, _, _ = self.headers["Host"].partition(":")
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((host, self.path))
            status, headers, data = responses[(host, self.path)]()
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = dispatch
        do_POST = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        dial = httpcore.SyncBackend.connect_tcp

        def fixture_socket(backend, address, port, *args):
            assert address == "2606:4700::1"
            assert port == server.server_port
            return dial(backend, "127.0.0.1", port, *args)

        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fixture_socket)
        try:
            yield server.server_port, handshakes, requests, responses
        finally:
            server.shutdown()
            listener.join(timeout=5)


def test_oidc_tls_pool_reuses_only_the_verified_authority(oidc_tls_server):
    port, handshakes, requests, responses = oidc_tls_server
    simultaneous = Barrier(2)

    def probe():
        simultaneous.wait(timeout=5)
        return 200, {}, {"ok": True}

    hosts = ("issuer.example", "token.example")
    for host in hosts:
        responses[host, "/probe"] = probe
    with oidc_transport.oidc_http_client() as client, ThreadPoolExecutor(max_workers=2) as callers:
        first = list(callers.map(lambda host: client.get(f"https://{host}:{port}/probe"), hosts))
        assert all(response.json() == {"ok": True} for response in first)
        responses["issuer.example", "/probe"] = lambda: (200, {}, {})
        assert client.get(f"https://issuer.example:{port}/probe").status_code == 200
        assert sorted(handshakes) == list(hosts)
        with pytest.raises(httpx.RequestError):
            client.get(f"https://mismatch.example:{port}/probe")
        assert handshakes[-1] == "mismatch.example"
        assert ("mismatch.example", "/probe") not in requests


@pytest.mark.parametrize("phase", ["token", "discovery", "keys", "keys-address"])
def test_oidc_provider_calls_refuse_redirects_and_recheck_signing_key_connection(
    oidc_tls_server, monkeypatch, phase,
):
    import jwt

    port, _, requests, responses = oidc_tls_server
    issuer = f"https://issuer.example:{port}"
    jwks = f"https://keys.example:{port}/keys"
    provider = OidcProviderConfig(
        "demo", issuer, issuer + "/authorize", f"https://token.example:{port}/token",
        "fixture-client", "https://app.example/callback", allowed_algorithms=("EdDSA",),
    )
    key = Ed25519PrivateKey.generate()
    transaction = PkceTransactionStore()
    started = transaction.create("demo")
    signed = jwt.encode({"nonce": started.nonce}, key, algorithm="EdDSA", headers={"kid": "fixture"})
    token = ("token.example", "/token")
    discovery = ("issuer.example", "/.well-known/openid-configuration")
    keys = ("keys.example", "/keys")
    responses[token] = lambda: (200, {}, {"id_token": signed})
    responses[discovery] = lambda: (200, {}, {"issuer": issuer, "jwks_uri": jwks})
    if phase == "keys-address":
        original = oidc_transport.getaddrinfo
        key_answers = 0

        def resolving(host, port, *, type):
            nonlocal key_answers
            if host == "keys.example":
                key_answers += 1
                if key_answers == 2:
                    return socket.getaddrinfo("::ffff:127.0.0.1", port, type=type, flags=socket.AI_NUMERICHOST)
            return original(host, port, type=type)

        monkeypatch.setattr(oidc_transport, "getaddrinfo", resolving)
    else:
        redirected = {"token": token, "discovery": discovery, "keys": keys}[phase]
        responses[redirected] = lambda: (302, {"Location": issuer + "/elsewhere"}, {})

    with oidc_transport.oidc_http_client() as client:
        service = OidcCallbackService({"demo": provider}, transaction, http_client=client)
        with pytest.raises(httpx.HTTPStatusError if phase == "token" else ValueError):
            service.complete(provider_id="demo", state=started.state, code="fixture-code")
    assert requests == {
        "token": [token], "discovery": [token, discovery], "keys": [token, discovery, keys],
        "keys-address": [token, discovery],
    }[phase]
    if phase == "keys-address":
        assert key_answers == 2


def test_oidc_dns_and_candidate_dials_share_the_connect_deadline(oidc_dns, monkeypatch):
    now = 10.0
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    oidc_dns["issuer.example"] = ("2606:4700::1", "2606:4700::2")
    original = oidc_transport._resolve
    attempts = []

    def resolve(host, port, deadline):
        nonlocal now
        assert deadline == 15
        now += 2
        return original(host, port, deadline)

    def connect(_backend, address, _port, timeout, *_):
        nonlocal now
        attempts.append((address, timeout))
        now += 2
        raise httpcore.ConnectError("fixture refused")

    monkeypatch.setattr(oidc_transport, "_resolve", resolve)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    with oidc_transport.oidc_http_client() as client, pytest.raises(httpx.RequestError):
        client.get("https://issuer.example", timeout=5)
    assert attempts == [("2606:4700::1", 3), ("2606:4700::2", 1)]


def test_oidc_resolver_deadline_does_not_wait_for_a_late_answer(monkeypatch):
    class BusyResolver:
        def add_done_callback(self, callback):
            callback(self)

        def result(self, timeout):
            assert timeout == 2
            raise TimeoutError

    monkeypatch.setattr(oidc_transport, "monotonic", lambda: 10.0)
    monkeypatch.setattr(oidc_transport._resolver, "submit", lambda *args, **kwargs: BusyResolver())
    with oidc_transport.oidc_http_client() as client, pytest.raises(httpx.TimeoutException, match="resolution deadline"):
        client.get("https://issuer.example", timeout=2)


def test_oidc_tls_gets_the_remaining_connection_budget(oidc_dns, monkeypatch):
    now = 10.0
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    stream = object()
    tls = []

    class TcpStream:
        def start_tls(self, _context, host, timeout):
            tls.append((host, timeout))
            return stream

    def connect(_backend, address, port, timeout, *_):
        nonlocal now
        assert (address, port, timeout) == ("2606:4700::1", 443, 5)
        now += 3
        return TcpStream()

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    backend = oidc_transport._OidcNetworkBackend()
    tcp = backend.connect_tcp("issuer.example", 443, timeout=5)
    assert tcp.start_tls(ssl.create_default_context(), "issuer.example", timeout=5) is stream
    assert tls == [("issuer.example", 2)]
