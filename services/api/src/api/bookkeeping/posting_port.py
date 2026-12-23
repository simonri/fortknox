"""The posting port (port of src/lib/posting/port.ts): every posting made through it records what happened in business
terms (a business_events row) and is linked to the verifikat it produced. The producer still builds its own journal
lines and the port hands them to the ledger adapter unchanged, which keeps booking output identical.

Order, for one posting under shadow or strict:
  1. the port checks the event against the closed lists and writes it (business_events), before anything else;
  2. the engine inserts the draft header, then the link (business_event_entries), then the lines;
  3. commit_journal_entry draws the voucher number and posts.
A set of verifikat that is one business act (post_journal_entry_set: a salary run) records ONE event in 1 and links it
to every draft of the set in 2, all before the first number is drawn in 3. A correction (correct_journal_entry) records
TWO events in 1, the storno's and the corrected verifikat's, and the storno service links each to its own draft in 2.
The storno is numbered and posted before the corrected verifikat is drafted, so that link is the one write in 2 that
comes after a number: refused under strict, the posted storno is cancelled as any later failure of a correction cancels
it, and keeps its number (the series has no gap). Any other failure in 1 or 2 never costs a number.

Under shadow a failure is logged and the posting goes ahead without the event (or without its link); under strict it
stops the posting (BookkeepingDatabaseError). With POSTING_EVENTS off nothing in 1 or 2 runs and the adapter is called
with the producer's arguments as they were.

An import job (record_event) records ONE event in 1 and links nothing: its verifikat are written chunk by chunk and the
read-side projection (business_event_projection.py) names the job per entry. A SQL posting function
(record_events_for_sql) drafts and commits its own verifikat in one transaction, so 2 moves into it: the port records
the events and answers their ids, and the producer hands them to the function through commit_sql_posting, which records
nothing in any mode.

An event is a mapping (posting_types.BusinessEventDraft) or a function answering one, called only while the port is on.
The builders read link_basis_columns, mapping_version, posting_evidence and year_end_storno_business_event from here.
"""

import inspect
import math
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, get_actor
from api.bookkeeping.business_event_evidence import clean_business_event_evidence
from api.bookkeeping.business_event_link import BusinessEventEntryRole, BusinessEventLink, SqlBusinessEventLink
from api.bookkeeping.business_event_store import BusinessEventRow, BusinessEventTaxAmount, BusinessEventWriteError, record_business_event
from api.bookkeeping.link_stamp import link_basis_columns as link_basis_columns
from api.bookkeeping.mapping_version import mapping_version as mapping_version
from api.bookkeeping.posting_categories import is_business_event_category
from api.bookkeeping.posting_kinds import is_business_event_kind
from api.bookkeeping.posting_ledger_adapter import DateCorrection, LinesCorrection, SqlPostingFunction, ledger_adapter
from api.bookkeeping.posting_mode import PostingEventsMode, posting_events_mode
from api.bookkeeping.posting_types import EventDraft, EventSource, EventsSource, PostingAdapter
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.storno_service import CorrectionBusinessEvents
from api.bookkeeping.year_end_business_events import posting_evidence as posting_evidence
from api.bookkeeping.year_end_business_events import year_end_storno_business_event as year_end_storno_business_event
from api.common.handles.registry import is_handle_type
from api.common.js_error import js_slice
from api.common.js_json import js_stringify, to_js_value

log = structlog.get_logger("posting.port")

type RecordingMode = Literal["shadow", "strict"]


class _ScopeActor:
  """No actor named: the event's is the surrounding run_with_actor scope's."""


SCOPE_ACTOR = _ScopeActor()

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_JURISDICTION = re.compile(r"[A-Z]{2}")


class BusinessEventInvalidError(Exception):
  """An event that does not fit the closed lists or the table's shape: a producer bug."""

  def __init__(self, reason: str) -> None:
    super().__init__(f"POSTING_EVENT_INVALID: {reason}")


