"""bookkeeping.api.06's early port of lib/bookkeeping/rot-rut-entries.ts against Accounted, recorded by
docs/port/tools/parity/record_bookkeeping_rot_rut_entries.py: api.bookkeeping.rot_rut_entries'
create_rot_rut_payout_set_entry, create_rot_rut_payout_entry, create_rot_rut_reclaim_entry and
create_migrated_deduction_entry.

The oracle replaces the engine the way the Accounted tests mock it, so does this test: find_fiscal_period answers the
case's recorded fiscal period id (None = no open period) and records the date asked for, create_journal_entry returns
the CreateJournalEntryInput it was handed, and the primary bank account is 1930 (a company with no cash accounts). Each
case compares {periodDate, input}; a refusal must raise with the TS's message (assert_parity only checks that it raises,
so _assert_messages compares the text, number digits included).
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import pytest
from api.bookkeeping import engine, settlement_account
from api.bookkeeping.rot_rut_entries import (
  create_migrated_deduction_entry,
  create_rot_rut_payout_entry,
  create_rot_rut_payout_set_entry,
  create_rot_rut_reclaim_entry,
)

Builder = Callable[[Any, str, str, Mapping[str, Any]], Awaitable[dict[str, Any]]]


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"fiscal_period_id": None, "period_date": None}

  async def find_fiscal_period(_session: Any, _company_id: Any, date: str) -> str | None:
    state["period_date"] = date
    return state["fiscal_period_id"]

  async def create_journal_entry(_session: Any, _company_id: Any, _user_id: Any, input_: dict[str, Any], *_: Any) -> dict[str, Any]:
    return input_

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)

  async def resolve_primary_bank_account(*_: Any) -> str:
    return "1930"

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(settlement_account, "resolve_primary_bank_account", resolve_primary_bank_account)
  return state


def _oracle(builder: Builder, state: dict[str, Any]) -> Callable[[str | None, Mapping[str, Any]], dict[str, Any]]:
  def call(fiscal_period_id: str | None, params: Mapping[str, Any]) -> dict[str, Any]:
    state["fiscal_period_id"] = fiscal_period_id
    state["period_date"] = None
    input_ = asyncio.run(builder(None, "company-1", "user-1", params))
    return {"periodDate": state["period_date"], "input": input_}

  return call


def _assert_messages(call: Callable[..., Any], fixture: Any) -> None:
  # By class name: pytest loads tests/parity/conftest.py under its own module name, so its Throws is not importable.
  refusals = [case for case in fixture.cases if type(case.result).__name__ == "Throws"]
  assert refusals
  wrong = []
  for case in refusals:
    try:
      call(*case.args)
    except Exception as exc:  # the port raises ValueError, the TS a plain Error: the text is what counts
      if str(exc) != case.result.message:
        wrong.append(f"{case.args!r}: expected {case.result.message!r}, got {str(exc)!r}")
    else:
      wrong.append(f"{case.args!r}: expected a raise ({case.result.message!r})")
  assert not wrong, f"{len(wrong)} of {len(refusals)} refusals differ:\n" + "\n".join(wrong[:20])


def _check(builder: Builder, state: dict[str, Any], fixture: Any, assert_parity: Any) -> None:
  call = _oracle(builder, state)
  assert_parity(call, fixture)
  _assert_messages(call, fixture)


def test_rot_rut_payout_set_entry_matches_ts(captured, parity_fixture, assert_parity) -> None:
  _check(create_rot_rut_payout_set_entry, captured, parity_fixture("bookkeeping/rot_rut_payout_set_entry.expected.json.gz"), assert_parity)


def test_rot_rut_payout_entry_matches_ts(captured, parity_fixture, assert_parity) -> None:
  _check(create_rot_rut_payout_entry, captured, parity_fixture("bookkeeping/rot_rut_payout_entry.expected.json.gz"), assert_parity)


def test_rot_rut_reclaim_entry_matches_ts(captured, parity_fixture, assert_parity) -> None:
  _check(create_rot_rut_reclaim_entry, captured, parity_fixture("bookkeeping/rot_rut_reclaim_entry.expected.json.gz"), assert_parity)


def test_rot_rut_payout_with_recognition_matches_ts(captured, parity_fixture, assert_parity) -> None:
  _check(create_rot_rut_payout_set_entry, captured, parity_fixture("bookkeeping/rot_rut_payout_recognition.expected.json.gz"), assert_parity)


def test_migrated_deduction_entry_matches_ts(captured, parity_fixture, assert_parity) -> None:
  _check(create_migrated_deduction_entry, captured, parity_fixture("bookkeeping/rot_rut_migrated_deduction.expected.json.gz"), assert_parity)
