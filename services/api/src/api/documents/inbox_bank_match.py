"""Match on arrival: the bank row an inbox item looks already paid by (port of src/lib/documents/inbox-bank-match.ts;
the stored proposal's reading, readInboxBankMatch and readInboxBankMatches ported early by documents.delta.02 for
getInboxItem's bank_match; the search and the proposing are documents.api.04's).

A proposal is a hint, never the item itself: it is stored on the item with the reading it was made for, and stands
only while the item is open, still reads the same, and its bank row is free.
"""

import re
from collections.abc import Sequence
from typing import Any, Literal, TypedDict, TypeGuard

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import RULE_LINK_BASES, RuleLinkBasis
from api.common.js_json import js_stringify, to_js_value
from api.documents import repository
from api.documents.inbox_item_state import is_open_inbox_item

type BankMatchEvidenceLevel = Literal["exakt", "stark", "trolig"]
BANK_MATCH_EVIDENCE_LEVELS: tuple[BankMatchEvidenceLevel, ...] = ("exakt", "stark", "trolig")
BANK_MATCH_BASES = RULE_LINK_BASES
type BankMatchBasis = RuleLinkBasis


def is_bank_match_evidence_level(value: object) -> TypeGuard[BankMatchEvidenceLevel]:
  return isinstance(value, str) and value in BANK_MATCH_EVIDENCE_LEVELS


def is_bank_match_basis(value: object) -> TypeGuard[BankMatchBasis]:
  return isinstance(value, str) and value in BANK_MATCH_BASES


class BankMatch(TypedDict):
  transaction_id: str
  date: Any
  amount: Any
  currency: str
  counterparty: str | None
  basis: BankMatchBasis
  evidence_level: BankMatchEvidenceLevel


def _pick(record: object, key: str) -> Any:
  if not isinstance(record, dict):
    return None
  value = record.get(key)
  return None if value is None else value


def _stable_json(value: object) -> str:
  if isinstance(value, list):
    return "[" + ",".join(_stable_json(v) for v in value) + "]"
  if isinstance(value, dict):
    return "{" + ",".join(f"{js_stringify(key)}:{_stable_json(value[key])}" for key in sorted(value)) + "}"
  return js_stringify(value)


def _fnv1a(text: str) -> str:
  """FNV-1a over the UTF-16 code units, as charCodeAt walks a JS string."""
  h = 0x811C9DC5
  units = text.encode("utf-16-le", "surrogatepass")
  for i in range(0, len(units), 2):
    h ^= units[i] | (units[i + 1] << 8)
    h = (h * 0x01000193) & 0xFFFFFFFF
  return f"{h:08x}"


def bank_match_source_key(item: dict[str, Any]) -> str:
  """What the proposal was made for: the parts of the reading and the item the match reads, hashed. A proposal stands
  only while the item still reads the same."""
  read = item.get("extracted_data")
  supplier, invoice, totals = _pick(read, "supplier"), _pick(read, "invoice"), _pick(read, "totals")
  projection = {
    "supplier": [_pick(supplier, "name"), _pick(supplier, "bankgiro"), _pick(supplier, "plusgiro")],
    "invoice": [_pick(invoice, "invoiceDate"), _pick(invoice, "dueDate"), _pick(invoice, "currency"), _pick(invoice, "paymentReference")],
    "totals": [_pick(totals, "total"), _pick(totals, "subtotal"), _pick(totals, "vatAmount")],
    "kind": [_pick(read, "documentKind"), _pick(read, "totalSource"), item.get("kind_hint")],
    "supplier_id": _str_or_none(item.get("matched_supplier_id")),
    "document_id": _str_or_none(item.get("document_id")),
  }
  # The JSON values the TS hashed: a numeric is a JS number, a UUID its string.
  return f"v1:{_fnv1a(_stable_json(to_js_value(projection)))}"


BANK_MATCH_RULES_VERSION = 2

_RULES_SUFFIX = re.compile(r"-r(\d+)$")


def bank_match_check_key(item: dict[str, Any]) -> str:
  return f"{bank_match_source_key(item)}-r{BANK_MATCH_RULES_VERSION}"


