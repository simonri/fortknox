# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The bank switch campaign's mails; port of src/lib/email/bank-switch-templates.ts.

The announcement (once per company), the reminder (at 14, 7, 3 and 1 days before the deadline) and the sunset mail
on the day the old feed stops, the first day after the deadline (once: from today the old connection fetches
nothing). Swedish, short, what to do: one button to the switch, a line that the history is kept, the deadline, and
for a byrå-managed company the note that the client's own BankID is what signs the switch. A company whose banks the
new provider does not reach gets `uncovered` instead, once: the feed ends on the deadline and the bank statement is
imported as a file from then on. Same calm chrome as the consent expiry mail (consent_notification_templates): no
red, the destination URL in plain text beside the button, signed by the app.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from api.common.format import format_date_long
from api.common.zod import js_trim
from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS, escape_html

type BankSwitchEmailKind = Literal["announcement", "reminder", "sunset", "uncovered"]

SERIF = "Georgia, 'Times New Roman', serif"


@dataclass(frozen=True, slots=True)
class BankSwitchEmailData:
  kind: BankSwitchEmailKind
  # The banks still to switch (for `uncovered`, the banks the new provider does not reach), as their Enable Banking rows name them.
  bank_names: list[str]
  # The campaign deadline (ISO date).
  deadline: str
  # Whole days to the deadline; negative once it has passed.
  days_left: int
  # Where the switch is done: the connection's deep link, or Kopplingar when several banks wait; for `uncovered`, the bank file import.
  switch_url: str
  # The company the connection belongs to; shown so the recipient knows which one, never used as the sender.
  company_name: str
  # The company is a byrå's client: the switch still needs the client's own BankID.
  byra_managed: bool
  # For a switch mail: the company's other banks, the ones the new provider does not reach (their path is the file import).
  uncovered_bank_names: list[str] = field(default_factory=list)


def join_bank_names(names: Sequence[str]) -> str:
  """ "Swedbank", "Swedbank och SEB", "Swedbank, SEB och Nordea"."""
  clean = [t for t in (js_trim(n) for n in names) if t]
  if len(clean) == 0:
    return "banken"
  if len(clean) == 1:
    return clean[0]
  return f"{', '.join(clean[:-1])} och {clean[-1]}"


def _dagar(n: int) -> str:
  return f"{n} {'dag' if n == 1 else 'dagar'}"


@dataclass(frozen=True, slots=True)
class _Lines:
  title: str
  intro: str
  how_to: str
  # The company's banks the new provider does not reach, in a switch mail: their file import.
  uncovered: str | None
  history: str
  byra: str | None
  button: str
  # The deadline row's label.
  date_label: str
  # Where else the page is, after the button's URL.
  elsewhere: str


_HISTORY = "Historiken behålls: redan hämtade transaktioner, kontona och bokföringen påverkas inte."


def _uncovered_lines(data: BankSwitchEmailData) -> _Lines:
  """The mail to a company whose banks the new provider does not reach: the feed ends on the deadline, then the file
  import."""
  banks = join_bank_names(data.bank_names)
  several = len(data.bank_names) > 1
  date = format_date_long(data.deadline, "sv")
  return _Lines(
    title=f"{'Kopplingarna' if several else 'Kopplingen'} till {banks} slutar hämta transaktioner {date}",
    intro=f"Transaktionerna från {banks} hämtas i dag genom en leverantör vi slutar använda, och den nya leverantören når inte {'de bankerna' if several else 'banken'} än. Efter {date} hämtas inga nya transaktioner därifrån.",
    how_to=f"Så gör du: ladda ner kontoutdraget från {banks} som fil (CSV eller camt) och importera det under Importera, Bankfil. Välj samma bokföringskonto som i dag, så känns redan hämtade transaktioner igen.",
    uncovered=None,
    history=_HISTORY,
    byra=None,
    button="Importera bankfil",
    date_label="Hämtas till",
    elsewhere="Du kan också logga in som vanligt och gå till Importera och sedan Bankfil.",
  )


