"""src/lib/reconciliation/__tests__/signoff-store.test.ts, on real account_reconciliations rows. The TS asserted the
builder's filters (`.is('reopened_at', null)`, `.limit(200)`); here the rows those filters keep or drop are asserted."""

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.reconciliation import signoff_store as store
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.rows import cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BANK_ID = "11111111-1111-4111-8111-111111111111"
BANK = f"bank:{BANK_ID}"


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "sig-1",
    "account_key": "skattekonto",
    "through_date": "2026-07-31",
    "external_balance": "1000.00",
    "ledger_balance": 1000,
    "unexplained_difference": "0.004",
    "note": None,
    "signed_by": "user-1",
    "signed_at": "2026-08-23T10:00:00Z",
    "reopened_at": None,
    "reopened_by": None,
    "reopen_reason": None,
    **overrides,
  }


def signoff_input(s: Seeded, **overrides: Any) -> dict[str, Any]:
  return {
    "account_key": "skattekonto",
    "through_date": "2026-07-31",
    "external_balance": 1000,
    "ledger_balance": 1000,
    "unexplained_difference": 0,
    "note": None,
    "signed_by": str(s.user_id),
    **overrides,
  }


async def bank_account(session: AsyncSession, s: Seeded) -> None:
  """The cash account BANK names (a bank: key must point at one of the company's cash accounts)."""
  await cash_account(session, s.company_id, "1930", account_id=UUID(BANK_ID))


async def reopen_directly(session: AsyncSession, s: Seeded, signoff_id: str) -> None:
  await session.execute(
    text("UPDATE account_reconciliations SET reopened_at = now(), reopened_by = :u WHERE id = CAST(:id AS uuid)"), {"u": s.user_id, "id": signoff_id}
  )


class TestSignoffStore:
  async def test_maps_numeric_strings_to_ore_rounded_numbers(self) -> None:
    mapped = store.map_signoff_row(row())
    assert mapped["external_balance"] == 1000
    assert mapped["ledger_balance"] == 1000
    assert mapped["unexplained_difference"] == 0

  async def test_get_latest_signoffs_keeps_the_first_newest_active_row_per_account(self, session: AsyncSession, tenant: Seeded) -> None:
    await bank_account(session, tenant)
    a = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, through_date="2026-07-31"))
    await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, through_date="2026-06-30"))
    c = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, account_key=BANK, through_date="2026-07-31"))
    # A reopened later sign-off is not the latest.
    later = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, through_date="2026-08-31"))
    await reopen_directly(session, tenant, later["id"])

    latest = await store.get_latest_signoffs(session, tenant.company_id)
    assert latest["skattekonto"]["id"] == a["id"]
    assert latest[BANK]["id"] == c["id"]
    assert set(latest) == {"skattekonto", BANK}

  async def test_list_signoffs_excludes_reopened_rows_unless_asked_and_clamps_the_limit(self, session: AsyncSession, tenant: Seeded) -> None:
    active = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, through_date="2026-07-31"))
    reopened = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant, through_date="2026-08-31"))
    await reopen_directly(session, tenant, reopened["id"])

    assert [r["id"] for r in await store.list_signoffs(session, tenant.company_id, "skattekonto", limit=5000)] == [active["id"]]
    assert [r["id"] for r in await store.list_signoffs(session, tenant.company_id, "skattekonto", include_reopened=True)] == [
      reopened["id"],
      active["id"],
    ]

    await bank_account(session, tenant)
    # 5000 is clamped to 200: 205 active sign-offs list 200, newest first.
    await session.execute(
      text("""
        INSERT INTO account_reconciliations (company_id, account_key, through_date, signed_by)
        SELECT :c, :k, DATE '2020-01-01' + g, :u FROM generate_series(1, 205) g
      """),
      {"c": tenant.company_id, "k": BANK, "u": tenant.user_id},
    )
    listed = await store.list_signoffs(session, tenant.company_id, BANK, limit=5000)
    assert len(listed) == 200
    assert listed[0]["through_date"] == "2020-07-24"

  async def test_insert_signoff_returns_the_mapped_row_and_raises_on_error(self, session: AsyncSession, tenant: Seeded) -> None:
    inserted = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant))
    assert (inserted["account_key"], inserted["through_date"], inserted["external_balance"]) == ("skattekonto", "2026-07-31", Decimal("1000.00"))
    assert inserted["signed_by"] == str(tenant.user_id)

    with pytest.raises(RuntimeError, match="ux_account_reconciliations_active"):
      await store.insert_signoff(session, tenant.company_id, signoff_input(tenant))

  async def test_stamp_reopen_guards_on_reopened_at_is_null_and_returns_none_when_nothing_matched(self, session: AsyncSession, tenant: Seeded) -> None:
    signed = await store.insert_signoff(session, tenant.company_id, signoff_input(tenant))
    first = await store.stamp_reopen(session, tenant.company_id, signed["id"], reopened_by=tenant.user_id, reason=None)
    assert first is not None and first["reopened_by"] == str(tenant.user_id)
    # new Date().toISOString(): the stamp has millisecond precision, never microseconds.
    assert re.search(r"\.\d{4,}", first["reopened_at"]) is None, first["reopened_at"]
    # Already reopened: the IS NULL guard matches nothing.
    assert await store.stamp_reopen(session, tenant.company_id, signed["id"], reopened_by=tenant.user_id, reason=None) is None
