"""Port of src/lib/core/bookkeeping/__tests__/year-end-service.engine-input.test.ts (6 cases).

Posting port, step 2g: what the year-end close hands the engine, recorded call by call and compared with Accounted's
committed fixture (fixtures/year_end_service.engine-input.json, copied verbatim), taken before the producer went through
the port: execute_year_end_closing's bokslutsverifikation and ingående balans (with its project split and the
per-account retry when the database refuses the split before anything is posted), the stornos it makes when the result
accounts do not zero or the IB/UB continuity fails, and generate_opening_balances on its own (the staged
set_opening_balances door). Every argument of create_journal_entry and reverse_entry is recorded, so an extra argument,
a changed input or a changed order of the calls fails here.

With POSTING_EVENTS shadow and the link basis a door hands down, the engine must get the same arguments plus only the
event link (inside the IB's own options, beside replayDimensions), one event per verifikat and per storno, the IB's
per-account retry linked to the event its first attempt recorded, and a refused event write must still post.

The TS mocked the ledger, the period service, the trial balance and the continuity check. Here every scenario has a
company of its own with real books: the recorded create_journal_entry goes on to the engine, the periods are locked and
closed for real, and only the answers a scenario needs to go wrong are injected. The stornos are recorded and answered
as in the TS, and the omföring and the object balances are replaced as the TS did. This run's ids are mapped to the
fixture's. The real trial balance is sorted by account number where the TS's mock listed the closing account last, so
the fixture's ingående balans lines are compared in that order.

All six wait for year-end-service.ts at the pin (bookkeeping.delta.28): the port at the previous pin takes no `posting`,
names voucher series A itself and does not turn the revaluation back. The three that run with POSTING_EVENTS shadow
wait for the posting port too (bookkeeping.api.18).
"""

import inspect
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, year_end_service
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.dates import today_iso_stockholm
from api.currency import revaluation
from api.reports import service as reports
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.engine_input import UNDEFINED, event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/core/bookkeeping/year-end-service.ts", "the posting context, the series map and the återföring of the revaluation"),
]

# The head module, untyped: the port at the previous pin takes no `posting`.
year_end: Any = year_end_service

FIXTURE = Path(__file__).parent / "fixtures" / "year_end_service.engine-input.json"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
CLOSING = "00000000-0000-4000-8000-00000000f001"
NEXT = "00000000-0000-4000-8000-00000000f002"
OPERATION = "00000000-0000-4000-8000-0000000c0001"
REVALUATION = "00000000-0000-4000-8000-0000000e0f01"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

USER_CREATED = {"link_basis": "user_created", "link_evidence": None}
STAGED = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}

ACCOUNTS = {
  "1470": ("Pågående arbeten", "asset", "debit"),
  "1510": ("Kundfordringar", "asset", "debit"),
  "1930": ("Företagskonto", "asset", "debit"),
  "2010": ("Eget kapital", "equity", "credit"),
  "2081": ("Aktiekapital", "equity", "credit"),
  "2099": ("Årets resultat", "equity", "credit"),
  "2440": ("Leverantörsskulder", "liability", "credit"),
  "2611": ("Utgående moms 25 %", "liability", "credit"),
  "2641": ("Ingående moms", "liability", "debit"),
  "3001": ("Försäljning tjänster 25 %", "revenue", "credit"),
  "5010": ("Lokalhyra", "expense", "debit"),
}

# The year's books before the close: a profit of 81 000, and 3 000 of 1470 on project P-100.
BOOKS = (
  Line("1470", debit_amount=3000, dimensions={"6": "P-100"}),
  Line("1470", debit_amount=2000),
  Line("1510", debit_amount=11000),
  Line("1930", debit_amount=112500),
  Line("2081", credit_amount=25000),
  Line("2440", credit_amount=5000),
  Line("2611", credit_amount=25000),
  Line("2641", debit_amount=7500),
  Line("3001", credit_amount=111000),
  Line("5010", debit_amount=30000),
)
CLOSED = (Line("3001", debit_amount=111000), Line("5010", credit_amount=30000), Line("2099", credit_amount=81000))

