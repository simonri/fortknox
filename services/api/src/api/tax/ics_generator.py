"""The ICS calendar feed for Apple Calendar and Google Calendar (port of src/lib/calendar/ics-generator.ts), with the
part of the `ics` npm package 3.12.0 (ISC) it used: the VCALENDAR/VEVENT/VALARM text, line folding and escaping, byte for
byte (docs/port/DECISIONS.md, tax.api.01).

The package wrote every duration as `P<weeks><days>T<time>` and kept the `T` when no time followed (`-P14DT`), which RFC
5545 section 3.3.6 forbids and calendar apps may drop; the TS rewrote those afterwards. They are written right here.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from api.common.dates import stockholm_wall_time_to_utc
from api.common.format import intl_decimal
from api.common.runes import runes

UID_DOMAIN = "accounted.se"


@dataclass(frozen=True, slots=True)
class _Event:
  uid: str
  title: str
  start: str
  """The DTSTART line's parameters and value."""
  duration: str
  description: str
  categories: tuple[str, ...]
  status: str
  alarm_days: Sequence[int]


def _event_uid(kind: str, id_: Any) -> str:
  """A stable UID, so calendar apps recognise an updated event."""
  return f"{kind}-{id_}@{UID_DOMAIN}"


# ── deadlines ────────────────────────────────────────────────────────────────────────────────────────────────

_TAX_TYPE_LABELS = {
  "moms_monthly": "Momsdeklaration (månad)",
  "moms_quarterly": "Momsdeklaration (kvartal)",
  "moms_yearly": "Momsdeklaration (år)",
  "f_skatt": "Preliminärskatt (F-skatt)",
  "arbetsgivardeklaration": "Arbetsgivardeklaration",
  "skatteinbetalning": "Skatteinbetalning (storföretag)",
  "inkomstdeklaration_ef": "Inkomstdeklaration EF",
  "inkomstdeklaration_ab": "Inkomstdeklaration AB",
  "inkomstdeklaration_ekonomisk_forening": "Inkomstdeklaration 2 (ekonomisk förening)",
  "inkomstdeklaration_ideell_forening": "Inkomstdeklaration 3 (ideell förening)",
  "arsredovisning": "Årsredovisning",
  "arsredovisning_ekonomisk_forening": "Årsredovisning och revisionsberättelse",
  "arsstamma": "Årsstämma",
  "foreningsstamma": "Föreningsstämma",
  "forenklat_arsbokslut": "Förenklat årsbokslut",
  "periodisk_sammanstallning": "Periodisk sammanställning",
}

_STATUS_LABELS = {
  "upcoming": "Kommande",
  "action_needed": "Åtgärd krävs",
  "in_progress": "Pågår",
  "submitted": "Inskickad",
  "confirmed": "Bekräftad",
  "overdue": "Försenad",
}


def _deadline_description(deadline: Mapping[str, Any]) -> str:
  lines: list[str] = []
  if tax_type := deadline.get("tax_deadline_type"):
    lines.append(f"Typ: {_TAX_TYPE_LABELS.get(tax_type, tax_type)}")
  if period := deadline.get("tax_period"):
    lines.append(f"Period: {period}")
  if notes := deadline.get("notes"):
    lines.append(f"\nNoteringar: {notes}")
  if status := deadline.get("status"):
    lines.append(f"\nStatus: {_STATUS_LABELS.get(status, status)}")
  return "\n".join(lines)


def _deadline_event(deadline: Mapping[str, Any]) -> _Event:
  deadline_type = deadline["deadline_type"]
  if deadline_type is None:
    raise ValueError("a deadline without a type has no calendar category")  # as the package's schema refused it
  # Deadline times are Swedish wall-clock times (09:00 when none is set); written as local time they followed the
  # server's zone (UTC), so 09:00 showed as 10:00 or 11:00. To the minute.
  starts_at = stockholm_wall_time_to_utc(deadline["due_date"], deadline.get("due_time") or "09:00")
  reminder_offsets = deadline.get("reminder_offsets")
  return _Event(
    uid=_event_uid("deadline", deadline["id"]),
    title=deadline["title"],
    start=f":{starts_at:%Y%m%dT%H%M}00Z",
    duration="PT1H",
    description=_deadline_description(deadline),
    categories=("Deadline", "Skatt" if deadline_type == "tax" else deadline_type),
    status="CONFIRMED" if deadline.get("is_completed") else "TENTATIVE",
    alarm_days=[7, 1] if reminder_offsets is None else reminder_offsets,
  )


