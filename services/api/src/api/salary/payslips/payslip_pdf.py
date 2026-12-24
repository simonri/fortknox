"""The Lönespecifikation PDF (port of src/lib/salary/pdf/payslip-template.tsx, ported early by salary.api.01):
templates/salary/payslip.html rendered by WeasyPrint. The template prints what the data holds; which optional
sections a copy carries is decided by build_payslip_data's audience."""

import math
from pathlib import Path
from typing import Any

from api.common.js_error import js_str
from api.common.pdf.number_text import pdf_amount, pdf_text
from api.common.pdf.render import render_pdf
from api.common.swedish_months import swedish_month_name
from api.companies.branding_config import get_branding
from api.money import round_ore_double
from api.salary.payment.pain001_generator import js_to_fixed2

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def _amount(value: Any) -> str:
  """fmt(x): a missing number prints NaN, as Intl formatted undefined."""
  return pdf_amount(math.nan if value is None else value)


def payslip_pdf_context(data: dict[str, Any]) -> dict[str, Any]:
  """What the template prints, every value formatted as the react-pdf document formatted it."""
  employer_cost = data.get("employerCost")
  tax_withheld = data["taxWithheld"]
  extra_tax = data.get("extraTaxWithheld") or 0
  return {
    "title": "Lönespecifikation",
    "data": data,
    "period_label": f"{swedish_month_name(int(data['periodMonth']))} {data['periodYear']}",
    "line_items": [
      # A text row (text_rows.py): its words across the row, no amount printed (crm#1076).
      {"text": True, "description": pdf_text(li["description"])}
      if li.get("text")
      else {
        "description": li["description"],
        "quantity": js_str(li["quantity"]) if li.get("quantity") is not None else "",
        "unit_price": _amount(li["unitPrice"]) if li.get("unitPrice") is not None else "",
        "amount": _amount(li["amount"]),
      }
      for li in data["lineItems"]
    ],
    "gross": _amount(data["grossSalary"]),
    # The statutory tax and the requested förhöjt skatteavdrag (SFL 11 kap. 22 §) are two rows.
    "tax": _amount(None if tax_withheld is None else round_ore_double(tax_withheld - extra_tax)),
    "extra_tax": _amount(extra_tax) if extra_tax > 0 else None,
    "net": _amount(data["netSalary"]),
    "employer_cost": {
      "rate": js_to_fixed2(employer_cost["avgifterRate"] * 100),
      "avgifter": _amount(employer_cost["avgifterAmount"]),
      "vacation": _amount(employer_cost["vacationAccrual"]),
      "vacation_avgifter": _amount(employer_cost["vacationAccrualAvgifter"]),
      "total": _amount(employer_cost["totalEmployerCost"]),
    }
    if employer_cost
    else None,
    "ytd_gross": _amount(data["ytdGross"]),
    "ytd_tax": _amount(data["ytdTax"]),
    "ytd_net": "Underlag saknas" if data["ytdNet"] is None else _amount(data["ytdNet"]),
    "steps": [{"label": s["label"], "formula": pdf_text(s["formula"]), "output": _amount(s["output"])} for s in data.get("breakdownSteps") or []],
    "app_name": get_branding().app_name.lower(),
  }


async def render_payslip_pdf(data: dict[str, Any]) -> bytes:
  return await render_pdf("salary/payslip.html", payslip_pdf_context(data), [TEMPLATES_DIR])
