"""Port of src/lib/invoices/__tests__/self-billed-amounts.test.ts (4): the amounts of a received self-bill, shared by the
registration and the editor's Summering (crm#1367): the screen shows what registering books."""

from uuid import UUID

import pytest
from api.invoices.self_billed_amounts import self_billed_sale_amounts
from api.invoices.self_billed_sale import resolve_self_billed_sale_draft
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer
from sqlalchemy.ext.asyncio import AsyncSession

# A received self-bill: netto 7 868,80 gives moms 1 967,20 on the summed base; line by line it came to 1 967,21.
ITEMS = [
  {"quantity": 1, "unit_price": 7000.02, "vat_rate": 25},
  {"quantity": 1, "unit_price": 1000.02, "vat_rate": 25},
  {"quantity": 1, "unit_price": -131.24, "vat_rate": 25},
]


class TestSelfBilledSaleAmounts:
  def test_computes_the_vat_on_the_summed_base_per_rate_and_spreads_it_over_the_lines(self) -> None:
    amounts = self_billed_sale_amounts(ITEMS, 25)
    assert amounts.ok
    assert (amounts.subtotal, amounts.vat_amount, amounts.total) == (7868.8, 1967.2, 9836)
    assert amounts.by_rate == [{"rate": 25, "base": 7868.8, "vat": 1967.2}]
    assert [line["vat_rate"] for line in amounts.lines] == [25, 25, 25]

  def test_takes_the_customers_default_rate_for_a_line_without_one_and_keeps_the_rates_apart(self) -> None:
    amounts = self_billed_sale_amounts([{"quantity": 2, "unit_price": 50}, {"quantity": 1, "unit_price": 100, "vat_rate": 12}], 25)
    assert amounts.ok
    assert amounts.by_rate == [{"rate": 25, "base": 100, "vat": 25}, {"rate": 12, "base": 100, "vat": 12}]
    assert amounts.total == 237

  def test_books_a_stated_vat_that_fits_and_refuses_one_that_does_not(self) -> None:
    stated = self_billed_sale_amounts(ITEMS, 25, [{"vat_rate": 25, "vat_amount": 1967.21}])
    assert (stated.ok, stated.vat_amount, stated.total) == (True, 1967.21, 9836.01)
    refused = self_billed_sale_amounts(ITEMS, 25, [{"vat_rate": 25, "vat_amount": 1990}])
    assert refused.ok is False
    assert refused.details is not None
    assert refused.details["reason"] == "outside_tolerance"

  @pytest.mark.asyncio
  async def test_is_what_the_registration_books_to_the_ore(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, "Aire AB", customer_type="swedish_business", country="SE")
    result = await resolve_self_billed_sale_draft(
      session,
      company,
      {
        "customer_id": str(customer),
        "external_invoice_number": "S2263",
        "invoice_date": "2026-07-09",
        "received_date": "2026-07-10",
        "due_date": "2026-08-08",
        "currency": "SEK",
        "items": [{**item, "description": "Rad", "unit": "st"} for item in ITEMS],
      },
    )
    editor = self_billed_sale_amounts(ITEMS, 25)
    assert result.ok, result.failure
    draft = result.draft
    assert draft is not None
    assert (editor.subtotal, editor.vat_amount, editor.total) == (draft.subtotal, draft.vat_amount, draft.total)
    assert [line["vat_amount"] for line in editor.lines] == [item["vat_amount"] for item in draft.items]
