"""Port of src/lib/bookkeeping/__tests__/transaction-entries.engine-input.test.ts (3 cases).

Posting port, step 1: what create_transaction_journal_entry hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/transaction_entries.engine-input.json, copied verbatim), taken before the pilot
went through the port. Every argument is recorded, an absent one as '<undefined>'; the trailing absent ones (the
adapter always passes createJournalEntry's commitMethod and rubricVersion positions) are dropped on both sides. The
earliest period and the cash account are read from real rows, recorded under the fixture's ids.

The scenarios run with the business event context the doors pass, as the options createTransactionJournalEntry takes
after the notes at f55bc8614 (a dict with the TS's keys, passed positionally). That argument is bookkeeping.delta.22's
transaction-entries.ts, so the first case is behind the pin until it lands; without it every scenario but the rubric
version's already matches the fixture. The other two run POSTING_EVENTS shadow; the posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import engine, transaction_entries
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call
from api.tests.fixtures.pg import Seeded, insert_cash_account, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "transaction_entries.engine-input.json"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/transaction-entries.ts", "the rubric version and the business event context as options")


def mapping(**overrides: Any) -> dict[str, Any]:
  return {
    "rule": None,
    "debit_account": "5420",
    "credit_account": "1930",
    "risk_level": "LOW",
    "confidence": 1,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [],
    "description": "Mapping",
    **overrides,
  }


def moms(account: str, debit: float, credit: float, description: str, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "description": description, **extra}


# `category`: what the door passes in the business event context. `no_period`: findFiscalPeriod answers None, which
# drives the pre-FY clamp onto the company's real first period.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "SEK purchase with ingående moms",
    "transaction": make_transaction(id="tx-purchase", amount=-1250, description="Programvarulicens", date="2026-03-14"),
    "category": "expense_software",
    "mapping": mapping(debit_account="5420", vat_lines=[moms("2641", 250, 0, "Ingående moms 25%")]),
  },
  {
    "name": "SEK sale with utgående moms",
    "transaction": make_transaction(id="tx-sale", amount=10000, description="Konsultuppdrag", date="2026-03-20"),
    "category": "income_services",
    "mapping": mapping(debit_account="1930", credit_account="3001", vat_lines=[moms("2611", 0, 2000, "Utgående moms 25%")]),
  },
  {
    "name": "private withdrawal",
    "transaction": make_transaction(id="tx-private", amount=-500, description="Privat", date="2026-04-02"),
    "category": "private",
    "mapping": mapping(debit_account="2893", default_private=True),
  },
  {
    "name": "multi-line pattern with a dimensions bag",
    "transaction": make_transaction(id="tx-pattern", amount=-1000, description="Mönster", date="2026-04-05"),
    "mapping": mapping(
      debit_account="5410",
      all_lines_complete=True,
      dimensions={"6": "P001"},
      vat_lines=[moms("5410", 800, 0, "Förbrukning", business_line=True), moms("2641", 200, 0, "Ingående moms 25%")],
    ),
  },
  {
    "name": "foreign currency purchase",
    "transaction": make_transaction(
      id="tx-eur", amount=-100, currency="EUR", amount_sek=-1150.25, exchange_rate=11.5025, description="Hotel Berlin", date="2026-05-12"
    ),
    "mapping": mapping(debit_account="5890"),
  },
  {
    "name": "audit note and rubric version",
    "transaction": make_transaction(id="tx-note", amount=-640, description="Restaurang Lunch", date="2026-06-03"),
    "mapping": mapping(debit_account="6071"),
    "notes": "Deltagare: kund A och B. Syfte: projektmöte",
    "options": {"rubricVersion": "bank-proposals.1+abc123def456"},
  },
  {
    "name": "pre-FY clamp onto the first day of the first fiscal year",
    "transaction": make_transaction(id="tx-prefy", amount=-45, description="Bankavgift", date="2025-12-20"),
    "category": "expense_bank_fees",
    "mapping": mapping(debit_account="6570"),
    "no_period": True,
  },
  {
    "name": "bank account with its own verifikationsserie",
    "transaction": make_transaction(id="tx-series", amount=-300, description="Kort", date="2026-07-01", cash_account_id="cash-1"),
    "mapping": mapping(debit_account="5410", credit_account="1931"),
  },
]


def uuid_for(index: int) -> str:
  """A stable UUID per scenario, for the runs whose events must pass the port's checks."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  """A company whose first fiscal year is 2026."""
  return await seed_company(session)


@pytest_asyncio.fixture
async def cash_account(session: AsyncSession, seeded: Seeded) -> str:
  """A bank account with its own verifikationsserie, B."""
  account_id = await insert_cash_account(session, seeded.company_id, "1931")
  await session.execute(text("UPDATE cash_accounts SET voucher_series = 'B' WHERE id = :id"), {"id": account_id})
  return str(account_id)


def _with_fixture_ids(value: Any, ids: dict[str, str]) -> Any:
  if isinstance(value, dict):
    return {k: _with_fixture_ids(v, ids) for k, v in value.items()}
  if isinstance(value, list):
    return [_with_fixture_ids(v, ids) for v in value]
  return ids.get(value, value) if isinstance(value, str) else value


