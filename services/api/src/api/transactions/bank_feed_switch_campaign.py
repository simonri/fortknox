"""The switch campaign: every company whose bank feed still runs through Enable Banking connects the bank again through
Open Payments before a deadline (port of src/lib/bank-feed/switch-campaign.ts; the parts the environment alone decides,
ported early by banking.delta.07: a company's state, the byrå batch and the counter come with banking.api.12).

OPENPAYMENTS_SWITCH_DEADLINE (an ISO date) switches the campaign on; unset or malformed means off, everywhere.
OPENPAYMENTS_SWITCH_MAILS=true lets the reminder cron and the byrå action send mail.
"""

import re
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso, today_iso_stockholm
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.settings import settings
from api.transactions.bank_feed_coverage import bank_covered_by_open_payments

SWITCH_URGENT_DAYS = 14
"""Inside this many days of the deadline the worklist row moves to the top and the reminders start."""
SWITCH_REMINDER_DAYS = (14, 7, 3, 1)
"""The days before the deadline on which the cron mails a reminder (once each)."""

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def switch_campaign() -> dict[str, Any]:
  """switchCampaign: `{on, deadline}` as the environment declares it."""
  raw = js_trim(settings.OPENPAYMENTS_SWITCH_DEADLINE)
  if not _ISO_DATE.fullmatch(raw):
    return {"on": False, "deadline": None}
  try:
    date.fromisoformat(raw)
  except ValueError:
    return {"on": False, "deadline": None}
  return {"on": True, "deadline": raw}


def switch_mails_enabled() -> bool:
  """switchMailsEnabled: whether the campaign may send mail at all (the cron and the byrå action both ask)."""
  return js_trim(settings.OPENPAYMENTS_SWITCH_MAILS).lower() == "true"


def switch_days_left(deadline: str, now: datetime | None = None) -> int:
  """switchDaysLeft: whole Swedish calendar days from today to the deadline; 0 on the day, negative after."""
  return int(days_between_iso(today_iso_stockholm(now), deadline))


def enable_banking_sunset(now: datetime | None = None) -> bool:
  """enableBankingSunset: the campaign is on and its deadline has passed (Stockholm calendar day). From that day the
  Enable Banking feed is over for every company at once; nothing changes on the deadline day itself."""
  campaign = switch_campaign()
  return campaign["on"] and switch_days_left(campaign["deadline"], now) < 0


ENABLE_BANKING_SUNSET_MESSAGE = "Den gamla bankkopplingen har upphört. Byt till ny koppling för att fortsätta hämta transaktioner."
"""What a refused sync says (ENABLE_BANKING_SUNSET), the error registry's message_sv."""


def enable_banking_closed_to_new() -> bool:
  """enableBankingClosedToNew: whether Enable Banking takes no new connection and no renewal, from the moment the
  campaign is on. The feed of the connections that exist runs on until the sunset."""
  return bool(switch_campaign()["on"])


ENABLE_BANKING_CLOSED_MESSAGE = "Den gamla bankkopplingen tar inte emot nya kopplingar."
"""What a refused Enable Banking connect, renewal or reuse opens with (ENABLE_BANKING_CLOSED), the registry's text."""


def enable_banking_closed_message(bank_name: str | None) -> str:
  """enableBankingClosedMessage: the refusal with where that bank goes instead, when the bank is known."""
  bank = js_trim(bank_name or "")
  if not bank:
    return f"{ENABLE_BANKING_CLOSED_MESSAGE} Koppla banken med BankID under Kopplingar i stället, eller importera kontoutdrag som fil om banken inte finns där."
  if bank_covered_by_open_payments(bank):
    return f"{ENABLE_BANKING_CLOSED_MESSAGE} Koppla {bank} med BankID under Kopplingar i stället, så hämtas transaktionerna genom den nya leverantören."
  return f"{ENABLE_BANKING_CLOSED_MESSAGE} {bank} nås inte av den nya leverantören: importera kontoutdrag därifrån som fil under Importera, Bankfil."


async def get_bank_switch_progress(session: AsyncSession, company_id: UUID, *, totals: bool) -> dict[str, Any]:
  """getBankSwitchProgress: `{campaign: {on, deadline, days_left, passed}, company, totals}`: the campaign, where this
  company stands, and with `totals` (the TS's service-role client) the counts across companies."""
  raise PortStub("src/lib/bank-feed/switch-campaign.ts:getBankSwitchProgress")