SPLIT_REFUSED = "the split ingående balans refused before posting: booked again, one line per account"
NOT_ZEROED = "the result accounts do not zero after the close: the bokslutsverifikation stornoed"
CONTINUITY_FAILS = "the IB/UB continuity fails: the ingående balans and the bokslutsverifikation stornoed"

# `split`: the project split of 1470 read back for the IB. `refuse_split`: the split IB is refused before anything is
# posted. `fails`: the error the scenario ends in, thrown after the stornos. `link_basis`: what the door hands down.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "aktiebolag: the bokslutsverifikation into 2099 and the ingående balans with its project split",
    "split": True,
    "link_basis": USER_CREATED,
  },
  {
    "name": "enskild firma: the bokslutsverifikation into 2010 and the ingående balans",
    "entity_type": "enskild_firma",
    "link_basis": STAGED,
  },
  {"name": SPLIT_REFUSED, "split": True, "refuse_split": True, "link_basis": USER_CREATED},
  {"name": NOT_ZEROED, "result_not_zeroed": True, "fails": "saknar nollställning"},
  {"name": CONTINUITY_FAILS, "continuity_fails": True, "fails": "IB/UB-kontinuitet misslyckades", "link_basis": STAGED},
  {"name": "the ingående balans on its own, as the staged set_opening_balances door books it", "door": "opening_balances", "split": True},
]


async def books(session: AsyncSession, entity_type: str, *, closed: bool) -> tuple[Seeded, str]:
  """A company with 2025 booked (and its result closed) and 2026 opened after it; the 2026 period's id."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type, accounting_method) VALUES (:c, :u, :e, 'accrual')"),
    {"c": company_id, "u": user_id, "e": entity_type},
  )
  period_id = await insert_fiscal_period(session, user_id, company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  next_id = await insert_fiscal_period(session, user_id, company_id, name="2026", period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :p WHERE id = :n"), {"p": period_id, "n": next_id})
  for number, (name, account_type, normal) in ACCOUNTS.items():
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, :name, :cls, :type, :normal, true)
      """),
      {"u": user_id, "c": company_id, "n": number, "name": name, "cls": int(number[0]), "type": account_type, "normal": normal},
    )
  s = Seeded(user_id, company_id, period_id)
  await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2025, 6, 1), lines=BOOKS)
  if closed:
    await insert_posted_journal_entry(session, s, voucher_number=2, entry_date=date(2025, 12, 31), source_type="year_end", lines=CLOSED)
  await session.execute(
    text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', :n)"),
    {"c": company_id, "u": user_id, "p": period_id, "n": 2 if closed else 1},
  )
  return s, str(next_id)


@dataclass
class EngineRecorder:
  """Every engine call in order: [function, arity, ...arguments]. A create goes on to the engine; a storno is answered."""

  refuse_split: bool = False
  calls: list[list[Any]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)

  def install(self, monkeypatch: pytest.MonkeyPatch, create: Callable[..., Awaitable[Any]], reverse: Callable[..., Awaitable[Any]]) -> None:
    async def create_journal_entry(*args: Any, **kwargs: Any) -> Any:
      self._record("createJournalEntry", create, args, kwargs, ("commit_method", "rubric_version"), {"replay_dimensions": "replayDimensions"})
      input_ = args[3]
      if self.refuse_split and input_["source_type"] == "opening_balance" and any(line.get("dimensions") for line in input_["lines"]):
        raise BookkeepingDatabaseError("create_entry_lines", "dimension bag refused", "23514")
      entry = await create(*args, **kwargs)
      self.entry_ids.append(str(entry["id"]))
      return entry

    async def reverse_entry(*args: Any, **kwargs: Any) -> Any:
      self._record("reverseEntry", reverse, args, kwargs, ("reversal_date",), {})
      return {"id": "storno", "voucher_series": "A", "voucher_number": 9}

    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    monkeypatch.setattr(engine, "reverse_entry", reverse_entry)

  def _record(self, name: str, fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any], optional: tuple[str, ...], flags: dict[str, str]) -> None:
    """The TS's arguments, however the call spells them: positions with a None default as undefined, the keyword
    spelling of an option inside `options`. A keyword with no TS counterpart is recorded as it is."""
    given = dict(inspect.signature(fn).bind(*args, **kwargs).arguments)
    options = {flags[k]: given.pop(k) for k in flags if k in given} | dict(given.pop("options", None) or {})
    positions = [given.pop(k, None) for k in optional]
    required = list(given)[:4]
    call = [given[k] for k in required]
    extra = {k: v for k, v in given.items() if k not in required}
    tail = [*(UNDEFINED if p is None else p for p in positions), (options | extra) or UNDEFINED]
    self.calls.append([name, *as_recorded(record_engine_call([call[0], str(call[1]), str(call[2]), *call[3:], *tail]))])


