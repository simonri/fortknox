"""Retagging posted lines: changing the dimension tags (kostnadsställe, projekt, custom dimensions) on lines of posted
verifikat, the one thing about a posted line that may change (port of src/lib/dimensions/retag-service.ts, ported
early by ledger.api.01, with the retag_line_dimensions RPC it called).

The write itself is the audited retag (retag_line_dimensions): it checks the line, the open period, the company lock
date, the active registry values and the writer's role, writes the immutable dimension_retag_log row and sets the
line's bag. It takes a line's WHOLE bag; what the caller asks for is either

- merge: set these pairs and keep every other dimension the line carries (the workbench default, and what an agent
  tagging projekt on lines that already carry a kostnadsställe means), or
- replace: the bag becomes exactly this map (consolidating typo or phantom codes).

Each line is its own transaction (a savepoint here): a line refused (its period was locked in between, say) never
rolls back the lines already retagged. One implementation behind the approval of gnubok_tag_journal_lines, the v1
retag operation and the dashboard workbench (POST /dimensions/tagging/apply, which sends each line's resulting bag
as a replace).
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
  message that names it instead."""
  return {**stored_dimensions(current), **requested} if mode == "merge" else dict(requested)


def same_dimensions(a: Mapping[str, str], b: Mapping[str, str]) -> bool:
  """True when two bags hold the same pairs, whatever their key order."""
  return len(a) == len(b) and all(key in b and b[key] == value for key, value in a.items())


def dimensions_label(bag: Mapping[str, str]) -> str:
  """ "1=KS01, 6=P001": a bag as one short line, dimensions in number order."""
  return ", ".join(f"{key}={bag[key]}" for key in sorted(bag, key=float))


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


def retag_result(retagged: int, unchanged: int, failed: list[RetagLineFailure]) -> dict[str, Any]:
  outcome: RetagOutcome = "complete" if not failed else "partial" if retagged + unchanged > 0 else "none"
  return {"outcome": outcome, "retagged": retagged, "unchanged": unchanged, "failed": failed, "failed_by_reason": group_retag_failures(failed)}


async def retag_lines(
  ctx: LedgerOperationContext, line_ids: Sequence[str], dimensions: Mapping[str, str], mode: RetagMode, reason: str, *, dry_run: bool = False
) -> OperationOutcome:
  """Retag the lines, each in its own transaction, in the order given. The lines are read first (company-scoped),
  with the lock state of their periods. A line that is not the company's is refused without a retag call, never
  retagged with the requested pairs alone, which would be a replace in disguise. A line in a closed or locked period,
  or on or before the lock date (api.dimensions.retag_lock), is refused the same way, with that reason. A dry run
  reads and computes every line's resulting bag and writes nothing; the retag's checks (period, lock date, registry,
  role) run at commit."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  try:
    async with session.begin_nested():
      current = await fetch_retag_lines(session, company_id, line_ids)
    locks = await fetch_retag_lock_facts(session, company_id, [line["fiscal_period_id"] for line in current.values()])
  except (DBAPIError, ValueError) as error:
    # Nothing was written. A lock state that could not be read is never taken for open: the retag waits for a read
    # that works.
    log.error("retag: reading the lines or their period locks failed", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return failure("UNKNOWN_ERROR", error=error)

  if dry_run:
    lines: list[dict[str, Any]] = []
    missing: list[str] = []
    unchanged_lines = 0
    for line_id in line_ids:
      line = current.get(str(line_id))
      if line is None:
        missing.append(line_id)
        continue
      before = line["dimensions"]
      after = resulting_dimensions(before, dimensions, mode)
      if same_dimensions(before, after):
        unchanged_lines += 1
      lines.append({"line_id": line_id, "dimensions_before": before, "dimensions_after": after})
    return OperationOutcome(ok=True, dry_run=True, preview={"mode": mode, "lines": lines, "missing_line_ids": missing, "unchanged_lines": unchanged_lines})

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
    block = retag_block_of(locks, own)
    if block is not None:
      failed.append({"line_id": line_id, "error": block["message"], "reason": block["reason"], "entry_date": own["entry_date"]})
      continue
    bag = resulting_dimensions(own["dimensions"], dimensions, mode)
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
  says why with the first error. A partial answer is not this failure: each line is its own transaction, and the
  lines that went through stay retagged."""
  return {"messageSv": no_line_retagged_message(result)} if result["outcome"] == "none" else None
