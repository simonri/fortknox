"""Issue #3313 (port of src/lib/import/__tests__/sie-object-balances.test.ts): #OIB/#OUB split the opening balance per
project. The parser counted the object balances and dropped them ("balanser per objekt stöds inte ännu"), and the IB
verifikat had one untagged line per account. Now each account's IB is one line per object of an accumulating dimension and
an untagged remainder; the account's total is the #IB amount exactly."""

import json
from collections.abc import Sequence
from typing import Any

import pytest
from api.dimensions.carry import split_balance_lines
from api.money import js_round2
from api.sie.dimensions import collect_sie_dimension_usage
from api.sie.effective_balances import get_effective_object_opening_balances
from api.sie.import_entries import build_sie_opening_balance_entry, validate_ib_balance
from api.sie.job_contract import CHUNK_LINES
from api.sie.job_preparation import prepare_sie_opening_balance, to_prepared
from api.sie.object_balances import describe_object_balance_plan, opening_balance_split_refused_notice, plan_object_balances
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.import_export.sie_recorded import parse
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PROJECTS = {"6"}
WORK = ('#VER A 1 20260115 "Arbete"', "{", '#TRANS 1470 {6 "P1"} 200.00', '#TRANS 4010 {6 "P1"} -200.00', "}")


def sie(*body: str) -> dict[str, Any]:
  return parse("\n".join(["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20260101 20261231", "#RAR -1 20250101 20251231", *body]))


def identity(parsed: dict[str, Any]) -> dict[str, str]:
  return {account["number"]: account["number"] for account in parsed["accounts"]}


def net_by_bag(lines: Sequence[dict[str, Any]]) -> dict[str, float]:
  """The net per account and project, debit positive."""
  out: dict[str, Any] = {}
  for line in lines:
    key = line["account_number"] + (f" {json.dumps(line['dimensions'], separators=(',', ':'))}" if line.get("dimensions") else "")
    out[key] = js_round2(out.get(key, 0) + line["debit_amount"] - line["credit_amount"])
  return out


def row(account: str, dim: str, code: str, amount: float) -> dict[str, Any]:
  return {"yearIndex": 0, "account": account, "dimNo": dim, "code": code, "amount": amount}


def opening(parsed: dict[str, Any], accounts: dict[str, str] | None = None, accumulating: set[str] | None = PROJECTS) -> dict[str, Any]:
  chosen = {} if accumulating is None else {"accumulating": accumulating}
  entry = build_sie_opening_balance_entry("fp-1", parsed, identity(parsed) if accounts is None else accounts, 0, "M", "2099", **chosen)
  assert entry is not None
  return entry


def messages(parsed: dict[str, Any], tag: str = "OIB") -> list[str]:
  return [issue["message"] for issue in parsed["issues"] if issue.get("tag") == tag]


