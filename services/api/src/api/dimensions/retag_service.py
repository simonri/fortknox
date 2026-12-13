"""Retagging posted lines: changing the dimension tags (kostnadsställe, projekt, custom dimensions) on lines of posted
verifikat, the one thing about a posted line that may change (port of src/lib/dimensions/retag-service.ts, ported
early by ledger.api.01, with the retag_line_dimensions RPC it called).

The write itself is the audited retag (retag_line_dimensions): it checks the line, the open period, the company lock
date, the active registry values and the writer's role, writes the immutable dimension_retag_log row and sets the
line's bag. It takes a line's WHOLE bag; what the caller asks for is either

- merge: set these pairs and keep every other dimension the line carries (the workbench default, and what an agent
  tagging projekt on lines that already carry a kostnadsställe means), or
- replace: the bag becomes exactly this map (consolidating typo or phantom codes).

An empty code removes that dimension ({"6": ""}, crm#1313): in a merge it takes that one dimension off and keeps the
others, in a replace it is simply absent from the resulting bag. A dimension an active 'required' account rule demands
for the line's account is never taken off a line that carries it: the same policy that refuses posting the line
without it (assert_mandatory_dimensions in api.dimensions.rules).

Each line is its own transaction (a savepoint here): a line refused (its period was locked in between, say) never
rolls back the lines already retagged. One implementation behind the approval of gnubok_tag_journal_lines, the v1
retag operation and the dashboard workbench (POST /dimensions/tagging/apply, which sends each line's resulting bag
as a replace).

A line in a closed or locked period, or on or before the company lock date, is never retagged. Whether a line is one
is asked in one place (api.dimensions.retag_lock), by the dry run and by the commit alike, so a preview counts the
lines an approval will tag, and every line left untagged carries its reason: an answer where lines were left is
'partial', never a bare success (crm#1908).
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict, get_args
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Uuid

from api.accounts.ops import LedgerOperationContext, OperationOutcome, failure
from api.common.db import sanctioned
from api.common.error_messages import get_error_message
from api.dimensions.retag_lock import RETAG_BLOCK_REASONS, RetagBlockReason, fetch_retag_lock_facts, retag_block_of
from api.dimensions.rules import AccountDimensionRule, fetch_active_dimension_rules

type RetagMode = Literal["merge", "replace"]
RETAG_MODES: tuple[RetagMode, ...] = get_args(RetagMode.__value__)
type LineDimensions = dict[str, str]

LINE_NOT_FOUND = "Verifikationsraden hittades inte."


def stored_dimensions(raw: Any) -> LineDimensions:
  """A line's stored bag (journal_entry_lines.dimensions): a plain object, else none."""
  if not isinstance(raw, dict):
    return {}
  return dict(raw)


def resulting_dimensions(current: Any, requested: Mapping[str, str], mode: RetagMode) -> LineDimensions:
  """The bag a line ends up with. The line's own pairs are kept verbatim in a merge, even ones the registry no longer
  knows: dropping one here would be a silent replace, and the retag refuses an unknown or archived code with a
  message that names it instead. A requested empty code removes the key."""
  bag = {**stored_dimensions(current), **requested} if mode == "merge" else dict(requested)
  return {key: code for key, code in bag.items() if not _is_removal(code)}


def _is_removal(code: str) -> bool:
  """An empty (or blank) code in a request: remove that dimension."""
  return code.strip() == ""


def retag_may_remove(requested: Mapping[str, str], mode: RetagMode) -> bool:
  """Whether a request can take a dimension off a line: a replace (every pair the request leaves out goes) or a merge
  with an empty code. A plain merge only sets pairs, so the required-dimension rule cannot be in play."""
  return mode == "replace" or any(_is_removal(code) for code in requested.values())


def required_dimensions_removed(
  account_number: str, before: Mapping[str, str], after: Mapping[str, str], rules: Sequence[AccountDimensionRule] | None
) -> list[AccountDimensionRule]:
  """The 'required' rules of the line's account whose dimension the line carries now and would not carry after the
  retag. A line that already lacked one is not this retag's doing: only a removal is refused."""
  if not rules:
    return []
  return [
    rule
    for rule in rules
    if rule["rule_type"] == "required" and rule["account_number"] == account_number and before.get(rule["sie_dim_no"]) and not after.get(rule["sie_dim_no"])
  ]


def required_dimension_removed_message(account_number: str, removed: Sequence[AccountDimensionRule]) -> str:
  """The Swedish refusal for a removed required dimension, naming the account and the dimensions."""
  names = ", ".join(rule["dimension_name"] for rule in removed)
  return f"Konto {account_number} kräver {names}: dimensionen kan inte tas bort från raden."