def mapped(value: Any, ids: dict[str, str]) -> Any:
  """The recorded value with this run's ids as the fixture's."""
  recorded = json.dumps(value, ensure_ascii=False)
  for real, fixture in ids.items():
    recorded = recorded.replace(real, fixture)
  return json.loads(recorded)


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[dict[str, Any]]:
  """`calls`: every engine call; `event_writes`: the business_events inserts tried, the refused included."""
  install_year_end_fakes(monkeypatch)
  # A test runs the scenarios twice: every run records in front of the real functions, not of the previous recorder.
  create, reverse = engine.create_journal_entry, engine.reverse_entry
  trial_balance, continuity = reports.generate_trial_balance, reports.validate_balance_continuity

  async def no_appropriation(*_: Any, **__: Any) -> None:
    return None

  out: list[dict[str, Any]] = []
  for scenario in SCENARIOS:
    alone = scenario.get("door") == "opening_balances"
    s, next_id = await books(session, scenario.get("entity_type", "aktiebolag"), closed=alone)
    objects = {"1470": [{"dimensions": {"6": "P-100"}, "amount": 3000}]} if scenario.get("split") else {}
    recorder = EngineRecorder(refuse_split=scenario.get("refuse_split", False))

    async def object_balances(*_: Any, _objects: dict[str, Any] = objects, **__: Any) -> dict[str, Any]:
      return _objects

    before_close: list[Any] = []

    async def unchanged_trial_balance(*args: Any, _seen: list[Any] = before_close, **kwargs: Any) -> Any:
      if not _seen:
        _seen.append(await trial_balance(*args, **kwargs))
      return _seen[0]

    async def broken_continuity(*_: Any, **__: Any) -> dict[str, Any]:
      return {
        "valid": False,
        "discrepancies": [{"account_number": "1930", "previous_ub_net": 112500, "current_ib_net": 112400, "difference": 100}],
      }

    basis = scenario.get("link_basis")
    posting = (lambda _basis=basis: {"linkBasis": _basis}) if basis else None
    with monkeypatch.context() as patch, event_inserts((await session.connection()).sync_connection) as inserts:
      recorder.install(patch, create, reverse)
      patch.setattr(year_end_service, "generate_result_appropriation", no_appropriation)
      patch.setattr(year_end_service, "fetch_object_closing_balances", object_balances)
      patch.setattr(reports, "generate_trial_balance", unchanged_trial_balance if scenario.get("result_not_zeroed") else trial_balance)
      patch.setattr(reports, "validate_balance_continuity", broken_continuity if scenario.get("continuity_fails") else continuity)
      args = (session, s.company_id, s.user_id, str(s.fiscal_period_id))
      if alone:
        await year_end.generate_opening_balances(*args, next_id, posting)
      elif scenario.get("fails"):
        with pytest.raises(year_end_service.YearEndError, match=scenario["fails"]):
          await year_end.execute_year_end_closing(*args, posting)
      else:
        await year_end.execute_year_end_closing(*args, posting)
    ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(s.fiscal_period_id): CLOSING, next_id: NEXT}
    ids |= {entry_id: f"je-{n}" for n, entry_id in enumerate(recorder.entry_ids, start=1)}
    recorded = mapped(recorder.calls, ids)
    out.append(
      {
        "name": scenario["name"],
        "functions": [name for name, *_ in recorded],
        "calls": [call for _, *call in recorded],
        "event_writes": len(inserts),
        "ids": ids,
      }
    )
  return out


