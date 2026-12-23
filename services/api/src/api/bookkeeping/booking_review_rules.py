"""Booking review rules (accounted#130 step 2; ports of src/lib/booking-review/rules.ts and respond.ts): reading them,
and writing them through the two RPCs that alone may (booking_review_rpc: owner or admin, every change in audit_log and
behandlingshistorik). See booking_review for what a rule matches."""

from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

import structlog
from pydantic import ConfigDict
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.bookkeeping import booking_review_rpc
from api.bookkeeping.booking_review import BookingReviewRule, BookingReviewVatClass, active_booking_review_rules, all_booking_review_rules
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_code
from api.common.errors import error_response_from_code
from api.common.invariants.zod import AccountNumberSchema
from api.common.zod import OMIT, RefineCtx, ZMoney, ZodModel, ZString, gt, lte, max_len, min_len, trim, zod_refine

log = structlog.get_logger("booking-review/rules")

# Postgres codes meaning "the table is not in this database yet".
_NOT_IN_DATABASE = frozenset(("42P01", "42883"))


async def load_active_booking_review_rules(session: AsyncSession, company_id: UUID | str) -> list[BookingReviewRule]:
  """loadActiveBookingReviewRules: the company's active rules. Fails open to none, logged: every door asks here only to
  refuse early and clearly; commit_journal_entry is the line that holds whatever this read says."""
  try:
    async with session.begin_nested():
      return await active_booking_review_rules(session, company_id)
  except DBAPIError as error:
    code = pg_error_code(error)
    if code not in _NOT_IN_DATABASE:
      log.warning("booking review rules could not be read; the database still holds them", companyId=str(company_id), code=code)
    return []


async def list_booking_review_rules(session: AsyncSession, company_id: UUID | str) -> list[BookingReviewRule]:
  """listBookingReviewRules: every version of every rule, newest first: the active ones and the archived history
  (/rules)."""
  try:
    async with session.begin_nested():
      return await all_booking_review_rules(session, company_id)
  except DBAPIError as error:
    if pg_error_code(error) in _NOT_IN_DATABASE:
      return []
    raise


class BookingReviewRuleInputSchema(ZodModel):
  """A new rule, as the /rules form sends it. At least one criterion."""

  model_config = ConfigDict(extra="forbid")

  accounts: Annotated[list[AccountNumberSchema], max_len(50)] = OMIT
  counterparty: Annotated[ZString, trim(), min_len(2), max_len(200)] = OMIT
  amount_from_sek: Annotated[ZMoney, gt(0), lte(100_000_000)] = OMIT
  vat_treatment: BookingReviewVatClass = OMIT
  note: Annotated[ZString, trim(), max_len(500)] = OMIT

  @zod_refine
  def _some_criterion(self) -> "BookingReviewRuleInputSchema":
    ctx = RefineCtx()
    if not (self.accounts or self.counterparty or self.amount_from_sek is not None or self.vat_treatment):
      ctx.add("Ange minst ett av konton, motpart, belopp eller momsbehandling")
    ctx.done()
    return self


type BookingReviewRuleRefusal = Literal["forbidden", "not_found", "unknown_counterparty", "invalid"]

# What the write functions refuse with, by the code their message starts with.
_REFUSALS: tuple[tuple[str, BookingReviewRuleRefusal], ...] = (
  ("BOOKING_REVIEW_RULE_FORBIDDEN", "forbidden"),
  ("BOOKING_REVIEW_RULE_NOT_FOUND", "not_found"),
  ("BOOKING_REVIEW_RULE_UNKNOWN_COUNTERPARTY", "unknown_counterparty"),
  ("BOOKING_REVIEW_RULE_INVALID", "invalid"),
)


class BookingReviewRuleWriteError(Exception):
  """A write function's own refusal."""

  def __init__(self, refusal: BookingReviewRuleRefusal, message: str) -> None:
    super().__init__(message)
    self.refusal = refusal


class BookingReviewRuleRef(TypedDict):
  id: str
  rule_id: str
  version: int


def _write_error(error: RpcError) -> Exception:
  return next((BookingReviewRuleWriteError(refusal, error.message) for code, refusal in _REFUSALS if error.message.startswith(code)), error)


async def create_booking_review_rule(session: AsyncSession, company_id: UUID | str, body: BookingReviewRuleInputSchema) -> BookingReviewRuleRef:
  """createBookingReviewRule: a rule, created as the signed-in person: owner or admin."""
  try:
    saved = await booking_review_rpc.save_booking_review_rule(
      session, company_id, body.accounts or None, body.counterparty, body.amount_from_sek, body.vat_treatment, body.note
    )
  except RpcError as error:
    raise _write_error(error) from error
  return {"id": saved["id"], "rule_id": saved["rule_id"], "version": saved["version"]}


async def archive_booking_review_rule(session: AsyncSession, company_id: UUID | str, rule_id: str) -> BookingReviewRuleRef:
  """archiveBookingReviewRule: it stops matching now, its history stays."""
  try:
    archived = await booking_review_rpc.archive_booking_review_rule(session, company_id, rule_id)
  except RpcError as error:
    raise _write_error(error) from error
  return {"id": archived["id"], "rule_id": archived["rule_id"], "version": archived["version"]}


def booking_review_rule_refusal_response(error: BookingReviewRuleWriteError, log: Any, request_id: str) -> Response:
  """bookingReviewRuleRefusalResponse: the response for a refusal of the write functions."""
  match error.refusal:
    case "forbidden":
      return error_response_from_code(
        "FORBIDDEN",
        log,
        request_id=request_id,
        message_sv="Bara företagets ägare eller en administratör kan lägga till eller arkivera spärrar.",
        message_en="Only the company owner or an administrator can add or archive blocks.",
        details={"required_roles": ["owner", "admin"]},
      )
    case "not_found":
      return error_response_from_code(
        "NOT_FOUND",
        log,
        request_id=request_id,
        message_sv="Spärren finns inte, eller är redan arkiverad.",
        message_en="The block does not exist, or is already archived.",
      )
    case "unknown_counterparty":
      return error_response_from_code(
        "VALIDATION_ERROR",
        log,
        request_id=request_id,
        message_sv="Namnet pekar inte ut en motpart. Skriv motpartens namn som det står i banktexten, till exempel Google Cloud.",
        message_en="The name does not identify a counterparty. Write the counterparty as the bank text names it, for example Google Cloud.",
        details={"field": "counterparty"},
      )
    case "invalid":
      return error_response_from_code(
        "VALIDATION_ERROR",
        log,
        request_id=request_id,
        message_sv="Spärren är ofullständig. Ange minst ett av konton, motpart, belopp eller momsbehandling.",
        message_en="The block is incomplete. Give at least one of accounts, counterparty, amount or VAT treatment.",
      )
