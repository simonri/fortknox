"""Port of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.engine-input.test.ts (5 cases).

Posting port, step 2g: what post_kontantmetod_cutoff hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/kontantmetod_cutoff.engine-input.json, copied verbatim), which was taken before
the producer went through the port: one carry verifikat per invoice open at the year end (#3440, no vändning), the
storno of a carry that could not be linked, and the correction of a cash verifikat booked before the cut-off. Every
argument of create_journal_entry, reverse_entry and correct_entry is recorded, so an extra argument, a changed input or
a changed order of the calls fails here.

The TS mocked the ledger and the link RPC. Here every scenario has a company of its own, the cash verifikat and the
carries are real posted rows (the writer reads both back for the correction), record_kontantmetod_cutoff_link is
replaced in its module, and this run's ids are mapped to the fixture's. A business event's subject must be a UUID, which
the fixture's 'je-cash' is not, so the TS gave the cash verifikat a second id in the shadow and strict runs; a real row
has a UUID in every run, so that switch has no counterpart.
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import customer_invoice_underlag, engine, kontantmetod_cutoff, storno_service, supplier_invoice_underlag
from api.common.dates import today_iso_stockholm
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches
from api.tests.fixtures.engine_input import UNDEFINED, event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.fixtures.pg import Line, insert_fiscal_period, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Untyped: the plans are built from plain dicts.
cutoff: Any = kontantmetod_cutoff

FIXTURE = Path(__file__).parent / "fixtures" / "kontantmetod_cutoff.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-0000000c0001"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# What the staged executor hands down: the approval being committed.
STAGED = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}
EVIDENCE = {"evidence": STAGED, "pending_operation_id": OPERATION}

type LineInput = dict[str, Any]


def dr(account_number: str, amount: int, **extra: Any) -> LineInput:
  return {"account_number": account_number, "debit_amount": amount, "credit_amount": 0, **extra}


def cr(account_number: str, amount: int, **extra: Any) -> LineInput:
  return {"account_number": account_number, "debit_amount": 0, "credit_amount": amount, **extra}


def carry(side: str, invoice_id: str, reference: str, lines: list[LineInput], total: int, **over: Any) -> dict[str, Any]:
  """A KontantmetodCarryPlan's fields; the description is the module's own (kontantmetod_carry_description)."""
  return {
    "side": side,
    "invoice_id": invoice_id,
    "reference": reference,
    "credit_note": False,
    "mode": "full",
    "notes": f"Årsomföring kontantmetoden, BFL 5 kap 2 §, faktura {reference}",
    "lines": lines,
    "total": total,
    **over,
  }


# A customer invoice at 25 % and 12 %, as the registration builder books it.
CUSTOMER = carry(
  "customer",
  "inv-1",
  "F-10",
  [
    dr("1510", 13620, line_description="Kundfaktura F-10"),
    cr("3001", 10000),
    cr("3002", 1000),
    cr("2611", 2500, line_description="Utgående moms 25%"),
    cr("2621", 120, line_description="Utgående moms 12%"),
  ],
  13620,
)

# A kreditfaktura still unsettled at the year end: the registration mirrored.
CUSTOMER_CREDIT = carry("customer", "inv-2", "F-11", [cr("1510", 625), dr("3001", 500), dr("2611", 125)], 625, credit_note=True)

# A domestic supplier invoice: cost, ingående moms on 2641, the skuld on 2440.
SUPPLIER = carry(
  "supplier",
  "si-1",
  "L-1",
  [dr("4010", 2000), dr("2641", 500, line_description="Ingående moms 25% Leverantörsfaktura L-1"), cr("2440", 2500)],
  2500,
)

# An EU service bought under omvänd skattskyldighet: the self-assessed pair stays in the lines.
SUPPLIER_REVERSE_CHARGE = carry(
  "supplier",
  "si-2",
  "L-2",
  [dr("6540", 1000), cr("2440", 1000), dr("4535", 1000), cr("4598", 1000), dr("2645", 250), cr("2614", 250)],
  1000,
)

# A ROT invoice partly settled at the year end: lines the accountant wrote (manual_carries).
MANUAL = carry(
  "customer",
  "inv-3",
  "F-12",
  [dr("1510", 2500), dr("1513", 2500), cr("3001", 4000), cr("2611", 1000)],
  2500,
  mode="manual",
  notes="Manuell årsomföring kontantmetoden, BFL 5 kap 2 §, faktura F-12",
)

# The kontantmetod cash verifikat E of CUSTOMER, booked in the new year before the cut-off.
CASH_LINES = [dr("1930", 13620), cr("3001", 10000), cr("3002", 1000), cr("2611", 2500), cr("2621", 120)]
CASH_ENTRY_KEYS = ("id", "company_id", "status", "entry_date", "description", "lines")
PAID_BEFORE_POSTING = {
  "side": "customer",
  "invoice_id": "inv-1",
  "reference": "F-10",
  "entry_date": "2026-01-14",
  "payment_row_id": "pay-1",
  "payment_amount": 13620,
  "carry_entry_id": None,
}

LINKED: dict[str, Any] = {"ok": True}
ALREADY_LINKED: dict[str, Any] = {"ok": False, "code": "CUTOFF_INVOICE_ALREADY_LINKED"}

# `links`: what record_kontantmetod_cutoff_link answers, call by call (linked when the list runs out). `refuse_posting`:
# the invoice whose posting the engine refuses. `refuse_storno`: the compensating storno is refused too. `partial`: the
# scenario ends in KontantmetodCutoffPartialError.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "every invoice open at the year end carried by its own verifikat on period end, each linked",
    "plans": [CUSTOMER, CUSTOMER_CREDIT, SUPPLIER, SUPPLIER_REVERSE_CHARGE],
  },
  {"name": "a manual carry: the accountant's lines, posted and linked like any carry", "plans": [MANUAL]},
  {
    "name": "a carry linked meanwhile: stornoed on the year end, the next carry stands",
    "plans": [CUSTOMER, SUPPLIER],
    "links": [ALREADY_LINKED, LINKED],
  },
  {
    "name": "a carry neither linked nor stornoed: the run stops, naming what posted",
    "plans": [CUSTOMER, SUPPLIER, SUPPLIER_REVERSE_CHARGE],
    "links": [LINKED, ALREADY_LINKED],
    "refuse_storno": True,
    "partial": True,
  },
  {
    "name": "a carry refused by the engine mid-run: what posted stands and is reported",
    "plans": [CUSTOMER, SUPPLIER],
    "refuse_posting": SUPPLIER["reference"],
    "partial": True,
  },
  {
    "name": "a cash verifikat booked before the cut-off corrected after its carry, on its own date",
    "plans": [CUSTOMER],
    "paid_before_posting": [PAID_BEFORE_POSTING],
  },
]
CORRECTION_SCENARIO = SCENARIOS[-1]


def _camel(name: str) -> str:
  head, *rest = name.split("_")
  return head + "".join(part.capitalize() for part in rest)


def _record(args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[Any]:
  """The call in the TS's shape: a None positional is an absent argument, the keyword options one camelCase object."""
  options = {_camel(k): v for k, v in kwargs.items() if v is not None}
  return record_engine_call([UNDEFINED if a is None else a for a in args] + ([options] if options else []))


