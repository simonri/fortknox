"""Port of src/app/api/webshop-orders/__tests__/bulk-book.test.ts (66), through the route. The TS mocked the engine, the
chart repair and the underlag; here every order is booked for real and its verifikat read back."""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, posting_port
from api.currency import riksbanken
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_account, insert_period
from api.tests.salary.conftest import as_viewer
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROUTE = "/webshop-orders/bulk-book"
SHOP = "minbutik.myshopify.com"
Line = tuple[str, float, float]
SWEDISH_25: list[Line] = [("1686", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]


def priced(total: float, *buckets: tuple[float, float, float]) -> dict[str, Any]:
  """The amounts of an order with these (rate, net, tax) buckets."""
  tax = round(sum(b[2] for b in buckets), 2)
  return {"total": total, "total_sek": total, "total_tax": tax, "vat_breakdown": [{"rate": r, "net": n, "tax": t} for r, n, t in buckets]}


ZERO_RATE = priced(500, (0, 500, 0))
GERMAN = priced(476, (19, 400, 76))


class Sweep:
  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.client, self.session, self.company, self.user, self.period = client, session, company, user, period

  async def order(self, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, **overrides)

  async def shopify(self, country: str | None, **overrides: Any) -> UUID:
    return await self.order(platform="shopify", store_scope=SHOP, payment_method="shopify_payments", customer_country=country, **overrides)

  async def account(self, number: str, name: str = "Försäljning tjänster", rate: float | None = None, treatment: str | None = None, **columns: Any) -> None:
    await insert_account(self.session, self.company, self.user.id, number, account_name=name, default_vat_rate=rate, default_vat_treatment=treatment, **columns)

  async def settings(self, payment_map: dict[str, Any] | None = None, *, rules: list[dict[str, Any]] | None = None) -> None:
    """The Shopify store's settings when `rules` is given, else the WooCommerce store's."""
    platform, scope = ("woocommerce", "butik.example.se") if rules is None else ("shopify", SHOP)
    parts = {"payment_method_account_map": json.dumps(payment_map or {}), "country_account_rules": json.dumps(rules or [])}
    await insert(self.session, "webshop_store_settings", company_id=self.company, user_id=self.user.id, platform=platform, store_scope=scope, **parts)

  async def post(self, *ids: Any, **body: Any) -> httpx.Response:
    return await self.client.post(ROUTE, json={"order_ids": [str(i) for i in ids], **body})

  async def run(self, *ids: UUID, **body: Any) -> list[dict[str, Any]]:
    response = await self.post(*ids, **body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    results = data["results"]
    booked = sum(r["success"] for r in results)
    assert (data["booked_count"], data["failed_count"]) == (booked, len(results) - booked)
    return results

  async def booked(self, order: UUID, **body: Any) -> list[Line]:
    """Books one order and reads its verifikat's lines."""
    [result] = await self.run(order, **body)
    assert result["success"], result
    return await self.lines(result)

  async def lines(self, result: dict[str, Any]) -> list[Line]:
    rows = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"),
      {"e": result["journal_entry_id"]},
    )
    return [(r.account_number, float(r.debit_amount), float(r.credit_amount)) for r in rows]

  async def refused(self, order: UUID, code: str, **body: Any) -> dict[str, Any]:
    """One order refused in a sweep that wrote no verifikat."""
    [result] = await self.run(order, **body)
    assert (result["success"], result["error"]["code"]) == (False, code)
    assert await self.entries() == []
    return result["error"]

  async def aborted(self, response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert await self.entries() == []
    return response.json()["error"].get("details") or {}

  async def entries(self) -> list[str]:
    rows = await self.session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c ORDER BY created_at, id"), {"c": self.company})
    return list(rows.scalars())


@pytest_asyncio.fixture
async def sweep(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Sweep:
  return Sweep(client, session, company, user, await insert_period(session, company, user.id))


class TestRequest:
  async def test_401_when_not_authenticated(self, app: FastAPI, sweep: Sweep) -> None:
    order = await sweep.order()
    assert (await anonymous(app, "POST", ROUTE, json={"order_ids": [str(order)]})).status_code == 401
    assert await sweep.entries() == []

  async def test_403_for_a_viewer(self, sweep: Sweep) -> None:
    order = await sweep.order()
    await as_viewer(sweep.session, sweep.company, sweep.user)
    assert (await sweep.post(order)).status_code == 403
    assert await sweep.entries() == []

  async def test_400_on_an_empty_selection_or_an_id_that_is_no_uuid(self, sweep: Sweep) -> None:
    assert (await sweep.post()).status_code == 400
    assert (await sweep.post("not-a-uuid")).status_code == 400

  async def test_404_when_no_order_exists_for_the_company(self, sweep: Sweep) -> None:
    await sweep.aborted(await sweep.post(uuid4(), uuid4()), 404, "WEBSHOP_ORDER_NOT_FOUND")


class TestSweep:
  async def test_books_every_order_as_its_own_verifikat(self, sweep: Sweep) -> None:
    orders = [await sweep.order(), await sweep.order(order_number="1002")]
    results = await sweep.run(*orders)
    assert [r["order_id"] for r in results] == [str(o) for o in orders]
    assert [(r["order_number"], r["voucher_series"], r["voucher_number"]) for r in results] == [("1001", "A", 1), ("1002", "A", 2)]
    for order, result in zip(orders, results, strict=True):
      entry = await row(sweep.session, "journal_entries", result["journal_entry_id"])
      assert (entry["source_type"], entry["source_id"], entry["fiscal_period_id"]) == ("webshop_order", order, sweep.period)
      assert (entry["status"], entry["entry_date"]) == ("posted", date(2026, 8, 1))
      assert entry["description"] == f"Order {result['order_number']} (Swish)"
      # No mapping saved: the payment leg defaults to the 1686 clearing account.
      assert await sweep.lines(result) == SWEDISH_25
      assert (await row(sweep.session, "webshop_orders", order))["journal_entry_id"] == entry["id"]
      # The orderunderlag is archived on the verifikat (#1881).
      assert result["underlag_archived"] is True
      documents = await sweep.session.execute(text("SELECT count(*) FROM document_attachments WHERE journal_entry_id = :e"), {"e": entry["id"]})
      assert documents.scalar_one() == 1

  async def test_the_payment_account_override_beats_the_stores_mapping(self, sweep: Sweep) -> None:
    for number in ("1580", "1930"):
      await sweep.account(number, "Konto")
    await sweep.settings({"swish": {"mode": "book", "account": "1580"}})
    assert (await sweep.booked(await sweep.order()))[0] == ("1580", 500, 0)
    assert (await sweep.booked(await sweep.order(), payment_account="1930"))[0] == ("1930", 500, 0)

  async def test_reports_a_booked_order_and_books_the_rest(self, sweep: Sweep) -> None:
    done, new = await sweep.order(), await sweep.order(order_number="1002")
    [first] = await sweep.run(done)
    failed, succeeded = await sweep.run(done, new)
    assert (failed["success"], failed["error"]["code"]) == (False, "WEBSHOP_ORDER_ALREADY_BOOKED")
    assert failed["error"]["details"]["journal_entry_id"] == first["journal_entry_id"]
    assert failed["error"]["message"]
    assert succeeded["success"]
    assert await sweep.entries() == ["posted", "posted"]

  async def test_books_a_released_order_again_in_its_series_and_year_only(self, sweep: Sweep) -> None:
    last_year = await insert_period(sweep.session, sweep.company, sweep.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    released: list[tuple[UUID, str]] = []
    for period, day in ((sweep.period, "2026-08-01"), (last_year, "2025-08-01")):
      order = await sweep.order()
      lines = [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in SWEDISH_25]
      body = {"fiscal_period_id": str(period), "entry_date": day, "description": "Order", "lines": lines, "voucher_series": "L"}
      response = await sweep.client.post(f"/webshop-orders/{order}/book", json=body)
      assert response.status_code == 200, response.text
      entry = response.json()["journal_entry_id"]
      await engine.reverse_entry(sweep.session, sweep.company, sweep.user.id, entry)
      released.append((order, entry))
    again, refused = await sweep.run(*(order for order, _ in released))
    assert (again["success"], again["voucher_series"], again["voucher_number"]) == (True, "L", 3)
    assert (refused["success"], refused["error"]["code"]) == (False, "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR")
    assert refused["error"]["details"] == {"journal_entry_id": released[1][1], "voucher_series": "L", "fiscal_period_id": str(last_year)}

  @pytest.mark.parametrize(
    ("overrides", "code", "details"),
    [
      # A 25 % + 6 % sale stored without rates: the ratio would guess 12 %.
      ({"total": 1117, "total_tax": 117, "vat_breakdown": []}, "WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING", None),
      ({"row_type": "refund", "total": -500, "total_sek": -500, "total_tax": 0, "vat_breakdown": []}, "WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING", None),
      # German VAT must not land on 2611.
      (priced(1190, (19, 1000, 190)), "WEBSHOP_ORDER_UNSUPPORTED_VAT_RATE", {"rates": [19]}),
      # A gift card: the gross is 120 kr below the breakdown.
      (priced(880, (25, 800, 200)), "WEBSHOP_ORDER_RESIDUAL_TOO_LARGE", None),
      ({"manually_booked_at": datetime(2026, 8, 1, tzinfo=UTC)}, "WEBSHOP_ORDER_MANUALLY_BOOKED", None),
    ],
  )
  async def test_never_books_a_guess_but_books_the_rest(self, sweep: Sweep, overrides: dict[str, Any], code: str, details: dict[str, Any] | None) -> None:
    failed, succeeded = await sweep.run(await sweep.order(**overrides), await sweep.order(order_number="1002"))
    assert (failed["error"]["code"], succeeded["success"]) == (code, True)
    if details:
      assert failed["error"]["details"] == details
    assert await sweep.entries() == ["posted"]

  async def test_refuses_an_invoice_mode_method_even_with_an_override(self, sweep: Sweep) -> None:
    await sweep.settings({"bacs": {"mode": "invoice"}})
    order = await sweep.order(payment_method="bacs", payment_method_title="Bank transfer")
    await sweep.refused(order, "WEBSHOP_ORDER_INVOICE_MODE_METHOD", payment_account="1930")

  async def test_aborts_when_the_settings_cannot_be_read(self, sweep: Sweep) -> None:
    # Booking against 1686 while the dialog showed the mapped accounts would be silent.
    order = await sweep.order()
    await sweep.session.execute(text("ALTER TABLE webshop_store_settings RENAME COLUMN company_id TO company_id_gone"))
    assert (await sweep.post(order)).status_code == 500
    assert await sweep.entries() == []

  async def test_continues_after_an_engine_failure_and_cleans_up_that_order_alone(self, sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> None:
    commit = posting_port.commit_journal_entry
    calls: list[Any] = []

    async def first_fails(*args: Any, **kwargs: Any) -> Any:
      calls.append(args)
      if len(calls) == 1:
        raise RuntimeError("period locked")
      return await commit(*args, **kwargs)

    monkeypatch.setattr(posting_port, "commit_journal_entry", first_fails)
    first, second = await sweep.order(), await sweep.order(order_number="1002")
    failed, succeeded = await sweep.run(first, second)
    assert (failed["success"], succeeded["success"]) == (False, True)
    assert (await row(sweep.session, "webshop_orders", first))["journal_entry_id"] is None
    assert sorted(await sweep.entries()) == ["cancelled", "posted"]

  async def test_a_database_refusal_of_one_order_does_not_poison_the_rest(self, sweep: Sweep) -> None:
    # The whole request is one transaction here; the TS had one per statement.
    await sweep.session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-06-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = '2026-06-30'
      """),
      {"u": sweep.user.id, "c": sweep.company},
    )
    locked = await sweep.order(order_date=date(2026, 6, 1), paid_date=date(2026, 6, 1))
    failed, succeeded = await sweep.run(locked, await sweep.order(order_number="1002"))
    assert (failed["success"], succeeded["success"], succeeded["voucher_number"]) == (False, True, 1)
    assert "2026-06-30" in failed["error"]["message"], failed
    assert (await row(sweep.session, "webshop_orders", locked))["journal_entry_id"] is None
    assert [s for s in await sweep.entries() if s != "cancelled"] == ["posted"]

  async def test_reports_ids_of_no_order_and_repeated_ids_once(self, sweep: Sweep) -> None:
    order, missing = await sweep.order(), uuid4()
    booked, unknown = await sweep.run(order, missing, order)
    assert booked["success"]
    assert (unknown["order_id"], unknown["order_number"], unknown["error"]["code"]) == (str(missing), None, "WEBSHOP_ORDER_NOT_FOUND")
    assert await sweep.entries() == ["posted"]

  async def test_fails_an_order_no_open_period_covers(self, sweep: Sweep) -> None:
    await sweep.refused(await sweep.order(order_date=date(2024, 8, 1), paid_date=date(2024, 8, 1)), "NO_OPEN_PERIOD_FOR_DATE")

  async def test_fails_an_order_without_a_rate_and_books_the_rest(self, sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_rate(*_args: Any) -> None:
      return None

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", no_rate)
    failed, succeeded = await sweep.run(await sweep.order(currency="EUR", total_sek=None, exchange_rate=None), await sweep.order())
    assert (failed["error"]["code"], succeeded["success"]) == ("WEBSHOP_ORDER_FX_UNRESOLVED", True)

  async def test_a_raced_claim_is_already_booked_and_its_draft_cancelled(self, sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await sweep.order()
    draft = posting_port.draft_journal_entry

    async def raced(*args: Any, **kwargs: Any) -> Any:
      entry = await draft(*args, **kwargs)
      await sweep.session.execute(text("UPDATE webshop_orders SET manually_booked_at = now() WHERE id = :id"), {"id": order})
      return entry

    monkeypatch.setattr(posting_port, "draft_journal_entry", raced)
    [result] = await sweep.run(order)
    assert result["error"]["code"] == "WEBSHOP_ORDER_ALREADY_BOOKED"
    assert await sweep.entries() == ["cancelled"]


class TestRevenueTemplate:
  async def test_routes_revenue_and_keeps_vat_derived(self, sweep: Sweep) -> None:
    await sweep.account("3041", rate=0.25)
    results = await sweep.run(await sweep.order(), await sweep.order(**priced(112, (12, 100, 12))), revenue_accounts={"25": "3041"})
    assert [await sweep.lines(r) for r in results] == [
      [("1686", 500, 0), ("3041", 0, 400), ("2611", 0, 100)],
      # A 25 % template leaves the 12 % order alone.
      [("1686", 112, 0), ("3002", 0, 100), ("2621", 0, 12)],
    ]

  async def test_composes_with_the_payment_account(self, sweep: Sweep) -> None:
    await sweep.account("3041", rate=0.25)
    await sweep.account("1930", "Företagskonto")
    lines = await sweep.booked(await sweep.order(), payment_account="1930", revenue_accounts={"25": "3041"})
    assert lines[:2] == [("1930", 500, 0), ("3041", 0, 400)]

  async def test_aborts_on_an_inactive_or_missing_account(self, sweep: Sweep) -> None:
    await sweep.account("3041", rate=0.25, is_active=False)
    response = await sweep.post(await sweep.order(), revenue_accounts={"25": "3041", "12": "3042"})
    assert await sweep.aborted(response, 422, "WEBSHOP_ORDER_REVENUE_ACCOUNT_UNKNOWN") == {"accounts": ["3042", "3041"]}

  @pytest.mark.parametrize("account", ["1930", "3740"])
  async def test_400_outside_class_3_and_for_3740(self, sweep: Sweep, account: str) -> None:
    assert (await sweep.post(await sweep.order(), revenue_accounts={"25": account})).status_code == 400
    assert await sweep.entries() == []

  @pytest.mark.parametrize(
    ("rate", "account", "chart"),
    [
      # 3002 is the 12 % default.
      (25, "3002", None),
      # No momssats, treatment or name with the rate: the base would drop out of ruta 05.
      (25, "3051", ("Försäljning tjänster", None)),
      # An explicit momssats outranks the name.
      (25, "3041", ("Försäljning tjänster 25 % moms", 0.06)),
      # A taxable account in the 0 % slot.
      (0, "3051", ("Försäljning varor", 0.25)),
    ],
  )
  async def test_refuses_an_account_that_does_not_fit_the_rate(self, sweep: Sweep, rate: int, account: str, chart: tuple[str, float | None] | None) -> None:
    if chart:
      await sweep.account(account, *chart)
    response = await sweep.post(await sweep.order(**(priced(500, (0, 500, 0)) if rate == 0 else {})), revenue_accounts={str(rate): account})
    details = await sweep.aborted(response, 422, "WEBSHOP_ORDER_REVENUE_ACCOUNT_RATE_MISMATCH")
    assert details == {"accounts": [{"rate": rate, "account": account}]}

  async def test_accepts_an_unconfigured_momsfri_account_at_0(self, sweep: Sweep) -> None:
    await sweep.account("3105", "Försäljning varor till land utanför EU")
    assert await sweep.booked(await sweep.order(**ZERO_RATE), revenue_accounts={"0": "3105"}) == [("1686", 500, 0), ("3105", 0, 500)]

  async def test_accepts_an_account_its_number_and_name_qualify(self, sweep: Sweep) -> None:
    await sweep.account("3041", "Försäljning tjänster 25 % moms")
    assert (await sweep.booked(await sweep.order(), revenue_accounts={"25": "3041"}))[1] == ("3041", 0, 400)

  async def test_still_bounds_the_residual(self, sweep: Sweep) -> None:
    await sweep.account("3041", rate=0.25)
    await sweep.refused(await sweep.order(**priced(500, (25, 0.8, 0.2))), "WEBSHOP_ORDER_RESIDUAL_TOO_LARGE", revenue_accounts={"25": "3041"})


EXPORT_NAME = "Försäljning varor till land utanför EU"


class TestZeroRateContext:
  """The rate-0 slot against the order's country (#1912)."""

  @pytest.mark.parametrize(
    ("country", "account", "treatment", "box"),
    [
      ("SE", "3105", None, "36"),
      # Goods to another EU country are ruta 35, never 36.
      ("de", "3105", None, "36"),
      ("US", "3108", None, "35"),
      ("SE", "3108", None, "35"),
      ("SE", "3305", None, "40"),
      # A company's own 3060 is ruta 36 through its treatment.
      ("SE", "3060", "export_goods", "36"),
    ],
  )
  async def test_refuses_a_contradicting_country(self, sweep: Sweep, country: str, account: str, treatment: str | None, box: str) -> None:
    await sweep.account(account, "Försäljning utland", treatment=treatment)
    order = await sweep.order(customer_country=country, **ZERO_RATE)
    error = await sweep.refused(order, "WEBSHOP_ORDER_ZERO_RATE_CONTEXT_MISMATCH", revenue_accounts={"0": account})
    assert error["details"] == {"account": account, "box": box, "customer_country": country.upper()}
    # The check knows the billing country only, and its copy says so instead of calling the account wrong.
    assert all(part in error["message"] for part in ("ruta 35-42", "faktureringslandet", "leveransadressen"))
    assert "välj rätt konto" not in error["message"]

  @pytest.mark.parametrize(
    ("country", "account", "name", "treatment"),
    [
      ("US", "3105", "Försäljning varor till land utanför EU", None),
      ("DE", "3108", "Försäljning varor till annat EU-land", None),
      # Ruta 40 is outside Sweden, which includes the EU.
      ("DE", "3305", "Försäljning tjänster utanför EU", None),
      # Configured as exempt (ruta 42), which outranks 3105's own box.
      ("SE", "3105", "Momsfri försäljning", "exempt"),
      (None, "3105", "Försäljning varor till land utanför EU", None),
      # The domestic direction only warns, in the dialog.
      ("DE", "3060", "Momsfri försäljning", "exempt"),
      # No box to contradict.
      ("SE", "3060", "Konsultarvode utland", None),
    ],
  )
  async def test_books_when_nothing_contradicts(self, sweep: Sweep, country: str | None, account: str, name: str, treatment: str | None) -> None:
    await sweep.account(account, name, treatment=treatment)
    lines = await sweep.booked(await sweep.order(customer_country=country, **ZERO_RATE), revenue_accounts={"0": account})
    assert lines == [("1686", 500, 0), (account, 0, 500)]

  async def test_never_blocks_the_default_3004(self, sweep: Sweep) -> None:
    lines = await sweep.booked(await sweep.order(customer_country="US", **ZERO_RATE), revenue_accounts={"0": "3004"})
    assert lines == [("1686", 500, 0), ("3004", 0, 500)]

  async def test_a_shopify_order_abroad_goes_to_the_country_rules(self, sweep: Sweep) -> None:
    await sweep.account("3105", EXPORT_NAME)
    error = await sweep.refused(await sweep.shopify("NO", **ZERO_RATE), "WEBSHOP_ORDER_COUNTRY_NOT_ROUTED", revenue_accounts={"0": "3105"})
    assert error["details"] == {"customer_country": "NO", "rates": [0]}

  @pytest.mark.parametrize("amounts", [{}, priced(500, (25, 400, 100), (0, 0, 0))])
  async def test_ignores_the_slot_without_a_0_percent_amount(self, sweep: Sweep, amounts: dict[str, Any]) -> None:
    await sweep.account("3105", EXPORT_NAME)
    assert await sweep.booked(await sweep.order(customer_country="SE", **amounts), revenue_accounts={"0": "3105"}) == SWEDISH_25

  async def test_refuses_per_order_and_books_the_rest(self, sweep: Sweep) -> None:
    await sweep.account("3105", EXPORT_NAME)
    orders = [await sweep.order(customer_country=country, **ZERO_RATE) for country in ("SE", "US")]
    refused, booked = await sweep.run(*orders, revenue_accounts={"0": "3105"})
    assert (refused["error"]["code"], booked["success"]) == ("WEBSHOP_ORDER_ZERO_RATE_CONTEXT_MISMATCH", True)
    assert await sweep.entries() == ["posted"]


EXPORT = {"country": "NON_EU", "vat_rate": 0, "mode": "accounts", "revenue_account": "3105", "vat_account": None}
OSS = [{"country": "EU", "vat_rate": None, "mode": "accounts", "revenue_account": "3106", "vat_account": "2670"}, EXPORT]
VOEC = {"country": "NO", "vat_rate": 25, "mode": "accounts", "revenue_account": "3105", "vat_account": "2890"}
SWEDISH_EU = {"country": "EU", "vat_rate": None, "mode": "swedish"}
SVERIGE = {"country": "SE", "vat_rate": None, "mode": "swedish", "revenue_account": "3011"}


class TestCountryRules:
  """Shopify orders shipped abroad (crm#1032)."""

  @pytest_asyncio.fixture(autouse=True)
  async def chart(self, sweep: Sweep) -> None:
    for number in ("3105", "3106", "2670", "2890"):
      await sweep.account(number, "Konto")
    await sweep.account("3011", "Försäljning webbshop 25 % moms")

  async def test_refuses_a_danish_order_without_a_rule(self, sweep: Sweep) -> None:
    error = await sweep.refused(await sweep.shopify("DK"), "WEBSHOP_ORDER_COUNTRY_NOT_ROUTED")
    assert error["details"] == {"customer_country": "DK", "rates": [25]}
    assert "Inställningar > Kopplingar > Shopify" in error["message"]

  @pytest.mark.parametrize(
    ("country", "amounts", "rules", "expected"),
    [
      ("DK", {}, OSS, [("1686", 500, 0), ("3106", 0, 400), ("2670", 0, 100)]),
      ("DE", GERMAN, OSS, [("1686", 476, 0), ("3106", 0, 400), ("2670", 0, 76)]),
      ("NO", {}, [*OSS, VOEC], [("1686", 500, 0), ("3105", 0, 400), ("2890", 0, 100)]),
      ("US", ZERO_RATE, OSS, [("1686", 500, 0), ("3105", 0, 500)]),
      ("DK", {}, [SWEDISH_EU], SWEDISH_25),
      # The reporting store's rules and its order of 94.50 kr (crm#1449).
      (
        "SE",
        priced(94.5, (25, 75.6, 18.9)),
        [{**SWEDISH_EU, "revenue_account": "3011"}, EXPORT, SVERIGE],
        [("1686", 94.5, 0), ("3011", 0, 75.6), ("2611", 0, 18.9)],
      ),
      # A Sverige row says nothing about sales abroad: no country is Swedish, not unknown.
      (None, {}, [SVERIGE], [("1686", 500, 0), ("3011", 0, 400), ("2611", 0, 100)]),
      # Settings without rules keep the Swedish booking.
      (None, {}, [], SWEDISH_25),
    ],
  )
  async def test_books_on_the_rules_accounts(
    self, sweep: Sweep, country: str | None, amounts: dict[str, Any], rules: list[dict[str, Any]], expected: list[Line]
  ) -> None:
    await sweep.settings(rules=rules)
    assert await sweep.booked(await sweep.shopify(country, **amounts)) == expected

  async def test_no_country_and_no_settings_keep_the_swedish_booking(self, sweep: Sweep) -> None:
    assert await sweep.booked(await sweep.shopify(None)) == SWEDISH_25

  async def test_mirrors_a_refund(self, sweep: Sweep) -> None:
    await sweep.settings(rules=OSS)
    # Refund buckets are magnitudes; the row type sets the side.
    refund = await sweep.shopify("DK", row_type="refund", total=-500, total_sek=-500, total_tax=-100)
    assert await sweep.booked(refund) == [("1686", 0, 500), ("3106", 400, 0), ("2670", 100, 0)]

  async def test_the_export_rule_never_swallows_a_voec_order(self, sweep: Sweep) -> None:
    await sweep.settings(rules=OSS)
    error = await sweep.refused(await sweep.shopify("NO"), "WEBSHOP_ORDER_COUNTRY_NOT_ROUTED")
    assert error["details"] == {"customer_country": "NO", "rates": [25]}

  async def test_refuses_a_foreign_rate_under_a_swedish_vat_rule(self, sweep: Sweep) -> None:
    await sweep.settings(rules=[SWEDISH_EU])
    await sweep.refused(await sweep.shopify("DE", **GERMAN), "WEBSHOP_ORDER_UNSUPPORTED_VAT_RATE")

  async def test_keeps_the_template_on_swedish_orders(self, sweep: Sweep) -> None:
    await sweep.settings(rules=OSS)
    lines = await sweep.booked(await sweep.shopify("SE"), revenue_accounts={"25": "3011"})
    assert lines == [("1686", 500, 0), ("3011", 0, 400), ("2611", 0, 100)]

  async def test_refuses_an_unknown_country_when_the_store_has_rules(self, sweep: Sweep) -> None:
    await sweep.settings(rules=OSS)
    error = await sweep.refused(await sweep.shopify(None), "WEBSHOP_ORDER_COUNTRY_UNKNOWN")
    assert "Inställningar > Kopplingar > Shopify" in error["message"]
    assert "Settings > Connections > Shopify" in error["message_en"]

  async def test_refuses_it_under_swedish_vat_rules_too_and_books_the_rest(self, sweep: Sweep) -> None:
    await sweep.settings(rules=[SWEDISH_EU])
    refused, booked = await sweep.run(await sweep.shopify(None), await sweep.shopify("SE"))
    assert (refused["error"]["code"], booked["success"]) == ("WEBSHOP_ORDER_COUNTRY_UNKNOWN", True)
    assert await sweep.entries() == ["posted"]

  async def test_leaves_a_woocommerce_billing_country_alone(self, sweep: Sweep) -> None:
    assert await sweep.booked(await sweep.order(customer_country="DK")) == SWEDISH_25
