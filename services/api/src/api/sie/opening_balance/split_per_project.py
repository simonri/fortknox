"""Splitting a year's ingående balans per project (port of src/lib/import/opening-balance/split-per-project.ts, issue #3313),
for a year whose IB was booked before project balances were carried.

Built on what the year-end close splits on: the previous year's closing balances per object of an accumulating dimension.
Each balance-sheet account with such a balance gets one line per object and one untagged remainder. The account's total
never moves, so no report but the project ones changes. The VAT accounts (26xx) and the rest are left alone.

The lines are struck and added inside the same verifikat (the engine's inline rättelse, BFL 5 kap 5 §), so the year must
be open, unlocked, past no lock date and without a bokslut. There is no storno fallback: a storno is refused in the same
states. An account already split another way is skipped, never overwritten, and running the split twice changes nothing.

The rättelse takes at most 100 new lines, so a large account is split over several, each keeping it at its total through
an interim untagged remainder. When one fails the earlier ones stand, are reported (partialPostedIds), and a rerun
continues from the remainder."""

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.opening_balance_split import build_opening_balance_lines, fetch_object_closing_balances
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.error_messages import get_error_message
from api.common.errors import is_lock_date_refusal
from api.common.js_json import js_stringify
from api.common.structured_errors import get_error_entry
from api.dimensions.carry import carries_object_balances, dimension_bag_key
from api.logging import Logger
from api.money import ORE_TOLERANCE, round_ore, to_double
from api.parties.collation import sv_key
from api.parties.rows import json_rows

log: Logger = structlog.get_logger(__name__)

MAX_NEW_LINES_PER_RATTELSE = 100

type SplitAccountStatus = Literal["change", "unchanged", "skipped"]
# existing_split: the IB carries another project split. The inline rättelse can strike neither a foreign-currency line nor
# one with a document of its own.
type SplitSkipReason = Literal["existing_split", "foreign_currency", "line_document"]
type Outcome = dict[str, Any]


class CurrentIbLine(TypedDict):
  """A line of the IB verifikat as it stands."""

  id: str
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str | None
  dimensions: dict[str, str]
  currency: str | None


class SplitLineView(TypedDict):
  debit_amount: Decimal
  credit_amount: Decimal
  # Signed, debit positive.
  amount: Decimal
  dimensions: dict[str, str]
  line_description: str | None


class CurrentLineView(SplitLineView):
  journal_entry_line_id: str


class SplitAccountPlan(TypedDict):
  account_number: str
  account_name: str | None
  # The account's IB, which the split keeps.
  total: Decimal
  status: SplitAccountStatus
  skip_reason: SplitSkipReason | None
  current_lines: list[CurrentLineView]
  proposed_lines: list[SplitLineView]


class UnresolvedDimension(TypedDict):
  sie_dim_no: str
  code: str
  reason: Literal["unknown_dimension", "resetting_dimension", "unknown_value"]
  accounts: list[str]


@dataclass(frozen=True, slots=True)
class RattelseStep:
  """One account's part of one rättelse. initial strikes the account's lines, continue its interim untagged remainder."""

  account_number: str
  kind: Literal["initial", "continue"]
  add: list[SplitLineView]


def _view(line: Mapping[str, Any]) -> SplitLineView:
  debit, credit = round_ore(line["debit_amount"]), round_ore(line["credit_amount"])
  return {
    "debit_amount": debit,
    "credit_amount": credit,
    "amount": round_ore(debit - credit),
    "dimensions": line.get("dimensions") or {},
    "line_description": line.get("line_description"),
  }


def _total(amounts: Iterable[Decimal]) -> Decimal:
  return round_ore(sum(amounts, Decimal(0)))


def _nets_by_bag(lines: Iterable[tuple[Mapping[str, str], Decimal]]) -> dict[str, Decimal]:
  """The net per bag, zero nets left out."""
  nets: dict[str, Decimal] = {}
  for bag, amount in lines:
    key = dimension_bag_key(bag)
    nets[key] = round_ore(nets.get(key, Decimal(0)) + amount)
  return {key: net for key, net in nets.items() if abs(net) >= ORE_TOLERANCE}


def _holds(nets: Mapping[str, Decimal], key: str, net: Decimal) -> bool:
  return key in nets and abs(nets[key] - net) < ORE_TOLERANCE