# ── invoices ─────────────────────────────────────────────────────────────────────────────────────────────────

_INVOICE_STATUS_LABELS = {
  "draft": "Utkast",
  "sent": "Skickad",
  "paid": "Betald",
  "overdue": "Förfallen",
  "cancelled": "Makulerad",
  "credited": "Krediterad",
}


def _invoice_event(invoice: Mapping[str, Any]) -> _Event:
  customer_name = (invoice.get("customer") or {}).get("name")
  lines = [
    f"Belopp: {intl_decimal(invoice['total'])} {invoice['currency']}",
    f"Status: {_INVOICE_STATUS_LABELS.get(invoice['status'], invoice['status'])}",
  ]
  if customer_name:
    lines.append(f"Kund: {customer_name}")
  number = invoice["invoice_number"]
  return _Event(
    uid=_event_uid("invoice", invoice["id"]),
    title=f"Faktura #{'null' if number is None else number} - {customer_name or 'Okänd kund'}",
    start=f";VALUE=DATE:{invoice['due_date'].replace('-', '')}",
    duration="P1D",
    description="\n".join(lines),
    categories=("Faktura",),
    status="CONFIRMED" if invoice["status"] == "paid" else "TENTATIVE",
    alarm_days=(3, 1),
  )


# ── the ics package's text ───────────────────────────────────────────────────────────────────────────────────


def _encode_new_lines(value: str) -> str:
  return re.sub(r"\r?\n", r"\\n", value)


def _format_text(value: str) -> str:
  return _encode_new_lines(value.replace("\\", "\\\\")).replace(";", "\\;").replace(",", "\\,")


def _fold_line(line: str) -> str:
  """At most 75 characters (as `runes` splits them) on the first line, 74 on the ones after it."""
  parts = runes(line)
  chunks = [parts[:75], *(parts[i : i + 74] for i in range(75, len(parts), 74))]
  return "\r\n\t".join("".join(chunk) for chunk in chunks)


def _event_lines(event: _Event, stamp: str) -> list[str]:
  lines = [f"UID:{_encode_new_lines(event.uid)}"]
  if event.title:
    lines.append(f"SUMMARY:{_format_text(event.title)}")
  lines += [f"DTSTAMP:{stamp}", f"DTSTART{event.start}"]
  if event.description:
    lines.append(f"DESCRIPTION:{_format_text(event.description)}")
  lines += [f"STATUS:{event.status}", f"CATEGORIES:{_encode_new_lines(','.join(event.categories))}", f"DURATION:{event.duration}"]
  for days in event.alarm_days:
    trigger = f"-P{days}D" if days else "PT0S"
    lines += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Påminnelse", f"TRIGGER:{trigger}", "END:VALARM"]
  return ["BEGIN:VEVENT", *map(_fold_line, lines), "END:VEVENT"]


def generate_calendar_feed(
  deadlines: Sequence[Mapping[str, Any]],
  invoices: Sequence[Mapping[str, Any]],
  *,
  include_tax_deadlines: bool,
  include_invoices: bool,
  now: datetime | None = None,
) -> str:
  """The company's feed.

  `include_tax_deadlines` governs SYSTEM-generated deadlines only: the user's own manual deadlines always appear in the
  feed."""
  visible = [d for d in deadlines if include_tax_deadlines or d.get("source") != "system"]
  events = [_deadline_event(d) for d in visible if d["deadline_type"] == "tax"]
  events += [_deadline_event(d) for d in visible if d["deadline_type"] != "tax"]
  if include_invoices:
    events += [_invoice_event(invoice) for invoice in invoices]

  stamp = f"{now or datetime.now(UTC):%Y%m%dT%H%M%SZ}"
  lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "CALSCALE:GREGORIAN", "PRODID:adamgibbons/ics", "METHOD:PUBLISH", "X-PUBLISHED-TTL:PT1H"]
  for event in events:
    lines += _event_lines(event, stamp)
  return "".join(f"{line}\r\n" for line in [*lines, "END:VCALENDAR"])
