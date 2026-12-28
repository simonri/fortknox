"""invoicing.api.25 against Node (fixture from docs/port/tools/parity/record_invoicing_api25.py): the subject, text and
HTML of the Peppol daily report's mail. Only the brand in the subject differs (Accounted's name, Fortknox's)."""

from datetime import datetime
from typing import Any

from api.invoices.peppol_daily_report import MonthSends, NewRequest, PeppolDailyReport, ReportDelivery, render_peppol_daily_report


def _at(value: str | None) -> datetime | None:
  return datetime.fromisoformat(value) if value else None


def _delivery(row: dict[str, Any]) -> ReportDelivery:
  invoice = row["invoice"] or {}
  return ReportDelivery(
    **{key: value for key, value in row.items() if key not in ("invoice", "status_at", "submitted_at")},
    status_at=datetime.fromisoformat(row["status_at"]),
    submitted_at=_at(row["submitted_at"]),
    invoice_number=invoice.get("invoice_number"),
    invoice_total=invoice.get("total"),
    invoice_currency=invoice.get("currency"),
    customer_name=(invoice.get("customer") or {}).get("name"),
  )


def test_render_peppol_daily_report(parity_fixture, assert_parity) -> None:
  """renderPeppolDailyReport over 300 seeded reports: Stockholm times over both DST days, amounts, names, caps, details."""

  def run(report: dict[str, Any]) -> dict[str, str]:
    subject, body, html = render_peppol_daily_report(
      PeppolDailyReport(
        since=datetime.fromisoformat(report["since"]),
        until=datetime.fromisoformat(report["until"]),
        sends=[_delivery(row) for row in report["sends"]],
        failures=[_delivery(row) for row in report["failures"]],
        month=[MonthSends(row["companyId"], row["sent"], row["max"]) for row in report["month"]],
        switched_on=report["switchedOn"],
        paused=report["paused"],
        new_requests=[NewRequest(row["companyId"], datetime.fromisoformat(row["requestedAt"]), row["paying"]) for row in report["newRequests"]],
        open_requests=report["openRequests"],
        inbound=report["inbound"],
        names=report["names"],
      )
    )
    assert subject.startswith("[fortknox peppol]")
    return {"subject": subject.replace("[fortknox ", "[accounted ", 1), "text": body, "html": html}

  assert_parity(run, parity_fixture("invoicing/peppol_daily_report.expected.json.gz"))