def expected_calls() -> list[dict[str, Any]]:
  """The fixture's calls without their trailing undefined arguments, each IB in the trial balance's account order."""
  out = []
  for scenario in json.loads(FIXTURE.read_text(encoding="utf-8")):
    calls = []
    for name, _, *args in scenario["calls"]:
      if name == "createJournalEntry" and args[3]["source_type"] == "opening_balance":
        args[3]["lines"].sort(key=lambda line: line["account_number"])
      calls.append([name, *record_engine_call(args)])
    out.append({"name": scenario["name"], "calls": calls})
  return out


def named(runs: list[dict[str, Any]], name: str) -> dict[str, Any]:
  return next(r for r in runs if r["name"] == name)


async def terms(session: AsyncSession, run: dict[str, Any]) -> list[dict[str, Any]]:
  """The run's events, with its ids as the fixture's."""
  events: list[dict[str, Any]] = mapped(await events_of(session, event_ids(run)), run["ids"])
  return events


class TestYearEndCloseEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session)
    recorded = [{"name": r["name"], "calls": [[fn, *call] for fn, call in zip(r["functions"], r["calls"], strict=True)]} for r in runs]
    assert recorded == expected_calls()
    assert [r["event_writes"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session)
    for run, before in zip(shadow, off, strict=True):
      assert run["functions"] == before["functions"], run["name"]
      assert [without_event_links(call) for call in run["calls"]] == before["calls"], run["name"]
      links = [link for call in run["calls"] for link in event_links_of(call)]
      assert len(links) == len(run["calls"]), run["name"]
      for fn, link in zip(run["functions"], links, strict=True):
        assert UUID_RE.match(link["id"]), run["name"]
        assert (link["role"], link["onFailure"]) == ("reversal" if fn == "reverseEntry" else "produced", "log"), run["name"]
      # Every attempt records its event before the engine is called.
      ids = [link["id"] for link in links]
      assert [e["id"] for e in await events_of(session, ids)] == ids, run["name"]
      assert run["event_writes"] == len(run["calls"]), run["name"]
    # The refused split IB and its per-account retry: one event, recorded by both attempts.
    closing, *attempts = event_ids(named(shadow, SPLIT_REFUSED))
    assert len(attempts) == 2
    assert attempts[0] == attempts[1] != closing
    # The IB's link rides in its own options, beside replayDimensions.
    options = shadow[0]["calls"][1][-1]
    assert set(options) == {"replayDimensions", "businessEvent"}
    assert (options["replayDimensions"], options["businessEvent"]["role"]) == (True, "produced")

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session)
    assert [(r["functions"], r["calls"]) for r in refused] == [(r["functions"], r["calls"]) for r in off]
    assert [r["event_writes"] for r in refused] == [len(r["calls"]) for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session)
    closing, opening = await terms(session, runs[0])
    matches(
      closing,
      {
        "kind": "year_end.closing",
        "category": None,
        "occurred_on": "2025-12-31",
        "subject_type": "fiscal_period",
        "subject_id": CLOSING,
        "party_type": None,
        "currency": "SEK",
        "amount": 81000,
        "amount_sek": 81000,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert closing["mapping_version"].startswith("se.year-end-closing@")
    # The ingående balans opens the next year: no amount, it carries balances.
    matches(
      opening,
      {
        "kind": "ledger.opening_balance",
        "occurred_on": "2026-01-01",
        "subject_type": "fiscal_period",
        "subject_id": NEXT,
        "currency": None,
        "amount": None,
        "evidence": {"link_basis": "user_created"},
      },
    )
    assert opening["mapping_version"].startswith("se.opening-balance@")
    # Approved from a staged run_year_end: every event names the operation.
    staged = await terms(session, runs[1])
    assert len(staged) == 2
    for event in staged:
      matches(event, {"evidence": STAGED, "pending_operation_id": OPERATION})
    # The stornos of a failed close: system_derived, still naming the approval, dated the day.
    events = await terms(session, named(runs, CONTINUITY_FAILS))
    assert [(e["kind"], e["subject_id"]) for e in events] == [
      ("year_end.closing", CLOSING),
      ("ledger.opening_balance", NEXT),
      ("ledger.storno", NEXT),
      ("ledger.storno", CLOSING),
    ]
    for storno in events[2:]:
      matches(
        storno,
        {
          "occurred_on": today_iso_stockholm(),
          "amount": None,
          "mapping_version": None,
          "evidence": {"link_basis": "system_derived", "link_evidence": {"pending_operation_id": OPERATION}},
          "pending_operation_id": OPERATION,
        },
      )
    # A close whose door handed nothing down records no basis, and its storno is system_derived.
    assert [e["evidence"] for e in await terms(session, named(runs, NOT_ZEROED))] == [{}, {"link_basis": "system_derived"}]


@dataclass
class RevaluationClose:
  """One aktiebolag close whose step 2 posted a revaluation; every engine call and the återföring, in order."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  period_id: str
  next_id: str
  calls: list[tuple[str, str]]

  async def run(self) -> None:
    await year_end.execute_year_end_closing(self.session, self.company_id, self.user_id, self.period_id, lambda: {"linkBasis": USER_CREATED})


async def close_with_revaluation(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> RevaluationClose:
  install_year_end_fakes(monkeypatch)
  s, next_id = await books(session, "aktiebolag", closed=False)
  close = RevaluationClose(session, s.company_id, s.user_id, str(s.fiscal_period_id), next_id, [])
  create = engine.create_journal_entry

  async def execute_currency_revaluation(*_: Any, **__: Any) -> dict[str, Any]:
    preview = {"items": [], "lines": [], "closingRates": {}, "totalGain": 500, "totalLoss": 0, "netEffect": 500}
    return {"entry": {"id": REVALUATION}, "preview": preview}

  async def create_journal_entry(*args: Any, **kwargs: Any) -> Any:
    close.calls.append(("createJournalEntry", args[3]["source_type"]))
    return await create(*args, **kwargs)

  async def reverse_entry(*args: Any, **_: Any) -> dict[str, Any]:
    close.calls.append(("reverseEntry", args[3]))
    return {"id": "storno", "voucher_series": "A", "voucher_number": 2}

  async def nothing(*_: Any, **__: Any) -> None:
    return None

  monkeypatch.setenv("POSTING_EVENTS", "")
  monkeypatch.setattr(revaluation, "execute_currency_revaluation", execute_currency_revaluation)
  monkeypatch.setattr(year_end_service, "generate_result_appropriation", nothing)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  return close


class TestRevaluationTurnedBackOnTheNextYearsFirstDay:
  """accounted#58: the balansdag revaluation is turned back on the next year's first day."""

  async def test_turns_the_revaluation_back_into_the_next_year_before_the_closing_entry(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    close = await close_with_revaluation(monkeypatch, session)
    asked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def sync(*args: Any, **kwargs: Any) -> dict[str, Any]:
      close.calls.append(("syncCurrencyRevaluationReversals", args[3]))
      asked.append((args, kwargs))
      return {"posted": [], "stornoed": []}

    monkeypatch.setattr(revaluation, "sync_currency_revaluation_reversals", sync)
    await close.run()

    [(args, kwargs)] = asked
    assert args[0] is session
    assert [str(a) for a in args[1:4]] == [str(close.company_id), str(close.user_id), close.period_id]
    assert kwargs == {"link_basis": USER_CREATED}
    # The next year it books into is the one the close opens.
    matches(await args[4](), {"id": close.next_id, "period_start": "2026-01-01"})
    assert close.calls == [
      ("syncCurrencyRevaluationReversals", close.period_id),
      ("createJournalEntry", "year_end"),
      ("createJournalEntry", "opening_balance"),
    ]

  async def test_a_refused_aterforing_stornoes_the_revaluation_and_stops_before_the_closing_entry(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    close = await close_with_revaluation(monkeypatch, session)

    async def refused(*_: Any, **__: Any) -> None:
      raise RuntimeError("Bookkeeping is locked through 2026-02-28")

    monkeypatch.setattr(revaluation, "sync_currency_revaluation_reversals", refused)
    with pytest.raises(RuntimeError, match="locked through"):
      await close.run()
    assert close.calls == [("reverseEntry", REVALUATION)]
