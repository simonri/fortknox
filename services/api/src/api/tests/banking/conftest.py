"""Shared fixtures for the banking route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId, getCompanyRole and the Supabase client, with queued
results per query. Here requests run through the real routes against the migrated database: `client` authenticates
as the test user, `company` is that user's active company (owner), and a queued Supabase row is a row the test
inserts. A queued `{ error }` is a statement the database refuses (`refuse`, a temporary trigger). The role mock is
the membership row itself (`set_role`). Owner-module stubs the routes reach are faked with their TS behavior while
they are stubs (fake_if_stubbed), so the cases run the real port once the owner lands.
"""

import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.account_classifier import classify_account
from api.accounts.bas_reference import get_bas_reference
from api.accounts.sru_mapping import compute_sru_code
from api.agent import service as agent_service
from api.auth.service import get_company_role
from api.common.port_stub import PortStub
from api.invoices import service as invoices_service
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.reconciliation import service as reconciliation_service
from api.sie import service as sie_service
from api.tests.invoicing.owner_fakes import is_sandbox_company as _is_sandbox_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.ledger.owner_fakes import guard_sandbox as _guard_sandbox
from api.tests.ledger.owner_fakes import session_failure_response as _session_failure_response
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_TRIM = "\t\n\v\f\r                  　﻿"
_WS = re.compile(r"\s")


# src/lib/operations/access.ts requireCompanyAdmin
async def require_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, message_sv: str) -> OperationOutcome | None:
  result = await get_company_role(session, user_id, company_id=company_id)
  if result.ok and result.role in ("owner", "admin"):
    return None
  return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=message_sv, details={"required_roles": ["owner", "admin"]})


# src/lib/invoices/payment-accounts.ts normalizeInvoicePaymentAccount / hasUsableInvoicePaymentAccount /
# isInvoicePaymentAccountCurrency
def _clean(value: Any) -> str | None:
  if value is None:
    return None
  trimmed = str(value).strip(_TRIM)
  return trimmed or None


def normalize_invoice_payment_account(account: Mapping[str, Any]) -> dict[str, str | None]:
  def squeeze(key: str, upper: bool) -> str | None:
    value = _clean(account.get(key))
    if value is None:
      return None
    value = _WS.sub("", value)
    return value.upper() if upper else value

  return {
    "bank_name": _clean(account.get("bank_name")),
    "clearing_number": _clean(account.get("clearing_number")),
    "account_number": _clean(account.get("account_number")),
    "bankgiro": _clean(account.get("bankgiro")),
    "plusgiro": _clean(account.get("plusgiro")),
    "swish": _clean(account.get("swish")),
    "iban": squeeze("iban", True),
    "bic": squeeze("bic", True),
    "bank_code": squeeze("bank_code", False),
    "foreign_account_number": squeeze("foreign_account_number", False),
  }


def has_usable_invoice_payment_account(account: Mapping[str, Any] | None, currency: str) -> bool:
  if not account:
    return False
  if currency != "SEK":
    non_iban_routing = bool(account.get("bank_code") and account.get("foreign_account_number") and account.get("bic"))
    return bool(account.get("iban")) or (currency in ("USD", "GBP") and non_iban_routing)
  return bool(
    account.get("iban")
    or account.get("bankgiro")
    or account.get("plusgiro")
    or account.get("swish")
    or (account.get("clearing_number") and account.get("account_number"))
  )


def is_invoice_payment_account_currency(value: Any) -> bool:
  return value in ("SEK", "EUR", "USD", "GBP", "NOK", "DKK")


# src/lib/import/account-sync.ts syncMappedAccounts, the create pass (updateAccountNames false, no VAT defaults):
# the one shape the manual bank-account create sends.
async def sync_mapped_accounts(
  session: AsyncSession, company_id: Any, user_id: Any, mappings: list[dict[str, Any]], update_account_names: bool
) -> dict[str, Any]:
  result: dict[str, Any] = {"created": 0, "renamed": 0, "renamedAccounts": [], "renameFailed": 0, "error": None}
  targets = list(dict.fromkeys(m["targetAccount"] for m in mappings if m.get("targetAccount")))
  if not targets:
    return result
  fallback = {m["targetAccount"]: m.get("targetName") or m.get("sourceName") for m in mappings if m.get("targetAccount")}
  existing = {r[0] for r in (await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id})).all()}
  for number in [t for t in targets if t not in existing]:
    ref = get_bas_reference(number)
    name = (ref["account_name"] if ref else None) or fallback.get(number) or f"Konto {number}"
    classified = classify_account(number)
    row = await session.execute(
      text("""
        INSERT INTO chart_of_accounts (
          user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, sru_code,
          plan_type, is_active, is_system_account, description, sort_order
        ) VALUES (:u, :c, :n, :name, :cls, :grp, :ty, :nb, :sru, 'full_bas', true, false, :descr, :sort)
        ON CONFLICT (company_id, account_number) DO NOTHING RETURNING account_number
      """),
      {
        "u": user_id,
        "c": company_id,
        "n": number,
        "name": name,
        "cls": ref["account_class"] if ref else int(number[0]),
        "grp": ref["account_group"] if ref else number[:2],
        "ty": ref["account_type"] if ref else classified["account_type"],
        "nb": ref["normal_balance"] if ref else classified["normal_balance"],
        "sru": (ref.get("sru_code") if ref else None) or _sru(number),
        "descr": ref["description"] if ref else name,
        "sort": int(number) if number.isdigit() else None,
      },
    )
    result["created"] += len(row.all())
  return result