def bank_match_rules_of(stored_key: str | None) -> int | None:
  if not isinstance(stored_key, str) or stored_key == "":
    return None
  version = _RULES_SUFFIX.search(stored_key)
  return int(version.group(1)) if version else 1


def _reading_of(stored_key: str | None) -> str | None:
  return _RULES_SUFFIX.sub("", stored_key, count=1) if isinstance(stored_key, str) else None


def _str_or_none(value: object) -> str | None:
  return None if value is None else str(value)


class StoredBankMatch(TypedDict):
  transaction_id: str
  basis: BankMatchBasis
  evidence_level: BankMatchEvidenceLevel


def stored_bank_match(item: dict[str, Any]) -> StoredBankMatch | None:
  """The proposal stored on the item, when it still stands as far as the item alone can tell: the item is open, every
  part is there, and the item reads as it did when the proposal was written. A proposal older rules made stands until
  the item is looked at again under the new ones. The bank row is checked by read_inbox_bank_match."""
  if not is_open_inbox_item(item):
    return None
  transaction_id = _str_or_none(item.get("bank_match_transaction_id"))
  if not transaction_id:
    return None
  basis, level = item.get("bank_match_basis"), item.get("bank_match_evidence_level")
  if not is_bank_match_basis(basis) or not is_bank_match_evidence_level(level):
    return None
  if _reading_of(item.get("bank_match_source_key")) != bank_match_source_key(item):
    return None
  return {"transaction_id": transaction_id, "basis": basis, "evidence_level": level}


_ROW_COLUMNS = """
  t.id, t.date, t.amount, t.currency, t.amount_sek, t.exchange_rate, t.description, t.original_description, t.merchant_name,
  t.reference, t.counterparty_account, t.journal_entry_id, t.is_ignored, t.invoice_id, t.supplier_invoice_id, t.receipt_id,
  t.document_id, t.potential_invoice_id, t.potential_supplier_invoice_id, t.potential_journal_entry_id,
  t.potential_rot_rut_payout_request_id, t.potential_match_method,
  (SELECT count(*) FROM transaction_voucher_links l WHERE l.transaction_id = t.id) AS voucher_links
"""


def _row_is_free(row: dict[str, Any], document_id: str | None) -> bool:
  if row.get("journal_entry_id") or row.get("is_ignored"):
    return False
  if row.get("invoice_id") or row.get("supplier_invoice_id") or row.get("receipt_id"):
    return False
  if row.get("potential_invoice_id") or row.get("potential_supplier_invoice_id") or row.get("potential_journal_entry_id"):
    return False
  if row.get("potential_rot_rut_payout_request_id") or row.get("potential_match_method"):
    return False
  if row.get("voucher_links"):
    return False
  if row.get("document_id") and _str_or_none(row["document_id"]) != document_id:
    return False
  amount = row.get("amount")
  return amount is not None and amount != 0


def _fail(what: str, error: dict[str, Any]) -> RuntimeError:
  return RuntimeError(f"inbox bank match: {what} failed: {error['message']}")


_ID_CHUNK = 100


class _Claims(TypedDict):
  paid: set[str]
  paired_with: dict[str, list[str]]


async def _claims_on(session: AsyncSession, company_id: Any, ids: Sequence[str]) -> _Claims:
  """What else claims these bank rows: a customer or supplier payment on them, or another inbox item matched to them."""
  claims: _Claims = {"paid": set(), "paired_with": {}}
  for start in range(0, len(ids), _ID_CHUNK):
    part = list(ids[start : start + _ID_CHUNK])
    params = {"c": company_id, "ids": part}
    for table, what in (("invoice_payments", "invoice payment read"), ("supplier_invoice_payments", "supplier payment read")):
      paid = await repository.fetch(session, f"SELECT transaction_id FROM {table} WHERE company_id = :c AND CAST(transaction_id AS text) = ANY(:ids)", params)
      if paid.error is not None:
        raise _fail(what, paid.error)
      claims["paid"].update(str(r["transaction_id"]) for r in paid.rows if r.get("transaction_id"))
    paired = await repository.fetch(
      session, "SELECT id, matched_transaction_id FROM invoice_inbox_items WHERE company_id = :c AND CAST(matched_transaction_id AS text) = ANY(:ids)", params
    )
    if paired.error is not None:
      raise _fail("paired inbox item read", paired.error)
    for r in paired.rows:
      if r.get("matched_transaction_id"):
        claims["paired_with"].setdefault(str(r["matched_transaction_id"]), []).append(str(r["id"]))
  return claims


