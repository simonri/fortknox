"""Which 19xx ledger account a connected bank account should book on, decided from what the books already say (crm#1066;
port of src/lib/cash-accounts/ledger-evidence.ts, ported early by banking.api.10).

A bank account gets its ledger account from a fixed rule when the bank is connected (api.cash_accounts.ledger_slots): the
currency default, then the next free slot. A company that moved in with imported bookkeeping already books each bank
account on a number of its own choosing, and when the connected account lands on another one, the sweep that links bank
rows to the imported verifikat finds nothing and every row reads as unbooked.

cash_account_ledger_evidence (ledger_suggestions) reads two kinds of evidence per connected account and ledger account:
  transactions  how many of the account's unbooked bank rows have a posted line there on the same date for the same
                signed amount, unless a bank row linked to that verifikat already carries the amount;
  balance       the day on which the bank's balance, rolled back, equals the ledger account's balance to the ore.
This module turns those rows into suggestions. It never applies one: a change goes through the bank picker's own save
(save_bank_account_selection).

The rule, per account:
  - Transactions point at ledger account L when L is not the current one, has at least MIN_TRANSACTION_HITS rows, and at
    least HIT_DOMINANCE times the rows of every other 19xx account, the current one included (never less than
    HIT_DOMINANCE itself). They point at the current account by the same measure.
  - The balance points at L when L is the only ledger account it equals. One match is enough on its own: books that end
    the day before the bank feed starts share no row with it. Several matches say nothing.
  - Both kinds must not disagree: a balance that equals another account than the transactions point at, the current one
    included, means no suggestion.
And across accounts, when the ledger account A points at is held by a live bank account H:
  - H points at A's ledger account: one swap, each on its own evidence ('swap'), also across two bank connections.
  - H is of the same bank connection, points nowhere, and nothing says it belongs where it is (no bank row of its own
    booked there, no balance match there): a one-sided swap ('one_sided_swap'). A takes the ledger account and H takes
    A's old one. H's placement carried no information, so trading places loses nothing, and it is one save. This is the
    common shape: the busy account got 1931 because a savings account with a handful of rows took 1930.
  - Otherwise nothing: H has evidence for where it is, which makes A's claim ambiguous; or H points at a third ledger
    account, and then its own suggestion comes first and frees the one A wants; or H is of another bank connection,
    where no single save can trade the two.
Two accounts pointing at the same ledger account are both left alone, and so is A when another account points at the
ledger account H would get.
"""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

MIN_TRANSACTION_HITS = 5
"""Fewest matching bank rows that make transactions evidence."""
HIT_DOMINANCE = 3
"""How many times the rows of any other ledger account the winner needs."""

type LedgerEvidenceBasis = Literal["transactions", "balance"]
type LedgerSuggestionKind = Literal["move", "swap", "one_sided_swap"]


@dataclass(frozen=True, slots=True)
class LedgerMove:
  """One account's change of ledger account, `from_` the one it books on now `to` the one the books say it belongs on.
  `basis` is what the move rests on (transactions win when both agree; None for the account that only makes room in a
  one-sided swap), `hits` the unbooked bank rows already booked on `to`, `balance_date` the day the bank balance equals
  the balance of `to`, when it does."""

  cash_account_id: str
  connection_id: str
  from_: str
  to: str
  basis: LedgerEvidenceBasis | None
  hits: int | float
  balance_date: str | None


@dataclass(frozen=True, slots=True)
class LedgerSuggestion:
  """One move, or the two halves of a swap. In a one-sided swap the first is the account with the evidence and the
  second the one that makes room."""

  kind: LedgerSuggestionKind
  moves: list[LedgerMove]


@dataclass(slots=True)
class _AccountEvidence:
  hits: dict[str, int | float] = field(default_factory=dict)
  balance: dict[str, str] = field(default_factory=dict)


_BANK_LEDGER = re.compile(r"19[0-9]{2}")


def _is_live(account: Mapping[str, Any]) -> bool:
  """A bank connection syncs onto the row: the definition the bank picker and the database use for a claim on a ledger
  account."""
  return account["bank_connection_id"] is not None and account["enabled"] is not False and account.get("connection_status") != "revoked"


def _number(value: Any) -> float:
  try:
    return float(value) if value is not None else 0
  except (TypeError, ValueError):
    return math.nan


def _evidence_by_account(rows: Sequence[Mapping[str, Any]]) -> dict[str, _AccountEvidence]:
  out: dict[str, _AccountEvidence] = {}
  for row in rows:
    if not _BANK_LEDGER.fullmatch(row["ledger_account"]):
      continue
    entry = out.setdefault(row["cash_account_id"], _AccountEvidence())
    if row["kind"] == "transactions":
      hits = _number(row["hits"])
      if math.isfinite(hits) and hits > 0:
        entry.hits[row["ledger_account"]] = int(hits) if hits.is_integer() else hits
    elif row["kind"] == "balance" and row["balance_date"]:
      entry.balance[row["ledger_account"]] = row["balance_date"]
  return out