class TestParsing:
  def test_one_object_per_row_and_a_warning_for_none_or_several(self) -> None:
    parsed = sie(
      "#IB 0 1470 3000.00",
      '#OIB 0 1470 {6 "P1"} 1000.00 2',
      "#OIB 0 1470 {} 50.00",
      '#OIB 0 1470 {1 "K1" 6 "P2"} 50.00',
      '#OUB 0 1470 {"06" "P1"} 1200.00',
    )
    assert parsed["objectOpeningBalances"] == [{**row("1470", "6", "P1", 1000), "quantity": 2}]
    assert parsed["objectClosingBalances"] == [row("1470", "6", "P1", 1200)]
    warnings = [issue for issue in parsed["issues"] if (issue["severity"], issue.get("tag")) == ("warning", "OIB")]
    assert len(warnings) == 2
    assert "exakt ett objekt" in warnings[0]["message"]

  def test_the_skipped_rows_are_counted_by_reason(self) -> None:
    parsed = sie(
      "#IB 0 1470 3000.00",
      "#IB 0 1510 500.00",
      '#OIB 0 1470 {6 "P1"} 1000.00',
      '#OIB 0 1510 {1 "K1"} 200.00',
      '#OIB 0 1510 {1 "K2"} 100.00',
      '#OIB 0 3010 {6 "P1"} -400.00',
    )
    described = describe_object_balance_plan(plan_object_balances(parsed["objectOpeningBalances"], PROJECTS), "oib")
    assert messages(parsed) == [issue["message"] for issue in described]
    assert described == [
      {
        "severity": "info",
        "message": "1 objektbalanser (#OIB) fördelar den ingående balansen per projekt på 1 konton: "
        + "varje objekt får en egen IB-rad och resten av kontots IB bokförs utan objekt",
      },
      {"severity": "info", "message": "1 objektbalanser (#OIB) på resultatkonton hoppas över: resultatkonton har ingen ingående balans"},
      {
        "severity": "info",
        "message": "2 objektbalanser (#OIB) på dimensioner som nollställs vid årsskiftet (till exempel kostnadsställe) hoppas över: "
        + "bara dimensioner som ackumuleras över åren (projekt) förs vidare till IB",
      },
    ]

  def test_a_closing_object_balance_is_checked_against_the_opening_one_and_the_movements(self) -> None:
    file = ("#IB 0 1470 1000.00", '#OIB 0 1470 {6 "P1"} 1000.00')
    [warning] = [issue for issue in sie(*file, '#OUB 0 1470 {6 "P1"} 1250.00', *WORK)["issues"] if issue.get("tag") == "OUB"]
    assert warning["severity"] == "warning"
    assert 'konto 1470 objekt 6 "P1"' in warning["message"]
    assert messages(sie(*file, '#OUB 0 1470 {6 "P1"} 1200.00', *WORK), "OUB") == []

  def test_says_the_rows_go_unused_without_an_opening_balance_to_split(self) -> None:
    assert any("används inte" in message for message in messages(sie('#OIB 0 1470 {6 "P1"} 1000.00')))

  def test_the_vat_accounts_are_told_as_skipped(self) -> None:
    parsed = sie("#IB 0 1510 1250.00", "#IB 0 2611 -250.00", '#OIB 0 1510 {6 "P1"} 1250.00', '#OIB 0 2611 {6 "P1"} -250.00')
    described = describe_object_balance_plan(plan_object_balances(parsed["objectOpeningBalances"], PROJECTS), "oib")
    assert messages(parsed) == [issue["message"] for issue in described]
    assert [message.split(")")[1][:14] for message in messages(parsed)] == [" fördelar den ", " på momskonton"]

  def test_a_derived_opening_balance_is_checked_against_last_years_objects(self) -> None:
    def told(closing: str) -> list[str]:
      last_year = ("#UB -1 1470 800.00", "#UB -1 2081 -800.00", '#OUB -1 1470 {6 "P1"} 300.00')
      return messages(sie(*last_year, f'#OUB 0 1470 {{6 "P1"}} {closing}', *WORK), "OUB")

    # 300 (#OUB -1) and 200 tagged are 500.
    assert (len(told("500.00")), len(told("650.00"))) == (0, 1)

  def test_nothing_is_checked_when_a_verifikat_stands_in_for_the_opening_balance(self) -> None:
    standing_in = ('#VER A 1 20260101 "Ingående balans"', "{", "#TRANS 1470 {} 800.00", "#TRANS 2081 {} -800.00", "}")
    parsed = sie('#OUB 0 1470 {6 "P1"} 1000.00', *standing_in, WORK[0].replace("A 1", "A 2"), *WORK[1:])
    assert get_effective_object_opening_balances(parsed).source == "none"
    assert messages(parsed, "OUB") == []


