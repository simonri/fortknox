"""Agreements for every company in the Bolaget rollout (port of src/lib/commitments/agreements.ts): registered by hand (origin
'manual'), shown beside the ones the Arkiv pipeline derives from documents. A manual agreement's expected payments and its dates in
Viktiga datum are written with it and refreshed daily (the arkiv_derive cron), and observed against the bank like the derived ones.
Derived agreements are the pipeline's: read here, never written. Every door (session routes, v1, MCP) calls these functions."""

from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import service as arkiv
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.commitments_switch import commitments_enabled_for
from api.common.dates import add_days_iso, today_iso_stockholm
from api.corporate.capital.values import refused
from api.corporate.commitments import repository
from api.corporate.commitments.columns import columns_from, unavailable
from api.corporate.commitments.schedule import manual_agreement_schedule, manual_deadline_note
from api.corporate.commitments.types import AgreementDeadline, AgreementView, ObligationView

_columns = partial(
  columns_from,
  columns=repository.AGREEMENT_COLUMNS,
  text=("counterparty_name", "renewal_terms", "notes"),
  money=("amount", "principal"),
)


def _payments_since(today: str) -> str:
  return add_days_iso(today, -60)


def agreement_view(row: Mapping[str, Any], obligations: Sequence[Mapping[str, Any]], deadlines: Mapping[str, Mapping[str, Any]], today: str) -> AgreementView:
  """An agreement with its next payment and its open dates, from the company's obligations and its deadlines by source key."""
  own = sorted((o for o in obligations if o["agreement_id"] == row["id"] and o["status"] != "waived"), key=lambda o: o["due_on"])
  ahead = [o for o in own if o["due_on"] >= today]
  expected = [o for o in ahead if o["status"] == "expected"]
  missed = [o for o in own if o["status"] == "missed"]
  following = next(iter(expected or missed[-1:] or ahead), None)

  def deadline(key: str) -> AgreementDeadline | None:
    found = deadlines.get(f"agreement:{row['id']}:{key}")
    return {"due_date": found["due_date"], "title": found["title"]} if found else None

  view = {
    "agreement_id": row["id"],
    "origin": row["origin"],
    "status": row["status"],
    "source_document_id": row["source_document_id"],
    **{column: row[column] for column in repository.AGREEMENT_COLUMNS},
    "next_payment": {key: following[key] for key in ("due_on", "amount", "currency", "status", "direction")} if following else None,
    "notice_deadline": deadline("notice"),
    "end_deadline": deadline("end") or deadline("maturity"),
  }
  return cast(AgreementView, view)


async def _view_of(ctx: OperationContext, row: Mapping[str, Any], today: str) -> AgreementView:
  obligations = await repository.obligations(ctx.session, ctx.company_id, since=_payments_since(today), agreement_id=row["id"])
  return agreement_view(row, obligations, await repository.agreement_deadlines(ctx.session, ctx.company_id), today)


