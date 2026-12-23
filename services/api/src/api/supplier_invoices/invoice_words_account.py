"""The account a supplier invoice's rows start on, read against the words on the invoice (port of
src/lib/categories/invoice-words-account.ts, ported early by purchasing.delta.06). A supplier card holds one default
account, and some suppliers bill several kinds of the same thing: the vehicle register bills trängselskatt and
fordonsskatt, a telecom mobile and broadband.

The words move the account only where they cannot misread it:
  - the item's own category (a person's choice, the supplier's instruction, else the proposal) is the one the lines name:
    a person's word is never overruled by the lines;
  - the account is one the country pack lists itself, for a category of the same group as the named one: a company's own
    sub-account (5617) is its own choice, and goods bought to sell stay on 4010 whatever the lines call them;
  - the account the Inkorg books for the named category is in the same kontogrupp (the first two digits) as the account.
Pure, no I/O.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_PACK
from api.agent.service import cost_account_for
from api.supplier_invoices.propose_purchase_category import PurchaseCategoryLineInput, dominant_line_category
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES, PurchaseCategoryCode, port_category_for


def account_for_invoice_words(account: str, lines: Sequence[PurchaseCategoryLineInput] | None, item_category: PurchaseCategoryCode | None) -> str:
  """The account to start the rows on: `account` (the supplier's default, or the account the company booked the
  counterparty on), unless the lines name `item_category` and the rules above let it move. Then the account the Inkorg
  books that category on (cost_account_for)."""
  named = dominant_line_category(lines)
  if not named or named != item_category:
    return account
  pack = SE_PURCHASE_CATEGORY_PACK
  booked = pack.categories_for(account)
  if named in booked:
    return account
  group = port_category_for(named)
  if not any(port_category_for(code) == group for code in booked if account in pack.accounts_for(code)):
    return account
  target = cost_account_for(named, None, account)
  return target if target and target[:2] == account[:2] else account


def accounts_moved_by_invoice_words(lines: Sequence[PurchaseCategoryLineInput] | None, item_category: PurchaseCategoryCode | None) -> dict[str, str]:
  """Every account the invoice's words move, to where it moves: the pack's accounts of the group the lines name, each
  read through account_for_invoice_words. Empty when nothing moves. For a client that cannot hold the chart: the
  supplier invoice editor looks its fill account up here (account_by_words on the inbox item read) and keeps any account
  the table does not list."""
  named = dominant_line_category(lines)
  if not named or named != item_category:
    return {}
  group = port_category_for(named)
  moved: dict[str, str] = {}
  for code in PURCHASE_CATEGORY_CODES:
    if port_category_for(code) != group:
      continue
    for account in SE_PURCHASE_CATEGORY_PACK.accounts_for(code):
      to = account_for_invoice_words(account, lines, item_category)
      if to != account:
        moved[account] = to
  return moved


def reading_lines_for_words(extracted: Mapping[str, Any] | None) -> list[PurchaseCategoryLineInput]:
  """The lines of a stored reading, as the words are read off them."""
  raw = extracted.get("lineItems") if isinstance(extracted, Mapping) else None
  out: list[PurchaseCategoryLineInput] = []
  for line in raw if isinstance(raw, list) else []:
    fields = line if isinstance(line, Mapping) else {}
    total = fields["lineTotal"] if fields.get("lineTotal") is not None else fields.get("line_total")
    description = fields.get("description")
    out.append(
      {
        "description": description if isinstance(description, str) else None,
        "lineTotal": total if isinstance(total, (int, float, Decimal)) and not isinstance(total, bool) else None,
      }
    )
  return out
