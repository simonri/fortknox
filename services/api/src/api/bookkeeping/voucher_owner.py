"""Which object owns a verifikat, and what to do there instead (port of src/lib/core/bookkeeping/voucher-owner.ts).

Some verifikat are the books of an object that lives outside the ledger: an invoice's registration, a periodisering's
monthly upplösning, a depreciation in the asset register, a payroll run's postings. Vänd or Rätta on such a verifikat
changes the books and leaves the object as it was: the invoice stays open in reskontran, the schedule counts the month
as posted, and a later Kreditera reverses the invoice a second time. The object's own action keeps both in step, so
every surface that offers Vänd or Rätta asks this module first and leads with that action: the verifikat page and list,
the dashboard and v1 reverse/correct routes, and the MCP staging of gnubok_reverse_journal_entry and
gnubok_correct_entry.

It never refuses anything itself: the reversal hooks do. Payment vouchers have no owner here: their Vänd runs a reversal
hook that keeps the invoice in step.

A storno or correction belongs to whatever its chain root belongs to (correction_chain_root): reverse_entry books
'storno' and correct_entry 'correction', so the owner is read off the original.

Owners are found by the voucher's own source columns or by the register row that points at it, never by an invoice's
journal_entry_id: that pointer can name a reversed voucher whose replacement is an unlinked import twin.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.correction_chain import correction_chain_root
from api.bookkeeping.creditable_statuses import is_creditable_invoice_status, is_creditable_supplier_invoice_status

log = structlog.get_logger("voucher-owner")

type VoucherOwnerKind = Literal["invoice", "credit_note", "supplier_invoice", "supplier_credit_note", "accrual_schedule", "asset", "salary_run"]

type VoucherOwnerAction = Literal[
  "credit_invoice", "open_invoice", "credit_supplier_invoice", "open_supplier_invoice", "open_accrual", "open_asset", "open_salary_run"
]


class VoucherOwner(TypedDict):
  kind: VoucherOwnerKind
  # The owner's id, of the table `kind` names (polymorphic, like a journal entry's source_id).
  owner_id: str
  # What the owner is known by: the invoice or supplier invoice number, the payroll period (YYYY-MM), the asset's name,
  # the periodisering's text. None when it has none (a supplier invoice stored without a number).
  label: str | None
  # The owner's own page in the dashboard.
  href: str
  action: VoucherOwnerAction
  # Where `action` is done: the credit flow for a Kreditera, else the owner's page.
  action_href: str
  # The MCP tool that does the action for an agent, when there is one.
  tool: str | None
  # One sentence for an API caller or agent: whose verifikat this is and what to do there.
  hint_sv: str
  hint_en: str


class VoucherOwnerEntry(TypedDict):
  """A verifikat as the resolver reads it; the source columns are fetched when absent."""

  id: str
  source_type: NotRequired[str | None]
  source_id: NotRequired[str | None]
  correction_of_id: NotRequired[str | None]
  reverses_id: NotRequired[str | None]


@dataclass(frozen=True, slots=True)
class VoucherOwnerSource:
  kind: VoucherOwnerKind
  via: Literal["source_id", "depreciation_schedules", "asset_disposal"]


# The source types an owner books, and where the owner is found: the voucher's own source_id (the engine writes the
# owner's id there), or the register row whose foreign key points at the voucher (the voucher carries no owner id: a
# depreciation is booked as 'year_end', an asset disposal as 'system', beside year-end and system entries that have no
# owner).
VOUCHER_OWNER_SOURCES: Mapping[str, VoucherOwnerSource] = MappingProxyType(
  {
    "invoice_created": VoucherOwnerSource("invoice", "source_id"),
    "credit_note": VoucherOwnerSource("credit_note", "source_id"),
    "supplier_invoice_registered": VoucherOwnerSource("supplier_invoice", "source_id"),
    "supplier_credit_note": VoucherOwnerSource("supplier_credit_note", "source_id"),
    "accrual": VoucherOwnerSource("accrual_schedule", "source_id"),
    "salary_payment": VoucherOwnerSource("salary_run", "source_id"),
    "year_end": VoucherOwnerSource("asset", "depreciation_schedules"),
    "system": VoucherOwnerSource("asset", "asset_disposal"),
  }
)

_CHAIN_SOURCE_TYPES = ("storno", "correction")


def may_have_voucher_owner(source_type: str | None) -> bool:
  """mayHaveVoucherOwner: whether a verifikat of this source type can have an owner at all, so a list asks only for
  those: the owned source types and the storno and correction rows that inherit their root's owner."""
  if not source_type:
    return False
  return source_type in VOUCHER_OWNER_SOURCES or source_type in _CHAIN_SOURCE_TYPES


