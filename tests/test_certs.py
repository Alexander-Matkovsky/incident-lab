"""The lab CA: certificates a strict client accepts, and the rule for when one is due for renewal."""

from __future__ import annotations

import socket
import ssl
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from incidentlab import certs

HOUR = 3600.0


def handshake(port: int, context: ssl.SSLContext, server_hostname: str = "localhost") -> bytes:
    """Connect like a customer's client would and return the certificate the server presented."""
    with (
        socket.create_connection(("127.0.0.1", port), timeout=2) as raw,
        context.wrap_socket(raw, server_hostname=server_hostname) as tls,
    ):
        der = tls.getpeercert(binary_form=True)
    assert der is not None
    return der


def test_a_strict_client_that_trusts_the_lab_ca_accepts_the_edge_certificate(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    port = serve(healthz_route, tls=server_tls(tls_dir))
    client = ssl.create_default_context(cafile=str(tls_dir / certs.CA_CERT))

    presented = handshake(port, client)

    assert client.verify_mode is ssl.CERT_REQUIRED and client.check_hostname
    assert certs.from_der(presented) == certs.read(tls_dir / certs.EDGE_PEM)


def test_the_edge_certificate_is_also_valid_for_the_loopback_address(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    port = serve(healthz_route, tls=server_tls(tls_dir))
    client = ssl.create_default_context(cafile=str(tls_dir / certs.CA_CERT))

    assert handshake(port, client, server_hostname="127.0.0.1")


def test_the_edge_certificate_is_not_valid_for_another_host_name(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    port = serve(healthz_route, tls=server_tls(tls_dir))
    client = ssl.create_default_context(cafile=str(tls_dir / certs.CA_CERT))

    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(port, client, server_hostname="orders.example.com")


def test_a_client_that_does_not_trust_the_lab_ca_refuses_the_edge_certificate(
    tls_dir: Path, tmp_path: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    port = serve(healthz_route, tls=server_tls(tls_dir))
    certs.create_ca(tmp_path / "another-ca", time.time())
    stranger = ssl.create_default_context(cafile=str(tmp_path / "another-ca" / certs.CA_CERT))

    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(port, stranger)


def test_create_ca_writes_a_ca_certificate_and_a_private_key_only_the_owner_can_read(tmp_path: Path) -> None:
    certs.create_ca(tmp_path, now=time.time())

    certificate = x509.load_pem_x509_certificate((tmp_path / certs.CA_CERT).read_bytes())
    key = serialization.load_pem_private_key((tmp_path / certs.CA_KEY).read_bytes(), password=None)
    constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value

    assert constraints.ca is True
    assert certificate.subject == certificate.issuer
    assert certificate.public_key().public_numbers() == key.public_key().public_numbers()  # type: ignore[union-attr]
    assert stat.S_IMODE((tmp_path / certs.CA_KEY).stat().st_mode) == 0o600


def test_issue_writes_key_and_certificate_in_one_private_file_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    certs.create_ca(tmp_path, now=time.time())

    certs.issue(tmp_path, now=time.time(), valid_for=HOUR)

    pem = (tmp_path / certs.EDGE_PEM).read_bytes()
    assert b"BEGIN PRIVATE KEY" in pem and b"BEGIN CERTIFICATE" in pem
    assert stat.S_IMODE((tmp_path / certs.EDGE_PEM).stat().st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([certs.CA_KEY, certs.CA_CERT, certs.EDGE_PEM])


def test_issue_reports_the_validity_that_is_written_into_the_certificate(tmp_path: Path) -> None:
    now = time.time()
    certs.create_ca(tmp_path, now)

    reported = certs.issue(tmp_path, now, valid_for=HOUR)

    on_disk = certs.read(tmp_path / certs.EDGE_PEM)
    # X.509 times are whole seconds.
    assert on_disk.not_after == pytest.approx(reported.not_after, abs=1.0)
    assert on_disk.not_before == pytest.approx(reported.not_before, abs=1.0)
    assert on_disk.remaining(now) == pytest.approx(HOUR, abs=1.0)


def test_the_ca_outlives_every_certificate_the_lab_would_issue(tmp_path: Path) -> None:
    now = time.time()

    certs.create_ca(tmp_path, now)

    assert certs.read(tmp_path / certs.CA_CERT).remaining(now) == pytest.approx(certs.CA_VALID_SECONDS, abs=1.0)


def test_a_certificate_is_never_valid_for_longer_than_the_ca_that_signed_it(tmp_path: Path) -> None:
    now = time.time()
    certs.create_ca(tmp_path, now)
    ca_ends = certs.read(tmp_path / certs.CA_CERT).not_after

    reported = certs.issue(tmp_path, now, valid_for=certs.CA_VALID_SECONDS * 2)

    assert reported.not_after == ca_ends
    assert certs.read(tmp_path / certs.EDGE_PEM).not_after == ca_ends


def test_a_freshly_issued_certificate_is_not_due_for_renewal(tmp_path: Path) -> None:
    now = time.time()
    certs.create_ca(tmp_path, now)

    info = certs.issue(tmp_path, now, valid_for=HOUR)

    assert info.due_for_renewal(now) is False


def test_an_aged_certificate_has_a_long_lifetime_and_little_of_it_left(tmp_path: Path) -> None:
    now = time.time()
    certs.create_ca(tmp_path, now)

    certs.issue(tmp_path, now, valid_for=45.0, already_used=HOUR - 45.0)

    info = certs.read(tmp_path / certs.EDGE_PEM)
    assert info.not_after - info.not_before == pytest.approx(HOUR, abs=10.0)
    assert info.remaining(now) == pytest.approx(45.0, abs=1.0)
    assert info.due_for_renewal(now) is True


def test_a_certificate_is_due_once_less_than_a_third_of_its_lifetime_is_left() -> None:
    info = certs.CertInfo(not_before=0.0, not_after=90.0)

    assert info.remaining(50.0) == 40.0
    assert info.due_for_renewal(59.0) is False
    assert info.due_for_renewal(60.0) is False, "exactly a third left is not yet due"
    assert info.due_for_renewal(61.0) is True
    assert info.due_for_renewal(100.0) is True, "an expired certificate is due as well"


def test_ensure_creates_the_ca_and_the_first_certificate(tmp_path: Path) -> None:
    tls_dir = tmp_path / "state" / "tls"

    certs.ensure(tls_dir, time.time(), valid_for=HOUR)

    assert {path.name for path in tls_dir.iterdir()} == {certs.CA_KEY, certs.CA_CERT, certs.EDGE_PEM}


def test_ensure_keeps_what_is_already_there(tls_dir: Path) -> None:
    before = {path.name: path.read_bytes() for path in tls_dir.iterdir()}

    certs.ensure(tls_dir, time.time(), valid_for=HOUR)

    assert {path.name: path.read_bytes() for path in tls_dir.iterdir()} == before


def test_ensure_issues_a_missing_certificate_from_the_existing_ca(tls_dir: Path) -> None:
    ca_before = (tls_dir / certs.CA_CERT).read_bytes()
    (tls_dir / certs.EDGE_PEM).unlink()

    certs.ensure(tls_dir, time.time(), valid_for=HOUR)

    leaf = x509.load_pem_x509_certificate((tls_dir / certs.EDGE_PEM).read_bytes())
    ca = x509.load_pem_x509_certificate(ca_before)
    assert (tls_dir / certs.CA_CERT).read_bytes() == ca_before
    leaf.verify_directly_issued_by(ca)


def test_from_der_reads_the_validity_of_a_certificate_received_in_a_handshake(tls_dir: Path) -> None:
    certificate = x509.load_pem_x509_certificate((tls_dir / certs.EDGE_PEM).read_bytes())

    info = certs.from_der(certificate.public_bytes(serialization.Encoding.DER))

    assert info == certs.read(tls_dir / certs.EDGE_PEM)