def _sru(number: str) -> str | None:
  """computeSRUCode, while its INK2R table (reports) is a stub: a bank account's SRU is not what these cases test."""
  try:
    return compute_sru_code(number)
  except PortStub:
    return None


# src/lib/reconciliation/bank-reconciliation.ts scopeTransactionsToAccount / fetchJunctionLinkedTxIds
_SCOPE_CURRENCY = re.compile(r"^[A-Z]{3}$")
_SCOPE_CASH_ACCOUNT_ID = re.compile(r"^[0-9a-fA-F-]{36}$")


def scope_transactions_to_account(
  cash_account_id: str | None, currency: str, include_unassigned: bool = True, *, alias: str = ""
) -> tuple[str, dict[str, Any]]:
  if not _SCOPE_CURRENCY.match(currency):
    raise ValueError(f"scopeTransactionsToAccount: invalid currency {currency!r}")
  col = f"{alias}." if alias else ""
  params: dict[str, Any] = {"scope_currency": currency}
  if cash_account_id:
    if not _SCOPE_CASH_ACCOUNT_ID.match(cash_account_id):
      raise ValueError("scopeTransactionsToAccount: invalid cashAccountId (expected UUID)")
    params["scope_cash_account_id"] = cash_account_id
    if include_unassigned:
      return f"({col}currency = :scope_currency AND ({col}cash_account_id = CAST(:scope_cash_account_id AS uuid) OR {col}cash_account_id IS NULL))", params
    return f"({col}currency = :scope_currency AND {col}cash_account_id = CAST(:scope_cash_account_id AS uuid))", params
  return f"({col}currency = :scope_currency)", params


async def fetch_junction_linked_tx_ids(session: AsyncSession, company_id: Any, transaction_ids: list[str]) -> set[str]:
  out: set[str] = set()
  for start in range(0, len(transaction_ids), 150):
    chunk = transaction_ids[start : start + 150]
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text("SELECT transaction_id FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = ANY(CAST(:ids AS uuid[]))"),
          {"c": company_id, "ids": chunk},
        )
    except Exception:
      return out
    out |= {str(r[0]) for r in rows}
  return out


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  from api.tests.banking import batch_fakes, match_fakes, payments_fakes

  payments_fakes.install(monkeypatch)
  match_fakes.install(monkeypatch)
  batch_fakes.install(monkeypatch)
  fake_if_stubbed(monkeypatch, reconciliation_service, "scope_transactions_to_account", scope_transactions_to_account)
  fake_if_stubbed(monkeypatch, reconciliation_service, "fetch_junction_linked_tx_ids", fetch_junction_linked_tx_ids)
  fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", _session_failure_response)
  fake_if_stubbed(monkeypatch, agent_service, "require_company_admin", require_company_admin)
  fake_if_stubbed(monkeypatch, invoices_service, "normalize_invoice_payment_account", normalize_invoice_payment_account)
  fake_if_stubbed(monkeypatch, invoices_service, "has_usable_invoice_payment_account", has_usable_invoice_payment_account)
  fake_if_stubbed(monkeypatch, invoices_service, "is_invoice_payment_account_currency", is_invoice_payment_account_currency)
  fake_if_stubbed(monkeypatch, sie_service, "sync_mapped_accounts", sync_mapped_accounts)
  fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", _guard_sandbox)
  fake_if_stubbed(monkeypatch, onboarding_service, "is_sandbox_company", _is_sandbox_company)


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  install(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


async def set_role(session: AsyncSession, company_id: UUID, user_id: UUID, role: str) -> None:
  """getCompanyRoleMock / requireWriteMock: the caller's membership row in the company."""
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company_id, "u": user_id})


