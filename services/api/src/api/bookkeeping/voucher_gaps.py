"""Voucher number gaps in a fiscal year (port of src/lib/core/bookkeeping/voucher-gaps.ts, bookkeeping.api.17, ported
early by bookkeeping.delta.04 for GET/POST /bookkeeping/voucher-gaps).

BFNAR 2013:2 p. 5.9: every series is unbroken and checkable in the system; a gap needs a documented reason. One listing
and one explanation write behind every door, so none reads a failed check as "no gaps".
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import journal_rpc
from api.bookkeeping.rows import pg_error_code, pg_row
from api.common.zod import RefineCtx, ZInt, ZodModel, ZString, gt, int_check, js_trim, max_len, min_len, regex, safe_parse, trim, uuid, zod_refine


@dataclass(slots=True)
class VoucherGapListing:
  # The series checked: the filter, else the year's voucher_sequences rows, else ['A'].
  series: list[str]
  # The year's voucher_sequences series (empty with a filter or without rows).
  sequence_series: list[str]
  gaps: list[dict[str, Any]]
  # The checked series' cancelled numbers; present only with with_cancelled.
  cancelled: list[dict[str, Any]] | None = field(default=None)


class VoucherGapCheckError(Exception):
  """A gap read that did not complete: never to be read as "no gaps"."""

  def __init__(self, stage: Literal["voucher_sequences", "detect_voucher_gaps", "voucher_gap_explanations", "cancelled_vouchers"], reason: str | None) -> None:
    super().__init__(f"Voucher gap check failed at {stage}{f': {reason}' if reason else ''}")
    self.stage = stage


def _reason(err: BaseException) -> str:
  orig = getattr(err, "orig", None)
  cause = getattr(orig, "__cause__", None) if orig is not None else None
  return str(cause or orig or err)


async def list_voucher_gaps(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, series: str | None = None, with_cancelled: bool = False
) -> VoucherGapListing:
  """listVoucherGaps: every gap in the year's series with its explanation. Series: the filter when given, else the
  year's voucher_sequences rows, else ['A'] (a year with vouchers but no sequence row is still checked). With
  with_cancelled, also the numbers those series hold on a cancelled verifikat. Raises VoucherGapCheckError on any
  failed read, so a caller fails closed."""
  c = str(company_id)
  sequence_series: list[str] = []
  if not series:
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text("SELECT voucher_series FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:fp AS text) AS uuid)"),
          {"c": c, "fp": fiscal_period_id},
        )
        sequence_series = [r[0] for r in rows]
    except DBAPIError as e:
      raise VoucherGapCheckError("voucher_sequences", _reason(e)) from e
  checked = [series] if series else sequence_series or ["A"]

  # The RPC checks one series per call and returns only (gap_start, gap_end).
  gaps: list[dict[str, Any]] = []
  for s in checked:
    try:
      found = await journal_rpc.detect_voucher_gaps(session, c, fiscal_period_id, s)
    except journal_rpc.RpcError as e:
      raise VoucherGapCheckError("detect_voucher_gaps", e.message) from e
    gaps += [{"series": s, "gap_start": g["gap_start"], "gap_end": g["gap_end"], "explanation": None} for g in found]

  # Read once, and only when a gap or a cancelled number asks for one; a cancelled number's note is the range [n, n].
  explanations_by_key: dict[str, dict[str, Any]] | None = None

  async def explanation_for(voucher_series: str, start: int, end: int) -> dict[str, Any] | None:
    nonlocal explanations_by_key
    if explanations_by_key is None:
      try:
        async with session.begin_nested():
          rows = (
            await session.execute(
              text("""
                SELECT id, voucher_series, gap_start, gap_end, explanation, user_id, created_at FROM voucher_gap_explanations
                 WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:fp AS text) AS uuid)
              """),
              {"c": c, "fp": fiscal_period_id},
            )
          ).mappings()
          explanations_by_key = {
            f"{e['voucher_series']}:{e['gap_start']}:{e['gap_end']}": {k: e[k] for k in ("id", "explanation", "user_id", "created_at")}
            for e in (pg_row(r) for r in rows)
          }
      except DBAPIError as e:
        raise VoucherGapCheckError("voucher_gap_explanations", _reason(e)) from e
    return explanations_by_key.get(f"{voucher_series}:{start}:{end}")

  for gap in gaps:
    gap["explanation"] = await explanation_for(gap["series"], gap["gap_start"], gap["gap_end"])
  if not with_cancelled:
    return VoucherGapListing(series=checked, sequence_series=sequence_series, gaps=gaps)

  # The numbers detect_voucher_gaps counts as used that no journal list shows: a cancelled verifikat that drew one. A
  # cancelled draft holds voucher_number 0 and no number.
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            SELECT id, voucher_series, voucher_number, entry_date, description FROM journal_entries
             WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:fp AS text) AS uuid) AND status = 'cancelled'
               AND voucher_number > 0 AND voucher_series = ANY(:series)
             ORDER BY voucher_series, voucher_number, id
          """),
          {"c": c, "fp": fiscal_period_id, "series": checked},
        )
      ).mappings()
      cancelled_rows = [pg_row(r) for r in rows]
  except DBAPIError as e:
    raise VoucherGapCheckError("cancelled_vouchers", _reason(e)) from e
  cancelled = [
    {
      "id": row["id"],
      "series": row["voucher_series"],
      "voucher_number": row["voucher_number"],
      "entry_date": row["entry_date"],
      "description": row["description"],
      "explanation": await explanation_for(row["voucher_series"], row["voucher_number"], row["voucher_number"]),
    }
    for row in cancelled_rows
  ]
  return VoucherGapListing(series=checked, sequence_series=sequence_series, gaps=gaps, cancelled=cancelled)


