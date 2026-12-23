"""Port of src/app/api/supplier-invoices/[id]/mark-paid/__tests__/duplicate-guard-band.test.ts (3): the duplicate
guard's ±2 % band and the column it is applied to must share a unit.

The TS recorded the FILTER VALUES the route's detector sent PostgREST (gte/lte on amount, the currency clause nested
in one .or() with the merchant_name/description needle). Here the detector runs SQL against real bank rows, so the
same filters are pinned by rows on both sides of each bound: inside the band and the right currency is a candidate,
one öre past it or in the wrong unit is not. The detector is invoicing's findDuplicatePaymentCandidatesForSupplierInvoice.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings, tx
from api.tests.purchasing.mark_paid_fakes import Pay, pay_real_detector
from api.tests.purchasing.si_fakes import insert_si, insert_supplier
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["pay_real_detector"]

pytestmark = pytest.mark.asyncio

# The route plans and books through invoicing's settle-supplier-payment.
settles = pytest.mark.needs_stub("api.invoices.settle_supplier_payment.plan_supplier_settlement")


async def approved(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name="Leverantör AB")
  values: dict[str, Any] = {"status": "approved", "paid_amount": Decimal(0), **columns}
  return await insert_si(session, company, user.id, supplier_id=supplier, **values)


async def bank_row(session: AsyncSession, company: UUID, user: User, **over: Any) -> str:
  """bankRow: an outbound row naming the supplier, dated the payment date (today: the POST sends none)."""
  values: dict[str, Any] = {
    "amount": -12500,
    "description": "Betalning Leverantör AB",
    "merchant_name": "Leverantör AB",
    "currency": "SEK",
    "is_business": True,
    **over,
  }
  return str(await tx(session, company, user, tx_date=datetime.now(UTC).date(), **values))


async def candidate_ids(client: httpx.AsyncClient, invoice_id: str) -> list[str]:
  res = await client.post(f"/supplier-invoices/{invoice_id}/mark-paid", json={})
  assert res.status_code == 409, res.text
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  return sorted(c["id"] for c in error["details"]["candidates"])


@settles
async def test_sek_invoice_one_kronor_banded_sweep_probing_both_name_columns(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await approved(session, company, user, currency="SEK", total=Decimal(12500), total_sek=Decimal(12500), remaining_amount=Decimal(12500))
  await set_settings(session, company, accounting_method="accrual")
  # The band is kronor (-12 750 .. -12 250), and NULL currency is kronor too (DEFAULT 'SEK').
  low = await bank_row(session, company, user, amount=-12750)
  high = await bank_row(session, company, user, amount=-12250, currency=None)
  await bank_row(session, company, user, amount=Decimal("-12750.01"))
  await bank_row(session, company, user, amount=Decimal("-12249.99"))
  # #2299: the needle is the first distinctive token, probed on merchant_name OR description.
  by_description = await bank_row(session, company, user, amount=-12500, merchant_name=None, description="LEVERANTÖR AB BG 123")
  # A row in another currency is outside the kronor sweep.
  await bank_row(session, company, user, amount=-12500, currency="EUR")
  assert await candidate_ids(client, si) == sorted([low, high, by_description])
  assert pay_real_detector.payment_calls == []


@settles
async def test_eur_invoice_with_a_rate_eur_rows_banded_in_eur_kronor_rows_banded_in_kronor(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await approved(
    session, company, user, currency="EUR", total=Decimal(1000), total_sek=Decimal(11500), exchange_rate=Decimal("11.5"), remaining_amount=Decimal(1000)
  )
  await set_settings(session, company, accounting_method="accrual")
  # EUR rows: -1 020 .. -980 EUR. Kronor rows: 1 000 EUR x 11,50 = 11 500 kr, -11 730 .. -11 270.
  eur_in = await bank_row(session, company, user, amount=-1020, currency="EUR", amount_sek=-11730)
  await bank_row(session, company, user, amount=Decimal("-1020.01"), currency="EUR", amount_sek=-11730)
  sek_in = await bank_row(session, company, user, amount=-11270)
  await bank_row(session, company, user, amount=Decimal("-11730.01"))
  # The pre-fix query asked kronor rows for -1 020..-980 and matched a same-magnitude kronor row.
  await bank_row(session, company, user, amount=-1000)
  assert await candidate_ids(client, si) == sorted([eur_in, sek_in])


@settles
async def test_eur_invoice_with_no_stored_rate_no_kronor_sweep_is_invented(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await approved(session, company, user, currency="EUR", total=Decimal(1000), total_sek=None, exchange_rate=None, remaining_amount=Decimal(1000))
  # A kronor row of the same magnitude cannot be brought into a shared unit: dropped, never read as -1000 EUR.
  await bank_row(session, company, user, amount=-1000, currency="SEK")
  # Kontantmetoden: no SEK to resolve before the guard. Under faktureringsmetoden the 2440 clearing refuses this invoice
  # first: with no rate there is no SEK to clear (#2955).
  await set_settings(session, company, accounting_method="cash")
  res = await client.post(f"/supplier-invoices/{si}/mark-paid", json={})
  # The guard lets it through.
  assert res.status_code == 200
  assert len(pay_real_detector.cash_calls) == 1
