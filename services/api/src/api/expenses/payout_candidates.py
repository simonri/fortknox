"""Bank-driven repayment of utlägg: port of src/lib/expenses/expense-payout-candidates.ts (purchasing.api.04).

Who is owed, and which unbooked bank outflow is the transfer that pays them. Pure functions on plain rows so the
worklist, the ingest path and the MCP tools share one definition of "this bank line repays that person" without a
schema hint column (the inbox and transactions pages read the web copy, apps/web/src/lib/expenses/). The match is
deliberately strict: an SEK outflow whose absolute amount equals ONE person's outstanding total to the öre. Two
people with the same total make the amount ambiguous and produce no suggestion; the user then picks the person in
the payout dialog.

Amounts are the TS's doubles (roundOre on doubles: round_ore_double), as the rows' JSON carried them.
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from api.agent.service import ExpensePayoutDue
from api.common.js_json import js_to_number, utf16_sort_key
from api.common.zod import js_trim
from api.money import js_math_round, round_ore_double, to_double


class ExpensePayoutMatch(TypedDict):
  """A bank outflow that repays one person's registered utlägg in full."""

  transaction_id: str
  person: ExpensePayoutDue


def expense_claimant_key(row: Mapping[str, Any]) -> str:
  """The person behind a claim: the employee id, or for the owner the trimmed, lower-cased name. Same rule as
  create_expense_payout_batch's claimant check (lower(btrim(claimant_name))), so "Anna" and "anna " are one person
  here exactly when the RPC would accept their claims in one payout."""
  employee_id = row.get("employee_id")
  if employee_id is not None:
    return employee_id
  return f"owner:{js_trim(row['claimant_name']).lower()}"


def _js_number(value: Any) -> float:
  """`Number(value)` of a JSON value."""
  if value is None:
    return 0.0
  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return to_double(value)


def _or_zero(value: float) -> float:
  """`x || 0`: NaN and -0 become 0."""
  return value if value and not math.isnan(value) else 0.0


class OutstandingClaimant(TypedDict):
  """One person's outstanding total on the Utlägg page."""

  key: str
  claimant_name: str  # as first written on that person's claims
  total_sek: float


def outstanding_by_claimant(rows: Iterable[Mapping[str, Any]]) -> list[OutstandingClaimant]:
  """The Utlägg page's "Att betala till" line: claims awaiting payout summed per person (expense_claimant_key), largest
  total first. Keyed like the payout RPC, so "Anna" and "anna" are one person to pay, not two."""
  by_person: dict[str, OutstandingClaimant] = {}
  for row in rows:
    if not row["awaits_payout"]:
      continue
    key = expense_claimant_key(row)
    amount = _or_zero(_js_number(row.get("amount_sek")))
    existing = by_person.get(key)
    if existing is not None:
      existing["total_sek"] = round_ore_double(existing["total_sek"] + amount)
    else:
      by_person[key] = {"key": key, "claimant_name": row["claimant_name"], "total_sek": round_ore_double(amount)}
  return sorted(by_person.values(), key=lambda p: -p["total_sek"])


def group_expense_claims_by_person(rows: Iterable[Mapping[str, Any]]) -> list[ExpensePayoutDue]:
  """Group registered claims into one item per person, oldest debt first.

  Claims on 2018 (an enskild firma owner's egen insättning) are skipped: the firm owes its owner nothing, a later
  withdrawal is eget uttag booked from the bank line like any other, so there is no Betala row and no transfer to
  pair. Only 2893 (AB owner) and 2820 (employee) are debts."""
  by_person: dict[str, ExpensePayoutDue] = {}
  for row in rows:
    if row["liability_account"] == "2018":
      continue
    key = expense_claimant_key(row)
    amount = _or_zero(_js_number(row.get("amount_sek")))
    existing = by_person.get(key)
    if existing is not None:
      existing["claim_count"] += 1
      existing["claim_ids"].append(row["id"])
      existing["total_sek"] = round_ore_double(existing["total_sek"] + amount)
      if utf16_sort_key(row["expense_date"]) < utf16_sort_key(existing["oldest_expense_date"]):
        existing["oldest_expense_date"] = row["expense_date"]
    else:
      by_person[key] = {
        "key": key,
        "employee_id": row.get("employee_id"),
        "claimant_name": row["claimant_name"],
        "liability_account": row["liability_account"],
        "claim_count": 1,
        "claim_ids": [row["id"]],
        "total_sek": round_ore_double(amount),
        "oldest_expense_date": row["expense_date"],
      }
  # Array.prototype.sort is stable, as is sorted().
  return sorted(by_person.values(), key=lambda p: utf16_sort_key(p["oldest_expense_date"]))


def match_transactions_to_expense_payouts(transactions: Iterable[Mapping[str, Any]], people: list[ExpensePayoutDue]) -> dict[str, ExpensePayoutMatch]:
  """Pair unbooked SEK outflows with the person whose outstanding total they equal. Amounts compared in öre. Totals
  shared by two or more people are skipped (ambiguous), as are rows already booked or flagged is_business."""
  out: dict[str, ExpensePayoutMatch] = {}
  transactions = list(transactions)
  if not people or not transactions:
    return out
  by_ore: dict[float, ExpensePayoutDue | None] = {}
  for p in people:
    ore = js_math_round(to_double(p["total_sek"]) * 100)
    if ore <= 0:
      continue
    # None marks an ambiguous total: two people owed the same amount.
    by_ore[ore] = None if ore in by_ore else p
  for tx in transactions:
    if tx.get("journal_entry_id") or tx.get("is_business") is not None:
      continue
    currency = tx.get("currency")
    if (currency if currency is not None else "SEK").upper() != "SEK":
      continue
    amount = tx.get("amount")
    if amount is None or not to_double(amount) < 0:
      continue
    person = by_ore.get(js_math_round(-to_double(amount) * 100))
    if person is not None:
      out[tx["id"]] = {"transaction_id": tx["id"], "person": person}
  return out