# ── Explanations: one write, one rule set ──────────────────────────────────────────────────────────────────────


class VoucherGapExplanationSchema(ZodModel):
  """The rules every door applies to a gap explanation: series A-Z, positive numbers, gap_end not before gap_start,
  text 1-500 characters after trimming (the table's CHECK). Unknown keys are stripped."""

  fiscal_period_id: Annotated[ZString, uuid()]
  voucher_series: Annotated[ZString, regex(r"^[A-Z]$", "voucher_series must be a single uppercase letter A-Z")]
  gap_start: Annotated[ZInt, int_check(), gt(0)]
  gap_end: Annotated[ZInt, int_check(), gt(0)]
  explanation: Annotated[ZString, trim(), min_len(1), max_len(500)]

  @zod_refine
  def _refine(self) -> "VoucherGapExplanationSchema":
    ctx = RefineCtx()
    if not self.gap_end >= self.gap_start:
      ctx.add("gap_end must be >= gap_start", ["gap_end"])
    ctx.done()
    return self


class VoucherGapExplanationStrictSchema(VoucherGapExplanationSchema):
  """The v1 request body: the same rules, unknown keys refused."""

  model_config = {"extra": "forbid"}


def _refusal(code: str, status: int, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "code": code, "status": status, **({"details": details} if details is not None else {})}


async def _validate_explanation(session: AsyncSession, company_id: str, raw: Any) -> dict[str, Any]:
  """The rules and the year's ownership: everything but the write."""
  parsed = safe_parse(VoucherGapExplanationSchema, raw)
  if not parsed.success or parsed.data is None:
    issues = parsed.error.issues if parsed.error is not None else []
    return _refusal("VALIDATION_ERROR", 400, {"issues": [{"path": ".".join(str(p) for p in i.path), "message": i.message} for i in issues]})
  body = parsed.data.model_dump()
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text("SELECT id FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": body["fiscal_period_id"], "c": company_id}
        )
      ).first()
  except DBAPIError as e:
    return _refusal("INTERNAL_ERROR", 500, {"step": "fiscal_period", "reason": _reason(e)})
  if found is None:
    return _refusal("NOT_FOUND", 404, {"resource": "fiscal_period", "field": "fiscal_period_id"})
  return {"ok": True, "body": body}


