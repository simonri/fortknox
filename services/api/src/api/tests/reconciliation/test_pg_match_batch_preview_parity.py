"""Port of tests/pg/match-batch-preview-parity.pg.test.ts (issue #3097): which bank account a payment lands on, pinned
against real rows.

match_batch_allocate books its bank leg on capture_bank_booking_context's settlement account (20260921180432): the
row's own cash account, else the only enabled cash account in its currency, else 1930. The staged preview
(build_batch_allocation_preview, invoicing's batch-allocation-preview.ts) is built from resolve_settlement_account; it
kept a hardcoded 1930 after the RPC changed. Both run on the same rows here, and the preview must name every posted
konto, debet and kredit.

Each bank-leg case is split in two: the posting and the resolver run now (match_batch_allocate, resolve_settlement_
account); the preview equality waits on invoicing's build_batch_allocation_preview (needs_stub, PLAN 4.10), the same
scenario run end to end. The salary cases run resolve_primary_bank_account against the schema; banking's
primary_ineligible_reason is installed from its TS (fake_if_stubbed) and set_cash_account_primary (banking,
python_service) is its two UPDATEs. Accounted's asServiceRole + p_user_id is a backend session passing user_id.
"""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.settlement_account import resolve_primary_bank_account, resolve_settlement_account
from api.cash_accounts import service as cash_accounts_service
from api.common.db.context import DBContext, set_session_context
from api.invoices.service import build_batch_allocation_preview
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking", "primary_rule")]

needs_preview = pytest.mark.needs_stub("api.invoices.service.build_batch_allocation_preview")

type Kind = Literal["supplier_invoice", "customer_invoice"]


class SilentLog:
  def warning(self, *_: Any, **__: Any) -> None: ...
  def info(self, *_: Any, **__: Any) -> None: ...
  def error(self, *_: Any, **__: Any) -> None: ...


SILENT = SilentLog()


# src/lib/cash-accounts/primary.ts primaryIneligibleReason (isBankCashAccount: /^19[2-9]\d$/)
def primary_ineligible_reason(account: Any) -> str | None:
  if not account.get("enabled"):
    return "disabled"
  if (account.get("currency") or "").upper() != "SEK":
    return "not_sek"
  ledger = account.get("ledger_account") or ""
  if not (len(ledger) == 4 and ledger.startswith("19") and ledger[2] in "23456789" and ledger[3].isdigit()):
    return "not_bank_account"
  return None


@pytest.fixture
def primary_rule(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, cash_accounts_service, "primary_ineligible_reason", primary_ineligible_reason)


class World:
  def __init__(self, owner: Seeded, manual_id: UUID, bank_id: UUID, supplier_invoice_id: UUID, customer_invoice_id: UUID) -> None:
    self.owner = owner
    self.manual_id = manual_id
    self.bank_id = bank_id
    self.supplier_invoice_id = supplier_invoice_id
    self.customer_invoice_id = customer_invoice_id


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  owner = await seed_company(session)
  manual_id, bank_id, supplier_invoice_id, customer_invoice_id = uuid4(), uuid4(), uuid4(), uuid4()
  c, u = owner.company_id, owner.user_id
  # The reported company: the 1930 row is disabled; the account the money moves through is 1931, the primary.
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled, is_primary)
            VALUES (:id, :c, '1930', 'SEK', 'manual', false, false)"""),
    {"id": manual_id, "c": c},
  )
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled, is_primary)
            VALUES (:id, :c, '1931', 'SEK', 'manual', true, true)"""),
    {"id": bank_id, "c": c},
  )
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, n, 'PG preview parity', cls, t, b FROM (VALUES
        ('1930', 1, 'asset', 'debit'), ('1931', 1, 'asset', 'debit'), ('1932', 1, 'asset', 'debit'),
        ('1510', 1, 'asset', 'debit'), ('2440', 2, 'liability', 'credit')) AS a(n, cls, t, b)
    """),
    {"u": u, "c": c},
  )
  supplier, customer = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, 'PG supplier', 'swedish_business', 'SE')"),
    {"id": supplier, "u": u, "c": c},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
        received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :s, 1, 'PG-1', '2026-06-01', '2026-07-01', '2026-06-01', 'approved', 'SEK', 25, 0, 25, 0, 25, 'standard_25', false, false)
    """),
    {"id": supplier_invoice_id, "u": u, "c": c, "s": supplier},
  )
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, 'PG customer', 'swedish_business', 'SE')"),
    {"id": customer, "u": u, "c": c},
  )
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
        total, paid_amount, remaining_amount, vat_treatment)
      VALUES (:id, :u, :c, :cust, 'PG-1', '2026-06-01', '2026-07-01', 'sent', 'SEK', 25, 0, 25, 0, 25, 'standard_25')
    """),
    {"id": customer_invoice_id, "u": u, "c": c, "cust": customer},
  )
  return World(owner, manual_id, bank_id, supplier_invoice_id, customer_invoice_id)


async def insert_transaction(session: AsyncSession, w: World, amount: int, cash_account_id: UUID | None) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""INSERT INTO transactions (id, company_id, user_id, date, amount, currency, description, cash_account_id)
            VALUES (:id, :c, :u, '2026-06-01', :amount, 'SEK', 'PG preview parity', :cash)"""),
    {"id": tx_id, "c": w.owner.company_id, "u": w.owner.user_id, "amount": amount, "cash": cash_account_id},
  )
  return tx_id


