"""Does the ledger already hold a skattekonto event? The checks behind every door that books one, and the refusals they word
(extensions/general/skatteverket/lib/skattekonto-booking.ts, the guard half).

A verifikat may carry the event on the skattekonto account (a twin, skattekonto_match.py), hold it in aggregate or by the ledger plan
(the reconciliation's own arithmetic, here), or book it without that account at all (skattekonto_direct.py). The first two are answered by
linking the row, the third by leaving it unbooked. Any is booked over only for a stated reason, which the verifikat's notes keep."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.format import format_currency
from api.common.skatteverket_types import SkattekontoLedgerCoverInfo, SkattekontoLedgerCoverInfoEntry, SkattekontoLedgerTwin
from api.common.zod import js_trim
from api.reconciliation.skattekonto_reconciliation import get_skattekonto_reconciliation_status
from api.skatteverket.skattekonto_direct import CounterLine, is_cash_account
from api.skatteverket.skattekonto_match import MatchCandidate

DUPLICATE_REASON_MAX_LENGTH = 500

_MAX_COVER_ENTRIES = 5
_MAX_NAMED = 3


@dataclass(frozen=True, slots=True)
class LedgerHolding:
  """What the ledger holds of the open rows that have no verifikat of their own. `cover`: the rows up to a date that unlinked verifikat
  hold in aggregate (a summarised year-end voucher, crm#1043). `planned`: the rows the ledger plan assigns to one verifikat (a monthly
  summary from the previous system, PH 171), whatever their date."""

  account: str
  cover: Mapping[str, Any] | None
  planned: Mapping[str, Mapping[str, Any]]

  def hold_of(self, row_id: str) -> SkattekontoLedgerCoverInfo | None:
    """What holds the row. The plan names the one verifikat, the more exact answer, so it wins over the cover."""
    if hold := self.planned.get(row_id):
      return {
        "account_number": self.account,
        "through_date": hold["to_date"],
        "kind": "planned_link",
        "event_count": len(hold["event_ids"]),
        "event_total": hold["total"],
        "event_ids": hold["event_ids"],
        "entries": [_cover_entry(hold["entry"])],
        "entry_count": 1,
      }
    if self.cover and row_id in self.cover["event_ids"]:
      return cover_info(self.cover)
    return None

  def hold_of_all(self, row_ids: Sequence[str]) -> SkattekontoLedgerCoverInfo | None:
    """The same for several rows together: an answer only when every one is held."""
    holds = [self.hold_of(row_id) for row_id in row_ids]
    return holds[0] if holds and all(holds) else None


def _cover_entry(entry: Mapping[str, Any]) -> SkattekontoLedgerCoverInfoEntry:
  return {
    "journal_entry_id": entry["journal_entry_id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "entry_date": entry["entry_date"],
    "description": entry["description"],
    "status": entry["status"],
    "open_amount": entry["open_amount"],
  }


def cover_info(cover: Mapping[str, Any]) -> SkattekontoLedgerCoverInfo:
  """The reconciliation's cover as a refusal carries it: the totals and the largest verifikat."""
  return {
    "account_number": cover["account_number"],
    "through_date": cover["through_date"],
    "kind": cover["kind"],
    "event_count": cover["event_count"],
    "event_total": cover["event_total"],
    "entries": [_cover_entry(entry) for entry in cover["entries"][:_MAX_COVER_ENTRIES]],
    "entry_count": len(cover["entries"]),
  }


async def find_ledger_holding(session: AsyncSession, company_id: UUID | str, account: str | None = None) -> LedgerHolding | None:
  """One bridge computation whatever the number of rows; None when the company has no skattekonto. Raises when the ledger cannot be read:
  no answer is safe without it."""
  status = await get_skattekonto_reconciliation_status(session, company_id, account=account)
  if status is None:
    return None
  account_number = status.status["account_number"]
  if status.ledger_read_failed:
    raise RuntimeError(f"Kunde inte kontrollera om händelsen redan finns i bokföringen: konto {account_number} kunde inte läsas. Försök igen.")
  return LedgerHolding(account_number, status.cover, status.planned_holds)


def ledger_twin_of(candidate: MatchCandidate) -> SkattekontoLedgerTwin:
  twin: SkattekontoLedgerTwin = {
    "journal_entry_id": candidate.journal_entry_id,
    "voucher_series": candidate.voucher_series,
    "voucher_number": candidate.voucher_number,
    "entry_date": candidate.entry_date,
    "description": candidate.description,
    "status": candidate.status,
  }
  if candidate.combined_with:
    twin["combined_with"] = [row.as_companion() for row in candidate.combined_with]
  return twin


def _named(entries: Sequence[SkattekontoLedgerTwin]) -> str:
  """ "verifikat A14 (2026-02-28)", up to three, and how many more."""
  shown = [
    f"verifikat {format_voucher(entry)} ({entry['entry_date']})" if entry["voucher_number"] else f"ett utkast ({entry['entry_date']})"
    for entry in entries[:_MAX_NAMED]
  ]
  rest = len(entries) - len(shown)
  if rest > 0:
    return f"{', '.join(shown)} och {rest} till"
  return f"{', '.join(shown[:-1])} och {shown[-1]}" if len(shown) > 1 else shown[0]