def _cash_entry_as_read(entry: dict[str, Any]) -> dict[str, Any]:
  """The loaded cash verifikat reduced to the fields the TS's mock row had."""
  lines = [{k: line[k] for k in ("account_number", "debit_amount", "credit_amount")} for line in entry["lines"]]
  return {**{k: entry[k] for k in CASH_ENTRY_KEYS}, "lines": lines}


def _with_fixture_ids(value: Any, ids: dict[str, str]) -> Any:
  recorded = json.dumps(value, ensure_ascii=False)
  for real, fixture in ids.items():
    recorded = recorded.replace(real, fixture)
  return json.loads(recorded)


async def refuse_event_kind(session: AsyncSession, kind: str) -> None:
  """From here on business_events refuses (42501) an event of this kind; an empty kind refuses none."""
  if await session.scalar(text("SELECT to_regproc('refuse_event_kind') IS NULL")):
    await session.execute(
      text("""
        CREATE FUNCTION refuse_event_kind() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.kind = current_setting('test.refuse_event_kind') THEN RAISE EXCEPTION 'refused' USING ERRCODE = '42501'; END IF;
          RETURN NEW;
        END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER refuse_event_kind BEFORE INSERT ON business_events FOR EACH ROW EXECUTE FUNCTION refuse_event_kind()"))
  await session.execute(text("SELECT set_config('test.refuse_event_kind', :kind, true)"), {"kind": kind})


async def run_scenario(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, scenario: dict[str, Any]) -> dict[str, Any]:
  """`calls` in order: ['createJournalEntry' | 'reverseEntry' | 'correctEntry', arity, ...args]; `event_writes`: the
  business_events inserts tried, the refused ones included; `result`: the writer's answer, None when it raised."""
  s = await seed_company(session)
  accounts = {line["account_number"] for plan in scenario["plans"] for line in plan["lines"]} | {line["account_number"] for line in CASH_LINES}
  await insert_accounts(session, s.company_id, s.user_id, *sorted(accounts))
  period = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  cash_entry = await insert_posted_journal_entry(
    session, s, voucher_number=1, entry_date=date(2026, 1, 14), description="Kontantbetalning F-10", lines=[Line(**line) for line in CASH_LINES]
  )
  ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(period): PERIOD, str(cash_entry): "je-cash"}
  descriptions = {p["reference"]: cutoff.kontantmetod_carry_description(p["side"], p["reference"], p["credit_note"]) for p in scenario["plans"]}
  calls: list[list[Any]] = []
  produced = [0]

  def next_entry(entry_id: UUID) -> dict[str, Any]:
    produced[0] += 1
    ids[str(entry_id)] = f"je-{produced[0]}"
    return {"id": str(entry_id), "voucher_series": "A", "voucher_number": produced[0]}

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append(["createJournalEntry", *_record(args, kwargs)])
    input_ = args[3]
    if input_["description"] == descriptions.get(scenario.get("refuse_posting", "")):
      raise ValueError("pg: posting refused")
    entry_id = await insert_posted_journal_entry(
      session,
      s,
      fiscal_period_id=period,
      voucher_number=produced[0] + 1,
      entry_date=date.fromisoformat(input_["entry_date"]),
      source_type="year_end",
      lines=[Line(**line) for line in input_["lines"]],
    )
    return {**next_entry(entry_id), "entry_date": input_["entry_date"]}

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append(["reverseEntry", *_record(args, kwargs)])
    if scenario.get("refuse_storno"):
      raise ValueError("pg: storno refused")
    return next_entry(uuid4())

  async def correct_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorded = {**kwargs, "preloaded_original": _cash_entry_as_read(kwargs["preloaded_original"])}
    # A posted row always holds its currency; the TS's cash lines had none, so the kept ledger currency is not recorded.
    lines = [{k: v for k, v in line.items() if (k, v) != ("currency", "SEK")} for line in args[4]]
    calls.append(["correctEntry", *_record((*args[:4], lines, *args[5:]), recorded)])
    return {"reversal": {"id": "je-storno-e"}, "corrected": {"id": "je-rattelse-e"}}

  links = list(scenario.get("links", []))

  async def record_link(*_: Any, **__: Any) -> dict[str, Any]:
    return links.pop(0) if links else LINKED

  async def no_anchor(*_: Any, **__: Any) -> None:
    """The carry's underlag anchoring (best effort, no verifikat) is pinned by its own tests."""

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(storno_service, "correct_entry", correct_entry)
  monkeypatch.setattr(cutoff, "record_kontantmetod_cutoff_link", record_link)
  for module, name in ((customer_invoice_underlag, "anchor_customer_invoice_document"), (supplier_invoice_underlag, "anchor_supplier_invoice_document")):
    monkeypatch.setattr(module, name, no_anchor)
    monkeypatch.setattr(cutoff, name, no_anchor, raising=False)

  async def post() -> Any:
    return await cutoff.post_kontantmetod_cutoff(
      session,
      s.company_id,
      s.user_id,
      fiscal_period_id=str(period),
      period_end="2025-12-31",
      plans=[cutoff.KontantmetodCarryPlan(**plan, description=descriptions[plan["reference"]]) for plan in scenario["plans"]],
      paid_before_posting=[cutoff.PaidBeforePosting(**item, entry_id=str(cash_entry)) for item in scenario.get("paid_before_posting", [])],
      posting=lambda: {"linkBasis": STAGED},
    )

  result = None
  with event_inserts((await session.connection()).sync_connection) as inserts:
    if scenario.get("partial"):
      with pytest.raises(cutoff.KontantmetodCutoffPartialError):
        await post()
    else:
      result = await post()
      assert len(result.posted) + len(result.compensated) == len(scenario["plans"]), scenario["name"]
  return {
    "name": scenario["name"],
    "calls": _with_fixture_ids([[fn, *as_recorded(call)] for fn, *call in calls], ids),
    "event_writes": len(inserts),
    "result": result,
    "period": str(period),
    "cash_entry": str(cash_entry),
  }


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[dict[str, Any]]:
  runs = []
  for scenario in SCENARIOS:
    run = await run_scenario(monkeypatch, session, scenario)
    if run["result"] is not None:
      assert len(run["result"].corrected) == len(scenario.get("paid_before_posting", [])), run["name"]
    runs.append(run)
  return runs


def links_of(run: dict[str, Any]) -> list[str]:
  return event_ids({"calls": [call for _, *call in run["calls"]]})


def correction_links(on_failure: str) -> list[tuple[str, str]]:
  return [("reversal", on_failure), ("correction", on_failure)]


class TestPostKontantmetodCutoffEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session)
    assert [{"name": r["name"], "calls": r["calls"]} for r in runs] == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [r["event_writes"] for r in runs] == [0 for _ in runs]

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session)
    for run, before in zip(shadow, off, strict=True):
      assert [fn for fn, *_ in run["calls"]] == [fn for fn, *_ in before["calls"]], run["name"]
      for (fn, *call), (_, *off_call) in zip(run["calls"], before["calls"], strict=True):
        assert without_event_links(call) == off_call, run["name"]
        links = event_links_of(call)
        # A correction goes through the port's correct_journal_entry: the storno's and the corrected verifikat's links.
        expected = correction_links("log") if fn == "correctEntry" else [("reversal" if fn == "reverseEntry" else "produced", "log")]
        assert [(link["role"], link["onFailure"]) for link in links] == expected, run["name"]
        assert all(UUID_RE.match(link["id"]) for link in links), run["name"]
      # One event per carry and per storno, two per correction.
      ids = links_of(run)
      assert len(set(ids)) == len(ids), run["name"]
      # A posting the engine refuses (each time the run's last) takes its event with it: the savepoint holds both (the TS
      # kept the event).
      refused = run["name"].startswith(("a carry neither linked nor stornoed", "a carry refused by the engine mid-run"))
      kept = ids[:-1] if refused else ids
      assert [e["id"] for e in await events_of(session, kept)] == kept, run["name"]
      assert len(await events_of(session, ids)) == len(kept), run["name"]
      assert run["event_writes"] == len(ids), run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session)
    assert [r["calls"] for r in refused] == [r["calls"] for r in off]
    assert [r["event_writes"] for r in refused] == [sum(2 if fn == "correctEntry" else 1 for fn, *_ in r["calls"]) for r in off]

  async def test_with_posting_events_strict_a_refused_correction_event_stops_the_correction_before_correct_entry_drafts_anything(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    # Either event refused: both are recorded before the storno is drafted, so correct_entry never runs and no voucher
    # number is drawn for the rättelse.
    for kind in ("ledger.storno", "ledger.correction"):
      await refuse_event_kind(session, kind)
      run = await run_scenario(monkeypatch, session, CORRECTION_SCENARIO)
      assert [fn for fn, *_ in run["calls"]] == ["createJournalEntry"], kind
      # The carry stands, linked; the correction is reported failed, so readiness keeps it and a re-run retries.
      result = run["result"]
      assert [p.invoice_id for p in result.posted] == ["inv-1"], kind
      assert result.corrected == [], kind
      assert [(f.side, f.invoice_id, f.entry_id, f.code) for f in result.correction_failed] == [
        ("customer", "inv-1", run["cash_entry"], "BOOKKEEPING_DATABASE_ERROR")
      ], kind
    # Strict with nothing refused: correct_entry gets both links, from strict ('abort').
    await refuse_event_kind(session, "")
    passed = await run_scenario(monkeypatch, session, CORRECTION_SCENARIO)
    [links] = [event_links_of(call) for fn, *call in passed["calls"] if fn == "correctEntry"]
    assert [(link["role"], link["onFailure"]) for link in links] == correction_links("abort")
    assert all(UUID_RE.match(link["id"]) for link in links)

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session)
    events = [await events_of(session, links_of(run)) for run in runs]
    customer, credit, supplier, reverse_charge = events[0]
    # One year_end.closing per invoice carried, on the year's last day: the 1510 leg and the utgående moms per treatment
    # the carry books.
    matches(
      customer,
      {
        "kind": "year_end.closing",
        "category": None,
        "occurred_on": "2025-12-31",
        "subject_type": "fiscal_period",
        "subject_id": runs[0]["period"],
        "party_type": None,
        "currency": "SEK",
        "amount": 13620,
        "amount_sek": 13620,
        "tax_amounts": [
          {"tax": "vat", "treatment": "standard_25", "amount_sek": 2500},
          {"tax": "vat", "treatment": "reduced_12", "amount_sek": 120},
        ],
        "jurisdiction": "SE",
        **EVIDENCE,
      },
    )
    assert customer["mapping_version"].startswith("se.kontantmetod-cutoff@")
    # A kreditfaktura's carry states the moms it takes back, as a magnitude.
    matches(credit, {"amount": 625, "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 125}]})
    # A supplier carry: the skuld, its ingående moms with no treatment; a reverse-charge pair states none.
    matches(supplier, {"amount": 2500, "tax_amounts": [{"tax": "vat", "treatment": None, "amount_sek": 500}]})
    matches(reverse_charge, {"amount": 1000, "tax_amounts": []})
    # No vändning: nothing is dated the next year's first day.
    assert [e for run_events in events for e in run_events if e["occurred_on"] == "2026-01-01"] == []

    # A manual carry's lines are the accountant's: no rule version.
    [manual] = events[1]
    matches(
      manual,
      {
        "kind": "year_end.closing",
        "amount": 2500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 1000}],
        "mapping_version": None,
      },
    )

    # A storno the writer makes of its own carry: system_derived, naming the approval, dated the day.
    today = today_iso_stockholm()
    stornos = [(run["period"], e) for run, run_events in zip(runs[:5], events[:5], strict=True) for e in run_events if e["kind"] == "ledger.storno"]
    assert len(stornos) == 1  # the refused storno's event went with it (the TS kept both)
    for period, storno in stornos:
      matches(
        storno,
        {
          "occurred_on": today,
          "subject_type": "fiscal_period",
          "subject_id": period,
          "amount": None,
          "currency": None,
          "mapping_version": None,
          "evidence": {"link_basis": "system_derived", "link_evidence": {"pending_operation_id": OPERATION}},
          "pending_operation_id": OPERATION,
        },
      )

    # The correction of E: the carry's event, then the rättelse's two, both of E (the verifikat corrected), dated the
    # day, with the door's basis; the corrected verifikat's lines are the cut-off rule's, so it names its version.
    assert [e["kind"] for e in events[5]] == ["year_end.closing", "ledger.storno", "ledger.correction"]
    carry_event, storno_of_e, correction_of_e = events[5]
    matches(carry_event, {"subject_type": "fiscal_period", "subject_id": runs[5]["period"]})
    for event in (storno_of_e, correction_of_e):
      matches(
        event,
        {
          "category": None,
          "occurred_on": today,
          "subject_type": "journal_entry",
          "subject_id": runs[5]["cash_entry"],
          "party_type": None,
          "currency": None,
          "amount": None,
          "tax_amounts": [],
          "jurisdiction": "SE",
          **EVIDENCE,
        },
      )
    assert storno_of_e["mapping_version"] is None
    assert correction_of_e["mapping_version"].startswith("se.kontantmetod-cutoff@")
