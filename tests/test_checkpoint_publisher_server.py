"""Exercise checkpoint publishing against a credential-free local HTTPS store."""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import logging
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from openmuse.audit_anchor import AuditCheckpoint
from openmuse.checkpoint_publisher import HTTPSPutPublisher, canonical_checkpoint


@pytest.fixture
def local_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run an in-memory immutable store over loopback TLS with a test-only cert."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )
    certificate_path = tmp_path / "local-store-cert.pem"
    key_path = tmp_path / "local-store-key.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)

    store: dict[str, bytes] = {}
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            target = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append(
                {
                    "path": target.path,
                    "if_none_match": self.headers.get("If-None-Match"),
                    "body": body,
                }
            )

            if target.path.startswith("/redirect/"):
                status = 307
                self.send_response(status)
                self.send_header("Location", "/redirect-target")
            elif target.path.startswith("/server-error/"):
                status = 503
                self.send_response(status)
            elif target.path in store and self.headers.get("If-None-Match") == "*":
                status = 412
                self.send_response(status)
            else:
                status = 201
                store[target.path] = body
                self.send_response(status)
                self.send_header("ETag", '"local-v1"')

            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.minimum_version = ssl.TLSVersion.TLSv1_2
    server_context.load_cert_chain(certificate_path, key_path)
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    original_create_default_context = ssl.create_default_context
    monkeypatch.setattr(
        "openmuse.checkpoint_publisher.ssl.create_default_context",
        lambda: original_create_default_context(cafile=str(certificate_path)),
    )

    try:
        yield f"https://127.0.0.1:{server.server_port}", store, requests
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def _checkpoint() -> AuditCheckpoint:
    return AuditCheckpoint(2, "a" * 64, 123, "b" * 64)


def _publisher(base_url: str, route: str = "/checkpoints/{key}") -> HTTPSPutPublisher:
    return HTTPSPutPublisher(f"{base_url}{route}?signature=fixture-only-secret")


def test_local_immutable_store_rejects_a_second_put(local_store):
    base_url, store, requests = local_store
    publisher = _publisher(base_url)
    checkpoint = _checkpoint()
    expected_body = canonical_checkpoint(checkpoint)

    receipt = publisher.publish(checkpoint, "checkpoint-1.json")

    assert receipt.status == 201
    assert receipt.sha256 == hashlib.sha256(expected_body).hexdigest()
    assert receipt.version == '"local-v1"'
    assert store["/checkpoints/checkpoint-1.json"] == expected_body
    assert requests[0]["if_none_match"] == "*"
    assert requests[0]["body"] == expected_body

    with pytest.raises(RuntimeError, match="HTTP 412") as error:
        publisher.publish(checkpoint, "checkpoint-1.json")

    assert len(requests) == 2
    assert store["/checkpoints/checkpoint-1.json"] == expected_body
    assert "fixture-only-secret" not in str(error.value)


@pytest.mark.parametrize(("route", "status"), [("/redirect/{key}", 307), ("/server-error/{key}", 503)])
def test_local_redirects_and_server_errors_fail_closed_without_logging_query(
    local_store,
    caplog: pytest.LogCaptureFixture,
    route: str,
    status: int,
):
    base_url, _store, requests = local_store
    publisher = _publisher(base_url, route)

    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError, match=f"HTTP {status}") as error:
        publisher.publish(_checkpoint(), "checkpoint-1.json")

    assert len(requests) == 1
    assert requests[0]["path"] == route.replace("{key}", "checkpoint-1.json")
    assert "fixture-only-secret" not in str(error.value)
    assert "fixture-only-secret" not in caplog.text