async def list_agreements(ctx: OperationContext, filter_: Mapping[str, Any] | None = None, today: str | None = None) -> OperationOutcome:
  """filter_: {status, kind, origin}; data {agreements}."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  today = today or today_iso_stockholm()
  rows = await repository.agreements(ctx.session, ctx.company_id, **(filter_ or {}))
  if not rows:
    return OperationOutcome(ok=True, data={"agreements": []})
  obligations = await repository.obligations(ctx.session, ctx.company_id, since=_payments_since(today))
  deadlines = await repository.agreement_deadlines(ctx.session, ctx.company_id)
  return OperationOutcome(ok=True, data={"agreements": [agreement_view(row, obligations, deadlines, today) for row in rows]})


async def list_obligations(ctx: OperationContext, filter_: Mapping[str, Any] | None = None, today: str | None = None) -> OperationOutcome:
  """Expected payments, oldest first; by default from 60 days back. filter_: {agreement_id, status, from, to}; data {obligations}."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  filter_ = filter_ or {}
  agreement_id, status, to = (filter_.get(key) for key in ("agreement_id", "status", "to"))
  if agreement_id and not await repository.agreement(ctx.session, ctx.company_id, agreement_id):
    return refused("AGREEMENT_NOT_FOUND")
  since = filter_.get("from") or _payments_since(today or today_iso_stockholm())
  rows = await repository.obligations(ctx.session, ctx.company_id, since=since, agreement_id=agreement_id)
  picked = [o for o in rows if (not status or o["status"] == status) and (not to or o["due_on"] <= to)]
  titles = await repository.agreement_titles(ctx.session, ctx.company_id, {o["agreement_id"] for o in picked})
  obligations: list[ObligationView] = [
    {
      "obligation_id": o["id"],
      "agreement_id": o["agreement_id"],
      "agreement_title": titles.get(o["agreement_id"], ""),
      "kind": o["kind"],
      "due_on": o["due_on"],
      "amount": o["amount"],
      "currency": o["currency"],
      "direction": o["direction"],
      "status": o["status"],
      "amount_is_estimate": o["amount_is_estimate"],
      "transaction_id": o["transaction_id"],
    }
    for o in picked
  ]
  return OperationOutcome(ok=True, data={"obligations": obligations})


async def check_references(
  ctx: OperationContext, input_: Mapping[str, Any], *, party_field: str, documents: bool = True, agreements: bool = False
) -> OperationOutcome | None:
  """The ids a write names belong to the company: a party, an archived document, an agreement. The refusal of the first that does not."""

  def missing(field: str) -> OperationOutcome:
    return refused("COMMITMENTS_REFERENCE_NOT_FOUND", details={"field": field})

  if (party_id := input_.get(party_field)) and not await repository.party_exists(ctx.session, ctx.company_id, party_id):
    return missing(party_field)
  if documents and (document_id := input_.get("document_id")) and not await repository.document_exists(ctx.session, ctx.company_id, document_id):
    return missing("document_id")
  if agreements and (agreement_id := input_.get("agreement_id")) and not await repository.agreement(ctx.session, ctx.company_id, agreement_id):
    return missing("agreement_id")
  return None


async def refresh_manual_agreement(session: AsyncSession, row: Mapping[str, Any], today: str) -> dict[str, int]:
  """Writes the expected payments and the dates a manual agreement implies today."""
  schedule, company_id = manual_agreement_schedule(row, today), UUID(row["company_id"])
  note_for = partial(manual_deadline_note, row["title"])
  return {
    "obligations": await arkiv.sync_obligations(session, company_id, row["id"], schedule.obligations, today),
    "deadlines": await arkiv.sync_agreement_deadlines(session, company_id, row["id"], schedule.deadlines, today, document_id=None, note_for=note_for),
  }


class RefreshedAgreements(NamedTuple):
  agreement_ids: list[str]
  refreshed: int


async def refresh_manual_agreements(session: AsyncSession, company_id: UUID, today: str) -> RefreshedAgreements:
  """Every manual agreement of a company, for the daily job; answers their ids for the observation."""
  rows = await repository.agreements(session, company_id, origin="manual")
  active = [row for row in rows if row["status"] == "active"]
  for row in active:
    await refresh_manual_agreement(session, row, today)
  return RefreshedAgreements([row["id"] for row in rows], len(active))


def _schedule_summary(terms: Mapping[str, Any], today: str) -> dict[str, Any]:
  schedule = manual_agreement_schedule(terms, today)
  return {
    "expected_payments": [{"due_on": o.due_on, "amount": o.amount, "currency": o.currency, "direction": o.direction} for o in schedule.obligations],
    "dates": [{"key": d.key, "due_on": d.due_on, "title": d.title} for d in schedule.deadlines],
  }


