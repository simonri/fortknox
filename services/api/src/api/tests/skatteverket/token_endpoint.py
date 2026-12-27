"""Skatteverket's system token endpoint as a TLS server on this machine: it demands the organisation certificate on the handshake, as
the real one does, and answers what the test says."""

import asyncio
import base64
import ipaddress
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def pem_setting(pem: str) -> str:
  return base64.b64encode(pem.encode()).decode()


@dataclass(frozen=True, slots=True)
class Identity:
  """One organisation certificate, its key, and the CA that issued it. The server and the client both present it."""

  ca_pem: str
  cert_pem: str
  key_pem: str


def _common_name(name: str) -> x509.Name:
  return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def issue_identity(*, valid_days: int = 90, subject: x509.Name | None = None) -> Identity:
  now = datetime.now(UTC)

  def certificate(name: x509.Name, key: ec.EllipticCurvePrivateKey, issuer: x509.Name, issuer_key: ec.EllipticCurvePrivateKey) -> x509.CertificateBuilder:
    return (
      x509.CertificateBuilder()
      .subject_name(name)
      .issuer_name(issuer)
      .public_key(key.public_key())
      .serial_number(x509.random_serial_number())
      .not_valid_before(now - timedelta(days=1))
      .not_valid_after(now + timedelta(days=valid_days, hours=1))
      .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
      .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
    )

  ca_name = _common_name("Test CA")
  ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
  signing = x509.KeyUsage(False, False, False, False, False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False)
  ca = certificate(ca_name, ca_key, ca_name, ca_key).add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
  ca = ca.add_extension(signing, critical=True)
  names = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
  leaf = certificate(subject or _common_name("Fortknox test"), key, ca_name, ca_key).add_extension(names, critical=False)
  pem = serialization.Encoding.PEM
  return Identity(
    ca.sign(ca_key, hashes.SHA256()).public_bytes(pem).decode(),
    leaf.sign(ca_key, hashes.SHA256()).public_bytes(pem).decode(),
    key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
  )


@dataclass
class TokenEndpoint:
  port: int = 0
  status: int = 200
  body: str = '{"access_token":"tok-1","expires_in":600}'
  # The connection drops before the body the headers promise is complete.
  drops: bool = False
  forms: list[dict[str, str]] = field(default_factory=list)
  presented: list[Any] = field(default_factory=list)

  @property
  def url(self) -> str:
    return f"https://127.0.0.1:{self.port}/token"

  async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
    length = int(head.split("content-length: ")[1].split("\r\n")[0])
    self.forms.append({name: values[0] for name, values in parse_qs((await reader.readexactly(length)).decode()).items()})
    self.presented.append(dict(pair[0] for pair in writer.get_extra_info("peercert")["subject"]))
    promised = len(self.body) + (100 if self.drops else 0)
    writer.write(f"HTTP/1.1 {self.status} X\r\nContent-Length: {promised}\r\nConnection: close\r\n\r\n{self.body}".encode())
    await writer.drain()
    writer.close()


@asynccontextmanager
async def token_endpoint(identity: Identity, directory: Path) -> AsyncIterator[TokenEndpoint]:
  chain = directory / "server.pem"
  chain.write_text(identity.cert_pem + identity.key_pem)
  context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cadata=identity.ca_pem)
  context.verify_mode = ssl.CERT_REQUIRED
  context.load_cert_chain(chain)
  endpoint = TokenEndpoint()
  server = await asyncio.start_server(endpoint.handle, "127.0.0.1", 0, ssl=context)
  endpoint.port = server.sockets[0].getsockname()[1]
  async with server:
    yield endpoint
