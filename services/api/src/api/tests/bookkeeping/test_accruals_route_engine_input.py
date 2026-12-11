"""Port of src/app/api/bookkeeping/fiscal-periods/[id]/accruals/__tests__/route.engine-input.test.ts (4).

Posting port, step 2g: what POST accruals (the year-end wizard's periodiseringar) hands the engine, recorded call by
call and compared with Accounted's committed fixture (fixtures/accruals_route.engine-input.json, copied verbatim),
which was taken before the route went through the port. Every argument of create_journal_entry is recorded, so an
extra argument or a changed input fails here. The calculators are closing's: while its stubs still raise PortStub they
are their TS bodies (accrual-detector.ts) here, except the semesterlöneskuld's, which reads the payroll and is faked
with a fixed proposal as the TS mocked it. The period is a real row; the ids recorded are mapped to the fixture's.

The TS's other three cases run the scenarios with POSTING_EVENTS=shadow (the event link, a refused event write, the
business terms of each event). The posting port and its mode are bookkeeping.api.18 (api.bookkeeping.posting_mode is
a stub), so they are needs_stub on it.
"""

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping import year_end_endpoints as routes
from api.closing import service as closing
from api.models.user import User
from api.money import js_math_round, to_double
from api.tests.bookkeeping.conftest import insert_period
from api.tests.fixtures.engine_input import record_engine_call
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "accruals_route.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"

SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "revisionsarvode, a förutbetald kostnad on a project, an upplupen ränta and a förutbetald intäkt",
    "items": [
      {"kind": "audit_fee", "amount": 15000},
      {
        "kind": "manual_prepaid_expense",
        "amount": 6000,
        "expense_account": "5010",
        "prepaid_account": "1710",
        "description": "Hyra januari 2026",
        "dimensions": {"6": "P-100"},
      },
      {"kind": "accrued_interest", "amount": 1250.5, "expense_account": "8410", "accrued_account": "2960", "description": "Ränta december"},
      {"kind": "deferred_revenue", "amount": 2000, "revenue_account": "3001", "deferred_account": "2970", "description": "Förskott kurs"},
    ],
  },
  {
    "name": "the semesterlöneskuld adjusted, a bokslut fee, an upplupen kostnad and one already posted, skipped",
    "items": [
      {"kind": "vacation_liability_change"},
      {"kind": "audit_fee", "amount": 8000, "liability_account": "2991"},
      {"kind": "manual_accrued_expense", "amount": 3000, "expense_account": "6212", "accrued_account": "2990", "description": "Telefoni december"},
      {"kind": "accrued_utility", "amount": 900, "expense_account": "5310", "accrued_account": "2990", "description": "El december"},
    ],
    # The description of a periodisering already posted in the period.
    "already_posted": ("accrued_utility", "El december"),
  },
]

VACATION_PROPOSAL = {
  "kind": "vacation_liability_change",
  "label": "Förändring av semesterlöneskuld",
  "description": "Debet 7290 och 7519, kredit 2920 och 2940.",
  "amount": 4200,
  "lines": [
    {"account_number": "7290", "debit_amount": 3200, "credit_amount": 0, "line_description": "Förändring av semesterlöneskuld"},
    {"account_number": "2920", "debit_amount": 0, "credit_amount": 3200, "line_description": "Upplupna semesterlöner"},
    {"account_number": "7519", "debit_amount": 1000, "credit_amount": 0, "line_description": "Sociala avgifter på semesterlöneskuld"},
    {"account_number": "2940", "debit_amount": 0, "credit_amount": 1000, "line_description": "Upplupna sociala avgifter"},
  ],
  "reverses_on": None,
}


# ── accrual-detector.ts, the calculators the TS ran for real ──────────────────────────────────────────────────


def _next_day(iso: str) -> str:
  return (date.fromisoformat(iso) + timedelta(days=1)).isoformat()


def _round(amount: Any) -> int:
  return int(js_math_round(to_double(amount)))


