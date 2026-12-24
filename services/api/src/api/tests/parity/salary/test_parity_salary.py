"""Golden parity of the salary tax and format outputs salary.api.01 ported early (recorded by
docs/port/tools/parity/record_salary.py; the table there maps each fixture to its TS export and Python port).

The fixtures hand the args over as Decimal (what a parsed request body or a numeric column carries). The one-off
tax helpers take them as they come, which is how a route calls them. The ports that answer JSON-ready numbers
(the bike benefit, the premium lines) return the TS's doubles; `_decimals` turns each into the Decimal of its
shortest digits, the value the TS printed, so a drift of one ulp still fails.
"""

import re
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.money import from_double, to_double
from api.salary import (
  account_mapping,
  benefit_payments,
  benefits,
  declared_avgifter,
  one_off_tax,
  personnummer,
  salary_entries,
  shift_premium_engine,
  vacation_pay_rate,
  work_schedule,
)
from api.salary.agi import reporting_period
from api.salary.agi import xml_generator as agi_xml_generator
from api.salary.payment import bg_lb_generator, effective_net, pain001_generator
from api.tax import service as tax
from api.tests.parity.conftest import ParityFixture


def _is_undefined(value: Any) -> bool:
  # By type name: pytest loads the parity conftest under its own module name, so its UNDEFINED is not the import's.
  return type(value).__name__ == "_Undefined"


def _plain_args(value: Any) -> Any:
  """A recorded arg as the Python port takes it: UNDEFINED keys dropped (UNDEFINED alone is None)."""
  if _is_undefined(value):
    return None
  if isinstance(value, dict):
    return {k: _plain_args(v) for k, v in value.items() if not _is_undefined(v)}
  if isinstance(value, list):
    return [_plain_args(v) for v in value]
  return value


def _doubles(value: Any) -> Any:
  """Decimal args as the doubles the TS held."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def _decimals(value: Any) -> Any:
  """A port's float results as the Decimal of the double's shortest digits."""
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {(from_double(k) if isinstance(k, float) else k): _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def test_validate_one_off_tax_line(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/validate_one_off_tax_line.expected.json.gz")
  assert_parity(one_off_tax.validate_one_off_tax_line, fixture, args=_plain_args)


def test_validate_one_off_tax_line_on_doubles(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  """The same cases with the amount as a row read back carries it (a float)."""
  fixture = parity_fixture("salary/validate_one_off_tax_line.expected.json.gz")
  assert_parity(one_off_tax.validate_one_off_tax_line, fixture, args=lambda a: _doubles(_plain_args(a)))


def test_group_one_off_bases_by_rate(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/group_one_off_bases_by_rate.expected.json.gz")
  assert_parity(one_off_tax.group_one_off_bases_by_rate, fixture, args=_plain_args)


def test_one_off_tax_for_group(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/one_off_tax_for_group.expected.json.gz")
  assert_parity(one_off_tax.one_off_tax_for_group, fixture)


def test_calculate_bike_benefit(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/calculate_bike_benefit.expected.json.gz")
  assert_parity(lambda v: _decimals(benefits.calculate_bike_benefit(v)), fixture)


def test_compute_premium_lines(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
  # isSwedishHolidayISO is tax's (stub api.tax.service.is_swedish_holiday_iso); its recorded answers stand in for it.
  holidays = parity_fixture("salary/is_swedish_holiday_iso.expected.json.gz")
  lookup = {case.args[0]: case.result for case in holidays.cases}
  assert sum(lookup.values()) >= 10
  monkeypatch.setattr(tax, "is_swedish_holiday_iso", lambda iso: lookup[iso])

  def call(args: dict[str, Any]) -> Any:
    monthly = args.get("monthlySalary")
    return _decimals(
      shift_premium_engine.compute_premium_lines(
        employee_id=args["employeeId"],
        base_hourly_rate=args["baseHourlyRate"],
        worked_days=args["workedDays"],
        rules=args["rules"],
        monthly_salary=shift_premium_engine.PremiumMonthlySalary(full_time=monthly["fullTime"], actual=monthly["actual"]) if monthly else None,
      )
    )

  fixture = parity_fixture("salary/compute_premium_lines.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result) > 500
  assert_parity(call, fixture, args=lambda a: [_doubles(_plain_args(a[0]))])


@pytest.mark.parametrize(
  ("name", "fn"),
  [
    ("mask_personnummer", personnummer.mask_personnummer),
    ("mask_personnummer_in_text", personnummer.mask_personnummer_in_text),
    ("format_personnummer", personnummer.format_personnummer),
    ("extract_last4", personnummer.extract_last4),
    ("extract_birth_date", personnummer.extract_birth_date),
    ("calculate_age", personnummer.calculate_age),
    ("calculate_age_at_year_start", personnummer.calculate_age_at_year_start),
    ("expand_personnummer_to_12", personnummer.expand_personnummer_to_12),
  ],
)
def test_personnummer_format(name: str, fn: Callable[..., Any], parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(fn, parity_fixture(f"salary/{name}.expected.json.gz"))


def test_line_item_account(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda item, ctx: account_mapping.line_item_account(item, account_mapping.SalaryAccountContext(ctx["employmentType"], ctx["personnelCategory"])),
    parity_fixture("salary/line_item_account.expected.json.gz"),
  )


def test_split_vacation_liability_change(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(account_mapping.split_vacation_liability_change, parity_fixture("salary/split_vacation_liability_change.expected.json.gz"))


@pytest.fixture
def luhn(monkeypatch: pytest.MonkeyPatch) -> None:
  """purchasing's luhnCheckDigit (stub api.payment_files.service.luhn_check_digit), the TS translation, while stubbed."""
  from api.payment_files import service as payment_files_service
  from api.tests.ledger.owner_fakes import fake_if_stubbed
  from api.tests.tenancy.owner_fakes import luhn_check_digit

  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_check_digit", luhn_check_digit)