@dataclass(frozen=True, slots=True)
class _Text:
  sv: str
  en: str


_ACTION_TOOLS: dict[VoucherOwnerAction, str | None] = {
  "credit_invoice": "gnubok_credit_invoice",
  "open_invoice": None,
  "credit_supplier_invoice": "gnubok_credit_supplier_invoice",
  "open_supplier_invoice": None,
  "open_accrual": "gnubok_list_accrual_schedules",
  "open_asset": None,
  "open_salary_run": "gnubok_correct_salary_run",
}

_OWNER_NAMES: dict[VoucherOwnerKind, _Text] = {
  "invoice": _Text("faktura", "invoice"),
  "credit_note": _Text("kreditfaktura", "credit note"),
  "supplier_invoice": _Text("leverantörsfaktura", "supplier invoice"),
  "supplier_credit_note": _Text("leverantörskreditfaktura", "supplier credit note"),
  "accrual_schedule": _Text("periodisering", "accrual"),
  "asset": _Text("anläggningstillgång", "fixed asset"),
  "salary_run": _Text("lönekörning", "payroll run"),
}

_ACTION_HINTS: dict[VoucherOwnerAction, _Text] = {
  "credit_invoice": _Text(
    "Kreditera fakturan i stället, så följer fakturan, kundreskontran och periodiseringarna med.",
    "Credit the invoice instead, so the invoice, the receivables ledger and its accruals follow.",
  ),
  "open_invoice": _Text(
    "Ändra den på fakturan i stället, så följer reskontran med.",
    "Change it on the invoice instead, so the ledger follows.",
  ),
  "credit_supplier_invoice": _Text(
    "Kreditera fakturan i stället, så följer fakturan, leverantörsreskontran och periodiseringarna med.",
    "Credit the invoice instead, so the invoice, the payables ledger and its accruals follow.",
  ),
  "open_supplier_invoice": _Text(
    "Ändra den på fakturan i stället, så följer reskontran med.",
    "Change it on the invoice instead, so the ledger follows.",
  ),
  "open_accrual": _Text(
    "Ändra periodiseringen i stället, annars räknar den månaden som bokförd.",
    "Change the accrual instead, or it keeps counting the month as posted.",
  ),
  "open_asset": _Text(
    "Ändra i anläggningsregistret i stället, annars räknar registret med verifikationen.",
    "Change it in the fixed asset register instead, or the register keeps counting the voucher.",
  ),
  "open_salary_run": _Text(
    "Korrigera hela lönekörningen i stället, så vänds alla dess verifikationer tillsammans.",
    "Correct the whole payroll run instead, so all its vouchers are reversed together.",
  ),
}

# What an open_supplier_invoice hint says when the invoice's page offers something particular: Ångra kreditering is there
# only on a credited invoice (and is where a supplier credit note is undone), and a paid or part-paid invoice's page
# changes nothing of its verifikat. The paid hint names no tool: it also reaches a storno or correction in the chain and
# a verifikat in a locked period, where correct_entry_lines_inline refuses.
_UNCREDIT_HINT = _Text(
  "Ändra den på fakturan i stället (Ångra kreditering), så följer reskontran med.",
  "Change it on the invoice instead (Undo credit), so the ledger follows.",
)
_PAID_HINT = _Text(
  "Fakturan är betald eller delbetald: dess sida ändrar inte verifikationen, och fakturan följer inte med en rättelse.",
  "The invoice is paid or part-paid: its page does not change the voucher, and the invoice does not follow a correction.",
)


