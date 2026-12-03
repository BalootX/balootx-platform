from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from ipaddress import IPv4Address
from multiprocessing import get_context
from os import getpid
import socket
import ssl
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from baloot_platform.security import OidcCallbackService, OidcProviderConfig, PkceTransactionStore
from baloot_platform.security.oidc import OidcSigningKeyError
from baloot_platform.security import oidc_transport


@pytest.fixture
def oidc_tls_server(tmp_path, monkeypatch, oidc_dns):
    hosts = ("issuer.example", "token.example", "keys.example", "issuer.provider.example", "keys.provider.example")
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
    handshakes, requests, responses, cookies = [], [], {}, []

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
            assert self.connection.fixture_name == host
            cookies.append(self.headers.get("Cookie"))
            status, headers, data = responses[(host, self.path)]()
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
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
            yield server.server_port, handshakes, requests, responses, cookies
        finally:
            server.shutdown()
            listener.join(timeout=5)


def test_oidc_tls_pool_isolates_the_verified_authority(oidc_tls_server):
    port, handshakes, requests, responses, _ = oidc_tls_server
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
        assert len(handshakes) == len(hosts) and set(handshakes) == set(hosts)
        # The handler checks the TLS name whether the pool keeps the first socket or opens a new one.
        responses["issuer.example", "/probe"] = lambda: (200, {}, {})
        assert client.get(f"https://issuer.example:{port}/probe").status_code == 200
        assert set(handshakes) == set(hosts)
        verified_handshakes = len(handshakes)
        with pytest.raises(httpx.RequestError):
            client.get(f"https://mismatch.example:{port}/probe")
        assert handshakes[verified_handshakes:] == ["mismatch.example"]
        assert ("mismatch.example", "/probe") not in requests


def test_oidc_idle_pool_connection_expires_and_resolves_again(oidc_tls_server, monkeypatch):
    from httpcore._sync import http11

    port, handshakes, _, responses, _ = oidc_tls_server
    host = "issuer.example"
    url = f"https://{host}:{port}/probe"
    responses[host, "/probe"] = lambda: (200, {}, {})
    clock = 10.0
    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=lambda: clock))
    resolve = oidc_transport.getaddrinfo
    lookups = []

    def lookup(name, *args, **kwargs):
        lookups.append(name)
        return resolve(name, *args, **kwargs)

    monkeypatch.setattr(oidc_transport, "getaddrinfo", lookup)
    with oidc_transport.oidc_http_client() as client:
        assert client.get(url).status_code == 200
        clock += 4
        assert client.get(url).status_code == 200
        assert handshakes == lookups == [host]
        clock += 6
        assert client.get(url).status_code == 200
        assert handshakes == lookups == [host, host]


@pytest.mark.parametrize("phase", ["token", "discovery", "keys", "keys-address"])
def test_oidc_provider_calls_refuse_redirects_and_recheck_signing_key_connection(
    oidc_tls_server, monkeypatch, phase,
):
    import jwt

    port, _, requests, responses, _ = oidc_tls_server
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
                return socket.getaddrinfo("::ffff:808:808", port, type=type, flags=socket.AI_NUMERICHOST)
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
        assert key_answers == 1


def test_oidc_dns_and_candidate_dials_share_the_connect_deadline(oidc_dns, monkeypatch):
    now = 10.0
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    ipv4 = str(IPv4Address(bytes((8, 8, 4, 4))))
    oidc_dns["issuer.example"] = ("2606:4700::1", ipv4)
    original = oidc_transport._resolve
    attempts = []

    def resolve(host, port, deadline):
        nonlocal now
        assert deadline.expires_at == 15
        now += 2
        return original(host, port, deadline)

    class Stream:
        def start_tls(self, _context, host, timeout):
            assert (host, timeout) == ("issuer.example", 1.5)
            return self

    def connect(_backend, address, _port, timeout, *_):
        nonlocal now
        attempts.append((address, timeout))
        if len(attempts) == 1:
            now += timeout
            raise httpcore.ConnectTimeout("fixture first route exhausted its allowance")
        return Stream()

    monkeypatch.setattr(oidc_transport, "_resolve", resolve)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    with oidc_transport.oidc_io_budget(5):
        backend = oidc_transport._OidcNetworkBackend()
        tcp = backend.connect_tcp("issuer.example", 443, timeout=5)
        tcp.start_tls(ssl.create_default_context(), "issuer.example", timeout=5)
    assert attempts == [("2606:4700::1", 1.5), (ipv4, 1.5)]


