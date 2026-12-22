"""Port of src/app/api/transactions/[id]/match-supplier-invoice/__tests__/door-parity.test.ts (2; its it.each rows each
a case here): the same bank row matched to the same supplier invoice books the same verifikat and ledger update
through the dashboard POST and the public v1 POST (#3253).

Both TS halves ran for real down to the engine, with createJournalEntry / findFiscalPeriod captured. The dashboard
half runs here the same way (the engine answers a real posted verifikat built from the captured lines) and is checked
against each case's expected books, so the door cannot agree with a wrong answer. The v1 door
(src/app/api/v1/companies/[companyId]/transactions/[id]/match-supplier-invoice/route.ts) belongs to public_api and is
not ported yet: its equality half is marked needs_stub until that route lands (DECISIONS banking.api.02).
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine
from api.currency import riksbanken
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import fetch_row, insert_transaction, replica
from api.tests.banking.match_fakes import Recorder, insert_supplier_invoice, insert_supplier_items, recorder
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]

ITEMS = [
  {
    "description": "Kontorsmaterial",
    "quantity": 1,
    "unit": "st",
    "unit_price": 800,
    "line_total": 800,
    "account_number": "6110",
    "vat_rate": 0.25,
    "vat_amount": 200,
  }
]


@dataclass
class Fixture:
  transaction: dict[str, Any]
  invoice: dict[str, Any] = field(default_factory=dict)
  accounting_method: str = "accrual"
  payment_rate: float | None = None  # Riksbanken's rate on the payment day
  carried_sek: float | None = None  # what the ledger carries for the invoice


@dataclass
class Door:
  payment_rate: float | None = None
  created: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Door:
  d = Door()

  async def find_fiscal_period(_session: Any, company_id: Any, day: str) -> Any:
    return "fp-1"

  async def create_journal_entry(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
    d.created.append(input_)
    lines = [(row["account_number"], row["debit_amount"], row["credit_amount"]) for row in input_["lines"]]
    return {"id": str(await posted_entry(session, company, user, lines))}

  async def fetch_exchange_rate(currency: str, day: Any = None, _session: Any = None) -> Any:
    return {"currency": "EUR", "rate": d.payment_rate, "date": "2026-09-15"} if d.payment_rate else None

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return d


async def seed(session: AsyncSession, company: UUID, user: User, f: Fixture) -> tuple[UUID, UUID]:
  async with replica(session):
    t = await insert_transaction(session, company, user.id, amount=Decimal(str(f.transaction["amount"])), tx_date=date(2026, 9, 15), currency="SEK")
  invoice: dict[str, Any] = {
    "supplier_invoice_number": "LF-100",
    "arrival_number": 7,
    "status": "registered",
    "currency": "SEK",
    "exchange_rate": None,
    "total": 1000,
    "paid_amount": 0,
    "remaining_amount": 1000,
    "registration_journal_entry_id": "registered",
    "reverse_charge": False,
    "vat_treatment": "standard_25",
    "default_dimensions": {"6": "P1"},
    "due_date": date(2099, 1, 1),
    **f.invoice,
  }
  if invoice["registration_journal_entry_id"] == "registered":
    invoice["registration_journal_entry_id"] = await posted_entry(
      session, company, user, None if f.carried_sek is None else [("6110", f.carried_sek, 0), ("2440", 0, f.carried_sek)]
    )
  if invoice["exchange_rate"] is not None:
    invoice["exchange_rate"] = Decimal(str(invoice["exchange_rate"]))
  si = await insert_supplier_invoice(session, company, user.id, supplier_name="Leverantor AB", supplier_type="swedish_business", **invoice)
  await insert_supplier_items(session, si, ITEMS)
  await set_settings(session, company, accounting_method=f.accounting_method)
  return t, si


def shape(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[row["account_number"], float(row["debit_amount"]), float(row["credit_amount"])] for row in lines]


AT_PIN = behind_pin(
  "files",
  "src/app/api/transactions/[id]/match-supplier-invoice/route.ts",
  "the payment-day rate and what 2440 carries (banking.delta.03)",
)

CASES = [
  pytest.param(Fixture({"amount": -1000}), [["2440", 1000, 0], ["1930", 0, 1000]], ("paid", 1000, 0), 1000, id="an exact SEK payment"),
  pytest.param(
    Fixture({"amount": -1010}),
    [["2440", 1000, 0], ["1930", 0, 1010], ["6570", 10, 0]],
    ("paid", 1000, 0),
    1000,
    id="a SEK payment with a bank fee on top (6570)",
  ),
  pytest.param(
    Fixture({"amount": -1001}),
    [["2440", 1000, 0], ["1930", 0, 1001], ["6570", 1, 0]],
    ("paid", 1000, 0),
    1000,
    id="a SEK payment exactly one krona over (6570, not a gap)",
  ),
  pytest.param(
    Fixture({"amount": -501}, {"paid_amount": 500, "remaining_amount": 500}),
    [["2440", 500, 0], ["1930", 0, 501], ["6570", 1, 0]],
    ("paid", 1000, 0),
    500,
    id="completing a part-paid invoice exactly one krona over",
  ),
  pytest.param(
    Fixture({"amount": -1234}, {"total": 1234.44, "remaining_amount": 1234.44}),
    [["2440", 1234.44, 0], ["1930", 0, 1234], ["3740", 0, 0.44]],
    ("paid", 1234.44, 0),
    1234.44,
    id="a whole-krona payment of an öre total (3740 vinst)",
  ),
  pytest.param(
    Fixture({"amount": -1235}, {"total": 1234.44, "remaining_amount": 1234.44}),
    [["2440", 1234.44, 0], ["1930", 0, 1235], ["3740", 0.56, 0]],
    ("paid", 1234.44, 0),
    1234.44,
    id="a rounded-up whole-krona payment (3740 förlust)",
  ),
  pytest.param(
    Fixture({"amount": -500}), [["2440", 500, 0], ["1930", 0, 500]], ("partially_paid", 500, 500), 500, id="a partial payment a krona or more short"
  ),
  pytest.param(
    Fixture({"amount": -1050}, {"currency": "EUR", "exchange_rate": 11, "total": 100, "remaining_amount": 100}, payment_rate=10.5),
    [["2440", 1100, 0], ["1930", 0, 1050], ["3960", 0, 50]],
    ("paid", 100, 0),
    100,
    id="a SEK row paying a EUR invoice (kursvinst)",
  ),
  pytest.param(
    Fixture({"amount": -525}, {"currency": "EUR", "exchange_rate": 11, "total": 100, "remaining_amount": 100}, payment_rate=10.5),
    [["2440", 550, 0], ["1930", 0, 525], ["3960", 0, 25]],
    ("partially_paid", 50, 50),
    50,
    id="a SEK row of half a EUR invoice: a part payment at the payment-day rate",
    marks=AT_PIN,
  ),
  pytest.param(
    Fixture(
      {"amount": -1965.43}, {"currency": "EUR", "exchange_rate": 11.123, "total": 176.7, "remaining_amount": 176.7}, payment_rate=11.123, carried_sek=1965.44
    ),
    [["2440", 1965.44, 0], ["1930", 0, 1965.43], ["3960", 0, 0.01]],
    ("paid", 176.7, 0),
    176.7,
    id="a full settlement of a EUR invoice clears what 2440 carries",
    marks=AT_PIN,
  ),
  pytest.param(
    Fixture({"amount": -1010}, {"registration_journal_entry_id": None}, "cash"),
    [["6110", 800, 0], ["2641", 200, 0], ["1930", 0, 1010], ["6570", 10, 0]],
    ("paid", 1000, 0),
    1000,
    id="a kontantmetoden payment with a bank fee on top",
  ),
  pytest.param(
    Fixture({"amount": -1001}, {"registration_journal_entry_id": None}, "cash"),
    [["6110", 800, 0], ["2641", 200, 0], ["1930", 0, 1001], ["6570", 1, 0]],
    ("paid", 1000, 0),
    1000,
    id="a kontantmetoden payment exactly one krona over",
  ),
]


async def via_dashboard(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, f: Fixture) -> tuple[httpx.Response, UUID, UUID]:
  t, si = await seed(session, company, user, f)
  return await client.post(f"/transactions/{t}/match-supplier-invoice", json={"supplier_invoice_id": str(si)}), t, si


class TestDoorParity:
  @pytest.mark.parametrize(("fixture", "lines", "ledger", "payment_amount"), CASES)
  async def test_the_dashboard_door_books_the_expected_payment(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    door: Door,
    recorder: Recorder,
    fixture: Fixture,
    lines: list[list[Any]],
    ledger: tuple[str, float, float],
    payment_amount: float,
  ) -> None:
    door.payment_rate = fixture.payment_rate
    res, t, si = await via_dashboard(client, session, company, user, fixture)
    assert res.status_code == 200, res.text
    [entry] = door.created
    assert shape(entry["lines"]) == lines
    # The payment account moves exactly what the bank row moved.
    bank = sum(float(row["credit_amount"]) - float(row["debit_amount"]) for row in entry["lines"] if row["account_number"] == "1930")
    assert round(bank, 2) == abs(fixture.transaction["amount"])
    row = await fetch_row(session, "supplier_invoices", si)
    assert (row["status"], float(row["paid_amount"]), float(row["remaining_amount"])) == ledger
    assert (row["paid_at"] is not None) == (ledger[0] == "paid")
    payment = (await session.execute(text("SELECT amount FROM supplier_invoice_payments WHERE transaction_id = :t"), {"t": t})).scalar_one()
    assert float(payment) == payment_amount
    body = res.json()
    assert (body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == ledger

  async def test_the_dashboard_door_refuses_an_overshoot_past_the_fee_cap_booking_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: Door, recorder: Recorder
  ) -> None:
    res, t, si = await via_dashboard(client, session, company, user, Fixture({"amount": -50000}, {"total": 5000, "remaining_amount": 5000}))
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
    assert door.created == []
    assert (await fetch_row(session, "supplier_invoices", si))["status"] == "registered"
    assert (await session.execute(text("SELECT count(*) FROM supplier_invoice_payments WHERE transaction_id = :t"), {"t": t})).scalar_one() == 0

  @pytest.mark.needs_stub("src/app/api/v1/companies/[companyId]/transactions/[id]/match-supplier-invoice/route.ts:POST (public_api)")
  @pytest.mark.parametrize(("fixture", "lines", "ledger", "payment_amount"), CASES)
  async def test_the_v1_door_books_exactly_what_the_dashboard_door_books(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    door: Door,
    recorder: Recorder,
    fixture: Fixture,
    lines: list[list[Any]],
    ledger: tuple[str, float, float],
    payment_amount: float,
  ) -> None:
    door.payment_rate = fixture.payment_rate
    res, _, _ = await via_dashboard(client, session, company, user, fixture)
    dashboard = (door.created[0], res.json())
    door.created.clear()
    t, si = await seed(session, company, user, fixture)
    v1 = await client.post(f"/api/v1/companies/{company}/transactions/{t}/match-supplier-invoice", json={"supplier_invoice_id": str(si)})
    assert v1.status_code == 200, v1.text
    assert {k: door.created[0][k] for k in ("description", "source_type", "lines")} == {k: dashboard[0][k] for k in ("description", "source_type", "lines")}
    data = v1.json()["data"]
    assert (data["invoice_status"], data["paid_amount"], data["remaining_amount"]) == (
      dashboard[1]["invoice_status"],
      dashboard[1]["paid_amount"],
      dashboard[1]["remaining_amount"],
    )
