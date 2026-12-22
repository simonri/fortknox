# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback
"""Post the verifikationer of one business event all or nothing (port of lib/bookkeeping/journal-entry-batch.ts).

A salary run's lön, arbetsgivaravgifter, semesteravsättning and pension must not end half booked because voucher 2
was refused after voucher 1 was numbered. So the engine's checks run for the whole set before the first number:

  1. the 'required' dimension rules commit_entry enforces, asserted on every voucher's lines after the default/fixed
     rules create_draft_entry applies (one refusal names every missing value across the set);
  2. create_draft_entry for every voucher (sides, balance, rules, registry, period, active accounts); a refusal
     cancels the drafts made so far and nothing reaches the ledger;
  3. commit_entry per draft, in order (commit_entry re-checks the required rules as the authority).

An API key's unattended ceiling is asked per voucher before step 1 too, and a periodisering voucher (source_type
'accrual', posted only by its schedule) refuses the set there.

What remains is non-deterministic (a transient database error, a rule or lock changed between the phases): the
vouchers committed by then stay posted, the remaining drafts are cancelled and the error is re-raised.

The posting port's options.businessEvent is the set's one business event, already recorded. Every draft carries the
link, written in step 2 before the first voucher number: a link refused under strict mode on any voucher stops the whole
set with no number drawn.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.service import AccrualDraftPostedByScheduleError, BookkeepingDatabaseError
from api.bookkeeping.unattended_ceiling import assert_lines_within_unattended_ceiling
from api.common.js_error import error_message
from api.dimensions import service as dimensions

log = structlog.get_logger("bookkeeping.journal-entry-batch")


async def create_journal_entries(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, inputs: list[dict[str, Any]], options: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
  """createJournalEntries: draft every voucher, then commit them in order; the posted entries in input order."""
  if not inputs:
    return []

  # Asked for the whole set before the first number: commit_entry asks both again, but by then a refusal of voucher k
  # would leave the ones before it posted.
  for input_ in inputs:
    assert_lines_within_unattended_ceiling(input_["lines"])
  if any(input_.get("source_type") == "accrual" for input_ in inputs):
    raise AccrualDraftPostedByScheduleError()
  await _assert_required_dimensions(session, company_id, inputs)

  business_event = (options or {}).get("businessEvent")
  drafts: list[dict[str, Any]] = []
  try:
    for input_ in inputs:
      if business_event:
        draft = await engine.create_draft_entry(session, company_id, user_id, input_, {"businessEvent": business_event})
      else:
        draft = await engine.create_draft_entry(session, company_id, user_id, input_)
      if not draft or not draft.get("id"):
        raise BookkeepingDatabaseError("create_draft_entry", "the draft could not be read back")
      drafts.append(draft)
  except BaseException:
    await _cancel_drafts(session, company_id, user_id, drafts)
    raise

  posted: list[dict[str, Any]] = []
  for i, draft in enumerate(drafts):
    try:
      committed = await engine.commit_entry(session, company_id, user_id, draft["id"])
      # commit_entry returns the reloaded row; the voucher is committed even when that reload came back empty.
      posted.append(committed if committed else {**draft, "status": "posted"})
    except BaseException as err:
      await _cancel_drafts(session, company_id, user_id, drafts[i:])
      if posted:
        log.error(
          "voucher set stopped partway: the earlier vouchers stay posted",
          error=error_message(err),
          companyId=str(company_id),
          userId=str(user_id),
          postedEntryIds=[entry.get("id") for entry in posted],
          failedEntryId=draft["id"],
        )
      raise
  return posted


async def _assert_required_dimensions(session: AsyncSession, company_id: UUID | str, inputs: list[dict[str, Any]]) -> None:
  """commit_entry's policy pulled in front of the whole set: the same fetch, the same default/fixed application
  create_draft_entry performs, the same assertion. A failed rule fetch fails open, as in the engine."""
  governed = [input_ for input_ in inputs if not dimensions.is_dimension_rule_exempt_source(input_.get("source_type"))]
  if not governed:
    return
  rules = await dimensions.fetch_active_dimension_rules(session, company_id)
  if not rules or not any(rule.get("rule_type") == "required" for rule in rules):
    return
  lines: list[Any] = []
  for input_ in governed:
    lines.extend(dimensions.apply_dimension_rules(input_["lines"], rules))
  dimensions.assert_mandatory_dimensions(lines, rules)


async def _cancel_drafts(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, drafts: list[dict[str, Any]]) -> None:
  for draft in drafts:
    try:
      await engine.cancel_draft_entry(session, company_id, user_id, draft["id"])
    except Exception as cancel_error:
      log.error(
        "draft cleanup failed (a phantom draft remains)",
        error=error_message(cancel_error),
        companyId=str(company_id),
        entityType="journal_entry",
        entityId=draft["id"],
      )