async def create_agreement(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool, today: str | None = None) -> OperationOutcome:
  """input_: a CreateAgreementBody's sent fields."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  today = today or today_iso_stockholm()
  if refusal := await check_references(ctx, input_, party_field="counterparty_party_id"):
    return refusal
  columns = _columns(input_)
  if dry_run:
    terms = {**dict.fromkeys(repository.AGREEMENT_COLUMNS), "currency": "SEK", **columns, "status": "active"}
    agreement = {**columns, "origin": "manual", "status": "active"}
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "create", "agreement": agreement, **_schedule_summary(terms, today)})
  row = await repository.insert_manual_agreement(ctx.session, ctx.company_id, ctx.user_id, columns)
  await refresh_manual_agreement(ctx.session, row, today)
  return OperationOutcome(ok=True, created=True, data=await _view_of(ctx, row, today))


async def _manual_agreement(ctx: OperationContext, agreement_id: str) -> tuple[dict[str, Any], None] | tuple[None, OperationOutcome]:
  """The agreement, or why it is not one a person may change."""
  row = await repository.agreement(ctx.session, ctx.company_id, agreement_id)
  if not row:
    return None, refused("AGREEMENT_NOT_FOUND")
  if row["origin"] != "manual":
    return None, refused("AGREEMENT_DERIVED", details={"source_document_id": row["source_document_id"]})
  return row, None


async def _changed(ctx: OperationContext, agreement_id: str, columns: Mapping[str, Any], today: str) -> OperationOutcome:
  row = await repository.update_manual_agreement(ctx.session, ctx.company_id, agreement_id, columns)
  await refresh_manual_agreement(ctx.session, row, today)
  return OperationOutcome(ok=True, data=await _view_of(ctx, row, today))


async def update_agreement(ctx: OperationContext, agreement_id: str, input_: Mapping[str, Any], *, dry_run: bool, today: str | None = None) -> OperationOutcome:
  """input_: an UpdateAgreementBody's sent fields."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  today = today or today_iso_stockholm()
  row, refusal = await _manual_agreement(ctx, agreement_id)
  if row is None:
    return cast(OperationOutcome, refusal)
  if refusal := await check_references(ctx, input_, party_field="counterparty_party_id"):
    return refusal
  changes = _columns(input_)
  merged = {**row, **changes}
  if merged["starts_on"] and merged["ends_on"] and merged["ends_on"] < merged["starts_on"]:
    return refused("VALIDATION_ERROR", "Slutdatumet ligger före startdatumet.", {"field": "ends_on"})
  if merged["amount"] and not merged["period"]:
    return refused("VALIDATION_ERROR", "Ange hur ofta beloppet ska betalas.", {"field": "period"})
  if dry_run:
    preview = {"action": "update", "agreement_id": agreement_id, "changes": changes, **_schedule_summary(merged, today)}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  if not changes:
    return OperationOutcome(ok=True, data=await _view_of(ctx, row, today))
  return await _changed(ctx, agreement_id, changes, today)


async def end_agreement(ctx: OperationContext, agreement_id: str, input_: Mapping[str, Any], *, dry_run: bool, today: str | None = None) -> OperationOutcome:
  """Ends an agreement: status ended, ends_on the day it ended (an earlier ends_on stays), its expected payments after that day and its
  dates in Viktiga datum go. Ending twice answers the same. input_: {ended_on}, today when left out."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  today = today or today_iso_stockholm()
  row, refusal = await _manual_agreement(ctx, agreement_id)
  if row is None:
    return cast(OperationOutcome, refusal)
  ended_on = input_.get("ended_on") or today
  if row["starts_on"] and ended_on < row["starts_on"]:
    return refused("VALIDATION_ERROR", "Avtalet kan inte avslutas före startdatumet.", {"field": "ended_on"})
  ends_on = min(row["ends_on"] or ended_on, ended_on)
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "end", "agreement_id": agreement_id, "title": row["title"], "ends_on": ends_on})
  return await _changed(ctx, agreement_id, {"status": "ended", "ends_on": ends_on}, today)
