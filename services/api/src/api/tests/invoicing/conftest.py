"""Shared fixtures for the invoicing route tests (invoicing.api.01).

Accounted's route tests mocked the Supabase client with queued results per query. Here requests run through the real
routes against the migrated database: `client` authenticates as the test user, `company` is that user's active
company (owner), and a queued Supabase row is a row the test inserts. A queued `{ error }` on a read is a statement
the database refuses (`refuse_next`, a temporary trigger or a patched read). Owner-module stubs the routes reach are
faked with their TS behavior while they are stubs (fake_if_stubbed), so the cases run the real port once the owner
lands.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.billing import service as billing_service
from api.common.api_schemas import invoices as invoice_schemas
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.payment_files import service as payment_files_service
from api.peppol import service as peppol_service
from api.public_v1 import service as public_v1_service
from api.reports import vat_revenue_accounts
from api.salary import service as salary_service
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing import owner_fakes as vat_fakes
from api.tests.ledger.owner_fakes import guard_sandbox, session_failure_response
from api.tests.parties.owner_fakes import decrypt_personnummer, encrypt_personnummer, fake_if_stubbed
from api.tests.tenancy.conftest import make_company
from api.vat import service as vat_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["encrypt_personnummer"]


# src/lib/salary/personnummer-format.ts maskPersonnummer
def mask_personnummer(personnummer: str) -> str:
  digits = re.sub(r"\D", "", personnummer)
  return f"{digits[:8]}-XXXX"


# src/lib/usage/gate.ts usageGateRefusal while USAGE_BILLING_KINDS bills nothing, its default
async def usage_gate_refusal(*_args: Any, **_kwargs: Any) -> None:
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  for name, fake in vat_fakes.FAKES.items():
    fake_if_stubbed(monkeypatch, vat_service, name, fake)
  # The invoice schemas import the country helpers by name (the delivery_country transform).
  for name in ("normalize_country_code", "is_assigned_country_code"):
    fake_if_stubbed(monkeypatch, invoice_schemas, name, vat_fakes.FAKES[name])
  for name, fake in vat_fakes.REPORTS_FAKES.items():
    fake_if_stubbed(monkeypatch, vat_revenue_accounts, name, fake)
  for name, fake in vat_fakes.SALARY_FAKES.items():
    fake_if_stubbed(monkeypatch, salary_service, name, fake)
  for name, fake in vat_fakes.LUHN_FAKES.items():
    fake_if_stubbed(monkeypatch, payment_files_service, name, fake)
  for name, fake in vat_fakes.PUBLIC_V1_FAKES.items():
    fake_if_stubbed(monkeypatch, public_v1_service, name, fake)
  for name, fake in vat_fakes.PEPPOL_FAKES.items():
    fake_if_stubbed(monkeypatch, peppol_service, name, fake)
  for name, fake in vat_fakes.PURCHASING_FAKES.items():
    fake_if_stubbed(monkeypatch, supplier_invoices_service, name, fake)
  fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
  fake_if_stubbed(monkeypatch, onboarding_service, "is_sandbox_company", vat_fakes.is_sandbox_company)
  fake_if_stubbed(monkeypatch, salary_service, "decrypt_personnummer", decrypt_personnummer)
  fake_if_stubbed(monkeypatch, salary_service, "encrypt_personnummer", encrypt_personnummer)
  fake_if_stubbed(monkeypatch, salary_service, "mask_personnummer", mask_personnummer)
  fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", session_failure_response)
  fake_if_stubbed(monkeypatch, billing_service, "usage_gate_refusal", usage_gate_refusal)


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  install(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


async def set_role(session: AsyncSession, company_id: UUID, user_id: UUID, role: str) -> None:
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company_id, "u": user_id})


async def upsert_settings(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> None:
  """The company_settings row (created when missing) with the given columns."""
  cols = ", ".join(["company_id", "user_id", *values])
  params = ", ".join([":c", ":u", *(f":{k}" for k in values)])
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values) or "company_id = EXCLUDED.company_id"
  await session.execute(
    text(f"INSERT INTO company_settings ({cols}) VALUES ({params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"), {"c": company_id, "u": user_id, **values}
  )


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID, name: str = "Test AB", **columns: Any) -> UUID:
  values: dict[str, Any] = {"id": uuid4(), "user_id": user_id, "company_id": company_id, "name": name, **columns}
  await session.execute(text(f"INSERT INTO customers ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def insert_invoice(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  status: str = "draft",
  invoice_number: str | None = None,
  customer_id: UUID | None | Any = ...,
  **columns: Any,
) -> UUID:
  """An invoices row: makeInvoice's defaults (10 000 net + 2 500 moms at 25 %), with a customer unless one is given
  (None leaves it without)."""
  if customer_id is ...:
    customer_id = await insert_customer(session, company_id, user_id)
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company_id,
    "customer_id": customer_id,
    "invoice_number": invoice_number,
    "invoice_date": date(2026, 5, 1),
    "due_date": date(2026, 5, 31),
    "status": status,
    "currency": "SEK",
    "subtotal": Decimal(10000),
    "vat_amount": Decimal(2500),
    "total": Decimal(12500),
    "vat_rate": Decimal(25),
    "vat_treatment": "standard_25",
    **columns,
  }
  await session.execute(text(f"INSERT INTO invoices ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def invoice_row(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": invoice_id})).mappings().one())


async def insert_document(session: AsyncSession, company_id: UUID, user_id: UUID, *, file_name: str = "faktura.pdf") -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
      VALUES (:id, :u, :c, :path, :name, 1024, 'application/pdf', :sha)
    """),
    {"id": document_id, "u": user_id, "c": company_id, "path": f"documents/{user_id}/{document_id}.pdf", "name": file_name, "sha": "a" * 64},
  )
  return document_id