class TestPlan:
  def test_keeps_accumulating_dimensions_on_balance_accounts_and_sums_duplicates(self) -> None:
    rows = [row("1470", "6", "P1", 600), row("1470", "6", "P1", 400), row("1470", "6", "P2", -50), row("1470", "6", "P3", 0)]
    plan = plan_object_balances(rows, PROJECTS)
    assert plan.by_account["1470"] == [{"dimensions": {"6": "P1"}, "amount": 1000}, {"dimensions": {"6": "P2"}, "amount": -50}]
    assert plan.applied == 4

  def test_asks_the_registry_and_not_the_sie_number(self) -> None:
    plan = plan_object_balances([row("1470", "6", "P1", 100), row("1470", "7", "X", 100)], {"7"})
    assert plan.by_account["1470"] == [{"dimensions": {"7": "X"}, "amount": 100}]
    assert plan.skipped["resetting_dimension"] == 1

  def test_splits_on_projekt_when_an_account_has_two_accumulating_dimensions_and_says_so(self) -> None:
    plan = plan_object_balances([row("1470", "7", "X", 100), row("1470", "6", "P1", 300)], {"6", "7"})
    assert plan.by_account["1470"] == [{"dimensions": {"6": "P1"}, "amount": 300}]
    assert plan.skipped["second_dimension"] == 1
    [several] = plan.multi_dimension_accounts
    assert (several.account, several.used_dim_no, list(several.ignored_dim_nos)) == ("1470", "6", ["7"])
    assert describe_object_balance_plan(plan, "prior_oub")[1:] == [
      {
        "severity": "warning",
        "message": "Konto 1470 har objektbalanser på flera dimensioner som förs vidare (6, 7): " + "IB delas upp på dimension 6, övriga bokförs utan objekt",
      }
    ]

  def test_never_splits_the_vat_accounts(self) -> None:
    plan = plan_object_balances([row("1510", "6", "P1", 1250), row("2611", "6", "P1", -250), row("2641", "6", "P2", 80)], PROJECTS)
    assert (list(plan.by_account), plan.skipped["vat_account"], plan.applied) == (["1510"], 2, 1)

  def test_skips_codes_the_registry_cannot_hold(self) -> None:
    plan = plan_object_balances([row("1470", "6", 'a"b', 100), row("1470", "6", "x" * 41, 1)], PROJECTS)
    assert (plan.by_account, plan.skipped["invalid_code"]) == ({}, 2)
    [told] = describe_object_balance_plan(plan, "oub")
    assert told["message"] == '2 objektbalanser (#OUB) hoppas över: objektkoden är ogiltig (1-40 tecken, inte " { })'


class TestSplitLines:
  def test_books_each_object_and_the_rest_in_either_sign(self) -> None:
    assert split_balance_lines("1470", 3000, [{"dimensions": {"6": "P1"}, "amount": 1000}], "IB 1470") == [
      {"account_number": "1470", "debit_amount": 1000, "credit_amount": 0, "line_description": "IB 1470", "dimensions": {"6": "P1"}},
      {"account_number": "1470", "debit_amount": 2000, "credit_amount": 0, "line_description": "IB 1470"},
    ]
    # An object larger than the account leaves a negative rest.
    larger = split_balance_lines("1470", 100, [{"dimensions": {"6": "P1"}, "amount": 250}], "x")
    assert net_by_bag(larger) == {'1470 {"6":"P1"}': 250, "1470": -150}

  def test_leaves_out_a_zero_rest_and_keeps_objects_that_offset(self) -> None:
    assert len(split_balance_lines("1470", 1000, [{"dimensions": {"6": "P1"}, "amount": 1000}], "x")) == 1
    offsetting = [{"dimensions": {"6": "P1"}, "amount": 100}, {"dimensions": {"6": "P2"}, "amount": -100}]
    assert net_by_bag(split_balance_lines("1470", 0, offsetting, "x")) == {'1470 {"6":"P1"}': 100, '1470 {"6":"P2"}': -100}