def test_oidc_resolver_deadline_does_not_wait_for_a_late_answer(monkeypatch):
    class BusyResolver:
        def add_done_callback(self, callback):
            callback(self)

        def result(self, timeout):
            assert timeout == 2
            raise TimeoutError

        def cancel(self):
            return False

    monkeypatch.setattr(oidc_transport, "monotonic", lambda: 10.0)
    monkeypatch.setattr(oidc_transport._resolver, "submit", lambda *args, **kwargs: BusyResolver())
    with oidc_transport.oidc_http_client() as client, pytest.raises(httpx.TimeoutException, match="resolution deadline"):
        client.get("https://issuer.example", timeout=2)


def test_oidc_tls_gets_the_remaining_connection_budget(oidc_dns, monkeypatch):
    now = 10.0
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    class SecureStream:
        def get_extra_info(self, name):
            assert name == "fixture"
            return "secure"

    stream = SecureStream()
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
    with oidc_transport.oidc_io_budget(5):
        tcp = backend.connect_tcp("issuer.example", 443, timeout=5)
        secured = tcp.start_tls(ssl.create_default_context(), "issuer.example", timeout=5)
    assert secured.get_extra_info("fixture") == "secure"
    assert tls == [("issuer.example", 2)]


@pytest.mark.parametrize("address", [
    pytest.param("::ffff:808:808", id="mapped-public"),
    pytest.param("::808:808", id="compatible-public"),
    pytest.param("::ffff:0:808:808", id="ipv4-translation"),
    pytest.param("64:ff9b::808:808", id="nat64"),
    pytest.param("64:ff9b:1::808:808", id="local-nat64"),
    pytest.param("2002:808:808::1", id="six-to-four"),
    pytest.param("2001::1", id="teredo"),
    pytest.param("fe80::1", id="link-local"),
    pytest.param(str(IPv4Address(bytes((169, 254, 0, 1)))), id="link-local-ipv4"),
    pytest.param("127.0.0.1", id="loopback"),
    pytest.param("fd00::1", id="private-ipv6"),
    pytest.param(str(IPv4Address(bytes((10, 0, 0, 1)))), id="private-ipv4"),
    pytest.param(str(IPv4Address(bytes((100, 64, 0, 1)))), id="cgnat"),
    pytest.param("ff02::1", id="multicast"),
    pytest.param(str(IPv4Address(bytes((224, 0, 0, 1)))), id="multicast-ipv4"),
    pytest.param("::", id="unspecified-ipv6"),
    pytest.param("0.0.0.0", id="unspecified-ipv4"),
    pytest.param("192.0.2.1", id="documentation-ipv4-test-net-1"),
    pytest.param("198.51.100.1", id="documentation-ipv4-test-net-2"),
    pytest.param("203.0.113.1", id="documentation-ipv4-test-net-3"),
    pytest.param("2001:db8::1", id="documentation-ipv6"),
    pytest.param("3fff::1", id="new-documentation-ipv6"),
])
def test_oidc_shared_address_policy_refuses_special_ranges_at_entry_and_connect(address, oidc_dns, monkeypatch):
    oidc_dns["issuer.example"] = ("2606:4700::1", address)
    url = "https://issuer.example"
    monkeypatch.setattr(
        httpcore.SyncBackend, "connect_tcp", lambda *_args, **_kwargs: pytest.fail("Refused DNS answers reached TCP"),
    )
    with pytest.raises(ValueError, match="host must use a public IP address"):
        oidc_transport.require_public_oidc_literal(address)
    with oidc_transport.oidc_http_client() as client, pytest.raises(
        httpx.RequestError, match="host must resolve to public IP addresses",
    ):
        client.get(url)


def test_oidc_shared_client_ignores_provider_cookies_on_both_authorities(oidc_tls_server, caplog):
    port, handshakes, _, responses, cookies = oidc_tls_server
    issuer, keys = "issuer.provider.example", "keys.provider.example"
    responses[issuer, "/discovery"] = lambda: (
        200, {"Set-Cookie": "fixture=provider-value; Domain=provider.example; Path=/; Secure"}, {},
    )
    responses[keys, "/keys"] = lambda: (200, {}, {})
    with oidc_transport.oidc_http_client() as client:
        initial = client.get(f"https://{issuer}:{port}/discovery")
        assert initial.status_code == 200 and "set-cookie" not in initial.headers
        assert not hasattr(client, "cookies")
        assert client.get(f"https://{keys}:{port}/keys").status_code == 200
        assert client.get(f"https://{issuer}:{port}/discovery", headers={"cookie": "fixture=explicit"}).status_code == 200
        marker = "synthetic-provider-query"
        responses[keys, "/keys?hint=" + marker] = lambda: (503, {}, {})
        with caplog.at_level("INFO"):
            response = client.get(f"https://{keys}:{port}/keys?hint={marker}")
        assert response.status_code == 503 and marker not in caplog.text
    assert cookies == [None, None, None, None]
    assert set(handshakes) == {issuer, keys}


