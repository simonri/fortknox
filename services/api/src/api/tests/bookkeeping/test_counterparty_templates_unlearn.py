"""Port of src/lib/bookkeeping/__tests__/counterparty-templates-unlearn.test.ts (9 cases).

crm#1275: a Skatteverket payment booked by mistake as 5890 with 25 % moms and undone two seconds later was learned
anyway, and came back as the row's proposal. These cover the three places that let it: learning and matching
Skatteverket payments, a correction that kept the old moms, and a reversal that left what the booking taught.

The TS's recording template table is the real categorization_templates table: a recorded update is read back off the
row (the TS's update filter on id and company_id is the row the test reads), and "no update" is the row unchanged.
The subject is counterparty-templates.ts at f55bc8614 (bookkeeping.delta.19): unlearn_counterparty_template, which
the port at the previous pin does not have, is read off the module by name (session, company id, bank row, reversed
lines, as the TS's arguments), and every case the old-pin port does not answer yet is a strict xfail until that
chunk closes.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import counterparty_templates as ct
from api.bookkeeping.counterparty_templates import (
  TemplateUpsertParams,
  calculate_confidence,
  find_counterparty_templates_batch,
  insert_or_update_template,
  normalize_counterparty_name,
  upsert_counterparty_template,
)
from api.tests.bookkeeping.counterparty_db import insert_template, template_row, template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.pg import seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "Skatteverket payments and reversals unlearn (bookkeeping.delta.19)")

SKV_TEXT = "SKATTEVERKET     BG 0000050501055 Bg-bet. via internet"
SKV_KEY = normalize_counterparty_name(SKV_TEXT)

TRAVEL_WITH_VAT: dict[str, Any] = {
  "rule": None,
  "debit_account": "5890",
  "credit_account": "1930",
  "risk_level": "NONE",
  "confidence": 0.9,
  "requires_review": False,
  "default_private": False,
  "vat_lines": [{"account_number": "2641", "debit_amount": 2445, "credit_amount": 0, "description": "Ingående moms 25%"}],
  "description": "SKATTEVERKET",
}

REVERSED_LINES = [
  {"account_number": "2641", "debit_amount": 2445, "credit_amount": 0},
  {"account_number": "5890", "debit_amount": 9780, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 12225},
]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def unlearn() -> Any:
  """unlearnCounterpartyTemplate: counterparty_templates has it only at f55bc8614."""
  return ct.unlearn_counterparty_template


def skv_payment() -> dict[str, Any]:
  return make_transaction(amount=-12225, merchant_name=None, description=SKV_TEXT, original_description=SKV_TEXT)


def bank_line() -> dict[str, Any]:
  return make_transaction(merchant_name=None, description=SKV_TEXT, original_description=SKV_TEXT)


async def insert_learned(session: AsyncSession, company_id: UUID, mode: str | None = None, **overrides: Any) -> dict[str, Any]:
  row = await insert_template(
    session,
    company_id,
    **{
      "counterparty_name": SKV_KEY,
      "counterparty_aliases": [SKV_TEXT.lower()],
      "debit_account": "5890",
      "credit_account": "1930",
      "occurrence_count": 1,
      **overrides,
    },
  )
  if mode is not None:
    await session.execute(text("UPDATE categorization_templates SET mode = :m WHERE id = CAST(:id AS uuid)"), {"m": mode, "id": row["id"]})
    row = await template_row(session, row["id"])
  return row


@pytest.mark.asyncio
class TestLearningAPaymentToSkatteverket:
  @HEAD
  async def test_learns_nothing_from_it_whatever_it_was_booked_on(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    await upsert_counterparty_template(session, company.company_id, skv_payment(), TRAVEL_WITH_VAT, "user_approved")
    assert await template_rows(session, company.company_id) == []

  @HEAD
  async def test_never_offers_a_template_learned_from_one_while_other_rows_still_match_theirs(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    await insert_template(session, company.company_id, counterparty_name=SKV_KEY, counterparty_aliases=[SKV_TEXT.lower()], debit_account="5890")
    telia = await insert_template(session, company.company_id)
    telia_tx = make_transaction(merchant_name="Telia Sverige AB", amount=-500)
    skv_tx = skv_payment()

    matches = await find_counterparty_templates_batch(session, company.company_id, [skv_tx, telia_tx])

    assert matches[telia_tx["id"]].template["id"] == telia["id"]
    assert skv_tx["id"] not in matches


@pytest.mark.asyncio
class TestCorrectingALearnedTemplate:
  @HEAD
  async def test_clears_the_moms_when_the_corrected_pair_books_none(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    existing = await insert_template(session, company.company_id, debit_account="5890", credit_account="1930", vat_treatment="standard_25", vat_account="2641")
    params = TemplateUpsertParams(
      counterparty_name=existing["counterparty_name"],
      aliases=[],
      debit_account="1630",
      credit_account="1930",
      vat_treatment=None,
      vat_account=None,
      category=None,
      occurrence_count=1,
      confidence=calculate_confidence(1),
      last_seen_date="2026-10-16",
      source="user_approved",
    )

    await insert_or_update_template(session, company.company_id, params, existing)

    row = await template_row(session, existing["id"])
    assert (row["debit_account"], row["vat_treatment"], row["vat_account"]) == ("1630", None, None)


@pytest.mark.asyncio
class TestUnlearnCounterpartyTemplate:
  @HEAD
  async def test_switches_off_a_template_that_booking_alone_taught(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    template = await insert_learned(session, company.company_id)

    outcome = await unlearn()(session, company.company_id, bank_line(), REVERSED_LINES)

    assert outcome == "deactivated"
    row = await template_row(session, template["id"])
    # The TS asserted the update payload ({is_active: false}); categorization_templates_sync_mode shows the row paused.
    assert row["paused_at"] is not None
    assert {**row, "updated_at": None, "paused_at": None} == {**template, "is_active": False, "mode": "paused", "updated_at": None}

  @HEAD
  async def test_takes_one_occurrence_off_a_template_other_bookings_taught_too(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    template = await insert_learned(session, company.company_id, occurrence_count=4)

    outcome = await unlearn()(session, company.company_id, bank_line(), REVERSED_LINES)

    assert outcome == "decremented"
    row = await template_row(session, template["id"])
    assert (row["occurrence_count"], float(row["confidence"]), row["is_active"]) == (3, float(calculate_confidence(3)), True)

  @HEAD
  async def test_leaves_a_template_on_another_account_alone_that_booking_never_taught_it(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    template = await insert_learned(session, company.company_id, debit_account="1630")

    assert await unlearn()(session, company.company_id, bank_line(), REVERSED_LINES) is None
    assert await template_row(session, template["id"]) == template

  @HEAD
  async def test_leaves_a_rule_the_person_set_to_book_on_its_own_alone(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    template = await insert_learned(session, company.company_id, mode="auto")

    assert await unlearn()(session, company.company_id, bank_line(), REVERSED_LINES) is None
    assert await template_row(session, template["id"]) == template

  @HEAD
  async def test_leaves_a_template_already_switched_off_alone(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    template = await insert_learned(session, company.company_id, is_active=False)

    assert await unlearn()(session, company.company_id, bank_line(), REVERSED_LINES) is None
    assert await template_row(session, template["id"]) == template

  @HEAD
  async def test_matches_an_income_template_on_its_credit_leg(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    customer = make_transaction(merchant_name="Kund AB", amount=1000)
    await insert_template(
      session, company.company_id, counterparty_name=normalize_counterparty_name("Kund AB"), debit_account="1930", credit_account="3001", occurrence_count=2
    )
    lines = [
      {"account_number": "1930", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 800},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 200},
    ]

    assert await unlearn()(session, company.company_id, customer, lines) == "decremented"
