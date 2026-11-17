"""Port of src/app/api/transactions/[id]/categorize/__tests__/suggestion-band-currency.test.ts (4): the invoice-match
suggestion bands each currency in its own unit.

The TS recorded the PostgREST filters of each sweep (`.or('currency.eq.EUR')`, `.gte('remaining_amount', 980)`).
Here the sweeps run against invoice rows: a row on the band's edge is found, one just outside is not, and a row in
the other currency only through its own band.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import DEFAULT_MAPPING, Fakes, fakes, insert_row, set_settings, tx
from api.tests.banking.test_transaction_categorize_route import customer_invoice, supplier_invoice
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["fakes"]

BASE = {**DEFAULT_MAPPING, "vat_lines": []}


def categorize(client: httpx.AsyncClient, tx_id: Any, category: str) -> Any:
  return client.post(f"/transactions/{tx_id}/categorize", json={"is_business": True, "category": category})


async def supplier_setup(session: AsyncSession, company: UUID, user: User, fakes: Fakes, **tx_columns: Any) -> tuple[UUID, UUID]:
  t = await tx(session, company, user, amount=-1000, merchant_name="Leverantör AB", **tx_columns)
  await set_settings(session, company, entity_type="enskild_firma", fiscal_year_start_month=1)
  fakes.mapping = {**BASE, "debit_account": "2440"}
  return t, await insert_row(session, "suppliers", user_id=user.id, company_id=company, name="Leverantör AB")


class TestSuggestionBands:
  async def test_sek_payment_to_2440_one_kronor_banded_sweep(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await supplier_setup(session, company, user, fakes, currency="SEK")
    edge = await supplier_invoice(session, company, user, supplier, 1020)
    await supplier_invoice(session, company, user, supplier, 1020.01)
    await supplier_invoice(session, company, user, supplier, 1000, "EUR", total_sek=11500, exchange_rate=11.5)
    res = await categorize(client, t, "expense_software")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"
    assert [c["supplier_invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(edge)]

  async def test_eur_payment_to_2440_eur_invoices_banded_in_eur_kronor_invoices_in_kronor(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await supplier_setup(session, company, user, fakes, currency="EUR", exchange_rate=11.5)
    await supplier_invoice(session, company, user, supplier, 1020.01, "EUR", total_sek=11730.12, exchange_rate=11.5)
    kronor = await supplier_invoice(session, company, user, supplier, 11730)
    await supplier_invoice(session, company, user, supplier, 11730.01)
    res = await categorize(client, t, "expense_software")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"
    assert [c["supplier_invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(kronor)]

  async def test_eur_receipt_to_1510_customer_invoices_are_banded_per_currency_too(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=1000, currency="EUR", amount_sek=11500, merchant_name="Acme AB", description="Inbetalning Acme AB")
    await set_settings(session, company, entity_type="enskild_firma", fiscal_year_start_month=1)
    fakes.mapping = {**BASE, "debit_account": "1930", "credit_account": "1510"}
    customer = await insert_row(session, "customers", user_id=user.id, company_id=company, name="Acme AB")
    await customer_invoice(session, company, user, customer, 979.99, "EUR", total_sek=11270, exchange_rate=11.5)
    kronor = await customer_invoice(session, company, user, customer, 11270)
    await customer_invoice(session, company, user, customer, 11269.99)
    res = await categorize(client, t, "income_services")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_CI_MATCH"
    assert [c["invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(kronor)]

  async def test_eur_payment_with_no_stored_rate_only_the_eur_sweep_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await supplier_setup(session, company, user, fakes, currency="EUR")
    await supplier_invoice(session, company, user, supplier, 1000)
    res = await categorize(client, t, "expense_software")
    assert res.status_code == 200
    assert res.json()["success"] is True
