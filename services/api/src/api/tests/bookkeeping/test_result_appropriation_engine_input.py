"""Port of src/lib/core/bookkeeping/__tests__/result-appropriation.engine-input.test.ts (4 cases).

Posting port, step 2g: what the omföring of föregående års resultat hands the engine, recorded call by call and compared
with Accounted's committed fixture (fixtures/result_appropriation.engine-input.json, copied verbatim), taken before the
producers went through the port: generate_result_appropriation (the close's step 11, for an aktiebolag's profit and loss
and an ideell förening) and post_historical_result_repair (the catch-up script's posting). Every argument of
create_journal_entry is recorded, trailing absent ones dropped, so an extra argument or a changed input fails here.

The TS mocked the ingående balans and the period's lines. Here every scenario has a company of its own with a real IB
verifikat, which the repair reads; the close's IB (reports' get_opening_balances) is replaced as the TS did. This run's
ids are mapped to the fixture's.

The other three cases run with POSTING_EVENTS shadow; the posting port and its mode are bookkeeping.api.18
(api.bookkeeping.posting_mode is a stub), so they are needs_stub on it. The close's scenarios hand the omföring the
door's link basis as the close does; the repair records system_derived on its own.
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.result_appropriation import generate_result_appropriation
from api.bookkeeping.result_appropriation_repair import post_historical_result_repair
from api.reports import service as reports
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "result_appropriation.engine-input.json"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f002"
OPENING_ENTRY = "00000000-0000-4000-8000-0000000e0001"
OPERATION = "00000000-0000-4000-8000-0000000c0001"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

USER_CREATED = {"link_basis": "user_created", "link_evidence": None}
STAGED = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}

# `ib`: the result account's ingående balans, credit-positive. `link_basis`: the close's door basis, handed down to the
# omföring (read only while the port is on).
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "aktiebolag: a profit carried from 2099 to 2098",
    "entity_type": "aktiebolag",
    "ib": ("2099", 48735),
    "door": "close",
    "link_basis": USER_CREATED,
  },
  {
    "name": "aktiebolag: a loss carried from 2099 to 2098",
    "entity_type": "aktiebolag",
    "ib": ("2099", -12500.5),
    "door": "close",
    "link_basis": STAGED,
  },
  {"name": "ideell förening: a surplus carried from 2069 to 2068", "entity_type": "ideell_forening", "ib": ("2069", 7300), "door": "close"},
  {"name": "repair: the 2099 an imported ingående balans still carries", "entity_type": "aktiebolag", "ib": ("2099", 25000), "door": "repair"},
]


async def opened_year(session: AsyncSession, scenario: dict[str, Any]) -> tuple[Seeded, str]:
  """A company whose 2026 opens with `ib` on the result account, and its IB verifikat."""
  account, net = scenario["ib"]
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=scenario["entity_type"])
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type) VALUES (:c, :u, :e)"),
    {"c": company_id, "u": user_id, "e": scenario["entity_type"]},
  )
  period_id = await insert_fiscal_period(session, user_id, company_id, name="2026", period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  s = Seeded(user_id, company_id, period_id)
  await insert_accounts(session, company_id, user_id, "1930", "2098", "2099")
  result_side, bank_side = ({"credit_amount": net}, {"debit_amount": net}) if net >= 0 else ({"debit_amount": -net}, {"credit_amount": -net})
  opening = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 1, 1),
    source_type="opening_balance",
    description="Ingående balans",
    lines=(Line("1930", **bank_side), Line(account, **result_side)),
  )
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": period_id})
  return s, str(opening)


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[dict[str, Any]]:
  """`calls`: every create_journal_entry call; `event_writes`: the business_events inserts tried, the refused included."""
  install_year_end_fakes(monkeypatch)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    s, opening = await opened_year(session, scenario)
    ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(s.fiscal_period_id): PERIOD, opening: OPENING_ENTRY}
    calls: list[list[Any]] = []

    async def create_journal_entry(*args: Any, _calls: list[list[Any]] = calls, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([args[0], str(args[1]), str(args[2]), *args[3:], *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}", "voucher_series": "A", "voucher_number": _index + 2, "entry_date": args[3]["entry_date"]}

    account, net = scenario["ib"]

    async def get_opening_balances(*_: Any, _account: str = account, _net: float = net, _opening: str = opening, **__: Any) -> dict[str, Any]:
      return {"balances": {_account: {"debit": max(-_net, 0), "credit": max(_net, 0)}}, "obEntryId": _opening}

    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    monkeypatch.setattr(reports, "get_opening_balances", get_opening_balances)
    with event_inserts((await session.connection()).sync_connection) as inserts:
      if scenario["door"] == "close":
        basis = scenario.get("link_basis")
        posting = (lambda _basis=basis: {"linkBasis": _basis}) if basis else None
        assert await generate_result_appropriation(session, s.company_id, s.user_id, str(s.fiscal_period_id), posting) is not None, scenario["name"]
      else:
        assessment, _ = await post_historical_result_repair(session, s.company_id, s.user_id, s.fiscal_period_id)
        assert assessment.status == "safe", assessment
    recorded = json.dumps([as_recorded(record_engine_call(c)) for c in calls], ensure_ascii=False)
    for real, fixture in ids.items():
      recorded = recorded.replace(real, fixture)
    out.append({"name": scenario["name"], "calls": json.loads(recorded), "event_writes": len(inserts), "period": str(s.fiscal_period_id)})
  return out


class TestResultAppropriationEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session)
    assert [{"name": r["name"], "createJournalEntry": r["calls"]} for r in runs] == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [r["event_writes"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    for run, before in zip(await run_scenarios(monkeypatch, session), off, strict=True):
      [call] = run["calls"]
      assert without_event_links(call) == before["calls"][0], run["name"]
      [link] = event_links_of(call)
      assert UUID_RE.match(link["id"]), run["name"]
      assert (link["role"], link["onFailure"]) == ("produced", "log"), run["name"]
      assert [e["id"] for e in await events_of(session, event_ids(run))] == [link["id"]], run["name"]
      assert run["event_writes"] == 1, run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session)
    assert [r["calls"] for r in refused] == [r["calls"] for r in off]
    assert [r["event_writes"] for r in refused] == [1 for _ in refused]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session)
    profit, loss, surplus, repair = [(await events_of(session, event_ids(run)))[0] for run in runs]
    matches(
      profit,
      {
        "kind": "year_end.result_appropriated",
        "category": None,
        "occurred_on": "2026-01-01",
        "subject_type": "fiscal_period",
        "subject_id": runs[0]["period"],
        "party_type": None,
        "currency": "SEK",
        "amount": 48735,
        "amount_sek": 48735,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert profit["mapping_version"].startswith("se.result-appropriation@")
    # A loss is a magnitude too; approved from a staged run_year_end, the event names the operation.
    matches(
      loss,
      {
        "amount": 12500.5,
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    # A close whose door handed nothing down records no basis.
    assert (surplus["amount"], surplus["evidence"].get("link_basis")) == (7300, None)
    # The historical repair: derived from the validated ingående balans, nobody chose the pair.
    matches(repair, {"amount": 25000, "evidence": {"link_basis": "system_derived"}, "pending_operation_id": None})
    assert repair["mapping_version"].startswith("se.result-appropriation@")
