"""Verifikat that are economically cancelled and are never the ledger side of a Skatteverket event
(src/lib/skatteverket/skattekonto-cancelled-entries.ts). Two shapes exist:

1. In-app storno: the original is `reversed` with reversed_by_id, the storno is posted with reverses_id.
2. Imported storno (SIE from another system): two ordinary posted verifikat with no link between them, exactly opposite per
   account, and anchored by the same entry date or by one naming the other ("Korrigering av ver.nr. A177"). The anchor keeps a real
   payment and a later refund of the same amount, also a mirror, out of the set.

Nothing here writes: the set filters match candidates, and the skattekonto reconciliation settles the imported pairs."""

import re
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines, fetch_lines_by_entry_ids
from api.common.dates import add_days_iso
from api.reconciliation.db import num
from api.reconciliation.skattekonto_ledger_plan import to_ore

CANCELLATION_LOOKAROUND_DAYS = 31
"""How far outside the window the loader looks for the other half of a pair."""


def _signature(entry: dict[str, Any], *, negate: bool) -> str:
  net: dict[str, int] = {}
  for line in entry["lines"]:
    ore = to_ore(num(line["debit_amount"])) - to_ore(num(line["credit_amount"]))
    net[line["account_number"]] = net.get(line["account_number"], 0) + ore
  return "|".join(f"{account}:{-ore if negate else ore}" for account, ore in sorted(net.items()) if ore)


def _names_voucher(description: str | None, entry: dict[str, Any]) -> bool:
  """Does the text name the voucher (series and number, "A177") as a whole token?"""
  if not description or entry.get("voucher_number") is None:
    return False
  ref = re.escape(f"{entry.get('voucher_series') or ''}{entry['voucher_number']}")
  return re.search(rf"(^|[^0-9A-Za-z]){ref}($|[^0-9A-Za-z])", description, re.IGNORECASE) is not None


def _anchored(a: dict[str, Any], b: dict[str, Any]) -> bool:
  return a["entry_date"] == b["entry_date"] or _names_voucher(b.get("description"), a) or _names_voucher(a.get("description"), b)


def _is_linked_storno(entry: dict[str, Any]) -> bool:
  return entry["status"] == "reversed" or bool(entry.get("reverses_id")) or bool(entry.get("reversed_by_id"))


def find_cancelled_entry_ids(entries: Sequence[dict[str, Any]]) -> set[str]:
  """The cancelled entries' ids. Pass every entry with all its lines, both halves of a pair included."""
  cancelled = {entry["id"] for entry in entries if _is_linked_storno(entry)}
  return cancelled.union(*find_imported_storno_pairs(entries))


def find_imported_storno_pairs(entries: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
  """The imported storno pairs, each (earlier, later). Formed one to one in date then voucher order, so two identical bookings with
  one storno lose only one of them."""
  open_ = sorted(
    (entry for entry in entries if entry["status"] == "posted" and not _is_linked_storno(entry)),
    key=lambda entry: (entry["entry_date"], entry.get("voucher_number") or 0, entry["id"]),
  )
  signatures = [_signature(entry, negate=False) for entry in open_]
  paired: set[str] = set()
  pairs: list[tuple[str, str]] = []
  for index, first in enumerate(open_):
    if first["id"] in paired or not signatures[index]:
      continue
    mirror = _signature(first, negate=True)
    for later in range(index + 1, len(open_)):
      second = open_[later]
      if second["id"] not in paired and signatures[later] == mirror and _anchored(first, second):
        paired.update((first["id"], second["id"]))
        pairs.append((first["id"], second["id"]))
        break
  return pairs


async def load_cancelled_entry_ids(session: AsyncSession, company_id: UUID | str, from_: str, to: str, account: str) -> set[str]:
  """The cancelled entries among those touching the skattekonto account in [from_, to]. Raises on a failed read: callers treat that
  as "no safe candidates"."""
  return find_cancelled_entry_ids(await _load_entries(session, company_id, from_, to, account))


async def load_imported_storno_pairs(session: AsyncSession, company_id: UUID | str, from_: str, to: str, account: str) -> list[tuple[str, str]]:
  """The imported storno pairs among entries touching the skattekonto account in [from_, to]. Raises on a failed read."""
  return find_imported_storno_pairs(await _load_entries(session, company_id, from_, to, account))


async def _load_entries(session: AsyncSession, company_id: UUID | str, from_: str, to: str, account: str) -> list[dict[str, Any]]:
  heads = await fetch_entry_lines(
    session,
    entry_columns="id, entry_date, status, voucher_series, voucher_number, description, reverses_id, reversed_by_id",
    line_columns="debit_amount, credit_amount",
    filter_entries=lambda q: (
      q.eq("company_id", company_id)
      .gte("entry_date", add_days_iso(from_, -CANCELLATION_LOOKAROUND_DAYS))
      .lte("entry_date", add_days_iso(to, CANCELLATION_LOOKAROUND_DAYS))
    ),
    filter_lines=lambda q: q.eq("account_number", account),
  )
  by_id: dict[str, dict[str, Any]] = {}
  for head in heads:
    entry = head["journal_entries"]
    if entry and entry["id"] not in by_id:
      by_id[entry["id"]] = {**entry, "lines": []}
  for line in await fetch_lines_by_entry_ids(session, list(by_id), "account_number, debit_amount, credit_amount"):
    by_id[line["journal_entry_id"]]["lines"].append(line)
  return list(by_id.values())