def plan_opening_balance_split(
  *,
  current_lines: Sequence[CurrentIbLine],
  object_balances: Mapping[str, Sequence[Mapping[str, Any]]],
  account_names: Mapping[str, str] | None = None,
  line_ids_with_documents: Collection[str] = (),
  accumulating_dimensions: Collection[str] | None = None,
) -> list[SplitAccountPlan]:
  """planOpeningBalanceSplit: the split per account with a tagged closing balance. `accumulating_dimensions` (by default
  the dimensions the balances carry) decides which tags on the IB count as an existing split."""
  accumulating = (
    set(accumulating_dimensions)
    if accumulating_dimensions is not None
    else {dimension for parts in object_balances.values() for part in parts for dimension in part["dimensions"]}
  )
  plans: list[SplitAccountPlan] = []
  for number in sorted(filter(carries_object_balances, object_balances)):
    parts = [{"dimensions": part["dimensions"], "amount": round_ore(part["amount"])} for part in object_balances[number] if part["dimensions"]]
    parts = [part for part in parts if part["amount"] != 0]
    if not parts:
      continue
    lines = [line for line in current_lines if line["account_number"] == number]
    current: list[CurrentLineView] = [{**_view(line), "journal_entry_line_id": line["id"]} for line in lines]
    total = _total(line["amount"] for line in current)
    name = (account_names or {}).get(number)
    account = {"account_number": number, "account_name": name if name is not None else number, "net": to_double(total)}
    proposed = [_view(line) for line in build_opening_balance_lines([account], {number: parts})]
    proposed_total = _total(line["amount"] for line in proposed)
    if abs(proposed_total - total) >= ORE_TOLERANCE:
      raise RuntimeError(f"opening balance split: {number} would move from {total} to {proposed_total}")

    target = _nets_by_bag((line["dimensions"], line["amount"]) for line in proposed)
    held = _nets_by_bag((line["dimensions"], line["amount"]) for line in current)
    status: SplitAccountStatus = "change"
    skip_reason: SplitSkipReason | None = None
    if held.keys() == target.keys() and all(_holds(target, key, net) for key, net in held.items()):
      status = "unchanged"
    else:
      # Only the tags that carry over a year-end: one on a resetting dimension is not a split.
      carried = _nets_by_bag(({dim: code for dim, code in line["dimensions"].items() if dim in accumulating}, line["amount"]) for line in current)
      carried.pop(dimension_bag_key({}), None)
      if not all(_holds(target, key, net) for key, net in carried.items()):
        skip_reason = "existing_split"
      elif any(line["currency"] not in (None, "SEK") for line in lines):
        skip_reason = "foreign_currency"
      elif any(line["id"] in line_ids_with_documents for line in lines):
        skip_reason = "line_document"
      if skip_reason:
        status = "skipped"

    plans.append(
      {
        "account_number": number,
        "account_name": name,
        "total": total,
        "status": status,
        "skip_reason": skip_reason,
        "current_lines": current,
        "proposed_lines": proposed,
      }
    )
  return plans


def _booked_bags(account: SplitAccountPlan) -> set[str]:
  """The proposed project lines an interrupted run already booked on a large account. Empty when a tagged line is not
  exactly one of them: the account then starts over."""
  target = {dimension_bag_key(line["dimensions"]): line["amount"] for line in account["proposed_lines"] if line["dimensions"]}
  booked: set[str] = set()
  for line in account["current_lines"]:
    if not line["dimensions"]:
      continue
    key = dimension_bag_key(line["dimensions"])
    if key in booked or not _holds(target, key, line["amount"]):
      return set()
    booked.add(key)
  return booked