async def required_rules_for(session: AsyncSession, company_id: UUID, requested: Mapping[str, str], mode: RetagMode) -> list[AccountDimensionRule] | None:
  """The company's active rules when a request may take a dimension off and at least one rule is 'required', else
  None (nothing to check). A failed rule read fails open, like every other reader of the rules."""
  if not retag_may_remove(requested, mode):
    return None
  rules = await fetch_active_dimension_rules(session, company_id)
  return rules if rules and any(rule["rule_type"] == "required" for rule in rules) else None


def same_dimensions(a: Mapping[str, str], b: Mapping[str, str]) -> bool:
  """True when two bags hold the same pairs, whatever their key order."""
  return len(a) == len(b) and all(key in b and b[key] == value for key, value in a.items())


def dimensions_label(bag: Mapping[str, str]) -> str:
  """ "1=KS01, 6=P001": a bag as one short line, dimensions in number order. A requested removal reads "6 tas bort", a
  bag without pairs "inga dimensioner"."""
  if not bag:
    return "inga dimensioner"
  return ", ".join(f"{key} tas bort" if _is_removal(bag[key]) else f"{key}={bag[key]}" for key in sorted(bag, key=float))


class RetagLine(TypedDict):
  """A line as the retag reads it: its account, its current bag, and the date and fiscal period of its verifikat (what
  the lock check reads)."""

  account_number: str
  dimensions: LineDimensions
  entry_date: str
  fiscal_period_id: str | None


_RETAG_LINES = text("""
  SELECT l.id, l.account_number, l.dimensions, je.entry_date, je.fiscal_period_id
  FROM journal_entry_lines l
  JOIN journal_entries je ON je.id = l.journal_entry_id
  WHERE l.id = ANY(:ids) AND je.company_id = :c
""").bindparams(bindparam("ids", type_=ARRAY(Uuid())))


async def fetch_retag_lines(session: AsyncSession, company_id: UUID, line_ids: Sequence[str]) -> dict[str, RetagLine]:
  """The account, current bag and verifikat of each line that belongs to the company, by line id.
  journal_entry_lines has no company_id: a line is kept only when its parent entry is the company's, so a foreign id
  is simply absent (and never tells anyone another company's tags)."""
  ids = [UUID(str(line_id)) for line_id in line_ids]
  rows = await session.execute(_RETAG_LINES, {"ids": ids, "c": company_id})
  return {
    str(row.id): {
      "account_number": str(row.account_number),
      "dimensions": stored_dimensions(row.dimensions),
      "entry_date": row.entry_date.isoformat(),
      "fiscal_period_id": str(row.fiscal_period_id) if row.fiscal_period_id is not None else None,
    }
    for row in rows
  }


# ── retag_line_dimensions ────────────────────────────────────────────────────────────────────────────────────