def _frozen_now(now_iso: str) -> Callable[[], str]:
  return lambda: now_iso[:19] + "Z"


def test_pain001(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(now_iso: str, company: dict[str, Any], employees: list[dict[str, Any]], options: dict[str, Any]) -> str:
    # The bank-assigned ids carry api.transactions.payments.initiating_party's keys here.
    swedbank = company.get("swedbank")
    debtor = {
      **company,
      "swedbank": swedbank and {"signer_id": swedbank["signerId"], "corporate_pay_id": swedbank["corporatePayId"]},
      "nordea_signer_id": company.get("nordeaSignerId"),
      "nordea_agreement_id": company.get("nordeaAgreementId"),
    }
    return pain001_generator.generate_pain001(debtor, employees, options, now=_frozen_now(now_iso))  # type: ignore[arg-type]

  fixture = parity_fixture("salary/pain001.expected.json.gz")
  assert sum(1 for case in fixture.cases if isinstance(case.result, str)) > 300
  assert_parity(call, fixture)


def test_bg_lb(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None], luhn: None) -> None:
  def call(now_iso: str, company: dict[str, Any], employees: list[dict[str, Any]], options: dict[str, Any]) -> Any:
    return _decimals(bg_lb_generator.generate_bg_lb(company, employees, options, today=lambda: today_iso_stockholm(datetime.fromisoformat(now_iso))))  # type: ignore[arg-type]

  fixture = parity_fixture("salary/bg_lb.expected.json.gz")
  assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and "content" in case.result) > 250
  assert_parity(call, fixture)


def test_bg_lb_tax_payment(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(now_iso: str, company: dict[str, Any], payment: dict[str, Any], options: dict[str, Any]) -> Any:
    return bg_lb_generator.generate_bankgiro_payment_bg_lb(company, payment, options, today=lambda: today_iso_stockholm(datetime.fromisoformat(now_iso)))  # type: ignore[arg-type]

  fixture = parity_fixture("salary/bg_lb_tax_payment.expected.json.gz")
  assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and "content" in case.result) > 40
  assert_parity(call, fixture)


def test_utbetalningsnummer(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None], luhn: None) -> None:
  assert_parity(bg_lb_generator.utbetalningsnummer, parity_fixture("salary/utbetalningsnummer.expected.json.gz"))