def test_oidc_cold_callback_resolves_the_key_host_only_at_dial(oidc_tls_server, monkeypatch, oidc_verifier_clock):
    import jwt

    port, _, requests, responses, _ = oidc_tls_server
    issuer = f"https://issuer.example:{port}"
    jwks = f"https://keys.example:{port}/keys"
    provider = OidcProviderConfig(
        "demo", issuer, issuer + "/authorize", f"https://token.example:{port}/token", "fixture-client",
        "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=5,
    )
    transactions = PkceTransactionStore()
    started = transactions.create("demo")
    key = Ed25519PrivateKey.generate()
    jwt_now = 1_800_000_000

    oidc_verifier_clock(jwt_now)
    claims = {"nonce": started.nonce, "iss": issuer, "aud": provider.client_id, "sub": "fixture",
              "iat": jwt_now, "exp": jwt_now + 60}
    jwt_token = jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": "fixture"})
    jwk = {**json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key())), "kid": "fixture"}
    responses["token.example", "/token"] = lambda: (200, {}, {"id_token": jwt_token})
    responses["issuer.example", "/.well-known/openid-configuration"] = lambda: (
        200, {}, {"issuer": issuer, "jwks_uri": jwks},
    )
    responses["keys.example", "/keys"] = lambda: (200, {}, {"keys": [jwk]})
    now = 10.0
    key_deadlines = []
    resolve = oidc_transport._resolve

    def advancing(host, port, deadline):
        nonlocal now
        answers = resolve(host, port, deadline)
        if host == "keys.example":
            key_deadlines.append(deadline)
            now += 4 if len(key_deadlines) == 1 else 1
        return answers

    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    monkeypatch.setattr(oidc_transport, "_resolve", advancing)
    with oidc_transport.oidc_http_client() as client:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=client)
        assert service.complete(provider_id="demo", state=started.state, code="fixture-code")["externalSubject"] == "fixture"
    assert len(key_deadlines) == 1 and key_deadlines[0].expires_at == 15
    assert requests == [
        ("token.example", "/token"), ("issuer.example", "/.well-known/openid-configuration"), ("keys.example", "/keys"),
    ]


