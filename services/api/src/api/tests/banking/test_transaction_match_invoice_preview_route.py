"""Port of src/app/api/transactions/[id]/match-invoice/preview/__tests__/route.test.ts (22): GET
/transactions/{id}/match-invoice/preview.

The TS mocked fetchExchangeRate (replaced the same way here) and kept the line builders real. The transaction,
invoice (makeInvoice's defaults: 10 000 net + 2 500 moms), items, company settings and cash accounts are database
rows; the failing cash_accounts lookup is that read failing inside the case's transaction.
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.currency import riksbanken
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.banking.match_fakes import insert_invoice, insert_items
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """fetchExchangeRate's answer (rates[0]) and its calls."""
  state: list[Any] = [None]

  async def fetch(currency: str, day: str | None = None, session: Any = None) -> Any:
    state.append((currency, day))
    return state[0]

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
  return state


async def tx(session: AsyncSession, company: UUID, user: User, amount: Any, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=amount, tx_date=columns.pop("tx_date", date(2026, 5, 30)), **columns)


async def booked_original(session: AsyncSession, company: UUID, user: User, receivable: Any = 1250) -> UUID:
  """The invoice's send verifikat (journal_entry_id set: the clearing path), `receivable` SEK on 1510."""
  period = await insert_period(session, company, user.id)
  net = round(receivable * 0.8, 2)
  entry, _ = await insert_entry(session, company, user.id, period, [("1510", receivable, 0), ("3001", 0, net), ("2611", 0, round(receivable - net, 2))])
  return entry


def preview(client: httpx.AsyncClient, tx_id: Any, invoice_id: Any, **params: str) -> Any:
  return client.get(f"/transactions/{tx_id}/match-invoice/preview", params={"invoice_id": str(invoice_id), **params})


def rows(body: dict[str, Any]) -> list[tuple[str, float, float]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in body["lines"]]