async def insert_draft_entry(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, source_id: UUID | None = None, entry_date: date = date(2026, 6, 15)
) -> UUID:
  """A draft journal entry (the start of a booking) in a 2026 fiscal period, referencing `source_id`."""
  period_id = (
    await session.execute(
      text("SELECT id FROM fiscal_periods WHERE company_id = :c AND :d BETWEEN period_start AND period_end"), {"c": company_id, "d": entry_date}
    )
  ).scalar_one_or_none()
  if period_id is None:
    period_id = await insert_fiscal_period(session, user_id, company_id)
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, entry_date, description, source_type, source_id, status, voucher_number)
      VALUES (:id, :u, :c, :p, :d, 'Faktura', 'invoice_created', :s, 'draft',
              (SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c))
    """),
    {"id": entry_id, "u": user_id, "c": company_id, "p": period_id, "d": entry_date, "s": source_id},
  )
  return entry_id


async def insert_items(session: AsyncSession, invoice_id: UUID, items: list[dict[str, Any]]) -> None:
  for index, item in enumerate(items):
    values = {"invoice_id": invoice_id, "sort_order": index, **item}
    await session.execute(text(f"INSERT INTO invoice_items ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)


@asynccontextmanager
async def refuse(session: AsyncSession, table: str, when: str = "INSERT OR UPDATE OR DELETE", message: str = "connection reset") -> AsyncIterator[None]:
  """A statement on `table` the database refuses (the TS's queued `{ error }`), for the block's duration."""
  name = f"refuse_{uuid4().hex[:8]}"
  await session.execute(text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'; END $$"))
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE {when} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER {name} ON {table}"))
    await session.execute(text(f"DROP FUNCTION {name}()"))


class RenderSpy:
  """The TS tests' mocks of react-pdf's renderToBuffer and of InvoicePDF: the template's props are recorded and the
  bytes are `pdf-bytes`, or the render raises `fail`. Everything before the template (the payee, the branding, the QR
  code) is the real render_invoice_pdf_buffer; the template itself has its own text parity (tests/parity/invoicing)."""

  def __init__(self) -> None:
    self.calls: list[Any] = []
    self.fail: Exception | None = None
    self.buffer = b"pdf-bytes"

  def __call__(self, props: Any) -> bytes:
    self.calls.append(props)
    if self.fail is not None:
      raise self.fail
    return self.buffer

  @property
  def last(self) -> Any:
    assert self.calls, "InvoicePDF was not called"
    return self.calls[-1]


class FakeEmailService:
  """The TS tests' mocked getEmailService(): `configured` answers isConfigured(), every sendEmail is recorded and
  answered with `result`."""

  def __init__(self) -> None:
    from api.mailer.service import SendEmailResult

    self.configured = True
    self.sent: list[Any] = []
    self.result = SendEmailResult(success=True, message_id="msg-1", provider="resend")

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: Any) -> Any:
    self.sent.append(options)
    return self.result


@pytest.fixture
def email_service(monkeypatch: pytest.MonkeyPatch) -> FakeEmailService:
  from api.mailer import service as mailer_service

  fake = FakeEmailService()
  monkeypatch.setattr(mailer_service, "_email_service", fake)
  return fake


@pytest.fixture
def render_spy(monkeypatch: pytest.MonkeyPatch) -> RenderSpy:
  from api.invoices import pdf_template

  spy = RenderSpy()
  monkeypatch.setattr(pdf_template, "render_invoice_pdf_document", spy)
  return spy