def test_legacy_oidc_discovery_and_signing_key_resolution_share_the_deadline(oidc_tls_server, monkeypatch):
    from baloot_platform.security.oidc_migration import legacy_oidc_profile

    port, _, requests, responses, _ = oidc_tls_server
    issuer = f"https://issuer.example:{port}"
    discovery_path = "/.well-known/openid-configuration"
    responses["issuer.example", discovery_path] = lambda: (
        200, {}, {"issuer": issuer, "jwks_uri": f"https://keys.example:{port}/keys"},
    )
    for name, value in {
        "ISSUER": issuer, "AUTHORIZATION_ENDPOINT": issuer + "/authorize",
        "TOKEN_ENDPOINT": issuer + "/token", "CLIENT_ID": "fixture",
        "REDIRECT_URI": "https://app.example/callback",
    }.items():
        monkeypatch.setenv("BALOOT_OIDC_" + name, value)
    monkeypatch.delenv("BALOOT_OIDC_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("BALOOT_OIDC_CREDENTIAL_BINDINGS", "[]")
    now = 10.0
    deadlines = []
    resolve = oidc_transport._resolve

    def advancing(host, port, deadline):
        nonlocal now
        answers = resolve(host, port, deadline)
        deadlines.append(deadline)
        now += 14 if len(deadlines) == 1 else 1
        return answers

    monkeypatch.setattr(oidc_transport, "monotonic", lambda: now)
    monkeypatch.setattr(oidc_transport, "_resolve", advancing)
    with oidc_transport.oidc_http_client() as client, pytest.raises(ValueError, match="host resolution exceeded"):
        legacy_oidc_profile(client, profile_id="fixture", version="1.0.0", reason="Fixture", algorithms=["EdDSA"])
    assert len(deadlines) == 2 and deadlines[0] is deadlines[1]
    assert deadlines[0].expires_at == 25
    assert requests == [("issuer.example", discovery_path)]


def test_legacy_oidc_unapproved_registration_uses_no_dns_or_http(oidc_tls_server, monkeypatch):
    from baloot_platform.security.oidc import OidcCredentialConfigurationError
    from baloot_platform.security.oidc_migration import legacy_oidc_profile

    port, handshakes, requests, _, _ = oidc_tls_server
    issuer = f"https://issuer.example:{port}"
    for name, value in {
        "ISSUER": issuer, "AUTHORIZATION_ENDPOINT": issuer + "/authorize",
        "TOKEN_ENDPOINT": issuer + "/token", "CLIENT_ID": "fixture",
        "REDIRECT_URI": "https://app.example/callback", "CLIENT_SECRET": "synthetic-fixture",
        "CREDENTIAL_BINDINGS": "[]",
    }.items():
        monkeypatch.setenv("BALOOT_OIDC_" + name, value)
    lookups = []

    def unavailable(host, *_args, **_kwargs):
        lookups.append(host)
        raise OSError("fixture DNS error")

    monkeypatch.setattr(oidc_transport, "getaddrinfo", unavailable)
    with oidc_transport.oidc_http_client() as client:
        with pytest.raises(OidcCredentialConfigurationError, match="approve its confidential registration"):
            legacy_oidc_profile(client, profile_id="fixture", version="1.0.0", reason="Fixture", algorithms=["EdDSA"])
    assert lookups == handshakes == requests == []


def test_oidc_pool_admission_uses_the_budget_remaining_after_token_exchange(oidc_tls_server, monkeypatch):
    import jwt

    port, _, requests, responses, _ = oidc_tls_server
    issuer = f"https://issuer.example:{port}"
    provider = OidcProviderConfig(
        "demo", issuer, issuer + "/authorize", f"https://token.example:{port}/token", "fixture-client",
        "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=5,
    )
    transactions = PkceTransactionStore()
    started = transactions.create("demo")
    token = jwt.encode({"nonce": started.nonce}, Ed25519PrivateKey.generate(), algorithm="EdDSA",
                       headers={"kid": "fixture"})
    clock = 10.0

    def exchange():
        nonlocal clock
        clock += 4
        return 200, {}, {"id_token": token}

    responses["token.example", "/token"] = exchange
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: clock)
    waits = []

    class BusyPool:
        def acquire(self, *, timeout):
            waits.append(timeout)
            return len(waits) == 1

        def release(self):
            pass

    with oidc_transport.oidc_http_client() as client:
        monkeypatch.setattr(client._transport, "_slots", BusyPool())
        service = OidcCallbackService({"demo": provider}, transactions, http_client=client)
        with pytest.raises(OidcSigningKeyError, match="issuer discovery deadline expired"):
            service.complete(provider_id="demo", state=started.state, code="fixture-code")
    assert waits == [5, 1]
    assert requests == [("token.example", "/token")]


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_oidc_transport_limits_provider_bytes_before_buffering(oidc_tls_server, monkeypatch, encoding):
    port, _, requests, responses, _ = oidc_tls_server
    raw = json.dumps({"fixture": "a" * 80}).encode()
    body = gzip.compress(raw) if encoding == "gzip" else raw
    responses["issuer.example", "/probe"] = lambda: (200, {"Content-Encoding": encoding}, body)
    monkeypatch.setattr(oidc_transport, "_MAX_RESPONSE_BYTES", 64)

    def unbounded_read(*_args, **_kwargs):
        pytest.fail("Provider response must be streamed through the byte limit")

    monkeypatch.setattr(httpcore.Response, "read", unbounded_read)
    with oidc_transport.oidc_http_client() as client, pytest.raises(httpx.DecodingError, match="exceeds the byte limit"):
        client.get(f"https://issuer.example:{port}/probe")
    assert requests == [("issuer.example", "/probe")]


def test_oidc_transport_preserves_compressed_provider_json(oidc_tls_server):
    port, _, _, responses, _ = oidc_tls_server
    responses["issuer.example", "/probe"] = lambda: (
        200, {"Content-Encoding": "gzip"}, gzip.compress(b'{"fixture":true}'),
    )
    with oidc_transport.oidc_http_client() as client:
        assert client.get(f"https://issuer.example:{port}/probe").json() == {"fixture": True}