def _lines(data: BankSwitchEmailData) -> _Lines:
  if data.kind == "uncovered":
    return _uncovered_lines(data)
  banks = join_bank_names(data.bank_names)
  several = len(data.bank_names) > 1
  date = format_date_long(data.deadline, "sv")
  passed = data.days_left < 0
  koppling = "bankkopplingarna" if several else "bankkopplingen"
  uncovered_banks = [t for t in (js_trim(n) for n in data.uncovered_bank_names) if t]

  if data.kind == "sunset":
    title = "Från i dag hämtar den gamla kopplingen inga transaktioner"
    intro = f"Den tidigare leverantören av {koppling} till {banks} har stängts, så inga nya transaktioner hämtas förrän banken är kopplad igen genom den nya. Koppla banken igen så fortsätter hämtningen, och det som hänt sedan stoppet hämtas ikapp."
  elif passed:
    title = f"Hämtningen från {banks} har stoppats"
    intro = f"Den tidigare leverantören har stängts och inga nya transaktioner hämtas från {banks}. Koppla banken igen så fortsätter hämtningen, och det som hänt sedan stoppet hämtas ikapp."
  elif data.kind == "announcement":
    title = f"{'Bankkopplingarna' if several else 'Bankkopplingen'} till {banks} byter leverantör"
    intro = f"Transaktionerna från {banks} hämtas i dag genom en leverantör vi slutar använda. Senast {date} behöver du koppla banken igen genom den nya. Gör du det inte stannar hämtningen den dagen."
  else:
    title = f"Påminnelse: byt {koppling} till {banks} senast {date}"
    intro = (
      f"Bytet av {koppling} till {banks} är inte gjort än, och i dag är sista dagen. Efter i dag hämtas inga nya transaktioner förrän banken är kopplad igen."
      if data.days_left == 0
      else f"Bytet av {koppling} till {banks} är inte gjort än. Det är {_dagar(data.days_left)} kvar till {date}; efter det hämtas inga nya transaktioner förrän banken är kopplad igen."
    )

  if len(uncovered_banks) == 0:
    uncovered = None
  elif passed:
    uncovered = f"{join_bank_names(uncovered_banks)} nås inte av den nya leverantören: importera kontoutdrag därifrån som fil under Importera, Bankfil."
  else:
    uncovered = (
      f"{join_bank_names(uncovered_banks)} nås inte av den nya leverantören: efter {date} importerar du kontoutdrag därifrån som fil under Importera, Bankfil."
    )

  return _Lines(
    title=title,
    intro=intro,
    how_to=f"Så gör du: öppna länken nedan, välj Byt till ny koppling och signera med BankID hos banken. Det tar cirka två minuter{' per bank' if several else ''}.",
    uncovered=uncovered,
    history=_HISTORY,
    byra=(
      "Bytet signeras med BankID av någon som har behörighet till företagets konton hos banken, så det behöver göras av er på företaget, inte av byrån."
      if data.byra_managed
      else None
    ),
    button="Byt bankkopplingarna" if several else "Byt bankkoppling",
    date_label="Senast",
    elsewhere="Du kan också logga in som vanligt och gå till Inställningar och sedan Kopplingar.",
  )


def generate_bank_switch_email_subject(data: BankSwitchEmailData) -> str:
  suffix = f" - {data.company_name}" if data.company_name else ""
  return f"{_lines(data).title}{suffix}"