def _claimed_for(claims: _Claims, row_id: str, inbox_item_id: str) -> bool:
  return row_id in claims["paid"] or any(i != inbox_item_id for i in claims["paired_with"].get(row_id, []))


def _to_bank_match(row: dict[str, Any], stored: StoredBankMatch) -> BankMatch:
  merchant = (row.get("merchant_name") or "").strip()
  description = (row.get("description") or "").strip()
  return {
    "transaction_id": str(row["id"]),
    "date": row["date"],
    "amount": row["amount"],
    "currency": (row.get("currency") or "SEK").upper(),
    "counterparty": merchant or description or None,
    "basis": stored["basis"],
    "evidence_level": stored["evidence_level"],
  }


async def read_inbox_bank_match(session: AsyncSession, company_id: Any, item: dict[str, Any]) -> BankMatch | None:
  """The proposal to show for an item, or None: none stored, the item no longer open or no longer reading the same, or
  its bank row booked, gone or claimed by something else since. Raises on a failed read; every caller answers None
  then, since the proposal is a hint and never the item itself."""
  stored = stored_bank_match(item)
  if not stored:
    return None
  fetched = await repository.fetch(
    session,
    f"SELECT {_ROW_COLUMNS} FROM transactions t WHERE CAST(t.id AS text) = :id AND t.company_id = :c",
    {"id": stored["transaction_id"], "c": company_id},
  )
  if fetched.error is not None:
    raise _fail("proposed bank row read", fetched.error)
  row = fetched.first
  if row is None or not _row_is_free(row, _str_or_none(item.get("document_id"))):
    return None
  claims = await _claims_on(session, company_id, [str(row["id"])])
  if _claimed_for(claims, str(row["id"]), str(item["id"])):
    return None
  return _to_bank_match(row, stored)


async def read_inbox_bank_matches(session: AsyncSession, company_id: Any, items: Sequence[dict[str, Any]]) -> dict[str, BankMatch]:
  """The proposals of a whole list of items at once, by item id, with the same checks as read_inbox_bank_match: the
  bank rows the standing proposals name are read together, then what else claims them, so the number of reads does not
  grow with the list. Items without a proposal that still stands are absent. Raises on a failed read."""
  out: dict[str, BankMatch] = {}
  standing = [(item, stored) for item in items if (stored := stored_bank_match(item))]
  if not standing:
    return out
  row_of: dict[str, dict[str, Any]] = {}
  ids = list(dict.fromkeys(s["transaction_id"] for _, s in standing))
  for start in range(0, len(ids), _ID_CHUNK):
    fetched = await repository.fetch(
      session,
      f"SELECT {_ROW_COLUMNS} FROM transactions t WHERE t.company_id = :c AND CAST(t.id AS text) = ANY(:ids)",
      {"c": company_id, "ids": ids[start : start + _ID_CHUNK]},
    )
    if fetched.error is not None:
      raise _fail("proposed bank rows read", fetched.error)
    for r in fetched.rows:
      row_of[str(r["id"])] = r
  free = [
    (item, stored, row)
    for item, stored in standing
    if (row := row_of.get(stored["transaction_id"])) is not None and _row_is_free(row, _str_or_none(item.get("document_id")))
  ]
  if not free:
    return out
  claims = await _claims_on(session, company_id, list(dict.fromkeys(str(row["id"]) for _, _, row in free)))
  for item, stored, row in free:
    if not _claimed_for(claims, str(row["id"]), str(item["id"])):
      out[str(item["id"])] = _to_bank_match(row, stored)
  return out