_processing_gate = None


def _init_processing_gate(entered, release):
    global _processing_gate
    _processing_gate = entered, release


def _hold_processing_gate():
    entered, release = _processing_gate
    entered.set()
    assert release.wait(15)


def _controlled_parser(content):
    if b'"blocked"' in content:
        _hold_processing_gate()
    return oidc_transport.read_oidc_json(content)


def _controlled_verifier(token, key, provider, nonce):
    from baloot_platform.security.oidc import _verify_jwt

    if provider.provider_id == "blocked":
        _hold_processing_gate()
    return _verify_jwt(token, key, provider, nonce)


@pytest.mark.parametrize("stage", ["parse", "verify"])
def test_oidc_processing_timeout_releases_callback_while_another_provider_succeeds(monkeypatch, stage):
    import jwt
    from urllib.parse import parse_qs

    from baloot_platform.security import oidc

    issuer = "https://issuer.example"
    providers = {
        name: OidcProviderConfig(
            name, issuer, issuer + "/authorize", issuer + "/token", "fixture-client",
            "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=timeout,
        )
        for name, timeout in (("blocked", 2), ("healthy", 5))
    }
    transactions = PkceTransactionStore()
    states = {name: transactions.create(name) for name in providers}
    key = Ed25519PrivateKey.from_private_bytes(b"a" * 32)
    jwk = {**json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key())), "kid": "fixture"}

    def respond(request):
        if request.method == "POST":
            name, = parse_qs(request.content.decode())["code"]
            token = jwt.encode({
                "iss": issuer, "sub": "fixture", "aud": "fixture-client", "nonce": states[name].nonce,
                "iat": 1_767_225_600, "exp": 4_102_444_800,
            }, key, algorithm="EdDSA", headers={"kid": "fixture"})
            return httpx.Response(200, json={"id_token": token, "case": name})
        if request.url.path == "/keys":
            return httpx.Response(200, json={"keys": [jwk]})
        return httpx.Response(200, json={"issuer": issuer, "jwks_uri": issuer + "/keys"})

    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    attribute, operation = (
        ("read_oidc_json", _controlled_parser) if stage == "parse" else ("_verify_jwt", _controlled_verifier)
    )
    monkeypatch.setattr(oidc, attribute, operation)
    with ProcessPoolExecutor(
        max_workers=2, mp_context=context, initializer=_init_processing_gate, initargs=(entered, release),
    ) as workers, httpx.Client(transport=httpx.MockTransport(respond)) as client, ThreadPoolExecutor(max_workers=1) as callers:
        assert workers.submit(getpid).result(timeout=10) != getpid()
        monkeypatch.setattr(oidc_transport, "_processor", workers)
        service = OidcCallbackService(providers, transactions, http_client=client)

        def finish(name):
            return service.complete(provider_id=name, state=states[name].state, code=name)

        pending = callers.submit(finish, "blocked")
        error = httpx.ReadTimeout if stage == "parse" else OidcSigningKeyError
        try:
            assert entered.wait(3)
            with pytest.raises(error, match="deadline expired"):
                pending.result(timeout=3)
            assert not release.is_set()
            assert finish("healthy")["externalSubject"] == "fixture"
            with pytest.raises(ValueError, match="reused OIDC state"):
                finish("blocked")
        finally:
            release.set()


@pytest.mark.parametrize("stage", ["read", "publish"])
def test_oidc_held_discovery_cache_lock_fails_within_callback_deadline(stage):
    import jwt

    from baloot_platform.security import oidc

    issuer = "https://issuer.example"
    provider = OidcProviderConfig(
        "demo", issuer, issuer + "/authorize", issuer + "/token", "fixture-client",
        "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=2,
    )
    transactions = PkceTransactionStore()
    state = transactions.create("demo")
    token = jwt.encode({"nonce": state.nonce}, Ed25519PrivateKey.from_private_bytes(b"a" * 32),
                       algorithm="EdDSA", headers={"kid": "fixture"})
    discovery_entered, release_discovery = Event(), Event()

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={"id_token": token})
        discovery_entered.set()
        assert release_discovery.wait(5)
        return httpx.Response(200, json={"issuer": issuer, "jwks_uri": issuer + "/keys"})

    # Warm process startup outside the callback being measured.
    assert oidc_transport._processor.submit(int, 1).result(timeout=10) == 1
    with httpx.Client(transport=httpx.MockTransport(respond)) as client, ThreadPoolExecutor(max_workers=1) as callers:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=client)
        lock = service._discovery_lock
        if stage == "read":
            lock.acquire()
        try:
            pending = callers.submit(service.complete, provider_id="demo", state=state.state, code="fixture")
            if stage == "publish":
                assert discovery_entered.wait(2)
                lock.acquire()
                release_discovery.set()
            with pytest.raises(oidc.OidcSigningKeyError, match="discovery cache deadline expired"):
                pending.result(timeout=3)
            assert lock.locked()
        finally:
            release_discovery.set()
            if lock.locked():
                lock.release()
        assert discovery_entered.is_set() == (stage == "publish")


