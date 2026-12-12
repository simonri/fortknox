"""Port of src/app/api/bookkeeping/fiscal-periods/[id]/bokslutsdispositioner/__tests__/route.test.ts (32).

The period and the legal form are database rows. What the TS mocked (the preview builder, the tax-adjustment service,
the bolagsskatt calculator, the year's result, the fond list, the överavskrivningar calculator, postDeferredTax and the
engine's createJournalEntry) is replaced with monkeypatch. The closing functions the TS ran for real
(resolveSchablonintaktRate, getPeriodiseringsfondCohortAccount, proposeOveravskrivningar) are their TS bodies here, used
only while closing's stubs still raise PortStub; so are the builder's per-kind functions the POST computes each item
with (loadDispositionState on the mocked readers, bolagsskattDisposition, ateforingDispositions and fondUppraekning on
no fonder, closingDeficitOf), which replace the stubs outright: they read the mocked calculators, not the ledger.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.models.user import User
from api.money import round_ore
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# ── TS bodies of the closing functions the TS test did not mock ──────────────────────────────────────────────

SCHABLONINTAKT_RATE_BY_CLOSING_YEAR = {2020: 0.005, 2021: 0.005, 2022: 0.005, 2023: 0.0194, 2024: 0.0262, 2025: 0.0196, 2026: 0.0255}


def resolve_schablonintakt_rate(fiscal_year: int, existing: list[dict[str, Any]], override: Any = None) -> Any:
  if override is not None:
    return override
  if not any(f["opening_balance"] > 0 for f in existing):
    return 0
  rate = SCHABLONINTAKT_RATE_BY_CLOSING_YEAR.get(fiscal_year)
  if rate is None:
    raise closing.SchablonintaktRateNotConfiguredError(fiscal_year)
  return rate


def get_periodiseringsfond_cohort_account(fiscal_year: int) -> str:
  return "2129" if fiscal_year == 2019 else "212" + str(fiscal_year % 10)


ACCOUNTS = {"machinery_equipment": ("8853", "2153"), "building": ("8852", "2152"), "immaterial": ("8851", "2151"), "group": ("8850", "2150")}
LABELS = {"machinery_equipment": "maskiner & inventarier", "building": "byggnader", "immaterial": "immateriella tillgångar", "group": "samlingskonto"}


def propose_overavskrivningar(input_: dict[str, Any]) -> dict[str, Any] | None:
  amount = round_ore(input_["additionalAmount"])
  if amount == 0:
    return None
  category = input_.get("category") or "machinery_equipment"
  expense, accumulated = ACCOUNTS[category]
  if amount > 0:
    return {
      "kind": "overavskrivningar",
      "label": f"Ökning av överavskrivningar ({LABELS[category]})",
      "description": f"Debet {expense}, kredit {accumulated}. Bokför skattemässig avskrivning utöver planenlig.",
      "amount": amount,
      "signedAmount": amount,
      "lines": [
        {"account_number": expense, "debit_amount": amount, "credit_amount": 0, "line_description": "Förändring av överavskrivningar"},
        {"account_number": accumulated, "debit_amount": 0, "credit_amount": amount, "line_description": "Ackumulerade överavskrivningar"},
      ],
      "warnings": [],
      "computation": {**(input_.get("computation") or {}), "additionalAmount": amount},
    }
  absolute = abs(amount)
  return {
    "kind": "overavskrivningar",
    "label": f"Upplösning av överavskrivningar ({LABELS[category]})",
    "description": f"Debet {accumulated}, kredit {expense}. Återför tidigare gjord överavskrivning.",
    "amount": absolute,
    "signedAmount": -absolute,
    "lines": [
      {"account_number": accumulated, "debit_amount": absolute, "credit_amount": 0, "line_description": "Upplösning ackumulerade överavskrivningar"},
      {"account_number": expense, "debit_amount": 0, "credit_amount": absolute, "line_description": "Förändring av överavskrivningar"},
    ],
    "warnings": ["Negativ förändring återför tidigare överavskrivning och ökar skattepliktigt resultat."],
    "computation": {**(input_.get("computation") or {}), "additionalAmount": -absolute},
    "required": True,
  }


# ── TS bodies of the builder's per-kind functions (dispositions-proposal-builder.ts) ──────────────────────────

NO_UPPRAEKNING = {"amount": 0, "reversed": 0, "rows": [], "warnings": []}


def _builder(monkeypatch: pytest.MonkeyPatch, mocks: "Mocks") -> None:
  async def load_disposition_state(session: Any, company_id: Any, period: dict[str, Any], form: Any = None) -> dict[str, Any]:
    mocks.calls.setdefault("load_disposition_state", []).append((company_id, period))
    existing = await closing.list_existing_periodiseringsfonder(
      session, company_id, period["period_end"], period["period_start"], period["opening_balance_entry_id"]
    )
    return {
      "fiscalPeriodId": period["id"],
      "fiscalYear": int(period["period_end"][0:4]),
      "result": mocks.returns["read_year_result"],
      "taxAdjustments": await closing.load_tax_adjustment_snapshot(session, company_id, period["id"]),
      "bookedTax": await closing.get_booked_bolagsskatt(session, company_id, period["id"]),
      "existingFonder": existing,
      # INK2S 4.9 (loadBuildingTaxAdjustment, mocked in the TS): no buildings here.
      "buildingTaxAdjustment": 0,
      "periodStart": period["period_start"],
      "taxYears": [],
    }

  def fond_uppraekning(state: dict[str, Any], pending_returns: Any = None) -> dict[str, Any]:
    # hasFondReversal is false without fonder: no uppräkning.
    assert state["existingFonder"] == [], "the fake covers no fonder"
    return NO_UPPRAEKNING

  def ateforing_dispositions(state: dict[str, Any], options: dict[str, Any] | None = None) -> dict[str, Any]:
    # proposeAteforing on no fonder: nothing to return, no schablonintäkt.
    assert state["existingFonder"] == [], "the fake covers no fonder"
    return {"proposals": [], "schablonintaktAmount": 0, "uppraekning": fond_uppraekning(state)}

  def bolagsskatt_disposition(state: dict[str, Any], options: dict[str, Any]) -> Any:
    tax = state["taxAdjustments"]
    return closing.calculate_bolagsskatt(  # type: ignore[call-arg]
      {
        "resultBeforeTax": state["result"]["beforeTax"] + options["pendingResultEffect"],
        "manualAdjustments": {
          "nonDeductibleExpenses": tax["nonDeductibleExpenses"],
          "nonTaxableIncome": tax["nonTaxableIncome"],
          "deficitCarryforward": tax.get("deficitCarryforward") or 0,
          "schablonintaktPeriodiseringsfond": options["schablonintaktAmount"],
          "uppraekningPeriodiseringsfond": options.get("uppraekningAmount") or 0,
          "other": state["buildingTaxAdjustment"],
        },
      }
    )

  def closing_deficit_of(bolagsskatt: dict[str, Any] | None) -> Any:
    taxable = ((bolagsskatt or {}).get("computation") or {}).get("taxableResult")
    return round_ore(-taxable) if isinstance(taxable, int | float | Decimal) and taxable < 0 else 0

  monkeypatch.setattr(closing, "load_disposition_state", load_disposition_state)
  monkeypatch.setattr(closing, "fond_uppraekning", fond_uppraekning)
  monkeypatch.setattr(closing, "ateforing_dispositions", ateforing_dispositions)
  monkeypatch.setattr(closing, "bolagsskatt_disposition", bolagsskatt_disposition)
  monkeypatch.setattr(closing, "closing_deficit_of", closing_deficit_of)


# ── The mocks of the TS test ─────────────────────────────────────────────────────────────────────────────────


class Mocks:
  def __init__(self) -> None:
    self.calls: dict[str, list[tuple[Any, ...]]] = {}
    self.returns: dict[str, Any] = {}
    self.raises: dict[str, BaseException] = {}

  def called(self, name: str) -> list[tuple[Any, ...]]:
    return self.calls.get(name, [])


def _mock(monkeypatch: pytest.MonkeyPatch, mocks: Mocks, module: Any, name: str, *, sync: bool = False) -> None:
  def record(args: tuple[Any, ...]) -> Any:
    mocks.calls.setdefault(name, []).append(args)
    if name in mocks.raises:
      raise mocks.raises[name]
    return mocks.returns.get(name)

  if sync:
    monkeypatch.setattr(module, name, lambda *args, **kwargs: record(args))
  else:

    async def fake(*args: Any, **kwargs: Any) -> Any:
      return record(args)

    monkeypatch.setattr(module, name, fake)


BOLAGSSKATT = {
  "kind": "bolagsskatt",
  "label": "Bolagsskatt 20,6 %",
  "description": "Skatt på årets skattemässiga resultat.",
  "amount": 123_180,
  "lines": [{"account_number": "8910", "debit_amount": 123_180, "credit_amount": 0}, {"account_number": "2512", "debit_amount": 0, "credit_amount": 123_180}],
  "warnings": [],
}


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  for module, name in (
    (closing, "build_dispositions_proposal"),
    (closing, "save_tax_adjustments"),
    (closing, "load_tax_adjustment_snapshot"),
    (closing, "get_booked_bolagsskatt"),
    (closing, "list_existing_periodiseringsfonder"),
    (closing, "calculate_overavskrivningar"),
    (closing, "calculate_sarskild_loneskatt"),
    (closing, "post_deferred_tax"),
    (engine, "create_journal_entry"),
  ):
    _mock(monkeypatch, m, module, name)
  _mock(monkeypatch, m, closing, "calculate_bolagsskatt", sync=True)
  _builder(monkeypatch, m)
  m.returns.update(
    {
      "build_dispositions_proposal": {"entityType": "aktiebolag", "fiscalPeriod": {"id": "period-1", "name": "2025"}, "netResultBefore": 592_722.21},
      "load_tax_adjustment_snapshot": {"items": [], "nonDeductibleExpenses": 5_244, "nonTaxableIncome": 0, "deficitCarryforward": 0},
      "read_year_result": {"beforeDispositions": 592_722.21, "beforeTax": 592_722.21},
      "get_booked_bolagsskatt": 0,
      "list_existing_periodiseringsfonder": [],
      "calculate_overavskrivningar": {
        "status": "not_applicable",
        "proposal": None,
        "warning": None,
        "currentReserve": 0,
        "currentPeriodChange": 0,
        "targetReserve": 0,
        "maximumSignedChange": 0,
      },
      "calculate_bolagsskatt": BOLAGSSKATT,
      "create_journal_entry": {"id": "entry-tax"},
    }
  )
  fake_while_stubbed(monkeypatch, closing, "resolve_schablonintakt_rate", resolve_schablonintakt_rate, 2025, [])
  fake_while_stubbed(monkeypatch, closing, "get_periodiseringsfond_cohort_account", get_periodiseringsfond_cohort_account, 2025)
  fake_while_stubbed(monkeypatch, closing, "propose_overavskrivningar", propose_overavskrivningar, {"additionalAmount": 0})
  return m


async def ab_with_period(session: AsyncSession, user: User, *, entity_type: str = "aktiebolag", start: str = "2024-10-07", locked: bool = False) -> UUID:
  company = await make_company(session, user, entity_type=entity_type)
  return await insert_period(session, company, user.id, start, "2025-12-31", name="2025", locked=locked)


async def company_of(session: AsyncSession, period: UUID) -> UUID:
  return (await session.execute(text("SELECT company_id FROM fiscal_periods WHERE id = :p"), {"p": period})).scalar_one()


def url(period_id: UUID | str) -> str:
  return f"/bookkeeping/fiscal-periods/{period_id}/bokslutsdispositioner"


# ── GET ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestPreview:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mocks: Mocks) -> None:
    assert (await anonymous(app, "GET", url("period-1"))).status_code == 401

  async def test_returns_the_proposal_snapshot(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.get(url("period-1"))
    assert res.status_code == 200
    assert res.json()["data"]["entityType"] == "aktiebolag"

  async def test_returns_404_when_the_builder_cannot_find_the_period(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    mocks.raises["build_dispositions_proposal"] = ValueError("Fiscal period not found")
    res = await client.get(url("period-1"))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_surfaces_a_missing_slr_year_as_a_typed_swedish_error_not_a_generic_500(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    mocks.raises["build_dispositions_proposal"] = closing.SchablonintaktRateNotConfiguredError(2030)
    res = await client.get(url("period-1"))
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "SCHABLONINTAKT_RATE_NOT_CONFIGURED"
    assert "Statslåneräntan" in res.json()["error"]["message"]


# ── PUT ──────────────────────────────────────────────────────────────────────────────────────────────────────

VALID_PUT = {
  "manualAdjustments": {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0, "deficitCarryforward": 0},
  "detectedAccounts": {"6992": True, "8423": True},
}


class TestAdjustments:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mocks: Mocks) -> None:
    assert (await anonymous(app, "PUT", url("period-1"), json=VALID_PUT)).status_code == 401

  async def test_returns_400_for_a_negative_manual_adjustment(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.put(url("period-1"), json={**VALID_PUT, "manualAdjustments": {"nonDeductibleExpenses": -1, "nonTaxableIncome": 0}})
    assert res.status_code == 400

  async def test_returns_400_for_a_negative_or_non_numeric_prior_year_deficit(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    negative = await client.put(
      url("period-1"), json={**VALID_PUT, "manualAdjustments": {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0, "deficitCarryforward": -5}}
    )
    assert negative.status_code == 400
    textual = await client.put(
      url("period-1"), json={**VALID_PUT, "manualAdjustments": {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0, "deficitCarryforward": "12000"}}
    )
    assert textual.status_code == 400
    assert mocks.called("save_tax_adjustments") == []

  async def test_treats_an_omitted_prior_year_deficit_as_zero_so_older_clients_keep_working(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    res = await client.put(
      url(period), json={"manualAdjustments": {"nonDeductibleExpenses": 10, "nonTaxableIncome": 0}, "detectedAccounts": {"6992": True, "8423": True}}
    )
    assert res.status_code == 200
    [(_, _, period_id, user_id, body)] = mocks.called("save_tax_adjustments")
    assert (period_id, user_id) == (str(period), user.id)
    assert body["manualAdjustments"] == {"nonDeductibleExpenses": 10, "nonTaxableIncome": 0, "deficitCarryforward": 0}

  async def test_returns_400_when_a_detected_account_key_is_not_a_four_digit_account(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    assert (await client.put(url("period-1"), json={**VALID_PUT, "detectedAccounts": {"69921": True}})).status_code == 400

  async def test_accepts_a_form_specific_detected_account_such_as_3901(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    res = await client.put(url(period), json={**VALID_PUT, "detectedAccounts": {"6992": True, "8423": False, "3901": True}})
    assert res.status_code != 400

  async def test_returns_404_when_the_fiscal_period_is_missing(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.put(url("00000000-0000-4000-8000-000000000001"), json=VALID_PUT)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_returns_period_locked_when_the_fiscal_period_is_locked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user, locked=True)
    res = await client.put(url(period), json=VALID_PUT)
    assert res.json()["error"]["code"] == "PERIOD_LOCKED"

  async def test_saves_the_adjustments_and_returns_the_recalculated_proposal(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    res = await client.put(url(period), json=VALID_PUT)
    assert res.status_code == 200
    [(_, company_id, period_id, user_id, body)] = mocks.called("save_tax_adjustments")
    assert (period_id, user_id) == (str(period), user.id)
    assert body == VALID_PUT
    assert res.json()["data"]["netResultBefore"] == 592_722.21

  @pytest.mark.parametrize("entity_type", ["ideell_forening", "enskild_firma"])
  async def test_refuses_tax_adjustments_with_a_400_before_touching_the_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks, entity_type: str
  ) -> None:
    company = await make_company(session, user, entity_type=entity_type)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", locked=True)
    res = await client.put(url(period), json=VALID_PUT)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "YEAR_END_DISPOSITIONS_WRONG_LEGAL_FORM"
    assert res.json()["error"]["details"]["entity_type"] == entity_type
    # A locked period would have answered PERIOD_LOCKED had the period been read first.
    assert mocks.called("save_tax_adjustments") == []


# ── POST ─────────────────────────────────────────────────────────────────────────────────────────────────────


class TestPost:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mocks: Mocks) -> None:
    assert (await anonymous(app, "POST", url("period-1"), json={"items": [{"kind": "bolagsskatt"}]})).status_code == 401

  async def test_rejects_an_inflated_schablonintakt_rate_with_400(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.post(url("period-1"), json={"items": [{"kind": "periodiseringsfond_avsattning", "schablonintaktRate": 100}]})
    assert res.status_code == 400

  async def test_rejects_a_negative_desired_amount_with_400(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.post(url("period-1"), json={"items": [{"kind": "periodiseringsfond_avsattning", "desiredAmount": -50000}]})
    assert res.status_code == 400

  async def test_rejects_negative_ateforing_amounts_with_400(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.post(url("period-1"), json={"items": [{"kind": "periodiseringsfond_ateforing", "returns": {"2129": -10000}}]})
    assert res.status_code == 400

  async def test_rejects_an_empty_items_array_with_400(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    assert (await client.post(url("period-1"), json={"items": []})).status_code == 400

  async def test_rejects_legacy_client_supplied_tax_adjustments_with_400(self, client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
    res = await client.post(url("period-1"), json={"items": [{"kind": "bolagsskatt", "manualAdjustments": {"nonDeductibleExpenses": 999_999}}]})
    assert res.status_code == 400

  async def test_posts_the_calculated_tax_through_the_bookkeeping_engine(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    res = await client.post(url(period), json={"items": [{"kind": "bolagsskatt"}]})
    assert res.status_code == 200
    assert len(res.json()["data"]["created"]) == 1
    # The tax the door books rests on the year's result, read once for every door.
    [(tax_input,)] = mocks.called("calculate_bolagsskatt")
    assert tax_input["resultBeforeTax"] == 592_722.21
    [call] = mocks.called("create_journal_entry")
    # The posting port's off path: the engine's four arguments (the TS's trailing commitMethod and rubricVersion are
    # undefined, so there are none here).
    assert len(call) == 4
    assert call[2] == user.id
    assert call[3]["source_id"] == str(period)

  async def test_does_not_post_a_duplicate_when_the_same_tax_is_already_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    mocks.returns["get_booked_bolagsskatt"] = 123_180
    res = await client.post(url(period), json={"items": [{"kind": "bolagsskatt"}]})
    assert res.status_code == 200
    assert res.json()["data"]["created"] == []
    assert mocks.called("create_journal_entry") == []

  async def test_posts_a_validated_excess_depreciation_increase_through_the_bookkeeping_engine(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user, start="2025-01-01")
    mocks.returns["calculate_overavskrivningar"] = {
      "status": "ready",
      "proposal": {
        "kind": "overavskrivningar",
        "label": "Överavskrivningar",
        "description": "Skillnad mellan bokförd och skattemässig avskrivning.",
        "amount": 10_000,
        "signedAmount": 10_000,
        "lines": [
          {"account_number": "8853", "debit_amount": 10_000, "credit_amount": 0},
          {"account_number": "2153", "debit_amount": 0, "credit_amount": 10_000},
        ],
        "warnings": [],
        "computation": {"maxAdditionalDepreciation": 10_000, "targetReserve": 10_000, "currentReserve": 0, "method": "30-rule"},
      },
      "warning": None,
      "currentReserve": 0,
      "currentPeriodChange": 0,
      "targetReserve": 10_000,
      "maximumSignedChange": 10_000,
    }
    res = await client.post(url(period), json={"items": [{"kind": "overavskrivningar", "additionalAmount": 8_000}]})
    assert res.status_code == 200
    assert len(res.json()["data"]["created"]) == 1
    [call] = mocks.called("create_journal_entry")
    entry = call[3]
    assert (entry["fiscal_period_id"], entry["entry_date"], entry["source_type"]) == (str(period), "2025-12-31", "year_end")
    assert entry["lines"] == [
      {"account_number": "8853", "debit_amount": 8_000, "credit_amount": 0, "line_description": "Förändring av överavskrivningar"},
      {"account_number": "2153", "debit_amount": 0, "credit_amount": 8_000, "line_description": "Ackumulerade överavskrivningar"},
    ]

  async def test_returns_409_when_a_stale_excess_depreciation_amount_exceeds_the_current_maximum(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user, start="2025-01-01")
    mocks.returns["calculate_overavskrivningar"] = {
      "status": "ready",
      "proposal": {"kind": "overavskrivningar", "label": "Överavskrivningar", "amount": 5_000, "signedAmount": 5_000, "lines": [], "warnings": []},
      "warning": None,
      "currentReserve": 0,
      "currentPeriodChange": 0,
      "targetReserve": 5_000,
      "maximumSignedChange": 5_000,
    }
    res = await client.post(url(period), json={"items": [{"kind": "overavskrivningar", "additionalAmount": 6_000}]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CONFLICT"
    assert mocks.called("create_journal_entry") == []

  async def test_posts_a_required_excess_depreciation_release_with_reversed_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user, start="2025-01-01")
    release_lines = [
      {"account_number": "2153", "debit_amount": 10_000, "credit_amount": 0, "line_description": "Upplösning ackumulerade överavskrivningar"},
      {"account_number": "8853", "debit_amount": 0, "credit_amount": 10_000, "line_description": "Förändring av överavskrivningar"},
    ]
    mocks.returns["calculate_overavskrivningar"] = {
      "status": "ready",
      "proposal": {
        "kind": "overavskrivningar",
        "label": "Återföring av överavskrivningar",
        "amount": 10_000,
        "signedAmount": -10_000,
        "lines": release_lines,
        "warnings": [],
        "required": True,
      },
      "warning": None,
      "currentReserve": 20_000,
      "currentPeriodChange": 0,
      "targetReserve": 10_000,
      "maximumSignedChange": -10_000,
    }
    res = await client.post(url(period), json={"items": [{"kind": "overavskrivningar", "additionalAmount": -10_000}]})
    assert res.status_code == 200
    [call] = mocks.called("create_journal_entry")
    assert call[3]["lines"] == release_lines

  async def test_does_not_post_a_duplicate_excess_depreciation_decision(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user, start="2025-01-01")
    res = await client.post(url(period), json={"items": [{"kind": "overavskrivningar", "additionalAmount": 8_000}]})
    assert res.status_code == 200
    assert res.json()["data"]["created"] == []
    assert mocks.called("create_journal_entry") == []

  async def test_returns_409_instead_of_posting_over_a_different_booked_tax_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    mocks.returns["get_booked_bolagsskatt"] = 123_181
    res = await client.post(url(period), json={"items": [{"kind": "bolagsskatt"}]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CONFLICT"
    assert res.json()["error"]["details"] == {"bookedAmount": 123_181, "expectedAmount": 123_180}
    assert mocks.called("create_journal_entry") == []

  @pytest.mark.parametrize("entity_type", ["ideell_forening", "enskild_firma"])
  async def test_legal_form_gate_refuses_every_disposition_kind_with_a_400_and_posts_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks, entity_type: str
  ) -> None:
    company = await make_company(session, user, entity_type=entity_type)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", locked=True)
    kinds: list[dict[str, Any]] = [
      {"kind": "bolagsskatt"},
      {"kind": "sarskild_loneskatt"},
      {"kind": "periodiseringsfond_avsattning", "desiredAmount": 10_000},
      {"kind": "periodiseringsfond_ateforing", "returns": {"2129": 1_000}},
      {"kind": "overavskrivningar", "additionalAmount": 8_000},
    ]
    for item in kinds:
      res = await client.post(url(period), json={"items": [item]})
      assert res.status_code == 400, item["kind"]
      assert res.json()["error"]["code"] == "YEAR_END_DISPOSITIONS_WRONG_LEGAL_FORM", item["kind"]
      assert res.json()["error"]["details"]["entity_type"] == entity_type
    assert mocks.called("create_journal_entry") == []
    assert mocks.called("calculate_bolagsskatt") == []
    assert mocks.called("calculate_overavskrivningar") == []

  async def test_legal_form_gate_reads_the_form_from_companies_and_lets_an_aktiebolag_through_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    period = await ab_with_period(session, user)
    assert (
      await session.execute(text("SELECT entity_type FROM companies c JOIN fiscal_periods p ON p.company_id = c.id WHERE p.id = :p"), {"p": period})
    ).scalar_one() == "aktiebolag"
    res = await client.post(url(period), json={"items": [{"kind": "bolagsskatt"}]})
    assert res.status_code == 200
    assert res.json()["data"]["created"] == [{"kind": "bolagsskatt", "entry": {"id": "entry-tax"}}]
    assert len(mocks.called("create_journal_entry")) == 1

  async def test_posts_the_k3_deferred_tax_on_temporary_differences_last_from_the_bolagsskatt_computations_underskott(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    # Not the removed kind below: uppskjuten_skatt_kap29 is deferred tax on temporary differences and a recognised loss
    # (K3 29.19), never on obeskattade reserver (29.37).
    period = await ab_with_period(session, user)
    mocks.returns["calculate_bolagsskatt"] = {
      "kind": "bolagsskatt",
      "label": "Bolagsskatt 20,6 %",
      "description": "Ingen skatt.",
      "amount": 0,
      "lines": [],
      "warnings": [],
      "computation": {"taxableResult": -100_000},
    }
    mocks.returns["post_deferred_tax"] = {"id": "entry-deferred"}
    res = await client.post(url(period), json={"items": [{"kind": "uppskjuten_skatt_kap29"}, {"kind": "bolagsskatt"}]})
    assert res.status_code == 200
    assert res.json()["data"]["created"] == [{"kind": "uppskjuten_skatt_kap29", "entry": {"id": "entry-deferred"}}]
    [(_, company_id, user_id, period_row, options)] = mocks.called("post_deferred_tax")
    assert (company_id, user_id) == (await company_of(session, period), user.id)
    assert (period_row["id"], period_row["period_end"]) == (str(period), "2025-12-31")
    assert options == {"closingDeficit": 100_000}

  # The pin's BookkeepingDatabaseError reads a lock refusal in its cause as PERIOD_LOCKED (lib/bookkeeping/errors.ts,
  # bookkeeping.delta.20); the Fortknox class still answers BOOKKEEPING_DATABASE_ERROR.
  @pytest.mark.needs_stub("src/lib/bookkeeping/errors.ts:BookkeepingDatabaseError (bookkeeping.delta.20)")
  async def test_answers_deferred_tax_that_commit_deferred_tax_refuses_behind_a_lock_as_400_period_locked_not_a_500(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    # The year was open when the route read it and locked before the commit: the function's own lock check refuses it
    # (23514), and a retry meets it again.
    period = await ab_with_period(session, user)
    mocks.raises["post_deferred_tax"] = BookkeepingDatabaseError("commit_deferred_tax", "Cannot post deferred tax in a locked or closed fiscal period", "23514")
    res = await client.post(url(period), json={"items": [{"kind": "uppskjuten_skatt_kap29"}]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_LOCKED"

  async def test_rejects_the_removed_uppskjuten_skatt_kind_as_a_validation_error(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mocks: Mocks
  ) -> None:
    # K3 29.37: the kind is gone from the schema.
    period = await ab_with_period(session, user)
    res = await client.post(url(period), json={"items": [{"kind": "uppskjuten_skatt"}]})
    assert res.status_code == 400
    assert mocks.called("create_journal_entry") == []
