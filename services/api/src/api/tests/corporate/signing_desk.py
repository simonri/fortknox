"""The sender's side of BankID signing on real rows, for the tests of requests, the seal and the public check: Karin at Bolaget AB with a
one-page Hyresavtal in the archive. Rows a case needs in a state only the ceremony writes (signed, completed, at an instant of the case's
own) are inserted with the triggers off."""

import base64
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.bookkeeping.fiscal_year_service import OperationContext
from api.signing.document import sha256_hex
from api.signing.tokens import generate_signing_token
from api.tests.corporate.signing_world import one_page_pdf
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

XML: Final = tuple(f'<?xml version="1.0"?><Signature><KeyInfo>cert of {n}</KeyInfo></Signature>'.encode() for n in ("199001011239", "198112189876"))
OCSP: Final = (bytes([0x30, 0x82, 0x01, 0x0A, 0xFF]), bytes([0x30, 0x82, 0x02, 0x0B, 0x00]))


def b64(value: bytes) -> str:
  return base64.b64encode(value).decode()


class Desk:
  def __init__(self, session: AsyncSession, bucket: LocalDocumentsBucket) -> None:
    self.session, self.bucket = session, bucket
    self.log = structlog.get_logger("test.signing")
    self.seeded = Seeded(UUID(int=0), UUID(int=0), UUID(int=0))
    self.pdf = b""
    self.document_id = self.request_id = UUID(int=0)

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id

  @property
  def sender_id(self) -> UUID:
    return self.seeded.user_id

  @property
  def path(self) -> str:
    return f"documents/{self.company_id}/{self.document_id}.pdf"

  def ctx(self, user_id: UUID | None = None) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.company_id, user_id=user_id or self.sender_id, log=self.log)

  async def sql(self, statement: str, **params: Any) -> Any:
    return await self.session.execute(text(statement), params)

  async def rows(self, table: str, order: str = "created_at") -> list[dict[str, Any]]:
    result = await self.sql(f"SELECT * FROM {table} WHERE company_id = :c ORDER BY {order}", c=self.company_id)
    return [dict(row) for row in result.mappings()]

  async def insert(self, table: str, **row: Any) -> None:
    """As the ceremony left it: past the guards on what it alone may write."""
    row = {"company_id": self.company_id, **row}
    await self.sql("SET LOCAL session_replication_role = replica")
    await self.sql(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})", **row)
    await self.sql("SET LOCAL session_replication_role = origin")

  async def update(self, table: str, row_id: UUID, **columns: Any) -> None:
    await self.sql("SET LOCAL session_replication_role = replica")
    await self.sql(f"UPDATE {table} SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :row_id", row_id=row_id, **columns)
    await self.sql("SET LOCAL session_replication_role = origin")

  async def store(self, pdf: bytes) -> None:
    assert await self.bucket.upload(self.path, pdf, "application/pdf", upsert=True) is None

  async def member(self, role: str = "member") -> UUID:
    user_id = await insert_user(self.session)
    await insert_company_member(self.session, self.company_id, user_id, role)
    return user_id

  async def request(self, **columns: Any) -> UUID:
    self.request_id = uuid4()
    expires_at = columns.setdefault("expires_at", datetime.now(UTC) + timedelta(days=14))
    columns.setdefault("created_at", expires_at - timedelta(days=15))
    row = {"created_by": self.sender_id, "created_via": "app", "document_id": self.document_id, "document_sha256": sha256_hex(self.pdf)}
    await self.insert("signing_requests", **{"id": self.request_id, **row, "title": "Hyresavtal", **columns})
    return self.request_id

  async def signer(self, position: int = 1, name: str = "Anna Andersson", **columns: Any) -> UUID:
    signer_id = uuid4()
    row = {"id": signer_id, "signing_request_id": self.request_id, "position": position, "name": name}
    await self.insert("signing_request_signers", **{**row, "token_hash": generate_signing_token().hash, **columns})
    return signer_id

  async def signed(
    self,
    position: int,
    name: str,
    given_name: str,
    surname: str,
    at: datetime,
    *,
    mask: str | None = None,
    xml: bytes = XML[0],
    ocsp: bytes = OCSP[0],
    **columns: Any,
  ) -> UUID:
    evidence = {"bankid_given_name": given_name, "bankid_surname": surname, "signed_at": at, "user_visible_data": "Jag signerar"}
    signer_id = await self.signer(position, name, status="signed", **{**evidence, **columns})
    if mask:
      signature = {"signature_xml": b64(xml), "ocsp_response": b64(ocsp), "bankid_personnummer_hash": "0" * 64, "bankid_session_id": str(signer_id)}
      await self.insert("signing_signer_private", signer_id=signer_id, personnummer_masked=mask, **signature)
    return signer_id


async def open_desk[D: Desk](desk: D) -> D:
  session = desk.session
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="Bolaget AB")
  await insert_company_member(session, company_id, user_id, "owner")
  desk.seeded = Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))
  await desk.sql("UPDATE users SET email = 'Karin@Byran.se' WHERE id = :u", u=user_id)
  await desk.sql("UPDATE companies SET org_number = '5566778899' WHERE id = :c", c=company_id)
  await desk.sql("INSERT INTO profiles (id, email, full_name) VALUES (:u, 'karin@byran.se', 'Karin Byråsson')", u=user_id)
  desk.document_id, desk.pdf = uuid4(), one_page_pdf("Hyresavtal mellan parterna")
  await desk.sql(
    """INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
    VALUES (:id, :u, :c, :path, 'hyresavtal.pdf', :size, 'application/pdf', :sha)""",
    id=desk.document_id, u=user_id, c=company_id, path=desk.path, size=len(desk.pdf), sha=sha256_hex(desk.pdf),
  )  # fmt: skip
  await desk.store(desk.pdf)
  return desk
