"""A certificate authority for the lab, and the rule for when a certificate is due for renewal.

In production this is cert-manager talking to a real CA. The lab keeps the same moving parts in three
files so that the failure "renewal stopped working and nobody noticed" can be caused and observed:

    ca.key    the CA's private key (the renewer needs to read it)
    ca.pem    the CA certificate (clients trust it)
    edge.pem  the edge's private key and certificate in one file, replaced atomically
"""

from __future__ import annotations

import datetime
import ipaddress
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_KEY, CA_CERT, EDGE_PEM = "ca.key", "ca.pem", "edge.pem"
# Renew when a third of the lifetime is left, as cert-manager does by default.
RENEW_AT_REMAINING_FRACTION = 1 / 3


@dataclass(frozen=True)
class CertInfo:
    not_before: float
    not_after: float

    def remaining(self, now: float) -> float:
        return self.not_after - now

    def due_for_renewal(self, now: float) -> bool:
        return self.remaining(now) < (self.not_after - self.not_before) * RENEW_AT_REMAINING_FRACTION


def _utc(timestamp: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(timestamp, datetime.UTC)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write_private(path: Path, data: bytes) -> None:
    """Write then rename, so a reader never sees half a file, with owner-only permissions."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


def _key_usage(signs_certificates: bool) -> x509.KeyUsage:
    """Strict verifiers (Python 3.13 among them) reject certificates that do not say what their key is for."""
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )


CA_VALID_SECONDS = 10 * 365 * 86400.0  # far longer than any certificate it signs


def create_ca(tls_dir: Path, now: float) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = _name("Incident Lab CA")
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_utc(now - 60))
        .not_valid_after(_utc(now + CA_VALID_SECONDS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(signs_certificates=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    tls_dir.mkdir(parents=True, exist_ok=True)
    _write_private(
        tls_dir / CA_KEY,
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    (tls_dir / CA_CERT).write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


def issue(tls_dir: Path, now: float, valid_for: float, already_used: float = 0.0) -> CertInfo:
    """Issue the edge certificate, signed by the lab CA.

    `already_used` backdates the start, to make a certificate that is already old: long lifetime,
    little of it left. That is what a certificate looks like when renewal has been failing for weeks.
    """
    ca_key = serialization.load_pem_private_key((tls_dir / CA_KEY).read_bytes(), password=None)
    ca_certificate = x509.load_pem_x509_certificate((tls_dir / CA_CERT).read_bytes())
    key = ec.generate_private_key(ec.SECP256R1())
    # Never valid for longer than the CA that signs it: past that point clients reject the chain
    # while the certificate itself still reports time left.
    ca_ends = ca_certificate.not_valid_after_utc.timestamp()
    info = CertInfo(not_before=now - already_used - 5, not_after=min(now + valid_for, ca_ends))
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name("localhost"))
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_utc(info.not_before))
        .not_valid_after(_utc(info.not_after))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.DNSName("edge"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(signs_certificates=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_certificate.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ) + certificate.public_bytes(serialization.Encoding.PEM)
    _write_private(tls_dir / EDGE_PEM, pem)
    return info


def ensure(tls_dir: Path, now: float, valid_for: float) -> None:
    """Create the CA and the first certificate when they do not exist yet."""
    if not (tls_dir / CA_KEY).exists() or not (tls_dir / CA_CERT).exists():
        create_ca(tls_dir, now)
    if not (tls_dir / EDGE_PEM).exists():
        issue(tls_dir, now, valid_for)


def _info(certificate: x509.Certificate) -> CertInfo:
    return CertInfo(certificate.not_valid_before_utc.timestamp(), certificate.not_valid_after_utc.timestamp())


def read(pem_path: Path) -> CertInfo:
    return _info(x509.load_pem_x509_certificate(pem_path.read_bytes()))


def from_der(der: bytes) -> CertInfo:
    """Validity of a certificate as a client received it in a TLS handshake."""
    return _info(x509.load_der_x509_certificate(der))