def allocation(w: World, kind: Kind) -> dict[str, Any]:
  if kind == "supplier_invoice":
    return {"kind": kind, "supplier_invoice_id": str(w.supplier_invoice_id), "amount": 25}
  return {"kind": kind, "invoice_id": str(w.customer_invoice_id), "amount": 25}


def _num(value: Decimal | float | int) -> str:
  """A JS number's text for a float8 amount."""
  return f"{Decimal(str(value)).normalize():f}"


def shape(lines: list[dict[str, Any]]) -> list[str]:
  return sorted(f"{line['account_number']} D{_num(line['debit'])} K{_num(line['credit'])}" for line in lines)


async def resolve_bank_account(session: AsyncSession, w: World, tx_id: UUID) -> tuple[str, dict[str, Any]]:
  tx = dict(
    (
      await session.execute(
        text("SELECT amount::float8 AS amount, currency, date::text AS date, cash_account_id FROM transactions WHERE id = :id"), {"id": tx_id}
      )
    )
    .mappings()
    .one()
  )
  cash = str(tx["cash_account_id"]) if tx["cash_account_id"] is not None else None
  return await resolve_settlement_account(session, w.owner.company_id, cash, SILENT, tx["currency"]), tx


async def preview(session: AsyncSession, w: World, kind: Kind, tx_id: UUID) -> tuple[str, list[str]]:
  """Preview first: the RPC settles the invoice and books the row."""
  bank_account, tx = await resolve_bank_account(session, w, tx_id)
  invoice_id = w.supplier_invoice_id if kind == "supplier_invoice" else w.customer_invoice_id
  table = "supplier_invoices" if kind == "supplier_invoice" else "invoices"
  invoice = dict(
    (
      await session.execute(
        text(
          "SELECT currency, exchange_rate::float8 AS exchange_rate, remaining_amount::float8 AS remaining_amount, total::float8 AS total"
          + f" FROM {table} WHERE id = :id"
        ),
        {"id": invoice_id},
      )
    )
    .mappings()
    .one()
  )
  built = build_batch_allocation_preview(
    {
      "transaction": {"amount": tx["amount"], "currency": tx["currency"], "date": tx["date"]},
      "bankAccount": bank_account,
      "allocations": [allocation(w, kind)],
      "invoices": {str(invoice_id): invoice},
    }
  )
  return bank_account, shape([{"account_number": line["account_number"], "debit": line["debit"], "credit": line["credit"]} for line in built["lines"]])


async def post(session: AsyncSession, w: World, kind: Kind, tx_id: UUID) -> list[str]:
  await set_session_context(session, DBContext(actor_type="system", actor_label="pending-operations"))
  try:
    result = await match_batch_allocate(session, tx_id, [allocation(w, kind)], w.owner.company_id, w.owner.user_id)
  finally:
    await set_session_context(session, DBContext())
  assert result["ok"] is True
  posted = (
    (
      await session.execute(
        text(
          "SELECT account_number, debit_amount::float8 AS debit, credit_amount::float8 AS credit FROM journal_entry_lines"
          + " WHERE journal_entry_id = CAST(:je AS uuid)"
        ),
        {"je": result["journal_entry_id"]},
      )
    )
    .mappings()
    .all()
  )
  return shape([dict(r) for r in posted])