class RetagRefused(Exception):
  """One of the retag's RAISE EXCEPTIONs: the Swedish message and its SQLSTATE (P0001 when the SQL named none), read
  as a database error by get_error_message, as the RPC's error was."""

  def __init__(self, message: str, sqlstate: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.sqlstate = sqlstate


_DIM_KEY = re.compile(r"[1-9][0-9]{0,3}")


async def retag_line_dimensions(
  session: AsyncSession, company_id: UUID, line_id: UUID | str, dimensions: Mapping[str, Any], reason: str | None, user_id: UUID | None = None
) -> dict[str, Any]:
  """The retag_line_dimensions RPC (db_objects: ledger, python_service): `{changed, log_id, old_dimensions?,
  new_dimensions?}`, or RetagRefused. The caller runs it in a transaction (savepoint) of its own."""
  current_user = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one()
  # A signed-in caller (the RPC's 'authenticated' JWT) must be a member and can never name someone else as the actor
  # (the behandlingshistorik attribution); user_id is only for callers without one, authenticated application-side.
  actor = user_id if user_id is not None else current_user
  if current_user is not None:
    member = (await session.execute(text("SELECT public.caller_is_company_member(:c)"), {"c": company_id})).scalar_one()
    if not member:
      raise RetagRefused(f"unauthorized: caller is not a member of company {company_id}", "42501")
    if user_id is not None and str(user_id) != str(current_user):
      raise RetagRefused("Du kan inte ange en annan användare som utförare av ändringen.", "42501")
    actor = current_user

  # Writer gate: any member except viewers (Fortnox parity: retag is ordinary bookkeeping work, not an admin one).
  role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": actor})
  ).scalar_one_or_none()
  if role is None or role not in ("owner", "admin", "member"):
    raise RetagRefused("Endast användare med skrivbehörighet kan ändra dimensioner.")

  # btrim() trims spaces only.
  if reason is None or len(reason.strip(" ")) < 3:
    raise RetagRefused("Ange en anledning till ändringen (minst 3 tecken).")
  if not isinstance(dimensions, Mapping):
    raise RetagRefused('Dimensionerna måste vara ett objekt ({"1":"KS01","6":"P001"}).')

  # Lock the line and read its entry's state.
  line = (
    (
      await session.execute(
        text("""
          SELECT jel.id, jel.dimensions, je.id AS entry_id, je.status, je.entry_date, je.fiscal_period_id, je.company_id AS entry_company_id
          FROM public.journal_entry_lines jel
          JOIN public.journal_entries je ON je.id = jel.journal_entry_id
          WHERE jel.id = :line_id
          FOR UPDATE OF jel
        """),
        {"line_id": line_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if line is None or line["entry_company_id"] != company_id:
    raise RetagRefused(LINE_NOT_FOUND)
  if line["status"] != "posted":
    raise RetagRefused("Endast rader på bokförda verifikat kan taggas om (utkast redigeras direkt).")

  # Tier boundaries: open periods only, company lock date honored.
  period = (
    (await session.execute(text("SELECT is_closed, locked_at FROM public.fiscal_periods WHERE id = :id"), {"id": line["fiscal_period_id"]}))
    .mappings()
    .one_or_none()
  )
  if period is not None and period["is_closed"]:
    raise RetagRefused("Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner.")
  if period is not None and period["locked_at"] is not None:
    raise RetagRefused("Perioden är låst: använd rättelseverifikat (storno) för att ändra dimensioner.")

  lock_date = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM public.company_settings WHERE company_id = :c"), {"c": company_id})
  ).scalar_one_or_none()
  if lock_date is not None and line["entry_date"] <= lock_date:
    raise RetagRefused(f"Bokföringen är låst t.o.m. {lock_date.isoformat()}: använd rättelseverifikat (storno).")

  # Every (dimension, code) pair against the ACTIVE registry: retag is a deliberate act on history, so unlike import
  # passthrough it must reference real, active registry values.
  for key, value in dimensions.items():
    if not _DIM_KEY.fullmatch(key):
      raise RetagRefused(f"Ogiltigt dimensionsnummer: {key}.")
    # jsonb_each_text: a JSON null is NULL, anything else its text.
    value_text = None if value is None else (value if isinstance(value, str) else json.dumps(value))
    if value_text is None or len(value_text.strip(" ")) == 0:
      raise RetagRefused(f"Dimension {key} saknar kod.")
    active = (
      await session.execute(
        text("""
          SELECT EXISTS (
            SELECT 1 FROM public.dimensions d
            JOIN public.dimension_values dv ON dv.dimension_id = d.id AND dv.company_id = d.company_id
            WHERE d.company_id = :c AND d.sie_dim_no = :dim_no AND d.is_active AND dv.code = :code AND dv.is_active
          )
        """),
        {"c": company_id, "dim_no": int(key), "code": value_text},
      )
    ).scalar_one()
    if not active:
      raise RetagRefused(f'Värdet "{value_text}" finns inte som aktivt värde för dimension {key}: registrera eller återaktivera det först.')

  # Idempotent no-op: nothing to log, nothing to write (jsonb equality).
  if line["dimensions"] == dict(dimensions):
    return {"changed": False, "log_id": None}

  new_bag = json.dumps(dict(dimensions))
  # The immutable before/after audit row FIRST: the trigger carve-out is only ever exercised in a transaction that
  # has already recorded the change.
  log_id = (
    await session.execute(
      text("""
        INSERT INTO public.dimension_retag_log (company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, actor, reason)
        VALUES (:c, :entry_id, :line_id, CAST(:old AS jsonb), CAST(:new AS jsonb), :actor, btrim(:reason))
        RETURNING id
      """),
      {
        "c": company_id,
        "entry_id": line["entry_id"],
        "line_id": line["id"],
        "old": json.dumps(line["dimensions"]),
        "new": new_bag,
        "actor": actor,
        "reason": reason,
      },
    )
  ).scalar_one()

  # The transaction-local flag admits exactly this UPDATE, and is closed again right after it. Only the bag is
  # written: cost_center/project are GENERATED from it.
  async with sanctioned(session, "gnubok.allow_dimension_retag"):
    await session.execute(text("UPDATE public.journal_entry_lines SET dimensions = CAST(:bag AS jsonb) WHERE id = :id"), {"bag": new_bag, "id": line["id"]})

  return {"changed": True, "log_id": log_id, "old_dimensions": line["dimensions"], "new_dimensions": dict(dimensions)}


# ── the service ──────────────────────────────────────────────────────────────────────────────────────────────

# Why a line was left untagged: the lock check's reasons (api.dimensions.retag_lock), a line that is not the
# company's, a dimension its account requires, or the retag's own refusal (a draft, a code that is not an active
# registry value, a period locked after the lock check).
type RetagFailureReason = RetagBlockReason | Literal["line_not_found", "required_dimension", "refused"]
RETAG_FAILURE_REASONS: tuple[str, ...] = (*RETAG_BLOCK_REASONS, "line_not_found", "required_dimension", "refused")

# How much of a retag went through: every line ('complete'), some ('partial') or none. A line that already carried
# the tags counts as done.
type RetagOutcome = Literal["complete", "partial", "none"]


class RetagLineFailure(TypedDict):
  line_id: str
  # The refusal, in Swedish.
  error: str
  reason: RetagFailureReason
  # The date of the line's verifikat, where the line was read.
  entry_date: NotRequired[str]


class RetagFailureGroup(TypedDict):
  """The lines left untagged for one reason, counted."""

  reason: RetagFailureReason
  lines: int
  # The refusal, in Swedish.
  message: str
  # First and last verifikat date among the lines, where known.
  date_from: NotRequired[str]
  date_to: NotRequired[str]


def group_retag_failures(failed: Sequence[RetagLineFailure]) -> list[RetagFailureGroup]:
  """Failures counted per reason and sentence, in the order they first occur: the whole count, also where a door
  lists only the first lines."""
  groups: dict[str, RetagFailureGroup] = {}
  for line_failure in failed:
    key = f"{line_failure['reason']}: {line_failure['error']}"
    group = groups.get(key) or {"reason": line_failure["reason"], "lines": 0, "message": line_failure["error"]}
    group["lines"] += 1
    entry_date = line_failure.get("entry_date")
    if entry_date:
      if not group.get("date_from") or entry_date < group["date_from"]:
        group["date_from"] = entry_date
      if not group.get("date_to") or entry_date > group["date_to"]:
        group["date_to"] = entry_date
    groups[key] = group
  return list(groups.values())


def describe_retag_failure_group(group: RetagFailureGroup) -> str:
  """A failure group as one Swedish sentence for a person: how many lines, their dates, and the refusal as it was
  given."""
  count = "1 rad" if group["lines"] == 1 else f"{group['lines']} rader"
  date_from, date_to = group.get("date_from"), group.get("date_to")
  if not date_from or not date_to:
    dates = ""
  elif date_from == date_to:
    dates = f" ({date_from})"
  else:
    dates = f" ({date_from} till {date_to})"
  return f"{count}{dates}: {group['message']}"


def retag_result(retagged: int, unchanged: int, failed: list[RetagLineFailure]) -> dict[str, Any]:
  outcome: RetagOutcome = "complete" if not failed else "partial" if retagged + unchanged > 0 else "none"
  return {"outcome": outcome, "retagged": retagged, "unchanged": unchanged, "failed": failed, "failed_by_reason": group_retag_failures(failed)}


def partial_retag_warning(result: Mapping[str, Any]) -> str | None:
  """The sentence a machine door says beside a partial answer, so a status of 'committed' or 200 is never read as
  every line tagged. None when every line went through."""
  failed = result["failed"]
  if not failed:
    return None
  total = result["retagged"] + result["unchanged"] + len(failed)
  parts: list[str] = []
  for group in result["failed_by_reason"]:
    date_from, date_to = group.get("date_from"), group.get("date_to")
    if date_from and date_to:
      dates = f", {date_from}" if date_from == date_to else f", {date_from} to {date_to}"
    else:
      dates = ""
    parts.append(f"{group['lines']} {group['reason']}{dates}")
  reasons = "; ".join(parts)
  return (
    f"PARTIAL: {len(failed)} of {total} lines were NOT tagged ({reasons}). "
    + f"{result['retagged']} were tagged and {result['unchanged']} already carried the tags. "
    + "failed_by_reason gives the reason per group: tell the user which lines were left and why."
  )


async def retag_lines(
  ctx: LedgerOperationContext, line_ids: Sequence[str], dimensions: Mapping[str, str], mode: RetagMode, reason: str, *, dry_run: bool = False
) -> OperationOutcome:
  """Retag the lines, each in its own transaction, in the order given. The lines are read first (company-scoped),
  with the lock state of their periods. A line that is not the company's is refused without a retag call, never
  retagged with the requested pairs alone, which would be a replace in disguise. A line in a closed or locked period,
  or on or before the lock date (api.dimensions.retag_lock), is refused the same way, with that reason. A request
  that may take a dimension off reads the company's rules: a line that would lose a dimension its account requires is
  refused too. A dry run makes the same checks and writes nothing; the retag's checks (the period once more, the
  registry, the role) run at commit."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  rules = await required_rules_for(session, company_id, dimensions, mode)

  try:
    async with session.begin_nested():
      current = await fetch_retag_lines(session, company_id, line_ids)
    locks = await fetch_retag_lock_facts(session, company_id, [line["fiscal_period_id"] for line in current.values()])
  except (DBAPIError, ValueError) as error:
    # Nothing was written. A lock state that could not be read is never taken for open: the retag waits for a read
    # that works.
    log.error("retag: reading the lines or their period locks failed", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return failure("UNKNOWN_ERROR", error=error)

  def refusal_of(line_id: str, line: RetagLine, after: Mapping[str, str]) -> RetagLineFailure | None:
    """Why the line is left untagged before any retag call, else None."""
    block = retag_block_of(locks, line)
    if block is not None:
      return {"line_id": line_id, "error": block["message"], "reason": block["reason"], "entry_date": line["entry_date"]}
    removed = required_dimensions_removed(line["account_number"], line["dimensions"], after, rules)
    if not removed:
      return None
    return {
      "line_id": line_id,
      "error": required_dimension_removed_message(line["account_number"], removed),
      "reason": "required_dimension",
      "entry_date": line["entry_date"],
    }

  if dry_run:
    lines: list[dict[str, Any]] = []
    missing: list[str] = []
    refused: list[RetagLineFailure] = []
    blocked: list[RetagLineFailure] = []
    unchanged_lines = 0
    for line_id in line_ids:
      line = current.get(str(line_id))
      if line is None:
        missing.append(line_id)
        continue
      after = resulting_dimensions(line["dimensions"], dimensions, mode)
      refusal = refusal_of(line_id, line, after)
      if refusal is not None and refusal["reason"] == "required_dimension":
        refused.append(refusal)
      elif refusal is not None:
        blocked.append(refusal)
      elif same_dimensions(line["dimensions"], after):
        unchanged_lines += 1
      preview_line: dict[str, Any] = {"line_id": line_id, "dimensions_before": line["dimensions"], "dimensions_after": after}
      if refusal is not None and refusal["reason"] != "required_dimension":
        preview_line["blocked"] = refusal["reason"]
      lines.append(preview_line)
    preview = {
      "mode": mode,
      "lines": lines,
      "taggable_lines": len(lines) - len(refused) - len(blocked),
      "missing_line_ids": missing,
      "refused_lines": refused,
      "blocked_lines": blocked,
      "blocked_by_reason": group_retag_failures(blocked),
      "unchanged_lines": unchanged_lines,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  retagged = 0
  unchanged = 0
  failed: list[RetagLineFailure] = []

  # Sequential on purpose: each call locks the line and writes an audit row; concurrent transactions buy nothing and
  # contend with live bookkeeping.
  for line_id in line_ids:
    own = current.get(str(line_id))
    if own is None:
      failed.append({"line_id": line_id, "error": LINE_NOT_FOUND, "reason": "line_not_found"})
      continue
    bag = resulting_dimensions(own["dimensions"], dimensions, mode)
    refusal = refusal_of(line_id, own, bag)
    if refusal is not None:
      failed.append(refusal)
      continue
    try:
      async with session.begin_nested():
        result = await retag_line_dimensions(session, company_id, line_id, bag, reason, ctx.user_id)
    except (RetagRefused, DBAPIError) as error:
      failed.append({"line_id": line_id, "error": str(get_error_message(error)), "reason": "refused", "entry_date": own["entry_date"]})
      continue
    if result.get("changed"):
      retagged += 1
    else:
      unchanged += 1

  return OperationOutcome(ok=True, data=retag_result(retagged, unchanged, failed))


def no_line_retagged_message(result: Mapping[str, Any]) -> str:
  """The refusal of a retag where no line went through, naming the first error."""
  return f"Ingen rad kunde taggas om ({len(result['failed'])} rader misslyckades). Första felet: {result['failed'][0]['error']}"


def every_retag_refused(result: Mapping[str, Any]) -> dict[str, str] | None:
  """The machine doors' reading of a retag where no line went through (outcome 'none'): the operation failed, and
  says why with the first error. A partial answer is not this failure (each line is its own transaction, and the
  lines that went through stay retagged): it is answered with its outcome, its counts per reason and
  partial_retag_warning."""
  return {"messageSv": no_line_retagged_message(result)} if result["outcome"] == "none" else None
