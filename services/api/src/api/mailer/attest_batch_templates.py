# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The batched attest mail to an attester; port of src/lib/email/attest-batch-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.common.format import format_currency, format_date
from api.mailer.attest_mail_layout import AttestMailButton, attest_mail_html, attest_mail_paragraph, escape_html

# The template's name, as the send log speaks of it.
ATTEST_BATCH_TEMPLATE = "supplier_invoice_attest_batch"


@dataclass(frozen=True, slots=True)
class AttestBatchEmailInvoice:
  """One invoice the mail asks about."""

  supplier_name: str
  # The supplier's invoice number, or None (the ankomstnummer is shown instead).
  invoice_number: str | None
  arrival_number: int
  total: Decimal
  currency: str
  due_date: str


@dataclass(frozen=True, slots=True)
class AttestBatchEmailData:
  # request: the round of newly registered invoices; reminder: the ones due soon, still waiting.
  kind: Literal["request", "reminder"]
  company_name: str
  # Every invoice waiting on the attester, soonest due first.
  invoices: list[AttestBatchEmailInvoice]
  # Who registered them, when it is one person.
  registered_by: str | None
  # The page with every invoice: approve them all or reject one.
  url: str
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _invoice_label(invoice: AttestBatchEmailInvoice) -> str:
  return f"faktura {invoice.invoice_number}" if invoice.invoice_number else f"ankomstnummer {invoice.arrival_number}"


def _invoice_line(invoice: AttestBatchEmailInvoice) -> str:
  return f"{invoice.supplier_name}, {_invoice_label(invoice)}, {format_currency(invoice.total, invoice.currency)}, förfaller {format_date(invoice.due_date)}"


def generate_attest_batch_email_subject(data: AttestBatchEmailData) -> str:
  """One invoice by supplier and amount, several by count."""
  if len(data.invoices) == 1:
    only = data.invoices[0]
    what = f"{only.supplier_name} {format_currency(only.total, only.currency)}"
    return f"Påminnelse: attestera {what}, förfaller {format_date(only.due_date)}" if data.kind == "reminder" else f"Attestera {what}"
  count = f"{len(data.invoices)} leverantörsfakturor väntar på din attest"
  return f"Påminnelse: {count}" if data.kind == "reminder" else count


def _intro(data: AttestBatchEmailData) -> str:
  one = len(data.invoices) == 1
  registered = f" {data.registered_by} har registrerat {'den' if one else 'dem'}." if data.registered_by else ""
  if data.kind == "reminder":
    return (
      f"En leverantörsfaktura till {data.company_name} förfaller snart och väntar fortfarande på din attest.{registered}"
      if one
      else f"De här leverantörsfakturorna till {data.company_name} förfaller snart och väntar fortfarande på din attest.{registered}"
    )
  return (
    f"En leverantörsfaktura till {data.company_name} väntar på din attest.{registered}"
    if one
    else f"{len(data.invoices)} leverantörsfakturor till {data.company_name} väntar på din attest.{registered}"
  )


def _how(data: AttestBatchEmailData) -> str:
  return (
    "Den betalas inte förrän den är attesterad. Knappen öppnar en sida med underlaget, där du godkänner eller nekar den. Du behöver inte logga in."
    if len(data.invoices) == 1
    else "De betalas inte förrän de är attesterade. Knappen öppnar en sida med underlagen, där du godkänner alla på en gång eller nekar en enskild. Du behöver inte logga in."
  )


_FOOTER = "Länken är personlig och gäller i sju dagar. Om du inte väntade dig det här mejlet kan du bortse från det. Du kan stänga av mejlen under Inställningar, Attest."


def generate_attest_batch_email_html(data: AttestBatchEmailData) -> str:
  """Plain and short, like the single invoice's attest mail it replaces: the invoices waiting, one button to the page
  with all of them and the URL in clear text beside it (so the mail does not pattern-match phishing). No button
  decides anything by itself: a mail scanner that follows links approves nothing. Swedish only, like the other
  attest surfaces."""
  rows = "".join(
    f"""<tr>
          <td style="padding: 8px 0; border-top: 1px solid #eee; font-size: 14px;"><strong>{escape_html(i.supplier_name)}</strong><br><span style="color: #666;">{escape_html(_invoice_label(i))}, förfaller {escape_html(format_date(i.due_date))}</span></td>
          <td style="padding: 8px 0 8px 16px; border-top: 1px solid #eee; font-size: 14px; text-align: right; white-space: nowrap;">{escape_html(format_currency(i.total, i.currency))}</td>
        </tr>"""
    for i in data.invoices
  )
  return attest_mail_html(
    title=generate_attest_batch_email_subject(data),
    body_html=f"""{attest_mail_paragraph(_intro(data))}
      <table role="presentation" style="width: 100%; border-collapse: collapse; margin: 0 0 16px 0;">{rows}</table>
      {attest_mail_paragraph(_how(data))}""",
    button=AttestMailButton(label="Granska och attestera", url=data.url),
    show_url=True,
    footer=_FOOTER,
    app_name=data.app_name,
  )


def generate_attest_batch_email_text(data: AttestBatchEmailData) -> str:
  return "\n".join(
    [
      _intro(data),
      "",
      *(f"- {_invoice_line(i)}" for i in data.invoices),
      "",
      _how(data),
      "",
      f"Granska och attestera: {data.url}",
      "",
      _FOOTER,
    ]
  )
