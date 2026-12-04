"""Disposable TLS material shared by native and CLI transport tests."""

from __future__ import annotations

import hashlib
import ipaddress
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path


def self_signed_cert(tmp_path: Path) -> tuple[str, str]:
    """Generate a throwaway self-signed cert for 127.0.0.1 (mock HMC TLS)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    certfile = tmp_path / "mock_hmc_cert.pem"
    keyfile = tmp_path / "mock_hmc_key.pem"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.touch(mode=0o600)
    keyfile.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return str(certfile), str(keyfile)


def ssl_cert_dir_hash(cert_path: str) -> str:
    """Compute OpenSSL's directory lookup name for our numeric IP fixture subject."""
    from cryptography.x509 import load_pem_x509_certificate

    cert = load_pem_x509_certificate(Path(cert_path).read_bytes())
    full_der = cert.subject.public_bytes()
    # Strip the outer SEQUENCE tag (0x30) and its length to get the inner bytes.
    # The length field is one byte when < 0x80 (short form), otherwise the first
    # byte encodes how many subsequent bytes hold the actual length.
    length_byte = full_der[1]
    inner = full_der[2:] if length_byte < 0x80 else full_der[2 + (length_byte & 0x7F) :]
    digest = hashlib.sha1(inner).digest()
    return f"{struct.unpack_from('<I', digest[:4])[0]:08x}"
