"""The records a question rests on, as lines a person can read: what each one is, its date, its amount and where it opens (port of
src/lib/questions/evidence-lines.ts).

  transaction       date, the merchant or the bank text, the amount
  journal_entry     entry date, the voucher (A113) with its description, the total
  invoice           invoice date, the number with the customer, the total
  supplier_invoice  invoice date, the supplier with its invoice number, the total
  document          the day it arrived, the file name
  fact              the day it was saved, its text
  account           today, the number with its name, the balance today

Every read filters company_id. A reference that names no record of the company comes back as a line with `found: false`, never as an error.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_balance import account_balance_through
from api.agent.context.wiki_record import linked_record_href, native_record_href
from api.agent.questions.types import EvidenceKind, EvidenceRef
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.invariants.account_number import is_account_number
from api.common.invariants.uuid import is_uuid
from api.common.js_error import js_slice
from api.common.zod import js_length, js_trim
from api.reconciliation import db


class EvidenceLine(TypedDict):
  kind: EvidenceKind
  id: str
  # False when the reference names no record of the company any more.
  found: bool
  # ISO date (yyyy-MM-dd).
  date: str | None
  # What the record is called: the counterpart, the voucher, the file, the fact.
  label: str | None
  # A second, quieter part: the voucher's description, the invoice's number.
  detail: str | None
  amount: Decimal | None
  currency: str | None
  # The record's page in the app, when it has one.
  href: str | None


# Facts are shown whole up to this many characters.
_FACT_LABEL_MAX: Final = 240

_OF_COMPANY: Final = "r.company_id = CAST(:company_id AS uuid) AND r.id = ANY(CAST(:ids AS uuid[]))"
# Each kind as (id, date, name, detail, amount, currency).
_READS: Final[Mapping[EvidenceKind, str]] = {
  "transaction": f"""
    SELECT r.id, r.date, r.merchant_name AS name, r.description AS other, r.amount, r.currency FROM transactions r WHERE {_OF_COMPANY}
  """,
  "journal_entry": f"""
    SELECT r.id, r.entry_date AS date, r.voucher_series, r.voucher_number, r.description, 'SEK' AS currency,
           (SELECT sum(l.debit_amount) FROM journal_entry_lines l WHERE l.journal_entry_id = r.id) AS amount
      FROM journal_entries r WHERE {_OF_COMPANY}
  """,
  "invoice": f"""
    SELECT r.id, r.invoice_date AS date, c.name, r.invoice_number AS other, r.total AS amount, r.currency
      FROM invoices r LEFT JOIN customers c ON c.id = r.customer_id AND c.company_id = r.company_id WHERE {_OF_COMPANY}
  """,
  "supplier_invoice": f"""
    SELECT r.id, r.invoice_date AS date, s.name, r.supplier_invoice_number AS other, r.total AS amount, r.currency
      FROM supplier_invoices r LEFT JOIN suppliers s ON s.id = r.supplier_id AND s.company_id = r.company_id WHERE {_OF_COMPANY}
  """,
  "document": f"SELECT r.id, r.created_at AS date, r.file_name AS name FROM document_attachments r WHERE {_OF_COMPANY}",
  "fact": f"SELECT r.id, r.created_at AS date, r.content AS name FROM agent_memory r WHERE {_OF_COMPANY}",
  "account": """
    SELECT r.account_number AS id, r.account_number AS name, r.account_name, 'SEK' AS currency FROM chart_of_accounts r
     WHERE r.company_id = CAST(:company_id AS uuid) AND r.account_number = ANY(:ids)
  """,
}


def _text(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def _fact(content: str | None) -> str | None:
  if content is None or js_length(content) <= _FACT_LABEL_MAX:
    return content
  return f"{js_trim(js_slice(content, _FACT_LABEL_MAX - 1))}…"


def _named(kind: EvidenceKind, row: Mapping[str, Any]) -> tuple[str | None, str | None]:
  """The line's label and its quieter detail."""
  name, other = _text(row.get("name")), _text(row.get("other"))
  match kind:
    case "journal_entry":
      return format_voucher(row) if row["voucher_number"] else None, _text(row["description"])
    case "invoice" | "supplier_invoice":
      return name or other, other if name else None
    case "account":
      return name, _text(row["account_name"])
    case "fact":
      return _fact(name), None
    case _:
      return name or other, None


def _href(kind: EvidenceKind, record_id: str) -> str | None:
  # A file and a verifikat open their own page in the app, not their wiki page.
  if kind in ("journal_entry", "document"):
    return native_record_href(kind, record_id)
  return None if kind in ("fact", "account") else linked_record_href(kind, record_id)


async def _lines_of(session: AsyncSession, company_id: UUID | str, kind: EvidenceKind, ids: list[str]) -> list[EvidenceLine]:
  today = today_iso_stockholm()
  lines: list[EvidenceLine] = []
  for row in await db.rows(session, _READS[kind], {"company_id": str(company_id), "ids": ids}):
    label, detail = _named(kind, row)
    is_account = kind == "account"
    lines.append(
      {
        "kind": kind,
        "id": row["id"],
        "found": True,
        "date": today if is_account else row["date"][:10] if row["date"] else None,
        "label": label,
        "detail": detail,
        "amount": await account_balance_through(session, company_id, row["id"], today) if is_account else row.get("amount"),
        "currency": _text(row.get("currency")),
        "href": _href(kind, row["id"]),
      }
    )
  return lines


def _well_formed(ref: EvidenceRef) -> bool:
  return is_account_number(ref["id"]) if ref["kind"] == "account" else is_uuid(ref["id"])


def _missing(ref: EvidenceRef) -> EvidenceLine:
  nothing: dict[str, Any] = dict.fromkeys(("date", "label", "detail", "amount", "currency", "href"))
  return {"kind": ref["kind"], "id": ref["id"], "found": False, **nothing}  # type: ignore[typeddict-item]


async def evidence_lines(session: AsyncSession, company_id: UUID | str, questions: Sequence[Sequence[EvidenceRef]]) -> list[list[EvidenceLine]]:
  """One line per reference, in the order given, read in one query per kind whatever the number of questions. Raises when a read fails."""
  ids_by_kind: dict[EvidenceKind, dict[str, None]] = {}
  for refs in questions:
    for ref in refs:
      if _well_formed(ref):
        ids_by_kind.setdefault(ref["kind"], {})[ref["id"]] = None
  lines: dict[tuple[EvidenceKind, str], EvidenceLine] = {}
  for kind, ids in ids_by_kind.items():
    lines.update({(kind, line["id"]): line for line in await _lines_of(session, company_id, kind, list(ids))})
  return [[lines.get((ref["kind"], ref["id"])) or _missing(ref) for ref in refs] for refs in questions]
