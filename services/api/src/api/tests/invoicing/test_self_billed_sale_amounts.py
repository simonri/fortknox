"""Port of src/lib/invoices/__tests__/self-billed-sale-amounts.test.ts (3): a received self-billing invoice is costed with
the same öre rule as an invoice we issue: whole-öre line nets and rounded header sums, so a three-decimal unit price
cannot store a total a fraction of an öre off (agent feedback seq 965009)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.self_billed_sale import SelfBilledSaleDraft, resolve_self_billed_sale_draft
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# 0,02 x 25 % rounds up on each of three lines: 0,015 per line, 0,045 on the sum.
LINES = [
  {"description": "Day-ahead", "quantity": 1, "unit": "st", "unit_price": 7000.02, "vat_rate": 25},
  {"description": "Stödtjänst", "quantity": 1, "unit": "st", "unit_price": 1000.02, "vat_rate": 25},
  {"description": "Minimiavgift", "quantity": 1, "unit": "st", "unit_price": -131.24, "vat_rate": 25},
]


async def resolve(session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]], **input_: Any) -> Any:
  customer = await insert_customer(session, company, user.id, "Aire AB", customer_type="swedish_business", country="SE")
  return await resolve_self_billed_sale_draft(
    session,
    company,
    {
      "customer_id": str(customer),
      "external_invoice_number": "S2263",
      "invoice_date": "2026-07-09",
      "received_date": "2026-07-10",
      "due_date": "2026-08-08",
      "currency": "SEK",
      "items": items,
      **input_,
    },
  )


def ore(value: Any) -> Decimal:
  return Decimal(str(value))


def header(draft: SelfBilledSaleDraft | None) -> tuple[Decimal, Decimal, Decimal]:
  assert draft is not None
  return ore(draft.subtotal), ore(draft.vat_amount), ore(draft.total)


class TestResolveSelfBilledSaleDraftAmounts:
  async def test_stores_ore_exact_line_and_header_amounts_for_a_three_decimal_unit_price(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await resolve(session, company, user, [{"description": "Tredecimalt pris", "quantity": 3, "unit": "st", "unit_price": 33.333, "vat_rate": 25}])
    assert result.ok is True
    assert (ore(result.draft.items[0]["line_total"]), ore(result.draft.items[0]["vat_amount"])) == (100, 25)
    assert header(result.draft) == (100, 25, 125)

  async def test_books_the_vat_on_the_summed_base_per_rate_the_receivable_the_customer_will_pay(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await resolve(session, company, user, LINES)
    assert result.ok is True, result.failure
    assert header(result.draft) == (Decimal("7868.8"), Decimal("1967.2"), 9836)
    assert sum(ore(item["vat_amount"]) for item in result.draft.items) == Decimal("1967.20")

  async def test_books_the_vat_the_document_states_when_it_fits_and_refuses_one_that_does_not(self, session: AsyncSession, company: UUID, user: User) -> None:
    stated = await resolve(session, company, user, LINES, vat_breakdown=[{"vat_rate": 25, "vat_amount": 1967.21}])
    assert stated.ok is True, stated.failure
    assert header(stated.draft)[1] == Decimal("1967.21")

    refused = await resolve(session, company, user, LINES, vat_breakdown=[{"vat_rate": 25, "vat_amount": 1980}])
    assert (refused.ok, refused.failure["code"]) == (False, "vat_breakdown_mismatch")
    assert (float(refused.failure["details"]["rate"]), refused.failure["details"]["reason"]) == (0.25, "outside_tolerance")