def test_effective_net_payout(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda row: from_double(effective_net.effective_net_payout_double(row)),
    parity_fixture("salary/effective_net_payout.expected.json.gz"),
    args=_plain_args,
  )


def test_pain001_transaction_id(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(pain001_generator.pain001_transaction_id, parity_fixture("salary/pain001_transaction_id.expected.json.gz"))


def _encrypted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """salary_declarations_oracle.ts's `encrypted`: plaintext personnummer encrypted with this side's key, a `raw:`
  value handed over as the (undecryptable) ciphertext it names."""
  out = []
  for row in rows:
    pnr = row.get("personnummer")
    if isinstance(pnr, str):
      row = {**row, "personnummer": pnr[4:] if pnr.startswith("raw:") else personnummer.encrypt_personnummer(pnr)}
    out.append(row)
  return out


def _resolution(result: Any) -> dict[str, Any]:
  if not result.ok:
    return {"ok": False, "error": result.error}
  b = result.benefits
  return {
    "ok": True,
    "benefits": _decimals(
      {
        "grossByType": b.gross_by_type,
        "taxableByType": b.taxable_by_type,
        "grossTotal": b.gross_total,
        "paid": b.paid,
        "reduction": b.reduction,
        "reducedTypes": b.reduced_types,
        "taxableTotal": b.taxable_total,
      }
    ),
  }


def test_resolve_taxable_benefits(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/resolve_taxable_benefits.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["ok"] and case.result["benefits"]["reduction"] > 0) > 200
  assert sum(1 for case in fixture.cases if not case.result["ok"]) > 20
  assert sum(1 for case in fixture.cases if case.result["ok"] and len(case.result["benefits"]["reducedTypes"]) > 1) > 20
  assert_parity(
    lambda lines: _resolution(
      benefit_payments.resolve_taxable_benefits([{"item_type": li["itemType"], "amount": li["amount"], "benefit_type": li.get("benefitType")} for li in lines])
    ),
    fixture,
  )


def test_salary_run_entry_lines(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/salary_run_entry_lines.expected.json.gz")
  assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and case.result["pensionLines"]) > 100
  assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and any(li["account_number"] == "3740" for li in case.result["avgifterLines"])) > 50
  for account, voucher in (("7010", "salaryLines"), ("7090", "vacationLines"), ("7381", "salaryLines")):
    assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and any(li["account_number"] == account for li in case.result[voucher])) > 10
  assert sum(1 for case in fixture.cases if isinstance(case.result, dict) and "regionalt stöd" in str(case.result["avgifterLines"])) > 50

  def call(run: dict[str, Any], roster: list[dict[str, Any]], bank_account: str) -> Any:
    data = salary_entries.salary_run_data_from_rows(run, roster)
    return salary_entries.build_salary_run_entry_lines(data, salary_entries.salary_run_description(run), bank_account)

  assert_parity(call, fixture, args=_plain_args)


def test_agi_xml(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/agi_xml.expected.json.gz")
  assert sum(1 for case in fixture.cases if isinstance(case.result, str)) > 400
  assert sum(1 for case in fixture.cases if isinstance(case.result, str) and "Franvarouppgift" in case.result) > 50

  def call(now_iso: str, company: dict[str, Any], employees: list[dict[str, Any]], totals: dict[str, Any], first_filed: bool) -> str:
    created = re.sub(r"\.\d+Z$", "", now_iso)
    return agi_xml_generator.generate_agi_xml(company, _encrypted(employees), totals, first_filed, now=lambda: created)

  assert_parity(call, fixture, args=_plain_args)


def test_individuppgifter_snapshot(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda employees: agi_xml_generator.build_individuppgifter_snapshot(_encrypted(employees)),
    parity_fixture("salary/individuppgifter_snapshot.expected.json.gz"),
    args=_plain_args,
  )


@pytest.mark.parametrize(
  ("name", "fn"),
  [
    ("work_schedule_hourly_divisor", work_schedule.hourly_divisor),
    ("work_schedule_daily_divisor", work_schedule.daily_divisor),
    ("work_schedule_scheduled_hours_per_day", work_schedule.scheduled_hours_per_day),
    ("work_schedule_default_day_hours", work_schedule.default_day_hours),
    ("work_schedule_degree_adjusted_monthly_salary", work_schedule.degree_adjusted_monthly_salary),
    ("vacation_pay_rate_resolve", vacation_pay_rate.resolve_vacation_pay_rate),
    ("vacation_pay_rate_from_percent_input", vacation_pay_rate.vacation_pay_rate_from_percent_input),
    ("vacation_pay_rate_to_percent", vacation_pay_rate.vacation_pay_rate_to_percent),
  ],
)
def test_schedule_and_vacation_rate(
  name: str, fn: Callable[..., Any], parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]
) -> None:
  assert_parity(lambda *args: _decimals(fn(*args)), parity_fixture(f"salary/{name}.expected.json.gz"), args=_plain_args)


