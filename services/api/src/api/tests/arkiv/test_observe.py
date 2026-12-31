"""Port of src/lib/arkiv/agreements/__tests__/observe.test.ts and observe-many-agreements.test.ts, against the real tables. Ids are
bound arrays here, so there is no gateway URL to slice for: a company with hundreds of agreements is read in one go."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.arkiv.agreements.observe import ObserveSummary, counterparty_keys, find_match, observe_obligations
from api.tests.arkiv.conftest import break_table, insert_agreement, insert_obligation, insert_party
from api.tests.documents.conftest import insert_doc, rows
from api.tests.fixtures.pg import Seeded, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-09-15"
KVARNEN = counterparty_keys({"display_name": "Fastighets AB Kvarnen", "legal_name": None, "alias_keys": ["fastighets ab kvarnen"]}, "Kvarnen")
RENT = {"due_on": "2026-09-01", "amount": Decimal(12500), "currency": "SEK"}


def tx(**over: Any) -> dict[str, Any]:
  return {
    "id": "tx-1",
    "date": "2026-09-01",
    "amount": Decimal(-12500),
    "currency": "SEK",
    "description": "Fastighets AB Kvarnen",
    "original_description": None,
    "merchant_name": None,
    **over,
  }


def basis(*transactions: dict[str, Any]) -> str | None:
  match = find_match(RENT, transactions, KVARNEN)
  return match.basis if match else None


class TestFindMatch:
  def test_proves_a_payment_by_amount_date_and_the_counterparty_in_the_bank_text(self) -> None:
    assert find_match(RENT, [tx()], KVARNEN) == (tx(), "proven")
    assert basis(tx(description="Överföring", original_description="KVARNEN FASTIGHETS")) == "proven"

  def test_guesses_from_a_single_amount_hit_without_the_counterparty_and_refuses_two(self) -> None:
    unnamed = tx(description="Överföring 4711")
    assert find_match(RENT, [unnamed], KVARNEN) == (unnamed, "guessed")
    assert basis(tx(description="A"), tx(id="tx-2", description="B")) is None

  def test_needs_the_ore_the_currency_and_a_date_within_ten_days(self) -> None:
    assert basis(tx(amount=Decimal("-12500.5"))) is None
    assert basis(tx(currency="EUR")) is None
    assert basis(tx(date="2026-09-12")) is None
    assert basis(tx(date="2026-09-11", currency=None)) == "proven"


async def agreement(session: AsyncSession, tenant: Seeded, party: UUID | None = None, name: str | None = None) -> UUID:
  return await insert_agreement(session, tenant, await insert_doc(session, tenant), counterparty_party_id=party, counterparty_name=name)


async def paid(session: AsyncSession, tenant: Seeded, day: str, amount: int, description: str, *, is_ignored: bool = False) -> UUID:
  bank_row = await insert_transaction(
    session, tenant.company_id, tenant.user_id, transaction_date=date.fromisoformat(day), amount=amount, description=description
  )
  if is_ignored:
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": bank_row})
  return bank_row


async def obligations_of(session: AsyncSession, tenant: Seeded) -> dict[UUID, tuple[Any, ...]]:
  found = await rows(session, "SELECT * FROM agreement_obligations WHERE company_id = :c", c=tenant.company_id)
  return {o["id"]: (o["status"], o["transaction_id"], o["matched_basis"], o["matched_at"] is not None) for o in found}


@pytest.mark.asyncio
class TestObserveObligations:
  async def test_marks_arrived_payments_matched_late_ones_missed_and_leaves_estimates_and_fresh_ones_alone(self, session: AsyncSession, tenant: Seeded) -> None:
    landlord = await insert_party(session, tenant, "Fastighets AB Kvarnen")
    rent, loan = await agreement(session, tenant, landlord, "Kvarnen"), await agreement(session, tenant, None, "Almi")
    late = await insert_obligation(session, tenant, rent, "2026-08-01", "expected")
    due = await insert_obligation(session, tenant, rent, "2026-09-01", "expected")
    interest = await insert_obligation(session, tenant, loan, "2026-08-02", "expected", amount=4625, amount_is_estimate=True)
    fresh = await insert_obligation(session, tenant, rent, "2026-09-14", "expected")
    ahead = await insert_obligation(session, tenant, rent, "2026-10-01", "expected")
    payment = await paid(session, tenant, "2026-09-01", -12500, "Fastighets AB Kvarnen")
    await paid(session, tenant, "2026-08-02", -4625, "Almi")
    await paid(session, tenant, "2026-08-02", -12500, "Fastighets AB Kvarnen", is_ignored=True)
    await paid(session, tenant, "2026-08-02", 12500, "Fastighets AB Kvarnen")
    await paid(session, await seed_company(session), "2026-08-02", -12500, "Fastighets AB Kvarnen")

    assert await observe_obligations(session, tenant.company_id, TODAY) == ObserveSummary(checked=4, matched=1, missed=1)

    untouched = ("expected", None, None, False)
    assert await obligations_of(session, tenant) == {
      late: ("missed", None, None, False),
      due: ("matched", payment, "proven", True),
      interest: untouched,
      fresh: untouched,
      ahead: untouched,
    }

  async def test_a_late_arrival_settles_a_missed_payment_and_a_customer_fee_arrives_as_money_in(self, session: AsyncSession, tenant: Seeded) -> None:
    customer = await agreement(session, tenant, None, "Kund AB")
    fee = await insert_obligation(session, tenant, customer, "2026-08-10", "missed", amount=2500, direction="in")
    await paid(session, tenant, "2026-08-12", -2500, "Kund AB")
    arrived = await paid(session, tenant, "2026-08-19", 2500, "Insättning")
    assert await observe_obligations(session, tenant.company_id, TODAY) == ObserveSummary(checked=1, matched=1)
    assert await obligations_of(session, tenant) == {fee: ("matched", arrived, "guessed", True)}

  async def test_does_nothing_when_no_obligation_is_due(self, session: AsyncSession, tenant: Seeded) -> None:
    await break_table(session, "transactions")
    assert await observe_obligations(session, tenant.company_id, TODAY) == ObserveSummary()

  async def test_surfaces_a_failed_read(self, session: AsyncSession, tenant: Seeded) -> None:
    await break_table(session, "agreement_obligations")
    with pytest.raises(Exception, match="obligations fetch failed: relation"):
      await observe_obligations(session, tenant.company_id, TODAY)

  async def test_matches_every_payment_of_250_agreements_and_only_of_the_agreements_asked_for(self, session: AsyncSession, tenant: Seeded) -> None:
    wanted = []
    for n in range(250):
      day = f"2026-09-{1 + n % 10:02}"
      party = await insert_party(session, tenant, f"Leverantör {n} AB")
      manual = await insert_agreement(session, tenant, None, origin="manual", counterparty_party_id=party)
      await insert_obligation(session, tenant, manual, day, "expected", amount=1000 + n)
      await paid(session, tenant, day, -(1000 + n), f"Leverantör {n} AB")
      wanted.append(str(manual))
    derived = await insert_obligation(session, tenant, await agreement(session, tenant), "2026-08-01", "expected", amount=7)

    assert await observe_obligations(session, tenant.company_id, TODAY, agreement_ids=[]) == ObserveSummary()
    asked = [*wanted, str(uuid4())]
    assert await observe_obligations(session, tenant.company_id, TODAY, agreement_ids=asked) == ObserveSummary(checked=250, matched=250)

    stored = await obligations_of(session, tenant)
    assert stored.pop(derived) == ("expected", None, None, False)
    assert {(status, by) for status, _transaction, by, _at in stored.values()} == {("matched", "proven")}

  @pytest.mark.parametrize("due_first_is_last", [True, False])
  async def test_lets_the_payment_due_first_take_the_one_bank_row(self, session: AsyncSession, tenant: Seeded, due_first_is_last: bool) -> None:
    days = ["2026-09-05", "2026-09-01"] if due_first_is_last else ["2026-09-01", "2026-09-05"]
    ids = {day: await insert_obligation(session, tenant, await agreement(session, tenant, None, "Fastighets AB Kvarnen"), day, "expected") for day in days}
    payment = await paid(session, tenant, "2026-09-03", -12500, "Fastighets AB Kvarnen")
    assert await observe_obligations(session, tenant.company_id, TODAY) == ObserveSummary(checked=2, matched=1)
    stored = await obligations_of(session, tenant)
    assert stored[ids["2026-09-01"]] == ("matched", payment, "proven", True)
    assert stored[ids["2026-09-05"]][0] == "expected"
