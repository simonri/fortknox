"""Port of tests/pg/bulk-book-dimensions.pg.test.ts (20260702201000, dimensions PR7): bulk_book_transactions' new-entry
lines may carry a dimensions bag {sie_dim_no: code}, stored on journal_entry_lines.dimensions with cost_center/project
generated from keys '1'/'6'. The bag is normalized as DimensionsBagSchema does (non-canonical keys and blank values
dropped, values trimmed); a line without a bag stores {} with NULL mirrors; a present-but-malformed bag (not an object)
is refused with BULK_BOOK_INVALID_DIMENSIONS before anything is written.

needs_stub: bulk_book_transactions is banking's python_service RPC, a PortStub in api.transactions.service until
banking ports it (PLAN 4.10). The TS called it as the member (withUserContext): here under `as_user`, and the lines
and links are read in the same transaction as the TS did.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_fiscal_period, insert_user
from api.transactions.service import bulk_book_transactions
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Uuid

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.transactions.service.bulk_book_transactions")]


@dataclass(frozen=True)
class Tenant:
  user_id: UUID
  company_id: UUID


async def seed_tenant(session: AsyncSession) -> Tenant:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      SELECT :u, :c, n, name, cls, atype, nbal, true
      FROM (VALUES
        ('1930', 'Bankkonto',            1, 'asset',     'debit'),
        ('2611', 'Utgående moms 25%',    2, 'liability', 'credit'),
        ('3001', 'Försäljning 25% moms', 3, 'revenue',   'credit')
      ) AS t(n, name, cls, atype, nbal)
    """),
    {"u": user_id, "c": company_id},
  )
  return Tenant(user_id, company_id)


async def insert_transaction(session: AsyncSession, tenant: Tenant, amount: int, tx_date: date = date(2026, 6, 5)) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
      VALUES (:id, :u, :c, :d, 'Bank tx', :amount, 'SEK', 'uncategorized')
    """),
    {"id": tx_id, "u": tenant.user_id, "c": tenant.company_id, "d": tx_date, "amount": amount},
  )
  return tx_id


_LINKS = text("SELECT 1 FROM transaction_voucher_links WHERE transaction_id = ANY(:ids)").bindparams(bindparam("ids", type_=ARRAY(Uuid())))


async def call_bulk_book(session: AsyncSession, tenant: Tenant, tx_ids: list[UUID], new_entry: Any) -> tuple[dict[str, Any], list[Any], int]:
  """Run the booking as the member and read back the created lines and the links in the same transaction."""
  async with as_user(session, tenant.user_id, tenant.company_id):
    result = await bulk_book_transactions(session, tx_ids, None, new_entry, tenant.company_id)
    lines: list[Any] = []
    if result.get("journal_entry_id"):
      lines = list(
        (
          await session.execute(
            text("SELECT account_number, dimensions, cost_center, project FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"),
            {"e": result["journal_entry_id"]},
          )
        )
        .mappings()
        .all()
      )
    link_count = len((await session.execute(_LINKS, {"ids": tx_ids})).all())
  return result, lines, link_count


def line(lines: list[Any], account_number: str) -> Any:
  return next(row for row in lines if row["account_number"] == account_number)


async def test_stores_the_bag_and_derives_the_cost_center_and_project_mirrors_from_keys_1_and_6(session: AsyncSession) -> None:
  tenant = await seed_tenant(session)
  tx = await insert_transaction(session, tenant, 500)

  result, lines, _ = await call_bulk_book(
    session,
    tenant,
    [tx],
    {
      "description": "Samlingsverifikation med dimensioner",
      "lines": [
        {"account_number": "1930", "debit_amount": 500, "credit_amount": 0, "currency": "SEK"},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 400, "currency": "SEK", "dimensions": {"1": "KS01", "6": "P001"}},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 100, "currency": "SEK", "dimensions": {"6": "P001"}},
      ],
    },
  )
  assert result["ok"] is True
  assert len(lines) == 3

  bank, revenue, vat = line(lines, "1930"), line(lines, "3001"), line(lines, "2611")
  assert bank["dimensions"] == {}
  assert bank["cost_center"] is None
  assert bank["project"] is None

  assert revenue["dimensions"] == {"1": "KS01", "6": "P001"}
  assert revenue["cost_center"] == "KS01"
  assert revenue["project"] == "P001"

  assert vat["dimensions"] == {"6": "P001"}
  assert vat["cost_center"] is None
  assert vat["project"] == "P001"


async def test_normalizes_the_bag_dropping_non_canonical_keys_and_blank_values_and_trimming_values(session: AsyncSession) -> None:
  tenant = await seed_tenant(session)
  tx = await insert_transaction(session, tenant, 250)

  result, lines, _ = await call_bulk_book(
    session,
    tenant,
    [tx],
    {
      "description": "Normaliseringstest",
      "lines": [
        {"account_number": "1930", "debit_amount": 250, "credit_amount": 0, "currency": "SEK"},
        # '01' (leading zero), 'abc' (non-numeric) and blank values must be dropped; ' KS02 ' must be stored trimmed.
        {
          "account_number": "3001",
          "debit_amount": 0,
          "credit_amount": 250,
          "currency": "SEK",
          "dimensions": {"01": "GHOST", "abc": "X", "7": "   ", "1": " KS02 "},
        },
      ],
    },
  )
  assert result["ok"] is True
  assert len(lines) == 2

  revenue = line(lines, "3001")
  assert revenue["dimensions"] == {"1": "KS02"}
  assert revenue["cost_center"] == "KS02"
  assert revenue["project"] is None


async def test_rejects_a_present_but_malformed_bag_with_bulk_book_invalid_dimensions(session: AsyncSession) -> None:
  tenant = await seed_tenant(session)
  tx = await insert_transaction(session, tenant, 100)

  result, _, link_count = await call_bulk_book(
    session,
    tenant,
    [tx],
    {
      "description": "Trasig dimensionspayload",
      "lines": [
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 0, "currency": "SEK"},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 100, "currency": "SEK", "dimensions": "not-an-object"},
      ],
    },
  )
  assert result["ok"] is False
  assert result["code"] == "BULK_BOOK_INVALID_DIMENSIONS"
  # Nothing booked: the transaction must remain unlinked.
  assert link_count == 0


async def test_keeps_dimension_less_bookings_identical_to_before_with_the_default_bag_and_null_mirrors(session: AsyncSession) -> None:
  tenant = await seed_tenant(session)
  tx = await insert_transaction(session, tenant, 300)

  result, lines, _ = await call_bulk_book(
    session,
    tenant,
    [tx],
    {
      "description": "Utan dimensioner",
      "lines": [
        {"account_number": "1930", "debit_amount": 300, "credit_amount": 0, "currency": "SEK"},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 300, "currency": "SEK"},
      ],
    },
  )
  assert result["ok"] is True
  assert len(lines) == 2

  for row in lines:
    assert row["dimensions"] == {}
    assert row["cost_center"] is None
    assert row["project"] is None