def _declared_params(p: dict[str, Any]) -> declared_avgifter.DeclaredAvgifterParams:
  def opt(v: Any) -> float | None:
    return None if v is None else to_double(v)

  return declared_avgifter.DeclaredAvgifterParams(standard_rate=to_double(p["standardRate"]), youth_cap=opt(p.get("youthCap")), vaxa_cap=opt(p.get("vaxaCap")))


def test_declared_avgifter_compute(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/declared_avgifter_compute.expected.json.gz")
  assert sum(1 for case in fixture.cases if len(case.result["cells"]) > 1) > 200

  def call(rows: list[dict[str, Any]], params: dict[str, Any]) -> Any:
    out = declared_avgifter.compute_declared_avgifter(rows, _declared_params(params))
    return _decimals({"cells": out.cells, "totalUnderlag": out.total_underlag, "totalAmount": out.total_amount})

  assert_parity(call, fixture, args=_plain_args)


def test_declared_avgifter_with_overrides(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(rows: list[dict[str, Any]], params: dict[str, Any]) -> Any:
    out = declared_avgifter.compute_declared_avgifter_with_overrides(rows, _declared_params(params))
    return _decimals({"totalAmount": out.total_amount, "totalUnderlag": out.total_underlag, "byCategory": out.by_category})

  assert_parity(call, parity_fixture("salary/declared_avgifter_with_overrides.expected.json.gz"), args=_plain_args)


def test_declared_avgifter_params(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(calculation_params: Any) -> Any:
    p = declared_avgifter.resolve_declared_avgifter_params(calculation_params)
    return _decimals({"standardRate": p.standard_rate, "youthCap": p.youth_cap, "vaxaCap": p.vaxa_cap})

  assert_parity(call, parity_fixture("salary/declared_avgifter_params.expected.json.gz"), args=_plain_args)


def test_declared_avgifter_reporting_category(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda row: declared_avgifter.reporting_category(to_double(row["rate"]), row.get("category")),
    parity_fixture("salary/declared_avgifter_reporting_category.expected.json.gz"),
    args=_plain_args,
  )


def test_agi_reporting_period(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def period(run: dict[str, Any]) -> Any:
    p = reporting_period.agi_reporting_period(run)
    return {"periodYear": p.period_year, "periodMonth": p.period_month}

  def as_period(p: dict[str, Any]) -> reporting_period.AgiReportingPeriod:
    return reporting_period.AgiReportingPeriod(p["periodYear"], p["periodMonth"])

  assert_parity(period, parity_fixture("salary/agi_reporting_period.expected.json.gz"), args=_plain_args)
  assert_parity(reporting_period.agi_period_differs_from_run_period, parity_fixture("salary/agi_period_differs.expected.json.gz"), args=_plain_args)
  assert_parity(lambda p: reporting_period.format_agi_period_compact(as_period(p)), parity_fixture("salary/agi_period_compact.expected.json.gz"))
  assert_parity(lambda p: reporting_period.format_agi_period_dashed(as_period(p)), parity_fixture("salary/agi_period_dashed.expected.json.gz"))
