"""The semesterskuld per employee as a PDF (port of src/lib/reports/semesterskuld-pdf-template.tsx): the computed liability and,
under the totals, what 2920/2940 hold and the difference to book."""

from collections.abc import Mapping
from typing import Any

from api.common.format import intl_decimal
from api.common.pdf.number_text import pdf_number_text
from api.common.pdf.render import render_pdf
from api.money import round_ore_double
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header

_DAY_COLUMNS = ("vacationDaysEntitled", "vacationDaysTaken", "vacationDaysRemaining", "vacationDaysSaved", "liabilityDays")


def _amount(value: float) -> str:
  return pdf_number_text(intl_decimal(value, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2))


def _days(value: float) -> str:
  return pdf_number_text(intl_decimal(value, locale="sv-SE", maximum_fraction_digits=2))


async def render_semesterskuld_pdf(*, report: Mapping[str, Any], check: Mapping[str, float] | None, company: Mapping[str, Any]) -> bytes:
  """`report` and `check` are generate_vacation_liability's and vacation_liability_check's, `company` {name, org_number}."""
  totals = report["totals"]

  def row(line: Mapping[str, Any]) -> dict[str, Any]:
    computed = (line["dayValue"], line["computedLiability"], line["computedAvgifter"], round_ore_double(line["computedLiability"] + line["computedAvgifter"]))
    return {"name": line["employeeName"], "days": [_days(line[key]) for key in _DAY_COLUMNS], "amounts": [_amount(value) for value in computed]}

  context = {
    "title": f"Semesterskuld {report['asOfDate']}",
    "company": company_header({"company_name": company["name"], **company}),
    "as_of": report["asOfDate"],
    "year_start": report["vacationYearStart"],
    "rows": [row(line) for line in report["rows"]],
    "totals": [_amount(totals[key]) for key in ("computedLiability", "computedAvgifter", "computedTotal")],
    "reconciliation": check
    and [
      ("Beräknad skuld", _amount(totals["computedLiability"]), _amount(totals["computedAvgifter"])),
      (f"Bokfört per {report['asOfDate']}", _amount(check["booked2920"]), _amount(check["booked2940"])),
      ("Skillnad att bokföra", _amount(check["computedDifference2920"]), _amount(check["computedDifference2940"])),
    ],
    "advance_debt": _amount(totals["advanceVacationDebt"]) if totals["advanceVacationDebt"] else None,
  }
  return await render_pdf("reports/semesterskuld.html", context, [TEMPLATES_DIR])