def ledger_twin_message(twins: Sequence[SkattekontoLedgerTwin], *, settled: bool = True, account: str) -> str:
  """The refusal naming the twins and the way out. A row Skatteverket has not carried out yet cannot be linked: wait, and link it then."""
  companions = len(twins[0].get("combined_with") or []) if len(twins) == 1 else 0
  if len(twins) > 1:
    target = "rätt verifikat"
  elif companions == 1:
    target = "det tillsammans med en annan rad på skattekontot"
  elif companions:
    target = f"det tillsammans med {companions} andra rader på skattekontot"
  else:
    target = "det"
  way_out = (
    f"Koppla raden till {target} i stället för att bokföra händelsen en gång till."
    if settled
    else f"Skatteverket har inte genomfört händelsen ännu: vänta tills den är genomförd och koppla då raden till {target} i stället för att bokföra händelsen en gång till."  # noqa: E501
  )
  return " ".join(
    [
      f"Händelsen finns redan i bokföringen: {_named(twins)} innehåller den redan på konto {account}.",
      way_out,
      "Bokför ändå bara om händelsen verkligen har inträffat två gånger.",
    ]
  )


def ledger_cover_message(cover: SkattekontoLedgerCoverInfo) -> str:
  """The refusal for a row a summarised verifikat already holds: what the arithmetic shows, which verifikat, and the way out."""
  account, count = cover["account_number"], cover["event_count"]
  shown = [
    f"{format_voucher(entry)} ({entry['entry_date']})" if entry["voucher_number"] else f"utan nummer ({entry['entry_date']})"
    for entry in cover["entries"][:_MAX_NAMED]
  ]
  rest = cover["entry_count"] - len(shown)
  entries = f"{', '.join(shown)} och {rest} till" if rest > 0 else ", ".join(shown)
  total = format_currency(cover["event_total"], "SEK", minimum_fraction_digits=2)
  if cover["kind"] == "planned_link":
    held = {1: "den här händelsen", 2: "den här händelsen och en annan obokförd händelse"}.get(
      count, f"den här händelsen och {count - 1} andra obokförda händelser"
    )
    return " ".join(
      [
        f"Händelsen finns redan i bokföringen: verifikat {entries} på konto {account} är inte kopplat till någon händelse",
        f"och motsvarar på öret {held} ({total}).",
        "Koppla händelserna till verifikatet i stället för att bokföra dem en gång till (Avstämning, Skattekonto, Koppla föreslagna).",
        "Bokför ändå bara om händelsen verkligen saknas i bokföringen.",
      ]
    )
  rows = "den obokförda händelsen" if count == 1 else f"de {count} obokförda händelserna"
  through = cover["through_date"]
  proof = (
    f"Verifikat på konto {account} som inte är kopplade till någon händelse ({entries}) motsvarar exakt {rows} t.o.m. {through} ({total})."
    if cover["kind"] == "events_equal"
    else f"Konto {account} stämmer redan med Skatteverket per {through} fast {rows} t.o.m. det datumet ({total}) saknar egna verifikat: de ingår i verifikat som inte är kopplade till någon händelse ({entries})."  # noqa: E501
  )
  return " ".join(
    [
      f"Händelsen ser redan ut att vara bokförd. {proof}",
      "Koppla händelserna till verifikatet i stället för att bokföra dem en gång till (Avstämning, Skattekonto, Matcha manuellt).",
      "Det verifikatet innehåller utöver händelserna står kvar som återstående belopp.",
      "Bokför ändå bara om händelsen verkligen saknas i bokföringen.",
    ]
  )


def ledger_direct_message(holders: Sequence[SkattekontoLedgerTwin], counter: CounterLine, account: str) -> str:
  """The refusal for an event booked without the skattekonto. The verifikat has no line there to link, so linking is no way out."""
  amount = format_currency(abs(counter.net), "SEK", minimum_fraction_digits=2)
  what = f"betalningen, {amount} på konto {counter.account}," if is_cash_account(counter.account) else f"{amount} på konto {counter.account} direkt mot banken,"
  return " ".join(
    [
      f"Händelsen finns redan i bokföringen utan skattekontot: {_named(holders)} bokför redan {what} utan någon rad på konto {account}.",
      "Bokförs raden kommer händelsen med två gånger.",
      f"Låt raden vara obokförd (ignorera den), eller rätta verifikatet så att betalningen går via konto {account} och koppla sedan raden till det.",
      "Bokför ändå bara om händelsen verkligen saknas i bokföringen.",
    ]
  )


def normalise_duplicate_reason(reason: Any) -> str | None:
  """The reason on one line and capped; None when none was given, which is no override."""
  if not isinstance(reason, str):
    return None
  return re.sub(r"\s+", " ", js_trim(reason))[:DUPLICATE_REASON_MAX_LENGTH] or None


def duplicate_override_note(reason: str, held_in: Sequence[SkattekontoLedgerTwin], account: str) -> str:
  """The verifikat's note of a booking over a guard: what already held the event and why it was booked anyway, so an auditor reads the
  decision where the entry is (BFNAR 2013:2 p. 9.16)."""
  names = ", ".join(format_voucher(entry) if entry["voucher_number"] else f"utkast {entry['entry_date']}" for entry in held_in[:5])
  return f"Bokförd trots att bokföringen redan innehåller händelsen ({names or f'verifikat på konto {account}'}). Skäl: {reason}"
