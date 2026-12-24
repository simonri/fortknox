"""The switch campaign: every company whose bank feed still runs through Enable Banking connects the bank again through
Open Payments before a deadline (port of src/lib/bank-feed/switch-campaign.ts). The one place that knows what the campaign is
and where a company stands in it; the worklist row, the notice line, the mails, the byrå column and the counter read it here.

- OPENPAYMENTS_SWITCH_DEADLINE (an ISO date) switches the campaign on; unset or malformed means off, everywhere.
- OPENPAYMENTS_SWITCH_MAILS=true lets the reminder cron and the byrå action send mail.
- A company's state is computed from its bank_connections rows, never stored: 'pending' when an active Enable Banking row at a
  bank Open Payments reaches has no Open Payments sibling yet, 'uncovered' when the only such rows are at banks Open Payments
  does not reach (file import is their path), 'done' otherwise. The dialog's switch supersedes the Enable Banking row, so a
  finished switch drops out of 'pending' without any write of ours.
- The campaign applies only where the door is open (bank_feed_door): a company the pilot does not admit gets no nudge.

A CompanySwitchState is a dict {state, pending, uncovered ([{connection_id, bank_name}]), open_payments, deadline, days_left,
passed, urgent}.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso, today_iso_stockholm
from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings
from api.transactions import bank_feed_connect
from api.transactions.bank_aggregator import LIVE_CONNECTION_STATUSES, aggregator_of
from api.transactions.bank_feed_coverage import UNCOVERED_BANK_NEEDLES, bank_covered_by_open_payments
from api.transactions.bank_feed_door import bank_feed_pilot_admits, open_company_bank_feed_door, starting_grants_exclude_trial
from api.transactions.bank_feed_match import match_bank_by_name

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


def _live(row: Mapping[str, Any], aggregator: str, statuses: Sequence[str]) -> bool:
  return aggregator_of(row) == aggregator and row["status"] in statuses and not row.get("superseded_by")


def switch_state_from(rows: Sequence[Mapping[str, Any]], deadline: str, now: datetime | None = None) -> dict[str, Any]:
  """switchStateFrom: where one company stands, from its live bank_connections rows. Pure."""
  open_payments = [row for row in rows if _live(row, "open_payments", LIVE_CONNECTION_STATUSES)]
  open_payments_banks = [{"name": row["bank_name"]} for row in open_payments if js_trim(row["bank_name"] or "")]
  pending: list[dict[str, str]] = []
  uncovered: list[dict[str, str]] = []
  for row in rows:
    if not _live(row, "enable_banking", ("active",)):
      continue
    connection = {"connection_id": str(row["id"]), "bank_name": row["bank_name"] or ""}
    if not bank_covered_by_open_payments(row["bank_name"]):
      uncovered.append(connection)
    elif match_bank_by_name(row["bank_name"], open_payments_banks) is None:
      pending.append(connection)
  days_left = switch_days_left(deadline, now)
  passed = days_left < 0
  return {
    "state": "pending" if pending else "uncovered" if uncovered else "done",
    "pending": pending,
    "uncovered": uncovered,
    "open_payments": len(open_payments),
    "deadline": deadline,
    "days_left": days_left,
    "passed": passed,
    "urgent": passed or days_left <= SWITCH_URGENT_DAYS,
  }


async def _live_rows(session: AsyncSession, company_ids: Sequence[str] | None) -> list[dict[str, Any]]:
  """The rows the state is computed from, of the given companies or (None) of every company with one."""
  rows = await session.execute(
    text(f"""
      SELECT id::text AS id, company_id::text AS company_id, bank_name, aggregator, status, superseded_by FROM bank_connections
      WHERE status = ANY(:statuses) AND superseded_by IS NULL {"" if company_ids is None else "AND company_id = ANY(CAST(:ids AS uuid[]))"}
      ORDER BY bank_connections.id
    """),
    {"statuses": list(LIVE_CONNECTION_STATUSES), **({} if company_ids is None else {"ids": list(company_ids)})},
  )
  return [dict(row) for row in rows.mappings()]


async def switch_state_for(session: AsyncSession, company_id: UUID, *, now: datetime | None = None) -> dict[str, Any] | None:
  """switchStateFor: where the company stands, or None when the campaign does not apply to it: the campaign is off, or the
  door is closed (no connector, not in the pilot, no paid plan)."""
  campaign = switch_campaign()
  if not campaign["on"] or not (await open_company_bank_feed_door(session, company_id))["ok"]:
    return None
  return switch_state_from(await _live_rows(session, [str(company_id)]), campaign["deadline"], now)


async def admitted_company_ids(session: AsyncSession, company_ids: Sequence[str]) -> set[str]:
  """admittedCompanyIds: the companies among `company_ids` the door admits, asked as a batch: the pilot list answers alone
  when it names companies, and one capability read covers every company when it says `*` (the door's grants)."""
  ids = list(dict.fromkeys(company_ids))
  if not ids or bank_feed_connect.get_bank_feed_connect() is None:
    return set()
  answers = {company_id: bank_feed_pilot_admits(company_id) for company_id in ids}
  admitted = {company_id for company_id, answer in answers.items() if answer == "yes"}
  need_capability = [company_id for company_id, answer in answers.items() if answer == "with_capability"]
  if need_capability:
    admitted |= await capabilities.get_company_ids_with_capability(
      session, need_capability, CAPABILITY.bank_sync, exclude_trial=starting_grants_exclude_trial()
    )
  return admitted


async def switch_states_for_companies(session: AsyncSession, company_ids: Sequence[str] | None, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
  """switchStatesForCompanies: where several companies stand (every company with a live row when `company_ids` is None): the
  live rows of all of them, then the door for the batch. A company the door does not admit is left out; a listed company
  without rows is 'done' with nothing to switch. Empty while the campaign is off."""
  campaign = switch_campaign()
  if not campaign["on"]:
    return {}
  ids = None if company_ids is None else list(dict.fromkeys(company_ids))
  by_company: dict[str, list[dict[str, Any]]] = {}
  for row in await _live_rows(session, ids):
    by_company.setdefault(row["company_id"], []).append(row)
  candidates = list(by_company) if ids is None else ids
  admitted = await admitted_company_ids(session, candidates)
  return {i: switch_state_from(by_company.get(i, []), campaign["deadline"], now) for i in candidates if i in admitted}


_PROGRESS_SQL = """
  WITH eb AS (
    SELECT b.company_id,
           coalesce(b.bank_name, '') AS bank,
           lower(btrim(coalesce(b.bank_name, ''))) AS bank_key,
           (b.status = 'revoked' AND b.superseded_by IS NOT NULL) AS superseded
    FROM bank_connections b
    WHERE b.aggregator = 'enable_banking'
      AND ((b.status = 'active' AND b.superseded_by IS NULL) OR (b.status = 'revoked' AND b.superseded_by IS NOT NULL))
  ),
  op AS (
    SELECT b.company_id, lower(btrim(b.bank_name)) AS bank_key
    FROM bank_connections b
    WHERE b.aggregator = 'open_payments'
      AND b.status IN ('active', 'pending_selection', 'expired', 'error')
      AND b.superseded_by IS NULL
      AND btrim(coalesce(b.bank_name, '')) <> ''
  ),
  classified AS (
    SELECT eb.company_id, eb.bank,
      CASE
        WHEN eb.superseded THEN 'switched'
        WHEN EXISTS (
          SELECT 1 FROM unnest(CAST(:uncovered AS text[])) AS n WHERE btrim(n) <> '' AND position(lower(btrim(n)) IN eb.bank_key) > 0
        ) THEN 'uncovered'
        WHEN eb.bank_key <> '' AND EXISTS (
          SELECT 1 FROM op
          WHERE op.company_id = eb.company_id
            AND (op.bank_key = eb.bank_key OR position(op.bank_key IN eb.bank_key) > 0 OR position(eb.bank_key IN op.bank_key) > 0)
        ) THEN 'switched'
        ELSE 'pending'
      END AS outcome
    FROM eb
  )
  SELECT {key} AS key,
         count(*) FILTER (WHERE outcome = 'pending') AS pending,
         count(*) FILTER (WHERE outcome = 'uncovered') AS uncovered,
         count(*) FILTER (WHERE outcome = 'switched') AS switched
  FROM classified
  GROUP BY {key}
  ORDER BY pending DESC, uncovered DESC, {key}
"""


async def bank_switch_progress_totals(session: AsyncSession, uncovered: Sequence[str] = UNCOVERED_BANK_NEEDLES) -> dict[str, Any]:
  """bankSwitchProgressTotals over the bank_switch_progress(p_uncovered) RPC: every Enable Banking row counted once, as pending,
  uncovered or switched, per company and per bank: {companies: {pending, uncovered, done}, connections: {pending, uncovered,
  switched}, banks: [{bank, pending, uncovered, switched}]}. Across every company; the pilot is not applied, since the counter
  is about what is left on Enable Banking, wherever. `uncovered` is the list of banks Open Payments does not reach."""
  params = {"uncovered": list(uncovered)}
  per_company = (await session.execute(text(_PROGRESS_SQL.format(key="company_id")), params)).all()
  per_bank = (await session.execute(text(_PROGRESS_SQL.format(key="bank")), params)).all()
  return {
    "companies": {
      "pending": sum(1 for c in per_company if c.pending > 0),
      "uncovered": sum(1 for c in per_company if c.pending == 0 and c.uncovered > 0),
      "done": sum(1 for c in per_company if c.pending == 0 and c.uncovered == 0),
    },
    "connections": {
      "pending": sum(c.pending for c in per_company),
      "uncovered": sum(c.uncovered for c in per_company),
      "switched": sum(c.switched for c in per_company),
    },
    "banks": [{"bank": b.key, "pending": b.pending, "uncovered": b.uncovered, "switched": b.switched} for b in per_bank],
  }


async def get_bank_switch_progress(session: AsyncSession, company_id: UUID, *, totals: bool, now: datetime | None = None) -> dict[str, Any]:
  """getBankSwitchProgress: `{campaign: {on, deadline, days_left, passed}, company, totals}`: the campaign, where this
  company stands (None when the campaign does not apply to it), and with `totals` (the TS's service-role client) the counts
  across companies."""
  campaign = switch_campaign()
  if not campaign["on"]:
    return {"campaign": {"on": False, "deadline": None, "days_left": None, "passed": False}, "company": None, "totals": None}
  days_left = switch_days_left(campaign["deadline"], now)
  return {
    "campaign": {"on": True, "deadline": campaign["deadline"], "days_left": days_left, "passed": days_left < 0},
    "company": await switch_state_for(session, company_id, now=now),
    "totals": await bank_switch_progress_totals(session) if totals else None,
  }