def plan_rattelse_calls(accounts: Iterable[SplitAccountPlan], maximum: int = MAX_NEW_LINES_PER_RATTELSE) -> list[list[RattelseStep]]:
  """planRattelseCalls: the changing accounts as rättelser of at most `maximum` new lines. A larger account takes several,
  each adding object lines and the untagged remainder the next one strikes. One that an interrupted run left half split
  continues from its remainder: striking and re-adding the lines in place would be refused as changing nothing."""
  calls: list[list[RattelseStep]] = []
  call: list[RattelseStep] = []
  large: list[SplitAccountPlan] = []
  for account in accounts:
    if account["status"] != "change":
      continue
    add = account["proposed_lines"]
    if len(add) > maximum:
      large.append(account)
      continue
    if call and sum(len(step.add) for step in call) + len(add) > maximum:
      calls.append(call)
      call = []
    call.append(RattelseStep(account["account_number"], "initial", add))
  if call:
    calls.append(call)

  for account in large:
    booked = _booked_bags(account)
    tagged = [line for line in account["proposed_lines"] if line["dimensions"] and dimension_bag_key(line["dimensions"]) not in booked]
    carried = _total(line["amount"] for line in account["current_lines"] if line["dimensions"]) if booked else Decimal(0)
    for start in range(0, len(tagged), maximum - 1):
      add = tagged[start : start + maximum - 1]
      carried = round_ore(carried + sum(line["amount"] for line in add))
      remainder = round_ore(account["total"] - carried)
      if remainder != 0:
        sides = {"debit_amount": max(remainder, Decimal(0)), "credit_amount": max(-remainder, Decimal(0))}
        add.append(_view({**sides, "line_description": account["proposed_lines"][0]["line_description"]}))
      calls.append([RattelseStep(account["account_number"], "initial" if start == 0 and not booked else "continue", add)])
  return calls


def changed_amount(accounts: Iterable[SplitAccountPlan]) -> Decimal:
  """changedAmount: the SEK the split moves, the largest side of what it strikes or adds. Both sides count: splitting a
  credit account moves credits only."""
  changing = [account for account in accounts if account["status"] == "change"]
  struck = [line for account in changing for line in account["current_lines"]]
  added = [line for account in changing for line in account["proposed_lines"]]
  return max(_total(side) for lines in (struck, added) for side in ((line["debit_amount"] for line in lines), (line["credit_amount"] for line in lines)))


def split_fingerprint(journal_entry_id: str | None, accounts: Iterable[SplitAccountPlan]) -> str:
  """splitFingerprint: identifies the split by the verifikat, what is struck and what is added."""
  payload = [
    [
      account["account_number"],
      sorted(line["journal_entry_line_id"] for line in account["current_lines"]),
      [[to_double(line["amount"]), dimension_bag_key(line["dimensions"])] for line in account["proposed_lines"]],
    ]
    for account in accounts
    if account["status"] == "change"
  ]
  return hashlib.sha256(js_stringify([journal_entry_id, payload]).encode()).hexdigest()[:32]