def _gap_of(body: Mapping[str, Any]) -> dict[str, Any]:
  return {"voucher_series": body["voucher_series"], "gap_start": body["gap_start"], "gap_end": body["gap_end"]}


async def check_voucher_gap_explanation(session: AsyncSession, company_id: UUID | str, raw: Any) -> dict[str, Any]:
  """checkVoucherGapExplanation: every check save_voucher_gap_explanation runs, an already explained gap included,
  without writing (the v1 dry run and the MCP staging check). `{ok: True, preview}` or a refusal."""
  checked = await _validate_explanation(session, str(company_id), raw)
  if not checked["ok"]:
    return checked
  body = checked["body"]
  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text("""
            SELECT id FROM voucher_gap_explanations
             WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid) AND voucher_series = :s AND gap_start = :gs AND gap_end = :ge
          """),
          {"c": str(company_id), "fp": body["fiscal_period_id"], "s": body["voucher_series"], "gs": body["gap_start"], "ge": body["gap_end"]},
        )
      ).first()
  except DBAPIError as e:
    return _refusal("INTERNAL_ERROR", 500, {"step": "existing", "reason": _reason(e)})
  if existing is not None:
    return _refusal("VOUCHER_GAP_ALREADY_EXPLAINED", 409, _gap_of(body))
  return {"ok": True, "preview": body}


async def save_voucher_gap_explanation(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  raw: Any,
  *,
  write_allowed: bool = True,
) -> dict[str, Any]:
  """saveVoucherGapExplanation: document why a voucher number gap exists (BFNAR 2013:2). Insert only: an explanation
  is write-once (DECISIONS 2026-10-01), so a second one for the same gap is refused with 409. The year must be the
  company's. `write_allowed=False` is the RLS refusal of the session client's insert (42501 in the TS): FORBIDDEN, at
  the point of the write, after the rules and the year were checked."""
  checked = await _validate_explanation(session, str(company_id), raw)
  if not checked["ok"]:
    return checked
  body = checked["body"]
  if not write_allowed:
    return _refusal("FORBIDDEN", 403)
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
              VALUES (:c, :u, CAST(:fp AS uuid), :s, :gs, :ge, :ex)
              RETURNING id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation, created_at
            """),
            {
              "c": str(company_id),
              "u": str(user_id),
              "fp": body["fiscal_period_id"],
              "s": body["voucher_series"],
              "gs": body["gap_start"],
              "ge": body["gap_end"],
              "ex": body["explanation"],
            },
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    code = pg_error_code(e)
    if code == "23505":
      return _refusal("VOUCHER_GAP_ALREADY_EXPLAINED", 409, _gap_of(body))
    if code == "42501":
      return _refusal("FORBIDDEN", 403)
    return _refusal("INTERNAL_ERROR", 500, {"step": "insert", "reason": _reason(e)})
  return {"ok": True, "data": pg_row(row)}


def voucher_gap_explanation_from_params(params: Mapping[str, Any]) -> dict[str, Any]:
  """voucherGapExplanationFromParams: the explanation input from MCP arguments or staged params; a numeric string
  still reads as its number, anything else is left for the schema to refuse."""

  def as_number(v: Any) -> Any:
    if not isinstance(v, str):
      return v
    digits = js_trim(v)
    if not (digits.isascii() and digits.isdigit()):
      return v
    try:
      return int(digits)
    except ValueError:  # past Python's digit limit; the TS gets Infinity, which the schema refuses too
      return v

  return {
    "fiscal_period_id": params.get("fiscal_period_id"),
    "voucher_series": params.get("voucher_series"),
    "gap_start": as_number(params.get("gap_start")),
    "gap_end": as_number(params.get("gap_end")),
    "explanation": params.get("explanation"),
  }
