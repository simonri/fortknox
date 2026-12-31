"""The current record of an agreement as rows that already mean something to the rest of the product (port of
src/lib/arkiv/agreements/store.ts): a party link, an agreements row, its obligations, and deadlines in Viktiga datum, each
pointing back at the page it came from. Idempotent: a rerun updates what the record now says and leaves what a person or a
bank transaction settled.

Accounted wrote each row in its own request, so a failure part-way keeps what was written and the retry finishes the rest.
Here each statement has its own savepoint, which gives the same."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.agreements.counterparty import CounterpartyInput, resolve_counterparty
from api.arkiv.agreements.derive import HORIZON_PAST_DAYS, AgreementDraft, DeadlineDraft, Derivation, ObligationDraft, agreement_kind_for, derive_agreement
from api.arkiv.facts.store import list_live_facts, revert_fact
from api.arkiv.graph.snapshot import mark_company_graph_stale
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db_error import db_error
from api.common.js_error import js_slice
from api.corporate.system_deadlines import initial_deadline_status
from api.documents.provenance import ActivityInput, record_activity, software_agent
from api.documents.repository import Fetched

DERIVER_NAME: Final = "arkiv.derive"
DERIVER_VERSION: Final = "1"

# Where a counterparty is printed, per schema, hard keys first.
_COUNTERPARTY_PREFIXES = ("landlord", "lessor", "lender", "provider", "insurer", "investor", "customer", "counterparty")
_COUNTERPARTY_FIELDS = [f"{prefix}_{key}" for key in ("org_number", "name") for prefix in _COUNTERPARTY_PREFIXES]


def _rows(fetched: Fetched, failure: str) -> list[dict[str, Any]]:
  if fetched.error is not None:
    raise db_error(fetched.error, failure)
  return fetched.rows


def _first(fetched: Fetched, failure: str) -> dict[str, Any] | None:
  return next(iter(_rows(fetched, failure)), None)


async def derive_document(session: AsyncSession, document_id: UUID | str, today: str | None = None) -> dict[str, Any]:
  """The agreement, its links, obligations and deadlines the document's current record derives. `{status: 'derived',
  agreementId, obligations, deadlines, counterparty, waitingOn}`, `{status: 'skipped', reason}` or `{status: 'error',
  reason}`."""
  today = today or today_iso_stockholm()
  try:
    doc = _first(await repository.document_to_derive(session, document_id), "document fetch failed")
    if doc is None:
      return {"status": "skipped", "reason": "not_found"}
    if doc["admission_state"] != "admitted":
      return {"status": "skipped", "reason": "not_admitted"}
    extraction = _first(await repository.current_extraction(session, str(document_id)), "extraction fetch failed")
    if extraction is None:
      return {"status": "skipped", "reason": "no_extraction"}
    derivation = derive_agreement(schema_type=extraction["schema_type"], payload=extraction["payload"], review_fields=extraction["review_fields"], today=today)
    if derivation is None:
      return {"status": "skipped", "reason": "not_agreement"}
    return await _store(session, doc, extraction, derivation, today)
  except Exception as err:
    return {"status": "error", "reason": js_slice(str(err), 300)}


async def _store(session: AsyncSession, doc: dict[str, Any], extraction: dict[str, Any], derivation: Derivation, today: str) -> dict[str, Any]:
  agreement = derivation.agreement
  citation = _citation_for(agreement)
  counterparty = await resolve_counterparty(
    session,
    CounterpartyInput(
      company_id=doc["company_id"],
      user_id=doc["user_id"],
      document_id=doc["id"],
      name=agreement.counterparty.name,
      org_number=agreement.counterparty.org_number,
      citation={"page": citation["page"], "quote": citation["quote"]} if citation else None,
    ),
  )
  activity_id = await record_activity(
    session,
    ActivityInput(
      company_id=doc["company_id"],
      document_id=doc["id"],
      agent_id=await software_agent(session, DERIVER_NAME, DERIVER_VERSION),
      kind="derive",
      schema_type=extraction["schema_type"],
      outcome="review" if derivation.waiting_on else "settled",
      detail={"waiting_on": derivation.waiting_on, "counterparty": counterparty.reason if counterparty.party_id is None else counterparty.basis},
    ),
  )
  agreement_id = await _upsert_agreement(session, doc, extraction["id"], agreement, counterparty.party_id, today)
  link = {"company_id": doc["company_id"], "document_id": doc["id"], "activity_id": activity_id}
  if counterparty.party_id is not None:
    _rows(await repository.retire_other_party_links(session, doc["id"], counterparty.party_id), "link retire failed")
    await _ensure_link(
      session,
      **link,
      target_kind="party",
      target_id=counterparty.party_id,
      basis=counterparty.basis,
      method=counterparty.method,
      confidence=counterparty.confidence,
      evidence=citation or {},
    )
  await _ensure_link(session, **link, target_kind="agreement", target_id=agreement_id, basis="proven", method="derived", confidence=1, evidence={})
  obligations = await sync_obligations(session, doc["company_id"], agreement_id, derivation.obligations, today)
  deadlines = await sync_agreement_deadlines(
    session,
    doc["company_id"],
    agreement_id,
    derivation.deadlines,
    today,
    document_id=doc["id"],
    note_for=lambda draft: _note_for(doc["file_name"], agreement, draft),
  )
  return {
    "status": "derived",
    "agreementId": agreement_id,
    "obligations": obligations,
    "deadlines": deadlines,
    "counterparty": counterparty.basis if counterparty.party_id is not None else None,
    "waitingOn": derivation.waiting_on,
  }


@dataclass(frozen=True, slots=True)
class WithdrawOutcome:
  """`{status: 'withdrawn', agreementId, facts, deadlines} | {status: 'skipped', reason} | {status: 'error', reason}`."""

  status: Literal["withdrawn", "skipped", "error"]
  agreement_id: str | None = None
  reason: str | None = None
  facts: int = 0
  deadlines: int = 0


async def withdraw_derived_agreement(session: AsyncSession, document_id: UUID | str, new_doc_type: str, reason: str) -> WithdrawOutcome:
  """A person says the document is not what the model read it as, so what that reading derived goes: the agreement (its
  obligations and links cascade), the deadlines it put in the calendar, and its facts, which are deprecated with the reason
  rather than deleted. When the new type is the same kind of agreement, nothing is withdrawn: the re-extraction refreshes
  the record in place."""
  try:
    agreement = _first(await repository.agreement_of_document(session, document_id), "agreement fetch failed")
    if agreement is None:
      return WithdrawOutcome("skipped", reason="no_agreement")
    if agreement_kind_for(new_doc_type) == agreement["kind"]:
      return WithdrawOutcome("skipped", reason="same_kind")
    company_id, agreement_id = agreement["company_id"], str(agreement["id"])

    facts = await list_live_facts(session, company_id, "agreement", agreement_id)
    for fact in facts:
      await revert_fact(session, fact["id"], reason)
    gone = _rows(await repository.delete_source_key_deadlines(session, company_id, _source_key(agreement_id)), "deadlines delete failed")
    _rows(await repository.delete_agreement(session, company_id, agreement_id), "agreement delete failed")
    await mark_company_graph_stale(session, company_id)
    return WithdrawOutcome("withdrawn", agreement_id=agreement_id, facts=len(facts), deadlines=len(gone))
  except Exception as err:
    return WithdrawOutcome("error", reason=js_slice(str(err), 300))


def _citation_for(agreement: AgreementDraft) -> dict[str, Any] | None:
  """`{field, page, quote}` of where the counterparty is printed."""
  return next(({"field": name, **agreement.sources[name]} for name in _COUNTERPARTY_FIELDS if name in agreement.sources), None)


async def _upsert_agreement(session: AsyncSession, doc: dict[str, Any], extraction_id: UUID, draft: AgreementDraft, party_id: str | None, today: str) -> str:
  row = {
    "company_id": doc["company_id"],
    "kind": draft.kind,
    "title": js_slice(draft.title, 200),
    "counterparty_party_id": party_id,
    "counterparty_name": draft.counterparty.shown,
    "starts_on": draft.starts_on,
    "ends_on": draft.ends_on,
    "notice_months": draft.notice_months,
    "renewal_terms": draft.renewal_terms,
    "amount": draft.amount,
    "currency": draft.currency,
    "period": draft.period,
    "principal": draft.principal,
    "interest_rate": draft.interest_rate,
    "status": "ended" if draft.ends_on and draft.ends_on < today else "active",
    "source_document_id": doc["id"],
    "source_extraction_id": extraction_id,
    "sources": draft.sources,
    "derived_at": datetime.now(UTC),
  }
  return str(_rows(await repository.upsert_derived_agreement(session, row), "agreement upsert failed")[0]["id"])


async def _ensure_link(session: AsyncSession, **link: Any) -> None:
  """link: {company_id, document_id, activity_id, target_kind, target_id, basis, method, confidence, evidence}."""
  if _first(await repository.live_link(session, link["document_id"], link["target_kind"], link["target_id"]), "link fetch failed") is None:
    _rows(await repository.insert_link(session, link), "link insert failed")


async def sync_obligations(session: AsyncSession, company_id: UUID, agreement_id: str, drafts: Sequence[ObligationDraft], today: str) -> int:
  """The schedule inside the horizon becomes rows: new dates are inserted, expected rows that changed are updated, expected
  rows the record no longer implies are removed. Matched, missed and waived rows are never touched. Answers how many the
  drafts are."""
  stored = _rows(await repository.agreement_obligations(session, agreement_id), "obligations fetch failed")
  existing = {(row["kind"], row["due_on"]): row for row in stored}
  wanted = {(draft.kind, draft.due_on): draft for draft in drafts}

  if new := [asdict(draft) for draft in drafts if (draft.kind, draft.due_on) not in existing]:
    _rows(await repository.insert_obligations(session, company_id, agreement_id, new), "obligations insert failed")
  for key, row in existing.items():
    if row["status"] != "expected":
      continue
    if draft := wanted.get(key):
      if row["amount"] != draft.amount or row["amount_is_estimate"] != draft.estimate:
        _rows(await repository.update_obligation_draft(session, row["id"], asdict(draft)), "obligation update failed")
    elif row["due_on"] >= add_days_iso(today, -HORIZON_PAST_DAYS):
      _rows(await repository.delete_obligation(session, row["id"]), "obligation delete failed")
  return len(drafts)


def _source_key(agreement_id: str, key: str = "") -> str:
  return f"agreement:{agreement_id}:{key}"


async def sync_agreement_deadlines(
  session: AsyncSession,
  company_id: UUID,
  agreement_id: str,
  deadlines: Sequence[DeadlineDraft],
  today: str,
  *,
  document_id: UUID | str | None,
  note_for: Callable[[DeadlineDraft], str],
) -> int:
  """The dates of an agreement in Viktiga datum, one row per key (agreement:<id>:<key>): new keys are inserted, moved dates
  updated, keys the agreement no longer implies removed. A person's opt-out or completion stands. Shared by the derived
  agreements (with their source document) and the manual ones (none). Answers how many the drafts are."""
  stored = _rows(await repository.source_key_deadlines(session, company_id, _source_key(agreement_id)), "deadlines fetch failed")
  existing = {row["source_key"]: row for row in stored}
  now = datetime.now(UTC)

  for draft in deadlines:
    key = _source_key(agreement_id, draft.key)
    row = existing.get(key)
    values = {"title": draft.title, "due_date": draft.due_on, "priority": draft.priority, "notes": note_for(draft)}
    if row is None:
      new = {**values, "status": initial_deadline_status(draft.due_on, today), "status_changed_at": now}
      inserted = await repository.insert_agreement_deadline(session, company_id, new, source_key=key, document_id=document_id)
      _rows(inserted, "deadline insert failed")
      continue
    # A person's opt-out or completion stands whatever the record now says.
    if row["dismissed_at"] or row["is_completed"]:
      continue
    if row["due_date"] == draft.due_on and row["title"] == draft.title:
      continue
    # A moved date gets its status recomputed unless a person is working on it.
    if row["due_date"] != draft.due_on and row["status"] in ("upcoming", "action_needed", "overdue"):
      values |= {"status": initial_deadline_status(draft.due_on, today), "status_changed_at": now}
    _rows(await repository.update_deadline(session, row["id"], values), "deadline update failed")
  wanted = {_source_key(agreement_id, draft.key) for draft in deadlines}
  for key, row in existing.items():
    if key not in wanted and not row["dismissed_at"] and not row["is_completed"]:
      _rows(await repository.delete_deadline(session, row["id"]), "deadline delete failed")
  return len(deadlines)


def _note_for(file_name: str, agreement: AgreementDraft, draft: DeadlineDraft) -> str:
  """ "Enligt hyresavtal.pdf, sida 2. Datumet räknas fram från ends_on, notice_months." """
  pages = sorted({page for f in draft.fields if (page := agreement.sources.get(f, {}).get("page")) is not None})
  where = f", sida {' och '.join(str(page) for page in pages)}" if pages else ""
  return f"Enligt {file_name}{where}. Datumet räknas fram från {', '.join(draft.fields)}."


def needs_rederivation(derived_at: datetime, now: datetime | None = None) -> bool:
  """Re-derivation keeps the horizon rolling: agreements derived more than a week ago are due again."""
  return (now or datetime.now(UTC)) - derived_at > timedelta(days=7)