async def insert_cash_account(session: AsyncSession, company_id: UUID, *, ledger_account: str = "1930", currency: str = "SEK", **columns: Any) -> UUID:
  """A cash_accounts row (manual, enabled, not primary unless given)."""
  values: dict[str, Any] = {
    "id": columns.pop("id", None) or uuid4(),
    "company_id": company_id,
    "ledger_account": ledger_account,
    "currency": currency,
    "source": "manual",
    "enabled": True,
    "is_primary": False,
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO cash_accounts ({cols}) VALUES ({params})"), values)
  return values["id"]


async def cash_account(session: AsyncSession, cash_account_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM cash_accounts WHERE id = :id"), {"id": cash_account_id})).mappings().one_or_none()
  return dict(row) if row else None


async def insert_bank_connection(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  status: str = "active",
  bank_name: str = "Testbanken",
  aggregator: str = "enable_banking",
  bic: str | None = None,
) -> UUID:
  connection_id = uuid4()
  await session.execute(
    text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, aggregator, bic) VALUES (:id, :u, :c, :b, :s, :a, :bic)"),
    {"id": connection_id, "u": user_id, "c": company_id, "b": bank_name, "s": status, "a": aggregator, "bic": bic},
  )
  return connection_id


async def insert_transaction(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  cash_account_id: UUID | None = None,
  amount: Decimal | int = -100,
  tx_date: date = date(2026, 3, 1),
  description: str = "Kortköp",
  currency: str = "SEK",
  **columns: Any,
) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company_id,
    "cash_account_id": cash_account_id,
    "date": tx_date,
    "description": description,
    "amount": Decimal(amount),
    "currency": currency,
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO transactions ({cols}) VALUES ({params})"), values)
  return values["id"]


@asynccontextmanager
async def refuse(session: AsyncSession, table: str, operation: str = "UPDATE", message: str = "boom", errcode: str = "42P01") -> AsyncIterator[None]:
  """A statement the database refuses: a BEFORE trigger on `table` raising `message` with `errcode` (the TS's queued
  `{ error: { message, code } }`)."""
  fn = f"refuse_{uuid4().hex[:12]}"
  await session.execute(
    text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{errcode}'; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE {operation} ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))


@asynccontextmanager
async def busy_link(session: AsyncSession, times: int) -> AsyncIterator[Callable[[], Awaitable[int]]]:
  """The bank-account lock refusing the first `times` updates of transactions (CASH_ACCOUNT_OPERATION_BUSY). Yields how
  many updates were attempted: a sequence counts them, since it survives the refused statement's rollback."""
  fn = f"busy_{uuid4().hex[:12]}"
  await session.execute(text(f"CREATE SEQUENCE {fn}_n"))
  await session.execute(
    text(f"""
      CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF nextval('{fn}_n') <= {times} THEN RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409'; END IF;
        RETURN NEW;
      END $$""")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE UPDATE ON transactions FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def attempts() -> int:
    return (await session.execute(text(f"SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM {fn}_n"))).scalar_one()

  try:
    yield attempts
  finally:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON transactions"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))
    await session.execute(text(f"DROP SEQUENCE IF EXISTS {fn}_n"))


@asynccontextmanager
async def replica(session: AsyncSession) -> AsyncIterator[None]:
  """Writes with FK and trigger enforcement off (session_replication_role = replica): a row pointing at a verifikat or
  invoice the case does not need to build, the TS's queued row with `journal_entry_id: 'je-1'`."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  try:
    yield
  finally:
    await session.execute(text("SET LOCAL session_replication_role = origin"))


async def insert_document(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, journal_entry_id: UUID | None = None, file_name: str = "kvitto.pdf"
) -> UUID:
  """A document_attachments row (an uploaded underlag), linked to a verifikat when journal_entry_id is given."""
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, journal_entry_id)
      VALUES (:id, :u, :c, :path, :name, 1024, 'application/pdf', :sha, :je)
    """),
    {
      "id": document_id,
      "u": user_id,
      "c": company_id,
      "path": f"documents/{company_id}/{user_id}/{document_id}.pdf",
      "name": file_name,
      "sha": "a" * 64,
      "je": journal_entry_id,
    },
  )
  return document_id


async def insert_inbox_item(session: AsyncSession, company_id: UUID, user_id: UUID, **columns: Any) -> UUID:
  """An invoice_inbox_items row (status 'received' unless given)."""
  values: dict[str, Any] = {"id": uuid4(), "user_id": user_id, "company_id": company_id, "status": "received", **columns}
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO invoice_inbox_items ({cols}) VALUES ({params})"), values)
  return values["id"]


async def fetch_row(session: AsyncSession, table: str, row_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one()
  return dict(row)