async def _read(session: AsyncSession, what: str, statement: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found = await attempt(session, statement, params)
  if found.error is not None:
    raise RuntimeError(f"Failed to read {what}: {db_message(found.error)}") from found.error
  return found.rows


async def _read_ib_lines(session: AsyncSession, entry_id: str) -> list[CurrentIbLine]:
  rows = await _read(
    session,
    "the opening balance lines",
    """
      SELECT id::text AS id, account_number, coalesce(debit_amount, 0) AS debit_amount, coalesce(credit_amount, 0) AS credit_amount,
             line_description, dimensions, currency
        FROM journal_entry_lines WHERE journal_entry_id = CAST(:entry AS uuid) ORDER BY journal_entry_lines.id
    """,
    {"entry": entry_id},
  )
  lines: list[CurrentIbLine] = []
  for row in rows:
    bag = row["dimensions"] if isinstance(row["dimensions"], dict) else {}
    lines.append(
      {
        "id": row["id"],
        "account_number": row["account_number"],
        "debit_amount": row["debit_amount"],
        "credit_amount": row["credit_amount"],
        "line_description": row["line_description"],
        "dimensions": {dimension: code for dimension, code in bag.items() if isinstance(code, str) and code},
        "currency": row["currency"],
      }
    )
  return lines


async def _resolve_bags(
  session: AsyncSession, company_id: UUID, registry: Mapping[str, bool], accounts: Iterable[SplitAccountPlan]
) -> tuple[list[UnresolvedDimension], list[dict[str, Any]]]:
  """The object codes the split would write that the registry does not hold as a value of an accumulating dimension, and
  the names of those it does. The rättelse books the bags it is given unchecked. An archived value resolves: a finished
  project can still hold a balance."""
  used: dict[tuple[str, str], set[str]] = {}
  for account in accounts:
    for line in account["proposed_lines"]:
      for tag in line["dimensions"].items():
        used.setdefault(tag, set()).add(account["account_number"])
  if not used:
    return [], []

  rows = await _read(
    session,
    "dimension values",
    """
      SELECT d.sie_dim_no::text AS sie_dim_no, v.code, coalesce(v.name, v.code) AS name, coalesce(v.is_active, true) AS is_active
        FROM dimension_values v JOIN dimensions d ON d.id = v.dimension_id
       WHERE v.company_id = :c AND d.company_id = :c AND v.code = ANY(CAST(:codes AS text[]))
    """,
    {"c": company_id, "codes": sorted({code for _, code in used})},
  )
  found = {(row["sie_dim_no"], row["code"]): row for row in rows}
  unresolved: list[UnresolvedDimension] = []
  values: list[dict[str, Any]] = []
  ranks = await sv_key((code for _, code in used), session)
  for dimension, code in sorted(used, key=lambda tag: (float(tag[0]), ranks(tag[1]))):
    accumulates = registry.get(dimension)
    if accumulates and (value := found.get((dimension, code))) is not None:
      values.append(value)
      continue
    unresolved.append(
      {
        "sie_dim_no": dimension,
        "code": code,
        "reason": "unknown_dimension" if accumulates is None else "unknown_value" if accumulates else "resetting_dimension",
        "accounts": sorted(used[(dimension, code)]),
      }
    )
  return unresolved, values


def _unresolved_message(unresolved: Sequence[UnresolvedDimension]) -> str:
  codes = ", ".join(f"{item['code']} (dimension {item['sie_dim_no']})" for item in unresolved[:5])
  more = f" och {len(unresolved) - 5} till" if len(unresolved) > 5 else ""
  return (
    f"Följande objekt med saldo finns inte i dimensionsregistret som en dimension som förs vidare mellan år: {codes}{more}. "
    + "Lägg upp dem under Dimensioner och försök igen."
  )


def _blocker(code: str, details: dict[str, Any] | None = None, message_sv: Any = None) -> dict[str, Any]:
  entry = get_error_entry(code)
  blocker = {
    "code": code,
    "message_sv": message_sv if message_sv is not None else entry.message_sv if entry else code,
    "message_en": entry.message_en if entry else code,
  }
  return {**blocker, "details": details} if details else blocker


async def _blocked(
  session: AsyncSession, company_id: UUID, period: Mapping[str, Any], entry_date: str, unresolved: Sequence[UnresolvedDimension]
) -> dict[str, Any] | None:
  """What stops the split, in the order the user has to fix it."""
  if period["is_closed"]:
    return _blocker("OB_SPLIT_PERIOD_CLOSED")
  if period["locked_at"]:
    return _blocker("OB_SPLIT_PERIOD_LOCKED")
  if period["lock_date"] and entry_date <= period["lock_date"]:
    details = {"lockDate": period["lock_date"]}
    message = get_error_message({"error": {"code": "OB_COMPANY_LOCK_DATE", "details": details}}, locale="sv")
    return _blocker("OB_COMPANY_LOCK_DATE", {**details, "entryDate": entry_date}, message)
  if period["has_year_end"]:
    return _blocker("OB_CORRECT_YEAR_END_EXISTS")
  if unresolved:
    return _blocker("OB_SPLIT_DIMENSION_UNRESOLVED", {"unresolved": list(unresolved)}, _unresolved_message(unresolved))
  return None


async def _load(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | str) -> tuple[dict[str, Any], list[CurrentIbLine]] | None:
  """The preview and the IB's lines as read, or None when the company has no such year. The split is planned for a locked
  year too, so the preview can show what would change and what to open first."""
  found = await attempt(
    session,
    """
      SELECT p.id, p.name, p.period_start, p.period_end, p.is_closed, p.locked_at, p.previous_period_id,
             e.id AS entry_id, e.entry_date, e.voucher_series, e.voucher_number, s.bookkeeping_locked_through AS lock_date,
             EXISTS (SELECT 1 FROM journal_entries y WHERE y.company_id = p.company_id AND y.fiscal_period_id = p.id
                        AND y.source_type = 'year_end' AND y.status = 'posted') AS has_year_end
        FROM fiscal_periods p
        LEFT JOIN journal_entries e ON e.id = p.opening_balance_entry_id AND e.company_id = p.company_id
                                   AND e.status = 'posted' AND p.opening_balances_set
        LEFT JOIN company_settings s ON s.company_id = p.company_id
       WHERE p.id = CAST(CAST(:p AS text) AS uuid) AND p.company_id = :c
    """,
    {"p": str(fiscal_period_id), "c": company_id},
  )
  if found.error is not None:
    raise RuntimeError(f"Failed to read the fiscal year: {db_message(found.error)}") from found.error
  if not found.rows:
    return None
  [period] = json_rows(found)

  preview: dict[str, Any] = {
    "fiscal_period_id": period["id"],
    "fiscal_period_name": period["name"],
    "journal_entry_id": None,
    "voucher": None,
    "source": "previous_year",
    "source_fiscal_period_id": None,
    "source_fiscal_period_name": None,
    "source_period_closed": None,
    "accumulating_dimensions": [],
    "method": "inline_rattelse",
    "accounts_to_change": 0,
    "accounts_unchanged": 0,
    "accounts_skipped": 0,
    "changed_amount_sek": Decimal(0),
    "can_apply": False,
    "blocked": None,
    "unresolved_dimensions": [],
    "dimension_values": [],
    "accounts": [],
    "fingerprint": split_fingerprint(None, []),
  }
  entry_id: str | None = period["entry_id"]
  if entry_id is None:
    return {**preview, "blocked": _blocker("OB_CORRECT_NO_EXISTING")}, []
  preview["journal_entry_id"] = entry_id
  preview["voucher"] = format_voucher(period) if period["voucher_series"] and period["voucher_number"] else None

  # Never an earlier year across a gap: its closing balances are not what this year opened with.
  previous = await resolve_previous_fiscal_period(session, company_id, period)
  if previous is None:
    return {**preview, "blocked": _blocker("OB_SPLIT_NO_PREVIOUS_YEAR")}, []

  dimensions = await _read(
    session,
    "the dimension registry",
    "SELECT sie_dim_no::text AS sie_dim_no, resets_annually IS FALSE AS accumulates FROM dimensions WHERE company_id = :c",
    {"c": company_id},
  )
  registry = {row["sie_dim_no"]: row["accumulates"] for row in dimensions}
  accumulating = {dimension for dimension, accumulates in registry.items() if accumulates}

  lines = await _read_ib_lines(session, entry_id)
  objects = await fetch_object_closing_balances(session, company_id, previous["id"], accumulating)
  names = await _read(
    session,
    "the chart of accounts",
    """
      SELECT account_number, account_name FROM chart_of_accounts
       WHERE company_id = :c AND account_name <> '' AND account_number = ANY(CAST(:accounts AS text[]))
    """,
    {"c": company_id, "accounts": list(objects)},
  )
  documented = await _read(
    session,
    "line-level underlag links",
    """
      SELECT DISTINCT journal_entry_line_id::text AS id FROM document_attachments
       WHERE company_id = :c AND journal_entry_line_id = ANY(CAST(:lines AS uuid[]))
    """,
    {"c": company_id, "lines": [line["id"] for line in lines if line["account_number"] in objects]},
  )
  accounts = plan_opening_balance_split(
    current_lines=lines,
    object_balances=objects,
    account_names={row["account_number"]: row["account_name"] for row in names},
    line_ids_with_documents={row["id"] for row in documented},
    accumulating_dimensions=accumulating,
  )
  unresolved, values = await _resolve_bags(session, company_id, registry, accounts)
  changing = {account["account_number"] for account in accounts if account["status"] == "change"}
  blocked = await _blocked(session, company_id, period, period["entry_date"], [item for item in unresolved if changing.intersection(item["accounts"])])
  preview |= {
    "source_fiscal_period_id": previous["id"],
    "source_fiscal_period_name": previous["name"],
    # False while the previous year is open: its balances may still move.
    "source_period_closed": bool(previous["is_closed"]),
    "accumulating_dimensions": sorted(accumulating, key=int),
    "accounts": accounts,
    "accounts_to_change": len(changing),
    "accounts_unchanged": sum(account["status"] == "unchanged" for account in accounts),
    "accounts_skipped": sum(account["status"] == "skipped" for account in accounts),
    # What the unattended-commit ceiling reads.
    "changed_amount_sek": changed_amount(accounts),
    "unresolved_dimensions": unresolved,
    "dimension_values": values,
    "fingerprint": split_fingerprint(entry_id, accounts),
    "blocked": blocked,
    "can_apply": bool(changing) and blocked is None,
  }
  return preview, lines


@dataclass(slots=True)
class _Applied:
  """What the rättelser of this run have booked so far."""

  entry_id: str
  accounts: list[str] = field(default_factory=list)
  log_ids: list[str] = field(default_factory=list)
  struck: int = 0
  added: int = 0

  def failure(self, code: str, details: Mapping[str, Any] | None = None, message_sv: Any = None) -> Outcome:
    """The refusal, with what stands despite it, so that a staged approval does not read as a clean rejection (#842)."""
    outcome: Outcome = {"ok": False, "code": code}
    booked: dict[str, Any] = {}
    if self.accounts:
      booked = {"accounts_changed": list(self.accounts), "rattelse_log_ids": list(self.log_ids)}
      logged = {"rattelse_log_ids": ",".join(self.log_ids)} if self.log_ids else {}
      outcome["partialPostedIds"] = {"journal_entry_id": self.entry_id, **logged, "accounts_changed": ",".join(self.accounts)}
    if booked or details:
      outcome["details"] = {**booked, **(details or {})}
    if message_sv is not None:
      outcome["messageSv"] = message_sv
    return outcome


def _unexpected(err: Exception, message: str, applied: _Applied | None = None) -> Outcome:
  log.error(message, error=str(err), exc_info=err)
  return (applied or _Applied("")).failure("OB_SPLIT_FAILED", {"reason": get_error_message(err)})


def _refusal(refused: RpcError, applied: _Applied, accounts: list[str]) -> Outcome:
  """The engine's refusal as the code the preview would have answered. Its own text for a locked year says to use a
  storno, which cannot carry a split."""
  log.error(
    "opening balance split: inline rättelse refused", error=refused.message, entryId=applied.entry_id, accounts=accounts, accountsChanged=applied.accounts
  )
  error = {"code": refused.code, "message": refused.message}
  if refused.code == "42501":
    return applied.failure("FORBIDDEN")
  if refused.code != "P0001":
    return applied.failure("OB_SPLIT_FAILED", {"reason": get_error_message(error)})
  if re.search("stängd eller låst", refused.message, re.IGNORECASE):
    return applied.failure("OB_SPLIT_PERIOD_LOCKED")
  if is_lock_date_refusal(refused.message):
    return applied.failure("OB_COMPANY_LOCK_DATE")
  if re.search("bokslut", refused.message, re.IGNORECASE):
    return applied.failure("OB_CORRECT_YEAR_END_EXISTS")
  return applied.failure("OB_SPLIT_REFUSED", message_sv=get_error_message(error, locale="sv"))


async def preview_opening_balance_split(session: AsyncSession, company_id: UUID, *, fiscal_period_id: UUID | str) -> Outcome:
  """previewOpeningBalanceSplit: per account the lines as they are and as proposed, and what blocks the split."""
  try:
    async with session.begin_nested():
      state = await _load(session, company_id, fiscal_period_id)
  except Exception as err:
    return _unexpected(err, "opening balance split preview failed")
  return {"ok": True, "data": state[0]} if state is not None else {"ok": False, "code": "OB_PERIOD_NOT_FOUND"}


async def split_opening_balances_per_project(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: UUID | str, expected_fingerprint: str | None = None, dry_run: bool = False
) -> Outcome:
  """splitOpeningBalancesPerProject: book the split. With `expected_fingerprint` it is refused unless it is still the
  split that was previewed. A dry run answers the preview, or OB_SPLIT_NOTHING_TO_DO so that nobody stages a no-op."""
  try:
    async with session.begin_nested():
      state = await _load(session, company_id, fiscal_period_id)
  except Exception as err:
    return _unexpected(err, "opening balance split failed to load")
  if state is None:
    return {"ok": False, "code": "OB_PERIOD_NOT_FOUND"}
  preview, lines = state
  fingerprint = {"fingerprint": preview["fingerprint"]}
  if expected_fingerprint and expected_fingerprint != preview["fingerprint"]:
    return {"ok": False, "code": "OB_SPLIT_PROPOSAL_CHANGED", "details": fingerprint}

  accounts: list[SplitAccountPlan] = preview["accounts"]
  changing = [account for account in accounts if account["status"] == "change"]
  skipped = [{"account_number": account["account_number"], "reason": account["skip_reason"]} for account in accounts if account["status"] == "skipped"]
  # A split already in place is never refused, whatever state the year is in, once there was something to compare with.
  nothing_to_do = not changing and preview["source_fiscal_period_id"] is not None
  if (blocked := preview["blocked"]) and not nothing_to_do:
    message = {"messageSv": blocked["message_sv"]} if blocked["code"] == "OB_SPLIT_DIMENSION_UNRESOLVED" else {}
    return {"ok": False, "code": blocked["code"], **({"details": blocked["details"]} if "details" in blocked else {}), **message}
  if dry_run:
    if nothing_to_do:
      details = {"accounts_unchanged": preview["accounts_unchanged"], "accounts_skipped": skipped}
      return {"ok": False, "code": "OB_SPLIT_NOTHING_TO_DO", "details": details}
    return {"ok": True, "dryRun": True, "preview": preview}

  applied = _Applied(preview["journal_entry_id"])
  if changing:
    refused = await _apply(session, company_id, user_id, changing, lines, applied, fingerprint)
    if refused is not None:
      return refused
    await _check_totals(session, company_id, changing, applied.entry_id)
    log.info(
      "audit: opening balance split per project",
      audit=True,
      audit_event="opening_balance.split_per_project",
      companyId=str(company_id),
      userId=str(user_id),
      fiscalPeriodId=preview["fiscal_period_id"],
      entryId=applied.entry_id,
      accounts=applied.accounts,
      rattelseLogIds=applied.log_ids,
    )
  return {
    "ok": True,
    "data": {
      "fiscal_period_id": preview["fiscal_period_id"],
      "journal_entry_id": applied.entry_id,
      # False when the IB already was the split.
      "applied": bool(changing),
      "accounts_changed": applied.accounts,
      "accounts_skipped": skipped,
      "lines_struck": applied.struck,
      "lines_added": applied.added,
      "rattelse_log_ids": applied.log_ids,
      **fingerprint,
    },
  }


async def _apply(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  changing: Sequence[SplitAccountPlan],
  lines: list[CurrentIbLine],
  applied: _Applied,
  fingerprint: dict[str, Any],
) -> Outcome | None:
  """Book the rättelser in turn; the refusal of the first that fails."""
  planned = {account["account_number"]: {line["journal_entry_line_id"] for line in account["current_lines"]} for account in changing}
  try:
    for index, call in enumerate(plan_rattelse_calls(changing)):
      if index > 0:
        lines = await _read_ib_lines(session, applied.entry_id)
      strike: list[str] = []
      for step in call:
        held = [line for line in lines if line["account_number"] == step.account_number]
        # Before an account's first step its lines must still be those the split was planned on.
        before = planned.pop(step.account_number, None)
        if before is not None and before != {line["id"] for line in held}:
          return applied.failure("OB_SPLIT_PROPOSAL_CHANGED", fingerprint)
        strike += [line["id"] for line in held if step.kind == "initial" or not line["dimensions"]]
      new_lines = [
        {
          "account_number": step.account_number,
          "debit_amount": line["debit_amount"],
          "credit_amount": line["credit_amount"],
          "line_description": line["line_description"],
          "dimensions": line["dimensions"],
        }
        for step in call
        for line in step.add
      ]
      try:
        booked = await bookkeeping.correct_entry_lines_inline(session, company_id, UUID(applied.entry_id), [UUID(i) for i in strike], new_lines, user_id)
      except RpcError as refused:
        return _refusal(refused, applied, [step.account_number for step in call])
      applied.log_ids.append(str(booked["log_id"]))
      applied.struck += len(strike)
      applied.added += len(new_lines)
      applied.accounts += [step.account_number for step in call if step.account_number not in applied.accounts]
  except Exception as err:
    return _unexpected(err, "opening balance split failed", applied)
  return None


async def _check_totals(session: AsyncSession, company_id: UUID, changing: Sequence[SplitAccountPlan], entry_id: str) -> None:
  """The engine keeps the verifikat balanced; an account whose own total moved is reported here."""
  try:
    after = await _read_ib_lines(session, entry_id)
  except Exception as err:
    log.warning("opening balance split: post-check read failed", error=str(err))
    return
  for account in changing:
    net = _total(line["debit_amount"] - line["credit_amount"] for line in after if line["account_number"] == account["account_number"])
    if abs(net - account["total"]) >= ORE_TOLERANCE:
      log.error(
        "opening balance split moved an account total",
        error="per-account IB drift",
        alert=True,
        companyId=str(company_id),
        entryId=entry_id,
        account=account["account_number"],
        expected=str(account["total"]),
        actual=str(net),
      )
