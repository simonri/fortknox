"""Port of src/lib/transactions/__tests__/categorize-core.skattekonto-double.test.ts (6).

Issue #50: the skattekonto row "Moms juni" is booked first (D 2650 / K 1630); the bank payment is then categorised
straight to 2650. That clears the moms twice, so the categorize door warns with the shared duplicate code once its
kontering is known, and books on the skattekonto account without a word.

The skattekonto verifikat is a real one, read by the real skattekonto half; the bank-line halves find nothing (the faked
detector). The door calls run_skattekonto_tax_guard from banking.delta.17, so the cases where it speaks are strict
behind_pin.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, set_settings, tx
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import statements
from api.tests.banking.test_categorize_core_reverse_charge_account import assert_refused
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.transactions.categorize_core import categorize_matched_transaction, categorize_transaction
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["core"]

SKV_TEXT = "SKATTEVERKET     BG 0000050501055 Bg-bet. via internet"

tax_guard = behind_categorize_core("the door runs the skattekonto half of the booking guard once its kontering is known")


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  await insert_period(core.session, core.company, core.user.id)
  for account in ("1630", "2650"):
    await insert_account(core.session, core.company, core.user.id, account)
  return core


async def moms_entry(c: Core) -> str:
  """The skattekonto row booked through 1630 later in the month: A12, 2026-07-12."""
  period = (await c.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": c.company})).scalar_one()
  entry, _ = await insert_entry(
    c.session,
    c.company,
    c.user.id,
    period,
    [("2650", 12225, 0), ("1630", 0, 12225)],
    entry_date=date(2026, 7, 12),
    description="Skattekonto: Moms juni 2026",
    voucher_number=12,
    source_type="system",
  )
  return str(entry)


async def bank_row(c: Core) -> str:
  return await tx(
    c.session,
    c.company,
    c.user,
    amount=-12225,
    amount_sek=-12225,
    exchange_rate=1,
    tx_date=date(2026, 7, 10),
    description=SKV_TEXT,
    original_description=SKV_TEXT,
  )


async def approve(c: Core, account: str, **opts: Any) -> dict[str, Any]:
  options: Any = {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": account, **opts}
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, await bank_row(c), options))


async def force(c: Core, entry: str) -> Mapping[str, Any]:
  return await categorize_transaction(
    c.session,
    c.user.id,
    c.company,
    await bank_row(c),
    {
      "is_business": True,
      "category": "expense_other",
      "vat_treatment": "exempt",
      "account_override": "2650",
      "force": True,
      "expected_duplicate_journal_entry_id": entry,
    },
    on_booked="refuse",
    invoice_match_intercept=False,
  )


@tax_guard
async def test_refuses_the_agent_door_with_the_skattekonto_candidate_and_says_to_book_on_1630(world: Core) -> None:
  await moms_entry(world)
  result = await approve(world, "2650")
  assert (result["status"], result["errorCode"]) == (409, "TRANSACTION_BOOK_POSSIBLE_DUPLICATE")
  assert "verifikat A12 (2026-07-12)" in result["error"]
  assert "bokför transaktionen mot 1630 i stället" in result["error"]
  assert world.created == []


async def test_books_when_no_skattekonto_verifikat_of_the_month_clears_the_tax(world: Core) -> None:
  assert "error" not in await approve(world, "2650")
  assert world.created[0]["mapping"]["debit_account"] == "2650"


async def test_books_on_the_skattekonto_account_without_reading_the_month_at_all(world: Core) -> None:
  await moms_entry(world)
  async with statements(world.session) as seen:
    result = await approve(world, "1630")
  assert "error" not in result
  assert world.created[0]["mapping"]["debit_account"] == "1630"
  assert not [s for s in seen if "journal_entries" in s and "entry_date >=" in s]


@tax_guard
async def test_books_over_it_on_allow_duplicate_and_records_the_dismissal(world: Core) -> None:
  entry = await moms_entry(world)
  result = await approve(world, "2650", allowDuplicate=True)
  assert "error" not in result
  assert world.created != []
  assert {"id": "duplicate", "result": "warn", "detail": f"allow_duplicate:journal_entry:{entry}"} in result["checks"]
  assert [(evt.payload["dismissed_journal_entry_id"], evt.payload.get("via")) for evt in world.history] == [(entry, "allow_duplicate")]


@tax_guard
async def test_books_on_force_bound_to_the_reviewed_candidate_deferred_past_the_bank_line_halves(world: Core) -> None:
  entry = await moms_entry(world)
  outcome = await force(world, entry)
  assert outcome["ok"] is True
  assert world.created != []
  assert [evt.payload["dismissed_journal_entry_id"] for evt in world.history] == [entry]


@tax_guard
async def test_refuses_a_force_whose_skattekonto_candidate_is_gone_once_the_kontering_is_known(world: Core) -> None:
  # It passes the first call by its accounts (2650 and 1630 this month), but clears another amount than this payment.
  entry = await moms_entry(world)
  async with replica(world.session):
    await world.session.execute(
      text("UPDATE journal_entry_lines SET debit_amount = debit_amount * 2, credit_amount = credit_amount * 2 WHERE journal_entry_id = :e"),
      {"e": UUID(entry)},
    )
  assert_refused(dict(await force(world, entry)), "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")
  assert world.created == []
