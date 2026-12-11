# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The registrant's side of the batched attest mail; port of src/lib/email/attest-notice-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.common.format import format_currency, format_date
from api.companies import service as companies
from api.mailer.attest_mail_layout import AttestMailButton, attest_mail_html, attest_mail_list, attest_mail_paragraph, escape_html

# The template's name, as the send log speaks of it.
ATTEST_NOTICE_TEMPLATE = "supplier_invoice_attest_notice"


@dataclass(frozen=True, slots=True)
class AttestNoticeEmailInvoice:
  supplier_name: str
  # The supplier's invoice number, or None (the ankomstnummer is shown instead).
  invoice_number: str | None
  arrival_number: int
  total: Decimal
  currency: str
  due_date: str


@dataclass(frozen=True, slots=True)
class AttestNoticeEmailData:
  # overdue: the due date passed without attest. blocked: nobody can attest under the current rules.
  kind: Literal["overdue", "blocked"]
  company_name: str
  invoices: list[AttestNoticeEmailInvoice]
  # overdue: the supplier invoice list; blocked: the attest rules.
  url: str
  # Why the recipient gets it: they registered the invoices, or they keep the company's books in the registrant's place.
  reason: Literal["registrant", "fallback"]
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _invoice_line(invoice: AttestNoticeEmailInvoice) -> str:
  label = f"faktura {invoice.invoice_number}" if invoice.invoice_number else f"ankomstnummer {invoice.arrival_number}"
  return f"{invoice.supplier_name}, {label}, {format_currency(invoice.total, invoice.currency)}, förfaller {format_date(invoice.due_date)}"


def generate_attest_notice_email_subject(data: AttestNoticeEmailData) -> str:
  only = data.invoices[0] if len(data.invoices) == 1 else None
  if data.kind == "overdue":
    return (
      f"{only.supplier_name} {format_currency(only.total, only.currency)} har passerat förfallodagen utan attest"
      if only
      else f"{len(data.invoices)} leverantörsfakturor har passerat förfallodagen utan attest"
    )
  return (
    f"Ingen kan attestera {only.supplier_name} {format_currency(only.total, only.currency)}"
    if only
    else f"{len(data.invoices)} leverantörsfakturor kan inte attesteras"
  )


def _body(data: AttestNoticeEmailData) -> str:
  one = len(data.invoices) == 1
  if data.kind == "overdue":
    return (
      f"Fakturan nedan till {data.company_name} har passerat förfallodagen och är fortfarande inte attesterad, så den betalas inte. Påminn attestanten, så kan den betalas när attesten är klar."
      if one
      else f"Fakturorna nedan till {data.company_name} har passerat förfallodagen och är fortfarande inte attesterade, så de betalas inte. Påminn attestanten, så kan de betalas när attesten är klar."
    )
  return (
    f"Med attestreglerna som gäller i {data.company_name} kan ingen attestera fakturan nedan, till exempel för att den enda attestanten registrerade den själv. Den betalas inte förrän någon kan attestera den. Lägg till en attestant, eller slå på Den som registrerar får också attestera, under Inställningar, Attest."
    if one
    else f"Med attestreglerna som gäller i {data.company_name} kan ingen attestera fakturorna nedan, till exempel för att den enda attestanten registrerade dem själv. De betalas inte förrän någon kan attestera dem. Lägg till en attestant, eller slå på Den som registrerar får också attestera, under Inställningar, Attest."
  )


def _footer(data: AttestNoticeEmailData, app_name: str) -> str:
  why = (
    f"Du får mejlet för att du registrerade fakturorna i {data.company_name}."
    if data.reason == "registrant"
    else f"Du får mejlet för att du är ägare eller administratör i {data.company_name} och den som registrerade fakturorna inte längre är med i bolaget."
  )
  return f"{why} Står du i ett annat bolag i {app_name}, byt till {data.company_name} först."


def _button_label(data: AttestNoticeEmailData) -> str:
  return "Öppna leverantörsfakturorna" if data.kind == "overdue" else "Öppna attestreglerna"


def _app_name(data: AttestNoticeEmailData) -> str:
  return data.app_name if data.app_name is not None else companies.get_branding().app_name


def generate_attest_notice_email_html(data: AttestNoticeEmailData) -> str:
  """The registrant's side of the batched attest mail: told once when an invoice passes its due date without attest,
  and once when nobody can attest it under the current rules, so it never waits in silence. Swedish only, like the
  other attest surfaces."""
  app_name = _app_name(data)
  return attest_mail_html(
    title=generate_attest_notice_email_subject(data),
    body_html=f"""{attest_mail_paragraph(_body(data))}
      {attest_mail_list([escape_html(_invoice_line(i)) for i in data.invoices])}""",
    button=AttestMailButton(label=_button_label(data), url=data.url),
    footer=_footer(data, app_name),
    app_name=app_name,
  )


def generate_attest_notice_email_text(data: AttestNoticeEmailData) -> str:
  app_name = _app_name(data)
  return "\n".join([_body(data), "", *(f"- {_invoice_line(i)}" for i in data.invoices), "", f"{_button_label(data)}: {data.url}", "", _footer(data, app_name)])
