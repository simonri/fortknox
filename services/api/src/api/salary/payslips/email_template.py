"""The payslip link email (port of src/lib/salary/payslips/email-template.ts, ported early by salary.api.01): Swedish
only (employee-facing). No salary data and no attachment, just the secure link. Names are user input and escaped."""

from dataclasses import dataclass

from api.mailer.user_text import escape_html, sanitize_subject_line
from api.salary.payslips.links import PAYSLIP_LINK_TTL_DAYS

MONTH_NAMES_SV = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")


@dataclass(frozen=True, slots=True)
class PayslipLinkEmail:
  subject: str
  html: str
  text: str


def build_payslip_link_email(
  *, employee_first_name: str, company_name: str, period_year: int, period_month: int, payment_date: str, url: str
) -> PayslipLinkEmail:
  month_name = MONTH_NAMES_SV[period_month - 1]
  subject = sanitize_subject_line(f"Lönespecifikation {month_name} {period_year} — {company_name}")
  first_name = escape_html(employee_first_name)
  company = escape_html(company_name)
  link = escape_html(url)
  html = f"""<p>Hej {first_name},</p>
<p>Din lönespecifikation för {month_name} {period_year} finns att hämta via länken nedan.</p>
<p><a href="{link}">Visa lönespecifikation</a></p>
<p>Utbetalningsdag: {escape_html(payment_date)}<br>
Länken är personlig och giltig i {PAYSLIP_LINK_TTL_DAYS} dagar.</p>
<p>Med vänliga hälsningar,<br>{company}</p>"""
  text = f"""Hej {employee_first_name},

Din lönespecifikation för {month_name} {period_year} finns att hämta här:
{url}

Utbetalningsdag: {payment_date}
Länken är personlig och giltig i {PAYSLIP_LINK_TTL_DAYS} dagar.

Med vänliga hälsningar,
{company_name}"""
  return PayslipLinkEmail(subject=subject, html=html, text=text)