def generate_bank_switch_email_html(data: BankSwitchEmailData) -> str:
  branding = companies.get_branding()
  app_name, support_email = branding.app_name, branding.support_email
  lines = _lines(data)
  banks = escape_html(join_bank_names(data.bank_names))
  company_name = escape_html(data.company_name)
  date = format_date_long(data.deadline, "sv")
  url = escape_html(data.switch_url)
  uncovered = f'<p style="margin: 0 0 14px 0; font-size: 15px;">{escape_html(lines.uncovered)}</p>' if lines.uncovered else ""
  byra = f'<p style="margin: 0 0 28px 0; font-size: 15px;">{escape_html(lines.byra)}</p>' if lines.byra else ""
  company_row = (
    f"""
        <tr>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #9ca3af;">Företag</td>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #111111;">{company_name}</td>
        </tr>
        """
    if company_name
    else ""
  )
  for_company = f" för {company_name}" if company_name else ""

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape_html(lines.title)}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 560px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border: 1px solid #e7e5e0; border-radius: 12px; padding: 40px;">

      <div style="font-family: {SERIF}; font-size: 19px; color: #111111; margin-bottom: 28px;">
        {escape_html(app_name)}
      </div>

      <h1 style="margin: 0 0 16px 0; font-family: {SERIF}; font-size: 23px; font-weight: 400; color: #111111; line-height: 1.3;">
        {escape_html(lines.title)}
      </h1>

      <p style="margin: 0 0 14px 0; font-size: 15px;">{escape_html(lines.intro)}</p>
      <p style="margin: 0 0 14px 0; font-size: 15px;">{escape_html(lines.how_to)}</p>
      {uncovered}
      <p style="margin: 0 0 {"14px" if lines.byra else "28px"} 0; font-size: 15px;">{escape_html(lines.history)}</p>
      {byra}

      <table role="presentation" style="width: 100%; border-collapse: collapse; margin-bottom: 28px; font-size: 14px;">
        <tr>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #9ca3af; width: 90px;">Bank</td>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #111111;">{banks}</td>
        </tr>
        {company_row}
        <tr>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; border-bottom: 1px solid #ececea; color: #9ca3af;">{escape_html(lines.date_label)}</td>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; border-bottom: 1px solid #ececea; color: #111111;">{date}</td>
        </tr>
      </table>

      <div style="margin-bottom: 12px;">
        <a href="{url}" style="display: inline-block; background: #1a1a1a; color: #ffffff; padding: 12px 26px; border-radius: 99px; text-decoration: none; font-weight: 500; font-size: 14px;">
          {escape_html(lines.button)}
        </a>
      </div>

      <p style="margin: 0 0 32px 0; font-size: 13px; color: #9ca3af;">
        Knappen leder till {url}.<br>
        {escape_html(lines.elsewhere)}
      </p>

      <div style="padding-top: 20px; border-top: 1px solid #ececea;">
        <p style="margin: 0 0 12px 0; font-size: 14px; color: #374151;">
          Med vänliga hälsningar,<br>
          <strong>{escape_html(app_name)}</strong>
        </p>
        <p style="margin: 0; font-size: 12.5px; color: #9ca3af;">
          Du får det här mejlet eftersom det finns en bankkoppling i {escape_html(app_name)}{for_company}.
          Undrar du något? Mejla <a href="mailto:{escape_html(support_email)}" style="color: #6b7280;">{escape_html(support_email)}</a>.
        </p>
      </div>
    </div>
  </div>
</body>
</html>
"""


def generate_bank_switch_email_text(data: BankSwitchEmailData) -> str:
  branding = companies.get_branding()
  app_name, support_email = branding.app_name, branding.support_email
  lines = _lines(data)
  date = format_date_long(data.deadline, "sv")

  text = f"{lines.title}\n\n"
  text += f"{lines.intro}\n\n"
  text += f"{lines.how_to}\n\n"
  if lines.uncovered:
    text += f"{lines.uncovered}\n\n"
  text += f"{lines.history}\n\n"
  if lines.byra:
    text += f"{lines.byra}\n\n"
  text += f"Bank: {join_bank_names(data.bank_names)}\n"
  if data.company_name:
    text += f"Företag: {data.company_name}\n"
  text += f"{lines.date_label}: {date}\n"
  text += f"\n{lines.button}: {data.switch_url}\n"
  text += f"{lines.elsewhere}\n\n"
  text += "Med vänliga hälsningar,\n"
  text += f"{app_name}\n\n"
  for_company = f" för {data.company_name}" if data.company_name else ""
  text += f"Du får det här mejlet eftersom det finns en bankkoppling i {app_name}{for_company}. Undrar du något? Mejla {support_email}.\n"
  return text
