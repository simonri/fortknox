"""What the attester decided, mailed back to the registrant; port of src/lib/email/attest-decision-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.common.format import format_currency, format_date
from api.companies import service as companies
from api.mailer.attest_mail_layout import AttestMailButton, attest_mail_html, attest_mail_list, attest_mail_paragraph, escape_html

# The template's name, as the send log speaks of it.
ATTEST_DECISION_TEMPLATE = "supplier_invoice_attest_decision"


@dataclass(frozen=True, slots=True)
class AttestDecisionEmailInvoice:
  """One invoice in the mail, with what the attester decided on it."""

  supplier_name: str
  # The supplier's invoice number, or None (the ankomstnummer is shown instead).
  invoice_number: str | None
  arrival_number: int
  total: Decimal
  currency: str
  due_date: str
  decision: Literal["approved", "rejected"]
  # The attester's comment on a rejection; None when none was given.
  comment: str | None


@dataclass(frozen=True, slots=True)
class AttestDecisionEmailData:
  company_name: str
  # Who decided: the attester's name, else their address.
  attester_name: str
  # Every invoice the attester decided in one go, approved and rejected alike.
  invoices: list[AttestDecisionEmailInvoice]
  # The supplier invoice list, on the Att betala tab when something was approved.
  list_url: str
  # Why the recipient gets it: they registered the invoices, or they keep the company's books in the registrant's place.
  reason: Literal["registrant", "fallback"]
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _invoice_label(invoice: AttestDecisionEmailInvoice) -> str:
  return f"faktura {invoice.invoice_number}" if invoice.invoice_number else f"ankomstnummer {invoice.arrival_number}"


def _invoice_line(invoice: AttestDecisionEmailInvoice) -> str:
  return f"{invoice.supplier_name}, {_invoice_label(invoice)}, {format_currency(invoice.total, invoice.currency)}, förfaller {format_date(invoice.due_date)}"


def _split(data: AttestDecisionEmailData) -> tuple[list[AttestDecisionEmailInvoice], list[AttestDecisionEmailInvoice]]:
  return [i for i in data.invoices if i.decision == "approved"], [i for i in data.invoices if i.decision == "rejected"]


def generate_attest_decision_email_subject(data: AttestDecisionEmailData) -> str:
  """One line that says what happened: one invoice by name and amount, several by count, and a mixed answer as an
  answer."""
  approved, rejected = _split(data)
  who = data.attester_name
  if len(data.invoices) == 1:
    only = data.invoices[0]
    verb = "godkände" if only.decision == "approved" else "nekade"
    return f"{who} {verb} {only.supplier_name} {format_currency(only.total, only.currency)}"
  if len(rejected) == 0:
    return f"{who} godkände {len(approved)} fakturor till {data.company_name}"
  if len(approved) == 0:
    return f"{who} nekade {len(rejected)} fakturor till {data.company_name}"
  return f"{who} har svarat på {len(data.invoices)} fakturor till {data.company_name}"


def _footer(data: AttestDecisionEmailData, app_name: str) -> str:
  why = (
    f"Du får mejlet för att du registrerade fakturorna i {data.company_name}."
    if data.reason == "registrant"
    else f"Du får mejlet för att du är ägare eller administratör i {data.company_name} och den som registrerade fakturorna inte längre är med i bolaget."
  )
  return f"{why} Står du i ett annat bolag i {app_name}, byt till {data.company_name} först."


def _app_name(data: AttestDecisionEmailData) -> str:
  return data.app_name if data.app_name is not None else companies.get_branding().app_name


def _list_item(invoice: AttestDecisionEmailInvoice, with_comment: bool) -> str:
  comment = f'<br><span style="color: #666;">Kommentar: {escape_html(invoice.comment)}</span>' if with_comment and invoice.comment else ""
  return f"{escape_html(_invoice_line(invoice))}{comment}"


def _list(items: list[AttestDecisionEmailInvoice], with_comment: bool) -> str:
  return attest_mail_list([_list_item(i, with_comment) for i in items])


def generate_attest_decision_email_html(data: AttestDecisionEmailData) -> str:
  """Plain and short, like the attest request it answers: the decision, the invoices ready to pay, the rejected ones
  with the attester's comment, and one button to the supplier invoice list. The recipient keeps the books of a
  Swedish company, so Swedish only, like the other attest surfaces."""
  app_name = _app_name(data)
  approved, rejected = _split(data)
  approved_block = (
    f'<p style="margin: 0 0 8px 0; font-size: 15px;"><strong>Redo att betala</strong>: attesterade och kan betalas nu.</p>{_list(approved, False)}'
    if len(approved) > 0
    else ""
  )
  rejected_block = (
    f'<p style="margin: 0 0 8px 0; font-size: 15px;"><strong>Nekade</strong>: betalas inte.</p>{_list(rejected, True)}' if len(rejected) > 0 else ""
  )
  return attest_mail_html(
    title=generate_attest_decision_email_subject(data),
    body_html=f"""{attest_mail_paragraph(f"{data.attester_name} har svarat på attesten för {data.company_name}.")}
      {approved_block}
      {rejected_block}""",
    button=AttestMailButton(label="Öppna leverantörsfakturorna", url=data.list_url),
    footer=_footer(data, app_name),
    app_name=app_name,
  )


def generate_attest_decision_email_text(data: AttestDecisionEmailData) -> str:
  app_name = _app_name(data)
  approved, rejected = _split(data)
  lines = [f"{data.attester_name} har svarat på attesten för {data.company_name}.", ""]
  if len(approved) > 0:
    lines.extend(["Redo att betala: attesterade och kan betalas nu.", *(f"- {_invoice_line(i)}" for i in approved), ""])
  if len(rejected) > 0:
    lines.append("Nekade: betalas inte.")
    for i in rejected:
      lines.append(f"- {_invoice_line(i)}")
      if i.comment:
        lines.append(f"  Kommentar: {i.comment}")
    lines.append("")
  lines.extend([f"Öppna leverantörsfakturorna: {data.list_url}", "", _footer(data, app_name)])
  return "\n".join(lines)