class TestOpeningBalance:
  WORK_IN_PROGRESS = ("#IB 0 1470 5000.00", "#IB 0 2081 -5000.00", '#OIB 0 1470 {6 "P1"} 1200.00')

  def test_books_the_project_and_the_rest(self) -> None:
    """The acceptance case."""
    parsed = sie(*self.WORK_IN_PROGRESS)
    assert net_by_bag(opening(parsed)["lines"]) == {'1470 {"6":"P1"}': 1200, "1470": 3800, "2081": -5000}
    # The accounts' totals, and so the balance check, are the #IB amounts.
    assert validate_ib_balance(parsed, identity(parsed)).rounding_adjustment == 0

  def test_splits_on_projekt_when_no_registry_is_given(self) -> None:
    assert net_by_bag(opening(sie(*self.WORK_IN_PROGRESS), accumulating=None)["lines"])['1470 {"6":"P1"}'] == 1200

  def test_leaves_a_kostnadsstalle_and_a_result_account_untagged(self) -> None:
    parsed = sie(*self.WORK_IN_PROGRESS[:2], '#OIB 0 1470 {1 "K1"} 1200.00', '#OIB 0 3010 {6 "P1"} -99.00')
    assert net_by_bag(opening(parsed)["lines"]) == {"1470": 5000, "2081": -5000}

  def test_splits_a_derived_opening_balance_on_last_years_objects(self) -> None:
    parsed = sie("#UB -1 1470 800.00", "#UB -1 2081 -800.00", '#OUB -1 1470 {6 "P1"} 300.00', '#OUB 0 1470 {6 "P1"} 999.00')
    assert get_effective_object_opening_balances(parsed).source == "prior_year_oub"
    entry = opening(parsed)
    assert "härledda" in entry["description"]
    assert net_by_bag(entry["lines"]) == {'1470 {"6":"P1"}': 300, "1470": 500, "2081": -800}

  def test_books_the_objects_of_an_account_whose_own_balance_is_zero(self) -> None:
    objects = ('#OIB 0 1470 {6 "P1"} 40.00', '#OIB 0 1470 {6 "P2"} -40.00')
    parsed = sie('#KONTO 1470 "Pågående arbeten"', "#IB 0 1930 100.00", "#IB 0 2081 -100.00", *objects)
    assert net_by_bag(opening(parsed)["lines"]) == {"1930": 100, "2081": -100, '1470 {"6":"P1"}': 40, '1470 {"6":"P2"}': -40}

  def test_books_a_vat_account_as_one_untagged_line_beside_a_split_1510(self) -> None:
    balances = ("#IB 0 1510 2500.00", "#IB 0 2611 -500.00", "#IB 0 2081 -2000.00")
    objects = [f'#OIB 0 {account} {{6 "{code}"}} {amount}' for account, amount in (("1510", "1250.00"), ("2611", "-250.00")) for code in ("P1", "P2")]
    lines = opening(sie(*balances, *objects))["lines"]
    assert [line for line in lines if line["account_number"] == "2611"] == [
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 500, "line_description": "IB 2611"}
    ]
    assert net_by_bag(lines) == {'1510 {"6":"P1"}': 1250, '1510 {"6":"P2"}': 1250, "2611": -500, "2081": -2000}
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines) == 2500

  def test_does_not_split_an_account_mapped_onto_a_vat_account(self) -> None:
    parsed = sie("#IB 0 2890 -300.00", "#IB 0 1930 300.00", '#OIB 0 2890 {6 "P1"} -300.00', '#OIB 0 2891 {6 "P2"} -40.00')
    lines = opening(parsed, {"2890": "2650", "2891": "2650", "1930": "1930"})["lines"]
    assert net_by_bag(lines) == {"2650": -300, "1930": 300}
    assert not any(line.get("dimensions") for line in lines)

  def test_a_file_without_object_balances_is_booked_as_before(self) -> None:
    assert opening(sie(*self.WORK_IN_PROGRESS[:2]))["lines"] == [
      {"account_number": "1470", "debit_amount": 5000, "credit_amount": 0, "line_description": "IB 1470"},
      {"account_number": "2081", "debit_amount": 0, "credit_amount": 5000, "line_description": "IB 2081"},
    ]


def test_the_objects_of_the_balances_are_registered_except_invalid_codes() -> None:
  rows = ('#OIB 0 1470 {6 "P1"} 100.00', '#OUB 0 1470 {6 "P2"} 100.00', '#OIB 0 1470 {6 "a{b"} 1.00')
  usage = collect_sie_dimension_usage(sie("#IB 0 1470 100.00", *rows))
  assert sorted(value.code for value in usage.values.values()) == ["P1", "P2"]
  assert len(usage.invalid_codes) == 0
  assert usage.dims[6].name == "Projekt"


def _line(account: str, debit: float, credit: float, project: str | None = None) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **({"dimensions": {"6": project}} if project else {})}


def _entry(*lines: dict[str, Any]) -> dict[str, Any]:
  head = {"fiscal_period_id": "fp-1", "entry_date": "2026-01-01", "description": "Ingående balanser från SIE-import"}
  return {**head, "source_type": "opening_balance", "voucher_series": "M", "lines": list(lines)}


def _prepare(entry: dict[str, Any]) -> dict[str, Any]:
  return to_prepared(entry, {"id": "job-1"}, 50_000, {"1470": "acc-1470"})