def _owner(
  kind: VoucherOwnerKind, owner_id: str, label: str | None, action: VoucherOwnerAction, href: str, action_href: str | None = None, hint: _Text | None = None
) -> VoucherOwner:
  """withHint over the owner found. `hint` replaces the action's own."""
  name = _OWNER_NAMES[kind]
  labelled = f" {label}" if label else ""
  advice = hint or _ACTION_HINTS[action]
  return {
    "kind": kind,
    "owner_id": owner_id,
    "label": label,
    "action": action,
    "href": href,
    "action_href": action_href or href,
    "tool": _ACTION_TOOLS[action],
    "hint_sv": f"Verifikationen hör till {name.sv}{labelled}. {advice.sv}",
    "hint_en": f"This voucher belongs to {name.en}{labelled}. {advice.en}",
  }


async def _read_one(session: AsyncSession, sql: str, company_id: UUID | str, row_id: str) -> dict[str, Any] | None:
  """`.maybeSingle()` with its `{ error }` unread, as the TS: a refused read answers no row. Its own savepoint, so the
  action the owner rides on still commits."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), {"c": str(company_id), "id": str(row_id)})).mappings().one_or_none()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


_ENTRY_SQL = """
  SELECT id::text AS id, source_type, source_id::text AS source_id, correction_of_id::text AS correction_of_id, reverses_id::text AS reverses_id
    FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)
"""
_INVOICE_SQL = "SELECT id::text AS id, invoice_number, status FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)"
_SUPPLIER_INVOICE_SQL = """
  SELECT id::text AS id, supplier_invoice_number, status, credited_invoice_id::text AS credited_invoice_id
    FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)
"""
_ACCRUAL_SQL = "SELECT id::text AS id, description FROM accrual_schedules WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)"
_SALARY_RUN_SQL = "SELECT id::text AS id, period_year, period_month FROM salary_runs WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)"

_DEPRECIATION_ASSET_SQL = """
  SELECT a.id::text AS id, a.name FROM depreciation_schedules r JOIN assets a ON a.id = r.asset_id
   WHERE r.company_id = CAST(:c AS uuid) AND r.journal_entry_id = CAST(:id AS uuid) LIMIT 1