class PostingPort:
  def __init__(
    self,
    *,
    adapter: PostingAdapter = ledger_adapter,
    mode: Callable[[], PostingEventsMode] = posting_events_mode,
    new_id: Callable[[], str] = lambda: str(uuid4()),
  ) -> None:
    self._adapter = adapter
    self._mode = mode
    self._new_id = new_id

  async def post_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    event: EventSource,
    input_: dict[str, Any],
    commit_method: str | None = None,
    rubric_version: str | None = None,
    options: Mapping[str, Any] | None = None,
  ) -> engine.Entry:
    """postJournalEntry: engine.create_journal_entry's own arguments; `options` its options without the event link. Lines
    the engine refuses on its own pure checks get no event: the engine raises its usual error, before any write."""
    business_event = await self._produced(session, company_id, event, [input_])
    return await self._adapter.create_journal_entry(
      session,
      company_id,
      user_id,
      input_=input_,
      commit_method=commit_method,
      rubric_version=rubric_version,
      options=options,
      business_event=business_event,
    )

  async def post_journal_entry_set(
    self, session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, event: EventSource, inputs: list[dict[str, Any]]
  ) -> list[engine.Entry]:
    """postJournalEntrySet: verifikat that are one business act, posted all or none, with one event for the set. An empty
    set (every voucher adopted from an earlier attempt) posts nothing and records nothing."""
    business_event = await self._produced(session, company_id, event, inputs)
    return await self._adapter.create_journal_entries(session, company_id, user_id, inputs=inputs, business_event=business_event)

  async def draft_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    event: EventSource,
    input_: dict[str, Any],
    options: Mapping[str, Any] | None = None,
  ) -> engine.Entry:
    """draftJournalEntry: the draft half of a posting a producer commits itself with commit_journal_entry, its own work in
    between (the kassa and webbshop doors claim their source row on the draft)."""
    business_event = await self._produced(session, company_id, event, [input_])
    return await self._adapter.create_draft_entry(session, company_id, user_id, input_=input_, options=options, business_event=business_event)

  async def commit_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    commit_method: str | None = None,
    rubric_version: str | None = None,
  ) -> engine.Entry:
    """commitJournalEntry: the draft carries its event link already, so nothing is recorded here in any mode."""
    return await self._adapter.commit_entry(session, company_id, user_id, entry_id=entry_id, commit_method=commit_method, rubric_version=rubric_version)

  async def correct_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    storno_event: EventSource,
    correction_event: EventSource,
    correction: LinesCorrection | DateCorrection,
  ) -> dict[str, Any]:
    """correctJournalEntry: a rättelse (BFL 5 kap 5 §), the storno of a posted verifikat and the corrected verifikat that
    replaces it, with new lines (correct_entry) or the same lines on another date (recordate_entry). Both events are
    recorded before the storno's draft, so under strict a refused event stops the correction before either number is
    drawn. Lines the storno service refuses itself (an unbalanced correction) get no event."""
    mode = self._mode()
    business_events: CorrectionBusinessEvents = {}
    if mode != "off" and ("lines" not in correction or engine.validate_balance(correction["lines"])[0]):
      reversal = await self._record_for(mode, session, company_id, storno_event, "reversal")
      corrected = await self._record_for(mode, session, company_id, correction_event, "correction")
      if reversal is not None:
        business_events["reversal"] = reversal
      if corrected is not None:
        business_events["correction"] = corrected
    return await self._adapter.correct_entry(session, company_id, user_id, entry_id=entry_id, correction=correction, business_events=business_events or None)

  async def reverse_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    event: EventSource,
    entry_id: str,
    reversal_date: str | None = None,
    options: Mapping[str, Any] | None = None,
    role: Literal["reversal", "correction"] = "reversal",
  ) -> engine.Entry:
    """reverseJournalEntry: engine.reverse_entry's own arguments; `role` is what the storno is to the event."""
    mode = self._mode()
    business_event = None if mode == "off" else await self._record_for(mode, session, company_id, event, role)
    return await self._adapter.reverse_entry(
      session, company_id, user_id, entry_id=entry_id, reversal_date=reversal_date, options=options, business_event=business_event
    )

  async def record_event(
    self, session: AsyncSession, company_id: UUID | str, *, event: EventSource, actor: CommitActor | None | _ScopeActor = SCOPE_ACTOR
  ) -> str | None:
    """recordEvent: a business act whose verifikat the port does not post, an SIE import job. The event's id, or None when
    none was recorded; under strict a refused write raises and the producer decides what that stops. `actor` names the
    event's actor (None for none) instead of the surrounding scope's: a worker running a job for someone else names the
    actor the job recorded."""
    mode = self._mode()
    return None if mode == "off" else await self._write_event(mode, session, company_id, event, actor)

  async def record_events_for_sql(self, session: AsyncSession, company_id: UUID | str, *, events: EventsSource) -> SqlBusinessEventLink | None:
    """recordEventsForSql: the events of verifikat a SQL posting function drafts and commits itself, in the order the
    function reads their ids (one per bank line, allocation or claim, or by position), and the mode. `events` is called
    only while the port is on, inside its error handling, so it may read what the events need. None when nothing was
    recorded: the function is then called as before. A shadow failure leaves its slot None. Written one by one on the
    request's session, where the TS sent waves of ten."""
    mode = self._mode()
    if mode == "off":
      return None
    try:
      async with session.begin_nested():
        built = events()
        drafts = await built if inspect.isawaitable(built) else built
    except Exception as err:
      if mode == "strict":
        raise
      log.warning("business events not built (shadow); the posting goes ahead without them", companyId=str(company_id), error=str(err))
      return None
    ids = [await self._write_event(mode, session, company_id, draft) for draft in drafts]
    return {"ids": ids, "mode": mode} if any(id_ is not None for id_ in ids) else None

  async def commit_sql_posting(self, session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, fn: SqlPostingFunction, args: Sequence[Any]) -> Any:
    """commitSqlPosting: a SQL posting function through its engine door, with the producer's own arguments after the user
    unchanged and in the same number. Its events were recorded before (record_events_for_sql, or the draft's)."""
    return await self._adapter.commit_sql_posting(session, company_id, user_id, fn=fn, args=args)

  async def _produced(self, session: AsyncSession, company_id: UUID | str, event: EventSource, inputs: Sequence[Mapping[str, Any]]) -> BusinessEventLink | None:
    mode = self._mode()
    if mode == "off" or not inputs or not all(_lines_pass_engine_checks(input_["lines"]) for input_ in inputs):
      return None
    return await self._record_for(mode, session, company_id, event, "produced")

  async def _record_for(
    self, mode: RecordingMode, session: AsyncSession, company_id: UUID | str, event: EventSource, role: BusinessEventEntryRole
  ) -> BusinessEventLink | None:
    """recordFor: the link the engine writes, or None when nothing is to be linked (a missing table, a shadow failure)."""
    event_id = await self._write_event(mode, session, company_id, event)
    return None if event_id is None else {"id": event_id, "role": role, "onFailure": "abort" if mode == "strict" else "log"}

  async def _write_event(
    self,
    mode: RecordingMode,
    session: AsyncSession,
    company_id: UUID | str,
    event: EventSource,
    actor: CommitActor | None | _ScopeActor = SCOPE_ACTOR,
  ) -> str | None:
    """writeEvent: the recorded event's id, or None when none was recorded."""
    kind: Any = None
    try:
      draft = event() if callable(event) else event
      kind = draft.get("kind")
      return (await record_business_event(session, build_row(company_id, draft, self._new_id, actor))).id
    except Exception as err:
      if mode == "strict":
        if isinstance(err, BusinessEventWriteError):
          raise BookkeepingDatabaseError("record_business_event", str(err), err.pg_code) from err
        raise
      log.warning(
        "business event not recorded (shadow); the posting goes ahead without it",
        companyId=str(company_id),
        kind=kind,
        error=str(err),
        pgCode=err.pg_code if isinstance(err, BusinessEventWriteError) else None,
      )
      return None