class TestBankLegRpcAndStagedPreviewAgree:
  async def test_supplier_batch_on_a_1931_row_credits_1931_the_rows_own_cash_account(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, -25, world.bank_id)
    bank_account, _ = await resolve_bank_account(session, world, tx_id)
    assert bank_account == "1931"
    assert await post(session, world, "supplier_invoice", tx_id) == ["1931 D0 K25", "2440 D25 K0"]

  @needs_preview
  async def test_supplier_batch_on_a_1931_row_preview_equals_the_posting(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, -25, world.bank_id)
    bank_account, preview_lines = await preview(session, world, "supplier_invoice", tx_id)
    posted_lines = await post(session, world, "supplier_invoice", tx_id)
    assert bank_account == "1931"
    assert posted_lines == ["1931 D0 K25", "2440 D25 K0"]
    assert preview_lines == posted_lines

  async def test_customer_batch_on_a_1931_row_debits_1931(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, 25, world.bank_id)
    assert await post(session, world, "customer_invoice", tx_id) == ["1510 D0 K25", "1931 D25 K0"]

  @needs_preview
  async def test_customer_batch_on_a_1931_row_preview_equals_the_posting(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, 25, world.bank_id)
    _, preview_lines = await preview(session, world, "customer_invoice", tx_id)
    posted_lines = await post(session, world, "customer_invoice", tx_id)
    assert posted_lines == ["1510 D0 K25", "1931 D25 K0"]
    assert preview_lines == posted_lines

  async def test_a_row_with_no_cash_account_lands_on_the_only_enabled_sek_account_1931(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, -25, None)
    bank_account, _ = await resolve_bank_account(session, world, tx_id)
    assert bank_account == "1931"
    assert await post(session, world, "supplier_invoice", tx_id) == ["1931 D0 K25", "2440 D25 K0"]

  @needs_preview
  async def test_a_row_with_no_cash_account_preview_equals_the_posting(self, session: AsyncSession, world: World) -> None:
    tx_id = await insert_transaction(session, world, -25, None)
    bank_account, preview_lines = await preview(session, world, "supplier_invoice", tx_id)
    assert bank_account == "1931"
    assert preview_lines == await post(session, world, "supplier_invoice", tx_id)

  async def test_a_row_with_no_cash_account_and_two_enabled_sek_accounts_keeps_1930(self, session: AsyncSession, world: World) -> None:
    await session.execute(
      text("INSERT INTO cash_accounts (company_id, ledger_account, currency, source, enabled) VALUES (:c, '1932', 'SEK', 'manual', true)"),
      {"c": world.owner.company_id},
    )
    tx_id = await insert_transaction(session, world, -25, None)
    bank_account, _ = await resolve_bank_account(session, world, tx_id)
    assert bank_account == "1930"
    assert await post(session, world, "supplier_invoice", tx_id) == ["1930 D0 K25", "2440 D25 K0"]

  @needs_preview
  async def test_a_row_with_no_cash_account_and_two_enabled_sek_accounts_preview_equals_the_posting(self, session: AsyncSession, world: World) -> None:
    await session.execute(
      text("INSERT INTO cash_accounts (company_id, ledger_account, currency, source, enabled) VALUES (:c, '1932', 'SEK', 'manual', true)"),
      {"c": world.owner.company_id},
    )
    tx_id = await insert_transaction(session, world, -25, None)
    bank_account, preview_lines = await preview(session, world, "supplier_invoice", tx_id)
    posted_lines = await post(session, world, "supplier_invoice", tx_id)
    assert bank_account == "1930"
    assert posted_lines == ["1930 D0 K25", "2440 D25 K0"]
    assert preview_lines == posted_lines


async def set_cash_account_primary(session: AsyncSession, company_id: UUID, cash_account_id: UUID) -> None:
  """set_cash_account_primary (banking, python_service): the flag moves with no eligibility rule (clear, then set)."""
  await session.execute(
    text("UPDATE cash_accounts SET is_primary = false WHERE company_id = :c AND is_primary = true AND id <> :id"), {"c": company_id, "id": cash_account_id}
  )
  await session.execute(text("UPDATE cash_accounts SET is_primary = true WHERE company_id = :c AND id = :id"), {"c": company_id, "id": cash_account_id})


class TestResolvePrimaryBankAccountAgainstTheRealSchema:
  async def test_answers_the_primary_cash_account_1931_not_the_disabled_1930(self, session: AsyncSession, world: World) -> None:
    assert await resolve_primary_bank_account(session, world.owner.company_id, SILENT) == "1931"

  async def test_passes_over_a_disabled_primary_to_the_only_enabled_sek_account(self, session: AsyncSession, world: World) -> None:
    # set_cash_account_primary carries the flag with no eligibility rule, so a disabled primary exists in live data.
    await set_cash_account_primary(session, world.owner.company_id, world.manual_id)
    await session.execute(text("UPDATE cash_accounts SET enabled = true WHERE id = :id"), {"id": world.bank_id})
    primaries = (
      (await session.execute(text("SELECT ledger_account, enabled FROM cash_accounts WHERE company_id = :c AND is_primary"), {"c": world.owner.company_id}))
      .mappings()
      .all()
    )
    assert [dict(r) for r in primaries] == [{"ledger_account": "1930", "enabled": False}]
    assert await resolve_primary_bank_account(session, world.owner.company_id, SILENT) == "1931"

  async def test_keeps_1930_for_a_company_with_no_cash_accounts(self, session: AsyncSession, world: World) -> None:
    await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": world.owner.company_id})
    assert await resolve_primary_bank_account(session, world.owner.company_id, SILENT) == "1930"
