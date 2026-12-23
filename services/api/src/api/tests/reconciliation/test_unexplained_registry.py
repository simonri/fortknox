"""The unexplained queue through its registry (checks.test.ts "the queue", refusals.test.ts), over unexplained_world.py:
the order and the handles of the queue, what the caller sent wrong, and a failed read, which is a refusal and never a
zero, never ok and never the end of the queue. What each check answers on each scenario is compared with Accounted's in
test_db_parity_unexplained_checks.py."""

import re
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from api.common.errors import get_error_entry
from api.reconciliation.unexplained import (
  CHECK_DEFINITIONS,
  CHECK_IDS,
  UnexplainedAnswer,
  UnexplainedCheck,
  UnexplainedExplanation,
  UnexplainedRefusal,
  explain_unexplained,
  get_unexplained_check,
  list_unexplained,
  registry,
)
from api.reconciliation.unexplained.checks import unbooked_bank
from api.reconciliation.unexplained.checks.unbooked_bank import booking_deadline, overdue_cutoff
from api.reconciliation.unexplained.checks.vat_settlement import VAT_DECLARED_NOT_SETTLED
from api.reports import general_ledger, vat_settlement, vat_settlement_match
from api.reports.period_dates import format_period_label
from api.reports.vat_settlement_match import SettlementVerifikat, late_settlement_lookup_end
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import failing_statements
from api.tests.reconciliation.test_unexplained_checks import DENIED, TIMEOUT, failing, session_works
from api.tests.reconciliation.unexplained_world import CA_1930, CA_1940, CO, TODAY, answer_reports, insert_world
from api.vat import service as vat
from sqlalchemy.ext.asyncio import AsyncSession

Q2 = {"period_type": "quarterly", "year": 2026, "period": 2}


async def check(session: AsyncSession, check_id: str) -> UnexplainedCheck:
  outcome = await get_unexplained_check(session, CO, check_id, today=TODAY)
  assert isinstance(outcome, UnexplainedAnswer)
  return outcome.data


async def explanation(session: AsyncSession, check_id: str, params: Any = None, **page: int) -> UnexplainedExplanation:
  outcome = await explain_unexplained(session, CO, check_id, params or {}, today=TODAY, **page)
  assert isinstance(outcome, UnexplainedAnswer)
  return outcome.data


async def refusal(session: AsyncSession, check_id: str, params: Any = None) -> UnexplainedRefusal:
  outcome = await explain_unexplained(session, CO, check_id, params or {}, today=TODAY)
  assert isinstance(outcome, UnexplainedRefusal)
  entry = get_error_entry(outcome.code)
  assert entry is not None
  assert entry.thrown_message_sv is True
  assert len(outcome.message_sv) > 10
  return outcome