def propose_audit_fee(input_: dict[str, Any]) -> dict[str, Any] | None:
  amount = _round(input_["amount"])
  if amount <= 0:
    return None
  liability_account = input_.get("liability_account") or "2992"
  is_bokslut = liability_account == "2991"
  expense_account = "6590" if is_bokslut else "6420"
  return {
    "kind": "audit_fee",
    "label": "Beräknat arvode för bokslut" if is_bokslut else "Beräknat arvode för revision",
    "description": f"Debet {expense_account}, kredit {liability_account}. Vänds vid faktura nästa år.",
    "amount": amount,
    "lines": [
      {
        "account_number": expense_account,
        "debit_amount": amount,
        "credit_amount": 0,
        "line_description": "Beräknat bokslutarvode" if is_bokslut else "Beräknat revisionsarvode",
      },
      {
        "account_number": liability_account,
        "debit_amount": 0,
        "credit_amount": amount,
        "line_description": "Beräknat arvode bokslut" if is_bokslut else "Beräknat arvode revision",
      },
    ],
    "reverses_on": _next_day(input_["closing_date"]),
    "warnings": [],
  }


def propose_manual_prepaid(input_: dict[str, Any]) -> dict[str, Any] | None:
  amount = _round(input_["amount"])
  if amount <= 0:
    return None
  description = input_["description"]
  return {
    "kind": "manual_prepaid_expense",
    "label": f"Förutbetald kostnad: {description}",
    "amount": amount,
    "lines": [
      {"account_number": input_["prepaid_account"], "debit_amount": amount, "credit_amount": 0, "line_description": f"Förutbetald: {description}"},
      {"account_number": input_["expense_account"], "debit_amount": 0, "credit_amount": amount, "line_description": f"Periodisering ut: {description}"},
    ],
    "reverses_on": _next_day(input_["closing_date"]),
    "warnings": [],
  }


def propose_manual_accrued(input_: dict[str, Any]) -> dict[str, Any] | None:
  amount = _round(input_["amount"])
  if amount <= 0:
    return None
  description = input_["description"]
  return {
    "kind": "manual_accrued_expense",
    "label": f"Upplupen kostnad: {description}",
    "amount": amount,
    "lines": [
      {"account_number": input_["expense_account"], "debit_amount": amount, "credit_amount": 0, "line_description": f"Periodisering in: {description}"},
      {"account_number": input_["accrued_account"], "debit_amount": 0, "credit_amount": amount, "line_description": f"Upplupen: {description}"},
    ],
    "reverses_on": _next_day(input_["closing_date"]),
    "warnings": [],
  }


def propose_revenue_deferral(input_: dict[str, Any]) -> dict[str, Any] | None:
  amount = _round(input_["amount"])
  if amount <= 0:
    return None
  description = input_["description"]
  return {
    "kind": "deferred_revenue",
    "label": f"Förutbetald intäkt: {description}",
    "description": f"Debet {input_['revenue_account']}, kredit {input_['deferred_account']}. Vänds vid årsskiftet.",
    "amount": amount,
    "lines": [
      {"account_number": input_["revenue_account"], "debit_amount": amount, "credit_amount": 0, "line_description": f"Periodisering intäkt ut: {description}"},
      {"account_number": input_["deferred_account"], "debit_amount": 0, "credit_amount": amount, "line_description": f"Förutbetald intäkt: {description}"},
    ],
    "reverses_on": _next_day(input_["closing_date"]),
    "warnings": [],
  }


def propose_accrued_interest(input_: dict[str, Any]) -> dict[str, Any] | None:
  base = propose_manual_accrued(input_)
  return None if base is None else {**base, "kind": "accrued_interest", "label": f"Upplupen ränta: {input_['description']}"}


def propose_accrued_utility(input_: dict[str, Any]) -> dict[str, Any] | None:
  base = propose_manual_accrued(input_)
  return None if base is None else {**base, "kind": "accrued_utility", "label": f"Upplupen förbrukning: {input_['description']}"}


