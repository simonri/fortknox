"""Port of src/app/api/transactions/[id]/categorize/__tests__/suggestion-band-currency.test.ts (4): the invoice-match
suggestion bands each currency in its own unit.

The TS recorded the PostgREST filters of each sweep (`.or('currency.eq.EUR')`, `.gte('remaining_amount', 980)`).
Here the sweeps run against invoice rows: a row on the band's edge is found, one just outside is not, and a row in
the other currency only through its own band. The currency filter itself ('currency.eq.EUR', and
'currency.is.null,currency.eq.SEK' for kronor) is observed through the sweeps' LIMIT: wrong-currency rows inside the
numeric band and dated later than the right row would fill the LIMIT and push it out if the filter were missing.
"""

from datetime import date
from itertools import count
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


_arrival = count(900)


async def dated_supplier_invoice(
  session: AsyncSession, company: UUID, user: User, supplier: UUID, remaining: float, currency: str, invoice_date: date, **extra: Any
) -> UUID:
  n = next(_arrival)
  return await insert_row(
    session,
    "supplier_invoices",
    user_id=user.id,
    company_id=company,
    supplier_id=supplier,
    arrival_number=n,
    supplier_invoice_number=f"INV-F-{n}",
    invoice_date=invoice_date,
    due_date=date(2026, 6, 30),
    status="registered",
    remaining_amount=remaining,
    total=remaining,
    currency=currency,
    total_sek=extra.pop("total_sek", remaining),
    **extra,
  )


async def dated_customer_invoice(
  session: AsyncSession, company: UUID, user: User, customer: UUID, remaining: float, currency: str | None, due_date: date, **extra: Any
) -> UUID:
  n = next(_arrival)
  return await insert_row(
    session,
    "invoices",
    user_id=user.id,
    company_id=company,
    customer_id=customer,
    invoice_number=f"2026-F{n}",
    invoice_date=date(2026, 5, 1),
    due_date=due_date,
    status="sent",
    remaining_amount=remaining,
    total=remaining,
    currency=currency,
    total_sek=extra.pop("total_sek", remaining),
    **extra,
  )


class TestSweepCurrencyFilter:
  """The sweeps' SQL currency filter, seen through LIMIT 5: five later-dated rows in the wrong currency sit inside the
  numeric band; without the filter they fill the LIMIT, fail the tolerance check afterwards and leave no candidate."""

  async def test_eur_sweep_filters_currency_eq_eur(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
    t, supplier = await supplier_setup(session, company, user, fakes, currency="EUR", exchange_rate=11.5)
    for day in range(5, 10):
      await dated_supplier_invoice(session, company, user, supplier, 1000, "SEK", date(2026, 5, day))
    eur = await dated_supplier_invoice(session, company, user, supplier, 1000, "EUR", date(2026, 5, 1), total_sek=11500, exchange_rate=11.5)
    res = await categorize(client, t, "expense_software")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"
    assert [c["supplier_invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(eur)]

  async def test_sek_sweep_filters_currency_is_null_or_sek(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=1000, currency="SEK", merchant_name="Acme AB", description="Inbetalning Acme AB")
    await set_settings(session, company, entity_type="enskild_firma", fiscal_year_start_month=1)
    fakes.mapping = {**BASE, "debit_account": "1930", "credit_account": "1510"}
    customer = await insert_row(session, "customers", user_id=user.id, company_id=company, name="Acme AB")
    for day in range(10, 15):
      await dated_customer_invoice(session, company, user, customer, 1000, "EUR", date(2026, 6, day), total_sek=11500, exchange_rate=11.5)
    null_currency = await dated_customer_invoice(session, company, user, customer, 1000, None, date(2026, 5, 31))
    res = await categorize(client, t, "income_services")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_CI_MATCH"
    assert [c["invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(null_currency)]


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