class TestMatchInvoicePreview:
  @pytest.mark.parametrize(
    "invoice_id",
    [
      # Version 0 and a wrong variant: the lax GUID shape, but not Zod 4's z.string().uuid().
      "12345678-1234-0234-1234-123456789012",
      "12345678-1234-4234-1234-123456789012",
      # A valid UUID with a trailing newline (Python's `$` would have let it through).
      "12345678-1234-4234-8234-123456789012\n",
    ],
  )
  async def test_refuses_an_invoice_id_zod_s_uuid_format_refuses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any], invoice_id: str
  ) -> None:
    # Port review: the query is QuerySchema = z.object({ invoice_id: z.string().uuid() }), so these never reach the
    # invoice lookup (no 404 MATCH_INVOICE_NOT_FOUND).
    t = await tx(session, company, user, 1000)
    res = await preview(client, t, invoice_id)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.json()["error"]["details"] == {"field": "invoice_id", "message": "invoice_id must be a UUID"}

  async def test_cross_currency_partial_under_kontantmetoden_is_rejected_like_the_post_handler(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t = await tx(session, company, user, 1000)
    inv = await insert_invoice(session, company, user.id, status="sent", currency="USD", exchange_rate=9.3, total=140, remaining_amount=140, paid_amount=0)
    await set_settings(session, company, accounting_method="cash", entity_type="enskild_firma")
    rates[0] = {"currency": "USD", "rate": 10.45, "date": "2026-05-30"}
    res = await preview(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"
    assert res.json()["error"]["details"]["reason"] == "partial_payment"

  async def test_same_currency_full_payment_under_kontantmetoden_still_previews_a_cash_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t = await tx(session, company, user, 12500)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await set_settings(session, company, accounting_method="cash", entity_type="enskild_firma")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["entry_type"] == "cash"
    assert body["is_fully_paid"] is True
    assert body["fx_conversion"]["required"] is False
    assert rates[1:] == []

  async def test_multi_item_sek_cash_entry_balances_line_total_is_net_not_gross(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t = await tx(session, company, user, 5213, tx_date=date(2026, 5, 18))
    inv = await insert_invoice(session, company, user.id, status="sent", total=5212.5, subtotal=4170, vat_amount=1042.5, remaining_amount=5212.5, paid_amount=0)
    await insert_items(
      session,
      inv,
      [
        {"vat_rate": 25, "line_total": 420, "vat_amount": 105},
        {"vat_rate": 25, "line_total": 1500, "vat_amount": 375},
        {"vat_rate": 25, "line_total": 2250, "vat_amount": 562.5},
      ],
    )
    await set_settings(session, company, accounting_method="cash", entity_type="enskild_firma")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["entry_type"] == "cash"
    total_debit = sum(line["debit_amount"] for line in body["lines"])
    total_credit = sum(line["credit_amount"] for line in body["lines"])
    # The crux: the previewed verifikat must balance.
    assert round((total_debit - total_credit) * 100) == 0
    by_account = {line["account_number"]: line for line in body["lines"]}
    assert by_account["3001"]["credit_amount"] == 4170  # net subtotal, NOT 3127.5
    assert by_account["2611"]["credit_amount"] == 1042.5
    # The whole-krona bank row (5 213) is what 1930 takes; the 0,50 over is öresavrundning on 3740.
    assert by_account["1930"]["debit_amount"] == 5213
    assert (by_account["3740"]["debit_amount"], by_account["3740"]["credit_amount"]) == (0, 0.5)

  async def test_clearing_entry_previews_the_bank_leg_on_the_transactions_own_linked_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, 1250, cash_account_id=ca)
    original = await booked_original(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1250, remaining_amount=1250, paid_amount=0, journal_entry_id=original)
    await set_settings(session, company, accounting_method="accrual", entity_type="enskild_firma")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["entry_type"] == "clearing"
    accounts = [line["account_number"] for line in body["lines"]]
    assert "1940" in accounts
    assert "1930" not in accounts
    assert next(line for line in body["lines"] if line["account_number"] == "1940")["debit_amount"] == 1250

  async def test_cash_entry_previews_the_bank_leg_on_the_transactions_own_linked_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, 12500, cash_account_id=ca)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await set_settings(session, company, accounting_method="cash", entity_type="enskild_firma")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["entry_type"] == "cash"
    accounts = [line["account_number"] for line in body["lines"]]
    assert "1940" in accounts
    assert "1930" not in accounts
    assert next(line for line in body["lines"] if line["account_number"] == "1940")["debit_amount"] == 12500

  async def test_defaults_to_1930_when_the_transaction_has_no_linked_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t = await tx(session, company, user, 1250)
    original = await booked_original(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1250, remaining_amount=1250, paid_amount=0, journal_entry_id=original)
    await set_settings(session, company, accounting_method="accrual", entity_type="enskild_firma")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert next(line for line in res.json()["lines"] if line["account_number"] == "1930")["debit_amount"] == 1250

  async def test_aborts_with_500_bookkeeping_database_error_when_the_cash_accounts_lookup_errors(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, 1250, cash_account_id=ca)
    original = await booked_original(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1250, remaining_amount=1250, paid_amount=0, journal_entry_id=original)
    await set_settings(session, company, accounting_method="accrual", entity_type="enskild_firma")
    # The TS queued `{ error: { message: 'connection reset' } }` for the cash_accounts lookup.
    await session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN ledger_account TO ledger_account_gone"))
    res = await preview(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "BOOKKEEPING_DATABASE_ERROR"


class TestCustomerOverpayment:
  """crm#1045: a booked invoice with 812,40 left."""

  async def sek(self, session: AsyncSession, company: UUID, user: User, amount: Any) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount)
    send = await booked_original(session, company, user, 812.4)
    inv = await insert_invoice(session, company, user.id, status="sent", total=812.4, remaining_amount=812.4, paid_amount=0, journal_entry_id=send)
    await set_settings(session, company, accounting_method="accrual", entity_type="aktiebolag")
    return t, inv

  async def foreign(
    self, session: AsyncSession, company: UUID, user: User, *, amount: Any, currency: str, rate: Any, total: Any, receivable: Any, day: date
  ) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount, tx_date=day)
    send = await booked_original(session, company, user, receivable)
    inv = await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      currency=currency,
      exchange_rate=rate,
      total=total,
      remaining_amount=total,
      paid_amount=0,
      journal_entry_id=send,
    )
    await set_settings(session, company, accounting_method="accrual", entity_type="aktiebolag")
    return t, inv

  async def test_an_excess_of_10_kr_or_more_offers_only_2420_and_previews_no_rows_until_it_is_named(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.sek(session, company, user, 1312.4)
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["lines"] == []
    assert res.json()["is_fully_paid"] is True
    assert res.json()["overpayment"] == {"excess": 500, "accounts": ["2420"], "account": None}

  async def test_an_exact_payment_carries_no_overpayment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.sek(session, company, user, 812.4)
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["overpayment"] is None
    assert res.json()["lines"] != []

  async def test_refuses_3740_for_an_excess_at_its_cap_as_the_post_does(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.sek(session, company, user, 1312.4)
    res = await preview(client, t, inv, overpayment_account="3740")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_OVERPAYMENT_ROUNDING_CAP"

  async def test_returns_400_for_an_account_that_may_not_take_an_overpayment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.sek(session, company, user, 1312.4)
    res = await preview(client, t, inv, overpayment_account="1510")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.json()["error"]["details"]["field"] == "overpayment_account"

  async def test_a_cross_currency_overshoot_is_refused_like_the_post_refuses_it_not_previewed_as_paid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.foreign(session, company, user, amount=2000, currency="USD", rate=10, total=140, receivable=1400, day=date(2026, 5, 30))
    rates[0] = {"currency": "USD", "rate": 10, "date": "2026-05-30"}
    res = await preview(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"

  async def test_a_cross_currency_payment_within_the_band_previews_the_invoice_paid_with_the_kursdifferens(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    # PH 227: a EUR invoice paid in full arrives converted at the bank's rate, 0.6 % under Riksbanken's.
    t, inv = await self.foreign(session, company, user, amount=97419.96, currency="EUR", rate=11.1145, total=8800, receivable=97807.6, day=date(2026, 10, 26))
    rates[0] = {"currency": "EUR", "rate": 11.1385, "date": "2026-10-26"}
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["is_fully_paid"] is True
    assert {("1930", 97419.96, 0), ("1510", 0, 97807.6), ("7960", 387.64, 0)} <= set(rows(res.json()))
    assert not any(account == "3960" for account, _, _ in rows(res.json()))

  async def test_previews_the_clearing_of_what_the_registration_left_the_ore_on_the_kursdifferens(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    # 176.70 EUR at 11.123 is 1965.43; the registration left 1965.44 on 1510.
    t, inv = await self.foreign(session, company, user, amount=1965.43, currency="EUR", rate=11.123, total=176.7, receivable=1965.44, day=date(2026, 10, 26))
    rates[0] = {"currency": "EUR", "rate": 11.123, "date": "2026-10-26"}
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert {("1930", 1965.43, 0), ("1510", 0, 1965.44), ("7960", 0.01, 0)} <= set(rows(res.json()))


class TestPaymentProviderFee:
  """crm#1364: 10 000 + 2 500 moms = 12 500, paid out as 12 262,50 (a 237,50 fee)."""

  async def payout(self, session: AsyncSession, company: UUID, user: User, amount: Any, method: str) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount, tx_date=date(2026, 10, 21))
    send = await booked_original(session, company, user, 12500) if method == "accrual" else None
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0, journal_entry_id=send)
    await set_settings(session, company, accounting_method=method, entity_type="aktiebolag")
    return t, inv

  async def test_faktureringsmetoden_previews_the_partial_and_offers_the_fee_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 12262.5, "accrual")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert rows(res.json()) == [("1930", 12262.5, 0), ("1510", 0, 12262.5)]
    assert res.json()["is_fully_paid"] is False
    assert res.json()["payment_fee"] == {"fee": 237.5, "account": None, "required": False}

  async def test_with_fee_account_6570_1510_cleared_in_full_the_fee_on_6570_invoice_paid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 12262.5, "accrual")
    res = await preview(client, t, inv, fee_account="6570")
    assert res.status_code == 200, res.text
    assert rows(res.json()) == [("1930", 12262.5, 0), ("1510", 0, 12500), ("6570", 237.5, 0)]
    assert res.json()["is_fully_paid"] is True
    assert res.json()["payment_fee"] == {"fee": 237.5, "account": "6570", "required": False}

  async def test_kontantmetoden_no_rows_until_the_fee_is_named_instead_of_refusing_the_partial(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 12262.5, "cash")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["lines"] == []
    assert res.json()["payment_fee"] == {"fee": 237.5, "account": None, "required": True}

  async def test_kontantmetoden_with_fee_account_revenue_and_moms_on_the_invoice_1930_the_payout_6570_the_fee(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 12262.5, "cash")
    res = await preview(client, t, inv, fee_account="6570")
    assert res.status_code == 200, res.text
    assert res.json()["entry_type"] == "cash"
    assert rows(res.json()) == [("1930", 12262.5, 0), ("3001", 0, 10000), ("2611", 0, 2500), ("6570", 237.5, 0)]
    assert res.json()["is_fully_paid"] is True
    # Still required: the dialog offers no partial to switch back to.
    assert res.json()["payment_fee"] == {"fee": 237.5, "account": "6570", "required": True}

  async def test_kontantmetoden_a_gap_too_large_for_a_fee_is_refused_as_the_partial_it_is(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 10000, "cash")
    res = await preview(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"

  async def test_refuses_fee_account_for_a_gap_of_a_tenth_or_more_as_the_post_does(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 10000, "accrual")
    res = await preview(client, t, inv, fee_account="6570")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_PAYMENT_FEE_NOT_ALLOWED"

  async def test_returns_400_for_any_other_fee_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]
  ) -> None:
    t, inv = await self.payout(session, company, user, 12262.5, "accrual")
    res = await preview(client, t, inv, fee_account="6064")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.json()["error"]["details"]["field"] == "fee_account"

  async def test_an_exact_payment_carries_no_fee(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: list[Any]) -> None:
    t, inv = await self.payout(session, company, user, 12500, "accrual")
    res = await preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["payment_fee"] is None