async def run_scenarios(
  monkeypatch: pytest.MonkeyPatch, session: AsyncSession, seeded: Seeded, cash_account: str, *, uuid_ids: bool = False
) -> list[dict[str, Any]]:
  fake_invoice_owner_stubs(monkeypatch)
  ids = {str(seeded.company_id): "company-1", str(seeded.user_id): "user-1", str(seeded.fiscal_period_id): "period-first", cash_account: "cash-1"}
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    calls: list[list[Any]] = []

    async def find_fiscal_period(*_: Any, _no_period: bool = bool(scenario.get("no_period"))) -> str | None:
      return None if _no_period else "period-1"

    async def create_journal_entry(*args: Any, _calls: list[list[Any]] = calls, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([*args, *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}", **args[3]}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    transaction = dict(scenario["transaction"])
    if uuid_ids:
      transaction["id"] = uuid_for(index)
    if transaction["cash_account_id"]:
      transaction["cash_account_id"] = cash_account
    with event_inserts((await session.connection()).sync_connection) as inserts:
      # The context the categorize door passes (lib/transactions/categorize-core.ts).
      await transaction_entries.create_transaction_journal_entry(
        session,
        seeded.company_id,
        seeded.user_id,
        transaction,
        scenario["mapping"],
        scenario.get("notes"),
        {
          **scenario.get("options", {}),
          "businessEvent": {
            "category": scenario.get("category"),
            "source": "category",
            "linkBasis": {"link_basis": "user_created", "link_evidence": None},
          },
        },
      )
    out.append(
      {
        "name": scenario["name"],
        "calls": [_with_fixture_ids(as_recorded(record_engine_call(c)), ids) for c in calls],
        "eventInserts": len(inserts),
      }
    )
  return out


class TestCreateTransactionJournalEntryEngineInput:
  @ENTRIES_HEAD
  async def test_hands_the_engine_exactly_what_main_handed_it(
    self, session: AsyncSession, seeded: Seeded, cash_account: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session, seeded, cash_account)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]]} for r in runs]
    expected = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]]} for r in json.loads(FIXTURE.read_text(encoding="utf-8"))]
    assert recorded == expected
    # Off writes nothing but the verifikat.
    assert [r["eventInserts"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_six_arguments_plus_only_the_event_link(
    self, session: AsyncSession, seeded: Seeded, cash_account: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded, cash_account, uuid_ids=True)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session, seeded, cash_account, uuid_ids=True)
    for run, before in zip(shadow, off, strict=True):
      assert len(run["calls"]) == 1, run["name"]
      call, before_call = run["calls"][0], before["calls"][0]
      assert call[0] == 7, run["name"]
      # The six positions; the off call's trailing undefined ones may be left out (record_engine_call).
      assert trim_trailing_undefined([6, *call[1:7]]) == trim_trailing_undefined(before_call), run["name"]
      events = await events_of(session, event_ids(run))
      assert len(events) == 1, run["name"]
      assert run["eventInserts"] == 1, run["name"]
      assert UUID_RE.match(events[0]["id"]), run["name"]
      assert call[7] == {"businessEvent": {"id": events[0]["id"], "role": "produced", "onFailure": "log"}}, run["name"]
      assert event_links_of(call) == [call[7]["businessEvent"]], run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms_for_each_scenario(
    self, session: AsyncSession, seeded: Seeded, cash_account: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session, seeded, cash_account, uuid_ids=True)
    events = {r["name"]: (await events_of(session, event_ids(r)))[0] for r in runs}

    purchase = events["SEK purchase with ingående moms"]
    matches(
      purchase,
      {
        "kind": "bank.categorized",
        "category": "expense.software",
        "occurred_on": "2026-03-14",
        "subject_type": "transaction",
        "subject_id": uuid_for(0),
        "currency": "SEK",
        "amount": 1250,
        "amount_sek": 1250,
        "tax_amounts": [{"tax": "vat", "treatment": None, "amount_sek": 250}],
        "evidence": {"direction": "out", "link_basis": "user_created"},
        "party_type": None,
        "party_id": None,
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    receipt = await session.execute(text("SELECT receipt_id FROM business_events WHERE id::text = :id"), {"id": purchase["id"]})
    assert receipt.scalar_one() is None
    assert re.match(r"^se\.category-mapping@", purchase["mapping_version"])
    matches(
      events["SEK sale with utgående moms"],
      {"category": "income.services", "tax_amounts": [{"tax": "vat", "amount_sek": 2000}], "evidence": {"direction": "in"}},
    )
    matches(events["private withdrawal"], {"category": "owner.transfer", "tax_amounts": []})
    matches(events["multi-line pattern with a dimensions bag"], {"category": None, "tax_amounts": []})
    matches(events["foreign currency purchase"], {"currency": "EUR", "amount": 100, "amount_sek": 1150.25})
    assert events["audit note and rubric version"]["mapping_version"] == "se.category-mapping@bank-proposals.1+abc123def456"
    # The business act's own date, not the clamped verifikat date.
    matches(
      events["pre-FY clamp onto the first day of the first fiscal year"],
      {"occurred_on": "2025-12-20", "category": "expense.bank_fees"},
    )