# ── the recorded runs ────────────────────────────────────────────────────────────────────────────────────────


def _as_recorded(value: Any, ids: dict[str, str]) -> Any:
  """The call as JSON records it, with this run's company, user and period ids as the fixture's."""
  text = json.dumps(value, default=str, ensure_ascii=False)
  for real, recorded in ids.items():
    text = text.replace(real, recorded)
  return json.loads(text)


@pytest.fixture
def calculators(monkeypatch: pytest.MonkeyPatch) -> None:
  for name, body in [
    ("propose_audit_fee", propose_audit_fee),
    ("propose_manual_prepaid", propose_manual_prepaid),
    ("propose_manual_accrued", propose_manual_accrued),
    ("propose_revenue_deferral", propose_revenue_deferral),
    ("propose_accrued_interest", propose_accrued_interest),
    ("propose_accrued_utility", propose_accrued_utility),
  ]:
    fake_while_stubbed(monkeypatch, closing, name, body, {})

  async def vacation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return VACATION_PROPOSAL

  monkeypatch.setattr(closing, "propose_vacation_liability_change", vacation)


async def run_scenarios(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
  ids = {str(company): COMPANY, str(user.id): USER, str(period): PERIOD}
  out: list[dict[str, Any]] = []
  for scenario in SCENARIOS:
    calls: list[list[Any]] = []

    async def create(*args: Any, calls: list[list[Any]] = calls) -> dict[str, Any]:
      calls.append(record_engine_call(list(args)))
      n = len(calls)
      return {"id": f"je-{n}", "voucher_series": "A", "voucher_number": n, "entry_date": args[3]["entry_date"]}

    monkeypatch.setattr(engine, "create_journal_entry", create)
    already_posted = scenario.get("already_posted")

    async def existing(ctx: Any, period_id: str, item: Any, already_posted: Any = already_posted) -> str | None:
      return "je-existing" if already_posted == (item.kind, getattr(item, "description", None)) else None

    monkeypatch.setattr(routes, "_existing_accrual_entry", existing)
    res = await client.post(f"/bookkeeping/fiscal-periods/{period}/accruals", json={"items": scenario["items"]})
    assert res.status_code == 200, f"{scenario['name']}: {res.text}"
    out.append({"name": scenario["name"], "createJournalEntry": _as_recorded(calls, ids)})
  return out


class TestAccrualsEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    recorded = await run_scenarios(client, session, user, company, monkeypatch)
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS ran the scenarios with POSTING_EVENTS off and shadow: each shadow call is the off call plus
    # {businessEvent: {id: <uuid>, role: 'produced', onFailure: 'log'}}, one business_events row per verifikat whose
    # ids are the links.
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(client, session, user, company, monkeypatch)
    assert [len(run["createJournalEntry"]) for run in shadow] == [4, 3]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS refused the business_events insert (42501): the engine calls equal the off calls, and one event write was
    # attempted per verifikat.
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(client, session, user, company, monkeypatch)
    assert refused == json.loads(FIXTURE.read_text(encoding="utf-8"))

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS asserted, with POSTING_EVENTS=shadow: the revisionsarvode's event is kind ledger.accrual, category null,
    # occurred_on 2025-12-31, subject fiscal_period/<period>, party_type null, SEK 15000 (amount_sek 15000),
    # tax_amounts [], evidence {link_basis: 'user_created'}, pending_operation_id null, jurisdiction SE and a
    # mapping_version se.year-end-accruals@...; the prepaid, interest and deferred revenue are ledger.accrual 6000,
    # 1251 and 2000; the semesterlöneskuld is payroll.vacation_liability_adjusted / expense.personnel 4200, then
    # ledger.accrual 8000 and 3000; inside runInOperationCommit the evidence is agent_proposed_user_approved with the
    # operation as pending_operation_id.
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(client, session, user, company, monkeypatch)
    assert runs