def _lines_pass_engine_checks(lines: list[engine.LineInput]) -> bool:
  try:
    engine.assert_lines_well_formed(lines)
  except Exception:
    return False
  return engine.validate_balance(lines)[0]


def build_row(
  company_id: UUID | str, event: EventDraft, new_id: Callable[[], str], actor_override: CommitActor | None | _ScopeActor = SCOPE_ACTOR
) -> BusinessEventRow:
  """buildRow: the business_events row for an event, or BusinessEventInvalidError. Pure but for the actor: the
  surrounding run_with_actor scope's unless the caller names one (None for none). A uuid or date the producer read off a
  row is taken as its text."""
  draft: dict[str, Any] = {key: str(value) if isinstance(value, UUID) else value for key, value in event.items()}
  kind, category = draft.get("kind"), draft.get("category")
  if not is_business_event_kind(kind):
    raise _invalid("unknown kind", kind)
  if category is not None and not is_business_event_category(category):
    raise _invalid("unknown category", category)
  occurred_on = to_js_value(draft.get("occurredOn"))
  if not _matches(_ISO_DATE, occurred_on):
    raise _invalid("occurredOn", occurred_on)
  event_id = draft.get("id") if draft.get("id") is not None else new_id()
  if not _matches(_UUID, event_id):
    raise BusinessEventInvalidError("id is not a UUID")
  subject = _reference(draft.get("subject"))
  if subject and not (is_handle_type(subject["type"]) and _matches(_UUID, subject["id"])):
    raise _invalid("subject", subject)
  party = _reference(draft.get("party"))
  if party and not _matches(_UUID, party["id"]):
    raise BusinessEventInvalidError("party id is not a UUID")
  currency = draft.get("currency")
  if currency is not None and not _matches(_CURRENCY, currency):
    raise _invalid("currency", currency)
  amount = _magnitude(draft.get("amount"), "amount")
  amount_sek = _magnitude(draft.get("amountSek"), "amountSek")
  if amount is not None and currency is None:
    raise BusinessEventInvalidError("amount without currency")
  jurisdiction = "SE" if draft.get("jurisdiction") is None else draft["jurisdiction"]
  if not _matches(_JURISDICTION, jurisdiction):
    raise _invalid("jurisdiction", jurisdiction)
  version, idempotency_key = draft.get("mappingVersion"), draft.get("idempotencyKey")
  if version is not None and not 1 <= _js_length(version) <= 200:
    raise BusinessEventInvalidError("mappingVersion length")
  if idempotency_key is not None and not 1 <= _js_length(idempotency_key) <= 200:
    raise BusinessEventInvalidError("idempotencyKey length")
  tax_amounts = [_tax_amount(tax) for tax in draft.get("taxAmounts") or []]
  actor = get_actor() if isinstance(actor_override, _ScopeActor) else actor_override

  return {
    "id": event_id,
    "company_id": str(company_id),
    "kind": cast(str, kind),
    "category": category,
    "occurred_on": occurred_on,
    "subject_type": subject["type"] if subject else None,
    "subject_id": subject["id"] if subject else None,
    "party_type": party["type"] if party else None,
    "party_id": party["id"] if party else None,
    "currency": currency,
    "amount": amount,
    "amount_sek": amount_sek,
    "tax_amounts": tax_amounts,
    "evidence": clean_business_event_evidence(draft.get("evidence")),
    "receipt_id": _uuid_or_none(draft.get("receiptId")),
    "pending_operation_id": _uuid_or_none(draft.get("pendingOperationId")),
    "actor_type": actor.type if actor else None,
    "actor_label": js_slice(actor.label, 200) if actor and actor.label else None,
    "mapping_version": version,
    "jurisdiction": jurisdiction,
    "idempotency_key": idempotency_key,
  }


