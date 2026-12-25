""" "Rättelse, inte momsredovisning" (src/lib/vat/momsredovisning-marks.ts, crm#1849): a person tells the momsdeklaration that a
posted verifikat the momsredovisning shapes catch is not a momsredovisning.

The shapes (vat_declaration_special_entries) recognise a manual momsredovisning by its lines, because intent is not recorded on
manual and imported verifikat. A correction that moves output VAT to 1650 next to a sales correction has the same lines as a
partial omföring, and every arithmetic narrowing of the shapes broke real momsredovisningar. So the tail gets an explicit answer
per verifikat: vat_momsredovisning_marks, append-only, the latest row per verifikat wins. A live mark makes the shapes skip the
verifikat (and its storno): the rutor read it and it no longer counts as the period's momsredovisning.

Only a verifikat the shapes catch can be marked: on any other the mark would change nothing while the person approving it read
that it does.

A mark changes what a declaration reads, so it follows the rules a booking follows: a posted verifikat, never the app's own
momsredovisning (source_type vat_settlement) and never a storno (it follows its original's mark), never in a closed or locked
period and never in a VAT period already filed (a filed period's changes must show on the Moms page, and a mark is no verifikat
the filed-period changes can name). Those checks live here.

Results are the TS's: `{"ok": True, ...}` or `{"ok": False, "code": ...}` with a MomsredovisningMarkErrorCode.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import period_status
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.reports import vat_declaration
from api.vat.filed_period_for_date import filed_vat_periods_of_dates
from api.vat.repository import VatMomsredovisningMarkRepository

type MomsredovisningMarkErrorCode = Literal[
  "JOURNAL_ENTRY_NOT_FOUND",
  "VAT_MARK_NOT_POSTED",
  "VAT_MARK_TAGGED_SETTLEMENT",
  "VAT_MARK_STORNO",
  "VAT_MARK_NOT_SHAPE",
  "VAT_MARK_PERIOD_LOCKED",
  "VAT_MARK_PERIOD_FILED",
  "VAT_MARK_NOT_FOUND",
]
type MarkAction = Literal["mark", "withdraw"]


class MomsredovisningMarkResult(TypedDict):
  journal_entry_id: str
  marked: bool  # True while the verifikat carries a live "not a momsredovisning" mark.
  changed: bool  # False when the verifikat was already in the asked state.


class MarkedMomsredovisningEntry(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str


class MomsredovisningMarkPreview(TypedDict):
  journal_entry_id: str
  verifikat: str  # The verifikat as the books name it, e.g. "A158".
  entry_date: str
  description: str
  marked_now: bool  # Whether the verifikat carries a live mark now.


def _refused(code: MomsredovisningMarkErrorCode) -> dict[str, Any]:
  return {"ok": False, "code": code}


async def is_marked_not_momsredovisning(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str) -> bool:
  """isMarkedNotMomsredovisning: True when the latest mark on the verifikat says it is no momsredovisning."""
  return await VatMomsredovisningMarkRepository(session, company_id).latest_action(journal_entry_id) == "not_momsredovisning"


async def list_marked_in_period(session: AsyncSession, company_id: UUID | str, period: Mapping[str, str]) -> list[MarkedMomsredovisningEntry]:
  """listMarkedInPeriod: the verifikat of the period ({start, end}) whose latest mark says they are no momsredovisning, oldest
  first, so the Moms page can name them and offer Ångra after the toast has gone. A marked verifikat annulled since nets out with
  its storno and can no longer be withdrawn (only a posted one can), so it is not offered."""
  rows = await VatMomsredovisningMarkRepository(session, company_id).list_marked_entries(period["start"], period["end"])
  return [
    {"journal_entry_id": row["id"], "voucher_series": row["voucher_series"], "voucher_number": row["voucher_number"], "entry_date": row["entry_date"]}
    for row in map(pg_row, rows)
  ]


async def preview_momsredovisning_mark(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str, action: MarkAction) -> dict[str, Any]:
  """previewMomsredovisningMark: what a mark or its withdrawal would do, `{ok, preview}`, with the same refusals, writing nothing:
  the staged MCP tools show it to the person who approves. A withdrawal of a verifikat that carries no mark is refused here too."""
  checked = await _check_mark_action(session, company_id, journal_entry_id, action)
  if not checked["ok"]:
    return checked
  entry = checked["entry"]
  preview: MomsredovisningMarkPreview = {
    "journal_entry_id": entry["id"],
    "verifikat": format_voucher(entry),
    "entry_date": entry["entry_date"],
    "description": entry["description"] or "",
    "marked_now": checked["marked_now"],
  }
  return {"ok": True, "preview": preview}


async def _check_mark_action(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str, action: MarkAction) -> dict[str, Any]:
  """Every check a mark or its withdrawal makes before anything is written, `{ok, entry, marked_now}`, so the preview an approver
  sees and the write refuse alike. A mark needs a verifikat the shapes catch (one already marked has nothing left to check:
  marking it again writes nothing); a withdrawal needs a live mark."""
  markable = await _markable_entry(session, company_id, journal_entry_id)
  if not markable["ok"]:
    return markable
  marked_now = await is_marked_not_momsredovisning(session, company_id, journal_entry_id)
  if action == "withdraw" and not marked_now:
    return _refused("VAT_MARK_NOT_FOUND")
  if action == "mark" and not marked_now and not await _caught_by_shapes(session, company_id, markable["entry"]):
    return _refused("VAT_MARK_NOT_SHAPE")
  return {"ok": True, "entry": markable["entry"], "marked_now": marked_now}


async def _caught_by_shapes(session: AsyncSession, company_id: UUID | str, entry: Mapping[str, Any]) -> bool:
  """Whether the momsdeklaration takes the verifikat for a momsredovisning: its own totals list it among the settlement-shaped
  entries. The shapes judge each verifikat by its own lines, so its own day answers as its whole VAT period would."""
  totals = await vat_declaration.fetch_vat_account_totals(session, company_id, entry["entry_date"], entry["entry_date"])
  return any(shaped["id"] == entry["id"] for shaped in totals["settlement_shaped_entries"])


async def _markable_entry(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str) -> dict[str, Any]:
  """The checks a mark and its withdrawal share, the verifikat and its period: `{ok, entry}`."""
  row = await VatMomsredovisningMarkRepository(session, company_id).get_entry(journal_entry_id)
  if row is None:
    return _refused("JOURNAL_ENTRY_NOT_FOUND")
  entry = pg_row(row)
  if entry["status"] != "posted":
    return _refused("VAT_MARK_NOT_POSTED")
  if entry["source_type"] == "vat_settlement":
    return _refused("VAT_MARK_TAGGED_SETTLEMENT")
  # A storno follows its original's mark (vat_declaration_special_entries): marked on its own, it would be read while the original
  # it annuls stays out.
  if entry["source_type"] == "storno" or entry["reverses_id"]:
    return _refused("VAT_MARK_STORNO")

  period = await period_status.resolve_period_status_for_date(session, company_id, entry["entry_date"])
  if period.status != "open":
    return _refused("VAT_MARK_PERIOD_LOCKED")
  if entry["entry_date"] in await filed_vat_periods_of_dates(session, company_id, [entry["entry_date"]]):
    return _refused("VAT_MARK_PERIOD_FILED")
  return {"ok": True, "entry": entry}


async def mark_not_momsredovisning(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, journal_entry_id: UUID | str) -> dict[str, Any]:
  """markNotMomsredovisning: mark a posted verifikat as a correction, not the period's momsredovisning: `{ok, data}`."""
  checked = await _check_mark_action(session, company_id, journal_entry_id, "mark")
  if not checked["ok"]:
    return checked
  if not checked["marked_now"]:
    await VatMomsredovisningMarkRepository(session, company_id).insert(journal_entry_id, "not_momsredovisning", user_id)
  data: MomsredovisningMarkResult = {"journal_entry_id": checked["entry"]["id"], "marked": True, "changed": not checked["marked_now"]}
  return {"ok": True, "data": data}


async def withdraw_not_momsredovisning(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, journal_entry_id: UUID | str) -> dict[str, Any]:
  """withdrawNotMomsredovisning: withdraw the mark: the shapes decide again whether it is a momsredovisning."""
  checked = await _check_mark_action(session, company_id, journal_entry_id, "withdraw")
  if not checked["ok"]:
    return checked
  await VatMomsredovisningMarkRepository(session, company_id).insert(journal_entry_id, "withdrawn", user_id)
  data: MomsredovisningMarkResult = {"journal_entry_id": checked["entry"]["id"], "marked": False, "changed": True}
  return {"ok": True, "data": data}