def test_oidc_provider_json_and_keys_are_bounded_before_native_parsing(monkeypatch):
    import jwt

    from baloot_platform.security import oidc

    nested = b"[" * 33 + b"0" + b"]" * 33
    with pytest.raises(ValueError, match="structure limit"):
        oidc_transport.read_oidc_json(nested)
    assert oidc_transport.read_oidc_json(b'{"value":"[[]]{},:"}') == {"value": "[[]]{},:"}

    monkeypatch.setattr(jwt.PyJWKSet, "from_dict", lambda *_args: pytest.fail("oversized JWK reached PyJWT"))
    for keys in ([{}] * 33, [{"n": "a" * 2049}]):
        with pytest.raises(ValueError, match="workload limit"):
            oidc._read_jwk_set(json.dumps({"keys": keys}).encode())
    with pytest.raises(ValueError, match="public key material"):
        oidc._read_jwk_set(b'{"keys":[{"kty":"RSA","d":"fixture"}]}')


def test_oidc_operator_guide_records_the_deployment_limits(root):
    from baloot_platform.security import oidc

    guide = (root / "docs/OIDC_OPERATIONS.md").read_text(encoding="utf-8")
    assert "Registry writes and revision validation work without DNS" in guide
    assert "direct HTTPS access" in guide and "only public addresses" in guide
    assert "identity, gzip, or deflate encoding" in guide
    assert f"{oidc_transport._MAX_RESPONSE_BYTES // (1024 * 1024)} MiB limit" in guide
    assert f"{oidc._MAX_ID_TOKEN_BYTES // 1024} KiB" in guide
    assert f"{oidc._MAX_JWKS_KEYS} keys" in guide


def test_oidc_signing_key_lock_uses_the_budget_remaining_after_token_exchange(oidc_dns, monkeypatch):
    import jwt

    from baloot_platform.security import oidc

    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/authorize",
        "https://token.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("EdDSA",), http_timeout_seconds=5,
    )
    transactions = PkceTransactionStore()
    started = {code: transactions.create("demo") for code in ("first", "second")}
    key = Ed25519PrivateKey.generate()
    clock = 10.0
    entered, release = Event(), Event()
    exchanges, waits = [], []
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: clock)

    def respond(request):
        nonlocal clock
        if request.method == "POST":
            from urllib.parse import parse_qs

            code = parse_qs(request.read().decode())["code"][0]
            exchanges.append(code)
            if code == "second":
                clock += 4
            token = jwt.encode({"nonce": started[code].nonce}, key, algorithm="EdDSA", headers={"kid": "fixture"})
            return httpx.Response(200, json={"id_token": token})
        if request.url.host == "keys.example":
            entered.set()
            assert release.wait(5)
            return httpx.Response(503)
        return httpx.Response(200, json={"issuer": provider.issuer, "jwks_uri": "https://keys.example/keys"})

    lock = Lock()

    def acquire(*, timeout):
        waits.append(timeout)
        return lock.acquire(blocking=False)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client, ThreadPoolExecutor(max_workers=2) as callers:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=client)
        monkeypatch.setattr(oidc, "threading", SimpleNamespace(Lock=lambda: SimpleNamespace(
            acquire=acquire, release=lock.release,
        )))

        def finish(code):
            return service.complete(provider_id="demo", state=started[code].state, code=code)

        first = callers.submit(finish, "first")
        try:
            assert entered.wait(3)
            second = callers.submit(finish, "second")
            with pytest.raises(OidcSigningKeyError, match="signing key lookup deadline expired"):
                second.result(timeout=2)
            assert lock.locked() and waits == [5, 1]
            assert exchanges == ["first", "second"]
        finally:
            release.set()
        with pytest.raises(OidcSigningKeyError, match="ID token validation failed"):
            first.result(timeout=3)