"""
# The register rows that point at a 'system' voucher: the asset's disposal, a K3 component replacement (owned by the
# asset whose component it took off the books) and a nedskrivning or its reversal.
_SYSTEM_ASSET_SQL = (
  "SELECT id::text AS id, name FROM assets WHERE company_id = CAST(:c AS uuid) AND disposal_journal_entry_id = CAST(:id AS uuid) LIMIT 1",
  """
  SELECT a.id::text AS id, a.name FROM asset_components r JOIN assets a ON a.id = r.asset_id
   WHERE r.company_id = CAST(:c AS uuid) AND r.derecognition_journal_entry_id = CAST(:id AS uuid) LIMIT 1
  """,
  """
  SELECT a.id::text AS id, a.name FROM asset_value_adjustments r JOIN assets a ON a.id = r.asset_id
   WHERE r.company_id = CAST(:c AS uuid) AND r.journal_entry_id = CAST(:id AS uuid) LIMIT 1
  """,
)


async def _invoice_owner(session: AsyncSession, company_id: UUID | str, kind: VoucherOwnerKind, source_id: str) -> VoucherOwner | None:
  row = await _read_one(session, _INVOICE_SQL, company_id, source_id)
  if row is None:
    return None
  href = f"/invoices/{row['id']}"
  if kind == "invoice" and is_creditable_invoice_status(row["status"]):
    return _owner(kind, row["id"], row["invoice_number"], "credit_invoice", href, f"{href}/credit")
  return _owner(kind, row["id"], row["invoice_number"], "open_invoice", href)


async def _supplier_invoice_owner(session: AsyncSession, company_id: UUID | str, kind: VoucherOwnerKind, source_id: str) -> VoucherOwner | None:
  row = await _read_one(session, _SUPPLIER_INVOICE_SQL, company_id, source_id)
  if row is None:
    return None
  number, status = row["supplier_invoice_number"], row["status"]
  if kind == "supplier_credit_note":
    # Ångra kreditering lives on the invoice the credit note credits.
    target = row["credited_invoice_id"] or row["id"]
    return _owner(kind, row["id"], number, "open_supplier_invoice", f"/supplier-invoices/{target}", hint=_UNCREDIT_HINT)
  href = f"/supplier-invoices/{row['id']}"
  if is_creditable_supplier_invoice_status(status):
    return _owner(kind, row["id"], number, "credit_supplier_invoice", href, f"{href}?action=credit")
  # The page offers Ångra kreditering on a credited invoice only.
  hint = _UNCREDIT_HINT if status == "credited" else _PAID_HINT if status in ("paid", "partially_paid") else None
  return _owner(kind, row["id"], number, "open_supplier_invoice", href, hint=hint)


async def _asset_owner(session: AsyncSession, company_id: UUID | str, via: str, entry_id: str) -> VoucherOwner | None:
  """Register rows that point at the voucher (no owner id on the voucher)."""
  for sql in (_DEPRECIATION_ASSET_SQL,) if via == "depreciation_schedules" else _SYSTEM_ASSET_SQL:
    asset = await _read_one(session, sql, company_id, entry_id)
    if asset is not None:
      return _owner("asset", asset["id"], asset["name"], "open_asset", "/assets")
  return None


async def _find_owner(session: AsyncSession, company_id: UUID | str, root: Mapping[str, Any]) -> VoucherOwner | None:
  source = VOUCHER_OWNER_SOURCES.get(root["source_type"]) if root["source_type"] else None
  if source is None:
    return None
  if source.via != "source_id":
    return await _asset_owner(session, company_id, source.via, root["id"])
  source_id = root["source_id"]
  if not source_id:
    return None
  if source.kind in ("invoice", "credit_note"):
    return await _invoice_owner(session, company_id, source.kind, source_id)
  if source.kind in ("supplier_invoice", "supplier_credit_note"):
    return await _supplier_invoice_owner(session, company_id, source.kind, source_id)
  if source.kind == "accrual_schedule":
    schedule = await _read_one(session, _ACCRUAL_SQL, company_id, source_id)
    if schedule is None:
      return None
    return _owner("accrual_schedule", schedule["id"], schedule["description"] or None, "open_accrual", "/bookkeeping/periodiseringar")
  run = await _read_one(session, _SALARY_RUN_SQL, company_id, source_id)
  if run is None:
    return None
  return _owner("salary_run", run["id"], f"{run['period_year']}-{run['period_month']:02d}", "open_salary_run", f"/salary/runs/{run['id']}")


async def resolve_voucher_owner(session: AsyncSession, company_id: UUID | str, entry: VoucherOwnerEntry) -> VoucherOwner | None:
  """resolveVoucherOwner: the object that owns a verifikat, or None when it has none (a manual verifikat, a payment
  voucher, an import) or the owner cannot be read. Every read is company-scoped."""
  row: Mapping[str, Any] | None = entry if "source_type" in entry else await _read_one(session, _ENTRY_SQL, company_id, entry["id"])
  if row is None:
    return None
  # reverse_entry books 'storno' and correct_entry 'correction': only those descend from another verifikat whose owner
  # they share.
  if row.get("source_type") in _CHAIN_SOURCE_TYPES:
    root = await correction_chain_root(session, company_id, dict(row))
  else:
    root = {"id": row["id"], "source_type": row.get("source_type"), "source_id": row.get("source_id")}
  return await _find_owner(session, company_id, root) if root is not None else None


async def voucher_owner_or_null(session: AsyncSession, company_id: UUID | str, entry: VoucherOwnerEntry) -> VoucherOwner | None:
  """voucherOwnerOrNull: resolve_voucher_owner for a response that must not fail because of it. The owner is advice, so
  an error answers None instead of failing the action it rides on."""
  try:
    return await resolve_voucher_owner(session, company_id, entry)
  except Exception as error:
    log.warning("voucher owner lookup failed; answering without an owner", companyId=str(company_id), entryId=entry["id"], error=str(error))
    return None