def test_the_job_nets_its_opening_balance_per_account_and_project() -> None:
  prepared = _prepare(_entry(_line("1470", 1200, 0, "P1"), _line("1470", 3000, 0), _line("1470", 800, 0), _line("2081", 0, 5000)))
  assert prepared["sourceId"] == "IB"
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"], line["dimensions"], line["sort_order"]) for line in prepared["lines"]] == [
    ("1470", 1200, 0, {"6": "P1"}, 0),
    ("1470", 3800, 0, {}, 1),
    ("2081", 0, 5000, {}, 2),
  ]


@pytest.mark.asyncio
class TestJobOpeningBalance:
  """The split never fails an import."""

  @staticmethod
  async def company(session: AsyncSession, **codes: bool) -> Seeded:
    """A company with projekt on, and its projects by whether they are active."""
    s = await seed_company(session)
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, dimensions_enabled) VALUES (:u, :c, true) "
        + "ON CONFLICT (company_id) DO UPDATE SET dimensions_enabled = true"
      ),
      {"u": s.user_id, "c": s.company_id},
    )
    dimension = await insert_dimension(session, s.company_id, 6, "Projekt")
    for code, active in codes.items():
      await insert_dimension_value(session, s.company_id, dimension, code, is_active=active)
    return s

  @staticmethod
  def build(objects: int, asked: list[bool] | None = None) -> Any:
    """An IB with one project line per object on 1470, and the equity side."""

    def built(split: bool) -> dict[str, Any]:
      if asked is not None:
        asked.append(split)
      work = [_line("1470", 1, 0, f"P{n + 1}") for n in range(objects)] if split else [_line("1470", objects, 0)]
      return _entry(*work, _line("2081", 0, objects))

    return built

  async def test_keeps_the_split_when_the_registry_accepts_every_object(self, session: AsyncSession) -> None:
    s = await self.company(session, P1=True, P2=True)
    result = await prepare_sie_opening_balance(session, s.company_id, self.build(2), True, _prepare)
    assert result is not None
    assert (result[1], sum(1 for line in result[0]["lines"] if line["dimensions"])) == (None, 2)

  async def test_books_per_account_when_the_split_is_larger_than_an_entry_may_be(self) -> None:
    untouched: Any = object()
    objects = CHUNK_LINES + 1
    result = await prepare_sie_opening_balance(untouched, untouched, self.build(objects), True, _prepare)
    assert result is not None
    assert result[1] == {"reason": "line_limit", "lines": objects + 1}
    booked = [(line["account_number"], line["debit_amount"], line["credit_amount"], line["dimensions"]) for line in result[0]["lines"]]
    assert booked == [("1470", objects, 0, {}), ("2081", 0, objects, {})]

  async def test_books_per_account_when_the_registry_refuses_an_object(self, session: AsyncSession) -> None:
    s = await self.company(session, P1=False)
    result = await prepare_sie_opening_balance(session, s.company_id, self.build(1), True, _prepare)
    assert result is not None
    assert result[1] is not None
    assert result[1]["reason"] == "registry"
    assert not any(line["dimensions"] for line in result[0]["lines"])

  async def test_reads_nothing_for_a_file_without_object_balances(self) -> None:
    untouched: Any = object()
    asked: list[bool] = []
    result = await prepare_sie_opening_balance(untouched, untouched, self.build(3, asked), False, _prepare)
    assert result is not None
    assert (result[1], asked) == (None, [False])

  async def test_there_is_none_without_an_opening_balance(self) -> None:
    untouched: Any = object()
    assert await prepare_sie_opening_balance(untouched, untouched, lambda _: None, True, _prepare) is None


def test_each_refused_split_has_a_notice_beside_its_text() -> None:
  told, notice = opening_balance_split_refused_notice({"reason": "registry", "detail": "Projekt P1 är arkiverat"})
  assert notice == {"code": "sie_ib_project_split_refused", "severity": "notice", "params": {"detail": "Projekt P1 är arkiverat"}}
  assert "utan fördelning per projekt" in told
  assert "Projekt P1 är arkiverat" in told
  told, notice = opening_balance_split_refused_notice({"reason": "line_limit", "lines": 2400})
  assert notice == {"code": "sie_ib_project_split_too_large", "severity": "notice", "params": {"lines": 2400}}
  assert "2400 rader" in told