def _invalid(what: str, value: Any) -> BusinessEventInvalidError:
  return BusinessEventInvalidError(f"{what} {js_stringify(to_js_value(value))}")


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
  return isinstance(value, str) and pattern.fullmatch(value) is not None


def _js_length(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _reference(reference: Mapping[str, Any] | None) -> dict[str, Any] | None:
  """A subject or a party: its type and its id as text."""
  if not reference:
    return None
  id_ = reference["id"]
  return {"type": reference["type"], "id": str(id_) if isinstance(id_, UUID) else id_}


def _tax_amount(tax: Mapping[str, Any]) -> BusinessEventTaxAmount:
  amount = tax.get("amount_sek")
  if tax.get("tax") != "vat" or not _is_magnitude(amount):
    raise _invalid("tax amount", tax)
  return {"tax": "vat", "treatment": tax.get("treatment"), "amount_sek": amount}


def _is_magnitude(value: Any) -> bool:
  if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
    return False
  return math.isfinite(value) and value >= 0


def _magnitude(value: Any, field: str) -> Any:
  if value is None or _is_magnitude(value):
    return value
  raise BusinessEventInvalidError(f"{field} must be a magnitude, got {value}")


def _uuid_or_none(value: str | None) -> str | None:
  return value if _matches(_UUID, value) else None


# The port every producer uses: the ledger adapter, POSTING_EVENTS read per posting.
_port = PostingPort()
post_journal_entry = _port.post_journal_entry
post_journal_entry_set = _port.post_journal_entry_set
draft_journal_entry = _port.draft_journal_entry
commit_journal_entry = _port.commit_journal_entry
correct_journal_entry = _port.correct_journal_entry
reverse_journal_entry = _port.reverse_journal_entry
record_event = _port.record_event
record_events_for_sql = _port.record_events_for_sql
commit_sql_posting = _port.commit_sql_posting