@pytest.mark.asyncio
class TestTheQueue:
  async def test_lists_unexplained_first_then_cannot_check_then_ok_with_an_explain_handle_on_every_row(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)

    queue = await list_unexplained(session, CO, today=TODAY)

    assert [r["status"] for r in queue["items"]] == ["unexplained"] * 2 + ["cannot_check"] * 2 + ["ok"] * 4
    assert queue["counts"] == {"unexplained": 2, "cannot_check": 2, "ok": 4}
    # The AR gap (3 000) before the unsettled Q2 moms (1 150).
    assert [(r["check_id"], r["difference"]) for r in queue["items"][:2]] == [("receivables_vs_ledger", 3000), ("vat_declared_not_settled", 1150)]
    for row in queue["items"]:
      assert row["explain"]["tool"] == "gnubok_explain_unexplained"
      assert row["explain"]["v1_path"].startswith(f"/api/v1/companies/{CO}/unexplained/{row['check_id']}/explain")
      assert (row["next"] is None) == (row["status"] != "unexplained")
      assert not re.search("[\u2013\u2014]", row["summary_sv"])
    assert queue["items"][1]["explain"]["v1_path"].endswith("/explain?period_type=quarterly&year=2026&period=2")

  async def test_says_how_many_rows_it_left_out(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(registry, "MAX_LIST_ROWS", 3)
    queue = await list_unexplained(session, CO, today=TODAY)
    assert (len(queue["items"]), queue["truncated"], sum(queue["counts"].values())) == (3, 5, 8)

  async def test_counts_come_after_money_whatever_their_size(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session, "overdue_bank_rows")
    answer_reports(monkeypatch, "overdue_bank_rows")
    queue = await list_unexplained(session, CO, today=TODAY, checks=["unbooked_bank_lines_overdue", "vat_declared_not_settled"])
    unexplained = [(r["check_id"], r["difference"]) for r in queue["items"] if r["status"] == "unexplained"]
    assert unexplained == [("vat_declared_not_settled", 1150), ("unbooked_bank_lines_overdue", 2)]

  async def test_keeps_running_when_one_check_fails_and_counts_the_failure_as_cannot_check(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(vat, "list_vat_filings", failing(session, "relation does not exist", "42P01"))

    queue = await list_unexplained(session, CO, today=TODAY)

    [row] = [r for r in queue["items"] if r["check_id"] == "vat_declared_not_settled"]
    assert (row["status"], row["refusal_code"], row["difference"], row["subject"]) == ("cannot_check", "SOURCE_FAILED", None, {"kind": "company"})
    assert [r["status"] for r in queue["items"] if r["check_id"] == "receivables_vs_ledger"] == ["unexplained"]

  async def test_a_failure_past_a_checks_own_guards_is_a_cannot_check(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    broken = replace(VAT_DECLARED_NOT_SETTLED, run=failing(session, *DENIED))
    monkeypatch.setitem(registry._BY_ID, broken.id, broken)

    data = await check(session, "vat_declared_not_settled")

    assert data["status"] == "cannot_check"
    [result] = data["results"]
    assert result["refusal"] is not None
    assert result["refusal"]["details"] == {"report": "Deklarerad moms som inte förts till redovisningskontot"}
    assert await session_works(session)


@pytest.mark.asyncio
class TestAnUnreadableSource:
  @pytest.mark.parametrize(("error", "retryable"), [(DENIED, False), (TIMEOUT, True)])
  async def test_the_unbooked_count(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: tuple[str, str], retryable: bool) -> None:
    await insert_world(session, "overdue_bank_rows")
    answer_reports(monkeypatch, "overdue_bank_rows")

    async with failing_statements(session, r"SELECT count\(\*\) FROM (transactions|open_bank_rows)", *error):
      [result] = (await check(session, "unbooked_bank_lines_overdue"))["results"]

    assert (result["status"], result["difference"]) == ("cannot_check", None)
    assert result["refusal"] is not None
    assert (result["refusal"]["code"], result["refusal"]["retryable"]) == ("SOURCE_FAILED", retryable)
    assert result["summary_sv"] == result["refusal"]["message_sv"]
    assert [s["amount"] for s in result["sides"]] == [None]
    assert await session_works(session)

  async def test_a_period_whose_proposal_fails_leaves_the_others_checked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    recorded, fail = vat_settlement.build_vat_settlement_proposal, failing(session, *TIMEOUT)

    async def q2_fails(session_: Any, company_id: Any, period_type: Any, year: int, period: int) -> Any:
      return await (fail if period == 2 else recorded)(session_, company_id, period_type, year, period)

    monkeypatch.setattr(vat_settlement, "build_vat_settlement_proposal", q2_fails)

    data = await check(session, "vat_declared_not_settled")

    assert [r["status"] for r in data["results"]] == ["cannot_check", "ok"]
    q2 = data["results"][0]
    assert q2["refusal"] is not None
    assert (q2["refusal"]["code"], q2["refusal"]["details"]) == ("SOURCE_FAILED", {"report": "Momsredovisningens förslag"})
    assert (q2["subject"]["label"], q2["subject"]["start"], q2["subject"]["end"], q2["as_of"]) == ("Kvartal 2 2026", "2026-04-01", "2026-06-30", "2026-06-30")

  async def test_a_period_is_not_called_unsettled_when_the_verifikat_after_it_cannot_be_read(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(vat_settlement_match, "settlements_dated", failing(session, *TIMEOUT))

    q2 = (await check(session, "vat_declared_not_settled"))["results"][0]

    assert (q2["status"], q2["difference"]) == ("cannot_check", None)
    assert q2["refusal"] is not None
    assert q2["refusal"]["details"] == {"report": "Verifikat efter perioden"}

  async def test_an_explanation_that_cannot_be_read_keeps_the_difference(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(general_ledger, "generate_general_ledger", failing(session, *TIMEOUT))

    e = await explanation(session, "receivables_vs_ledger")

    assert (e["status"], e["difference"], e["parts"], e["items"]["total"], e["residual"], e["reconciles"]) == ("unexplained", 3000, [], 0, None, False)
    assert e["refusal"] is not None
    assert (e["refusal"]["code"], e["refusal"]["retryable"]) == ("SOURCE_FAILED", True)
    assert e["refusal"]["details"] == {"report": "Kundreskontran mot bokförda kundfordringar, förklaringen"}
    assert e["note"] == "The difference was computed, but the items behind it could not be read."
    assert await session_works(session)


@pytest.mark.asyncio
class TestWhatTheCallerSentWrong:
  async def test_an_unknown_check_lists_the_valid_ids(self, session: AsyncSession) -> None:
    outcome = await get_unexplained_check(session, CO, "bank", today=TODAY)
    assert isinstance(outcome, UnexplainedRefusal)
    assert (outcome.code, outcome.details) == ("UNEXPLAINED_CHECK_NOT_FOUND", {"check_id": "bank", "valid": list(CHECK_IDS)})
    assert outcome.message_sv == f'Kontrollen "bank" finns inte. Giltiga kontroller: {", ".join(CHECK_IDS)}.'
    assert (await refusal(session, "bank")).code == "UNEXPLAINED_CHECK_NOT_FOUND"

  async def test_a_subject_parameter_the_check_does_not_take_is_refused_not_ignored(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)

    r = await refusal(session, "receivables_vs_ledger", {"cash_account_id": CA_1930})
    assert (r.code, r.details["refused"]) == ("UNEXPLAINED_PARAMETER_NOT_ACCEPTED", ["cash_account_id"])
    assert r.message_sv == "Kundreskontran mot bokförda kundfordringar tar inte cash_account_id. Kontrollen gäller hela bolaget."

    r = await refusal(session, "vat_declared_not_settled", {"cash_account_id": CA_1930, **Q2})
    assert r.details == {"check_id": "vat_declared_not_settled", "refused": ["cash_account_id"], "accepted": ["period_type", "year", "period"]}
    assert r.message_sv.endswith(" tar inte cash_account_id. Giltiga parametrar: period_type, year, period.")

  async def test_a_check_with_several_results_asks_which_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    r = await refusal(session, "bank_balance_vs_bank")
    assert r.code == "UNEXPLAINED_SUBJECT_REQUIRED"
    assert r.details["subjects"] == [{"cash_account_id": CA_1930}, {"cash_account_id": CA_1940}]
    assert r.message_sv.endswith(" har flera resultat: ange cash_account_id för det som ska förklaras.")

  @pytest.mark.parametrize("params", [{**Q2, "period": 3}, {"year": 2026}])
  async def test_a_subject_the_check_has_no_result_for(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, params: dict[str, Any]) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    r = await refusal(session, "vat_declared_not_settled", params)
    assert r.code == "UNEXPLAINED_SUBJECT_NOT_FOUND"
    assert r.details["subjects"] == [Q2, {**Q2, "period": 1}]
    assert r.message_sv.endswith(f" har inget resultat för {', '.join(f'{k}={v}' for k, v in params.items())}.")

  async def test_a_company_wide_refusal_does_not_answer_for_a_named_subject(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session, "no_bank_account")
    answer_reports(monkeypatch, "no_bank_account")
    r = await refusal(session, "bank_balance_vs_bank", {"cash_account_id": CA_1930})
    assert (r.code, r.details["subjects"]) == ("UNEXPLAINED_SUBJECT_NOT_FOUND", [])

  async def test_explaining_a_cannot_check_result_answers_its_refusal_not_an_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session, "cash_method")
    answer_reports(monkeypatch, "cash_method")
    e = await explanation(session, "receivables_vs_ledger")
    assert e["refusal"] is not None
    assert (e["status"], e["refusal"]["code"], e["parts"], e["items"]["total"], e["next_action"]) == ("cannot_check", "CASH_METHOD", [], 0, None)


@pytest.mark.asyncio
class TestThePage:
  @pytest.mark.parametrize(
    ("page", "listed", "offset", "next_offset"),
    [({}, 2, 0, None), ({"limit": 0}, 1, 0, 1), ({"limit": 1, "offset": 1}, 1, 1, None), ({"offset": -5}, 2, 0, None), ({"offset": 9}, 0, 9, None)],
  )
  async def test_is_clamped(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, page: dict[str, int], listed: int, offset: int, next_offset: int | None
  ) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    items = (await explanation(session, "vat_declared_not_settled", Q2, **page))["items"]
    assert (len(items["list"]), items["total"], items["offset"], items["next_offset"]) == (listed, 2, offset, next_offset)

  async def test_never_exceeds_the_largest_page(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(registry, "MAX_ITEM_LIMIT", 1)
    items = (await explanation(session, "vat_declared_not_settled", Q2, limit=1000))["items"]
    assert (len(items["list"]), items["next_offset"]) == (1, 1)


@pytest.mark.asyncio
class TestThePossibleLateSettlements:
  async def test_name_neither_another_declared_periods_nor_one_that_clears_the_period_exactly(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """One that clears the period and still is not its own is another period's (the proposal's judgement); one a declared
    period lists is that period's, whatever its amounts."""
    await insert_world(session)
    answer_reports(monkeypatch)
    q1 = await vat_settlement.build_vat_settlement_proposal(session, CO, "quarterly", 2026, 1)

    def dated(entry_id: str, label: str, net: int) -> SettlementVerifikat:
      return {
        "journal_entry_id": entry_id,
        "entry_date": "2026-08-12",
        "status": "posted",
        "source_type": "manual",
        "voucher_series": "A",
        "voucher_number": int(label[1:3]),
        "label": label,
        "cleared": Decimal(net),
        "net": Decimal(net),
        "via": "net_account",
      }

    exact, other = "e0000000-0000-4000-8000-000000000901", "e0000000-0000-4000-8000-000000000902"
    late = [dated(exact, "A70 Moms", 1150), dated(q1["existing_entries"][0]["id"], "A71 Moms", 7), dated(other, "A72 Moms", 7)]
    monkeypatch.setattr(vat_settlement_match, "settlements_dated", Recorder(late))

    items = (await explanation(session, "vat_declared_not_settled", Q2))["items"]["list"]

    assert [i["journal_entry_id"] for i in items if i["part"] == "possible_late_settlement"] == [other]


@pytest.mark.asyncio
class TestTheUnbookedList:
  async def test_a_list_cut_at_its_cap_says_so(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session, "overdue_bank_rows")
    answer_reports(monkeypatch, "overdue_bank_rows")
    monkeypatch.setattr(unbooked_bank, "MAX_ROWS", 1)
    e = await explanation(session, "unbooked_bank_lines_overdue")
    assert (e["difference"], e["items"]["total"], e["residual"], e["reconciles"]) == (2, 1, 1, False)
    assert e["note"] is not None
    assert e["note"].startswith("Only the first 1 rows were read. The cut-off is")

  async def test_a_row_booked_between_the_count_and_the_list(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session, "overdue_bank_rows")
    answer_reports(monkeypatch, "overdue_bank_rows")

    async def counted(*_args: Any, **_kwargs: Any) -> dict[str, int]:
      return {"total": 3, "untriaged": 3, "business_unbooked": 0}

    monkeypatch.setattr(unbooked_bank.transactions, "count_unbooked_bank_transactions", counted)
    e = await explanation(session, "unbooked_bank_lines_overdue")
    assert (e["residual"], e["reconciles"]) == (1, False)
    assert e["note"] is not None
    assert e["note"].startswith("The count and the list were read a moment apart; a row was booked or added in between. The cut-off is")


class TestDates:
  def test_the_cut_off_is_the_last_month_whose_50th_day_after_month_end_has_passed(self) -> None:
    # July's deadline is 19 September (passed), August's 20 October (not yet).
    assert overdue_cutoff("2026-10-16") == "2026-07-31"
    assert overdue_cutoff("2026-10-21") == "2026-08-31"
    assert overdue_cutoff("2026-10-20") == "2026-07-31"
    assert booking_deadline("2026-06-29") == "2026-08-19"
    assert booking_deadline("2026-02-10") == "2026-04-19"
    assert booking_deadline("2026-12-31") == "2027-02-19"

  def test_looks_400_days_past_the_period_or_to_the_first_open_day_the_proposal_moved_to_when_that_is_later(self) -> None:
    assert late_settlement_lookup_end("2026-06-30", "2026-06-30") == "2027-08-04"
    # The crm#1316 shape: helårsmoms due and debited eight months after the räkenskapsår.
    assert late_settlement_lookup_end("2024-12-31", "2026-01-01") == "2026-02-04"
    # Two closed years ahead: the proposal books on the first open day after them.
    assert late_settlement_lookup_end("2024-12-31", "2026-03-01") == "2026-03-01"

  def test_period_labels(self) -> None:
    assert format_period_label("monthly", 2026, 1) == "Januari 2026"
    assert format_period_label("monthly", 2026, 12) == "December 2026"
    assert format_period_label("quarterly", 2026, 3) == "Kvartal 3 2026"
    assert format_period_label("yearly", 2026, 1) == "Helår 2026"


class TestTheRegistry:
  def test_defines_every_check_with_a_definition_a_basis_what_it_compares_and_a_fix(self) -> None:
    assert tuple(c.id for c in CHECK_DEFINITIONS) == CHECK_IDS
    for c in CHECK_DEFINITIONS:
      assert (len(c.definition) > 150, len(c.definition_sv) > 120, len(c.basis) > 80, len(c.compares) > 0) == (True,) * 4, c.id
      assert all(s["mcp_tool"].startswith("gnubok_") for s in c.compares), c.id
      assert c.next_action["tool"].startswith("gnubok_"), c.id
      assert not c.next_action["message_sv"].startswith("Att "), c.id
      assert c.tolerance >= Decimal(0)
      assert not re.search("[\u2013\u2014]", f"{c.definition}{c.definition_sv}{c.basis}{c.name_sv}{c.next_action['message_sv']}"), c.id

  @pytest.mark.needs_stub("src/lib/operations/unexplained.ts:CHECK_ID_LIST (agent.api.23)")
  def test_keeps_the_id_list_the_operations_document_in_step_with_the_registry(self) -> None:
    from api.operations.unexplained import CHECK_ID_LIST  # type: ignore[import-not-found]

    assert ", ".join(CHECK_IDS) == CHECK_ID_LIST
