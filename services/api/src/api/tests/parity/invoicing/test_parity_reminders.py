"""invoicing.api.27 against Node (fixtures from docs/port/tools/parity/record_invoicing_api27.py): whether an invoice is
reminded and at which level, and the reminder mail's subject, HTML and text."""

from decimal import Decimal
from typing import Any

from api.invoices.reminders_policy import ReminderHistoryEntry, ReminderInvoiceFacts, decide_reminder
from api.invoices.reminders_templates import render_reminder_email


def _facts(facts: dict[str, Any]) -> ReminderInvoiceFacts:
  return ReminderInvoiceFacts(
    kind=facts["kind"],
    status=facts["status"],
    invoice_date=facts["invoiceDate"],
    due_date=facts["dueDate"],
    remaining=Decimal(str(facts["remaining"])),
    credited=facts["credited"],
    delivery=facts["delivery"],
    imported=facts["imported"],
    autogiro=facts["autogiro"],
    recipient=facts["recipient"],
    customer_excluded=facts["customerExcluded"],
    with_collections=facts["withCollections"],
  )


def _entry(row: dict[str, Any]) -> ReminderHistoryEntry:
  return ReminderHistoryEntry(
    level=row["level"],
    status=row["status"],
    sent_on=row["sentOn"],
    provider_status=row["providerStatus"],
    response_type=row["responseType"],
    legacy=row["legacy"],
    outcome_unknown=row.get("outcomeUnknown"),
  )


def test_decide_reminder(parity_fixture: Any, assert_parity: Any) -> None:
  def run(case: dict[str, Any]) -> Any:
    return decide_reminder(
      today=case["today"],
      schedule=tuple(case["schedule"]["days"]),
      enabled_at=case["enabledAt"],
      invoice=_facts(case["invoice"]),
      history=[_entry(row) for row in case["history"]],
      picked=case["picked"],
    )

  assert_parity(run, parity_fixture("invoicing/reminder_decision.expected.json.gz"))


def test_render_reminder_email(parity_fixture: Any, assert_parity: Any) -> None:
  def run(case: dict[str, Any]) -> dict[str, str]:
    mail = render_reminder_email(
      level=case["level"],
      invoice=case["invoice"],
      customer=case["customer"],
      company=case["company"],
      amount=Decimal(str(case["amount"])),
      remaining=Decimal(str(case["remaining"])),
      pay_by=case["payBy"],
      overdue_days=case["overdueDays"],
      action_url=case["actionUrl"],
      reply_to=case["replyTo"],
    )
    return {"subject": mail.subject, "html": mail.html, "text": mail.text}

  assert_parity(run, parity_fixture("invoicing/reminder_email.expected.json.gz"))