def _transactions_point_at(hits: Mapping[str, int | float]) -> str | None:
  """The ledger account the transactions point at, or None when they point nowhere."""
  ranked = sorted(hits.items(), key=lambda item: (-item[1], item[0]))
  if not ranked:
    return None
  ledger, best = ranked[0]
  runner_up = ranked[1][1] if len(ranked) > 1 else 0
  if best < MIN_TRANSACTION_HITS or best < HIT_DOMINANCE * max(runner_up, 1):
    return None
  return ledger


def _target_for(account: Mapping[str, Any], evidence: _AccountEvidence | None) -> LedgerMove | None:
  """Where one account's own evidence says it belongs, or None when it says nothing clear."""
  if evidence is None:
    return None
  current = account["ledger_account"]
  by_transactions = _transactions_point_at(evidence.hits)
  balance_ledgers = list(evidence.balance)
  basis: LedgerEvidenceBasis
  if by_transactions is not None:
    # The rows already agree with the mapping.
    if by_transactions == current:
      return None
    # A balance that equals the current account, or only other accounts than the one the rows point at, contradicts them.
    if balance_ledgers and (current in balance_ledgers or by_transactions not in balance_ledgers):
      return None
    to, basis = by_transactions, "transactions"
  else:
    # No clear word from the rows: the balance decides, when it names one account.
    if len(balance_ledgers) != 1 or balance_ledgers[0] == current:
      return None
    to, basis = balance_ledgers[0], "balance"
  return LedgerMove(
    cash_account_id=account["id"],
    connection_id=account["bank_connection_id"],
    from_=current,
    to=to,
    basis=basis,
    hits=evidence.hits.get(to, 0),
    balance_date=evidence.balance.get(to),
  )


def _belongs_where_it_is(account: Mapping[str, Any], evidence: _AccountEvidence | None) -> bool:
  """Whether anything in the books says the account belongs on the ledger account it holds: a bank row of its own booked
  there, or a balance match there. Without either, its placement is the allocation rule's and nothing else."""
  if evidence is None:
    return False
  return evidence.hits.get(account["ledger_account"], 0) > 0 or account["ledger_account"] in evidence.balance


def suggest_ledger_changes(accounts: Sequence[Mapping[str, Any]], evidence: Sequence[Mapping[str, Any]]) -> list[LedgerSuggestion]:
  """suggestLedgerChanges: the suggestions for a company: its cash accounts (every row, so that the holder of a wanted
  ledger account is known; `connection_status` is bank_connections.status) and the evidence rows."""
  by_account = _evidence_by_account(evidence)
  targets: dict[str, LedgerMove] = {}
  for account in accounts:
    if not _is_live(account):
      continue
    target = _target_for(account, by_account.get(account["id"]))
    if target is not None:
      targets[account["id"]] = target

  # One ledger account cannot be the answer for two bank accounts.
  wanted: dict[str, int] = {}
  for move in targets.values():
    wanted[move.to] = wanted.get(move.to, 0) + 1

  holder_of = {account["ledger_account"]: account for account in accounts}
  out: list[LedgerSuggestion] = []
  swapped: set[str] = set()
  for move in sorted(targets.values(), key=lambda m: (m.from_, m.cash_account_id)):
    if move.cash_account_id in swapped or wanted.get(move.to, 0) > 1:
      continue
    holder = holder_of.get(move.to)
    if holder is None or holder["id"] == move.cash_account_id or not _is_live(holder):
      # Free, or held by a row nothing syncs onto: the save adopts that row or refuses by name (selection_refusal).
      out.append(LedgerSuggestion("move", [move]))
      continue
    counter = targets.get(holder["id"])
    if counter is not None:
      if counter.to == move.from_ and wanted.get(counter.to, 0) == 1:
        swapped.add(holder["id"])
        out.append(LedgerSuggestion("swap", [move, counter]))
      # A holder that points at a third ledger account moves first.
      continue
    if holder["bank_connection_id"] == move.connection_id and not _belongs_where_it_is(holder, by_account.get(holder["id"])) and move.from_ not in wanted:
      makes_room = replace(move, cash_account_id=holder["id"], from_=move.to, to=move.from_, basis=None, hits=0, balance_date=None)
      out.append(LedgerSuggestion("one_sided_swap", [move, makes_room]))
    # Otherwise the holder stays where it is: see the header.
  return out
