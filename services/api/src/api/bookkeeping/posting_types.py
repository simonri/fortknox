"""The posting port's shapes (port of src/lib/posting/types.ts): what a producer says happened, and the adapter a
posting lands in. The SQL posting functions' names and doors are in posting_ledger_adapter.py. The TS's request objects
are the port methods' keyword arguments (posting_port.py), described there.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, Protocol, Required, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.business_event_link import BusinessEventLink
from api.bookkeeping.business_event_projection import BusinessEventSubject
from api.bookkeeping.business_event_store import BusinessEventPartyType, BusinessEventTaxAmount
from api.bookkeeping.posting_ledger_adapter import DateCorrection, LinesCorrection, SqlPostingFunction
from api.bookkeeping.storno_service import CorrectionBusinessEvents
from api.money import Number


class BusinessEventParty(TypedDict):
  type: BusinessEventPartyType
  id: str


class BusinessEventDraft(TypedDict, total=False):
  """What happened, as a producer describes it to the port. The producer still builds its own journal lines and the port
  hands them to the adapter unchanged: the event describes the posting, it does not generate it."""

  # Made by the port when absent. A producer that retries a whole posting passes its own id (or an idempotencyKey) so
  # the retry records no second event.
  id: NotRequired[str | None]
  kind: Required[str]
  category: str | None
  # The date of the business act (the bank line's date), not the verifikat's.
  occurredOn: Required[str]
  # The producer's own record: a typed handle's type and the row's UUID.
  subject: BusinessEventSubject | None
  # The counterparty by type and id only: never a name or a personnummer.
  party: BusinessEventParty | None
  currency: str | None
  # Magnitudes in `currency` and in SEK, never negative: the kind and evidence say which way the money went.
  amount: Number | None
  amountSek: Number | None
  taxAmounts: list[BusinessEventTaxAmount]
  # Cleaned against the closed evidence shape (business_event_evidence.py) before the write.
  evidence: Mapping[str, Any]
  # The decision receipt (suggestion_log row), when it exists at posting time.
  receiptId: str | None
  # The staged operation whose approval posts this.
  pendingOperationId: str | None
  # The rule source and version that produced the lines (mapping_version.py).
  mappingVersion: str | None
  # ISO 3166-1 alpha-2; 'SE' when absent.
  jurisdiction: str
  # Unique per company when set: one event per import job.
  idempotencyKey: str | None


# A callable is called only while POSTING_EVENTS is shadow or strict, inside the port's error handling, so with the port
# off not even the event is built. The builders (the *_business_events.py modules) answer plain dicts.
type EventDraft = BusinessEventDraft | Mapping[str, Any]
type EventSource = EventDraft | Callable[[], EventDraft]
type EventsSource = Callable[[], Sequence[EventDraft] | Awaitable[Sequence[EventDraft]]]


class PostingAdapter(Protocol):
  """Where a posting lands. The ledger (posting_ledger_adapter.py) is the only adapter: it calls the engine with the
  producer's input unchanged."""

  @property
  def id(self) -> Literal["ledger"]: ...

  async def create_journal_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    input_: dict[str, Any],
    commit_method: str | None = None,
    rubric_version: str | None = None,
    options: Mapping[str, Any] | None = None,
    business_event: BusinessEventLink | None = None,
  ) -> dict[str, Any]: ...

  async def create_journal_entries(
    self, session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, inputs: list[dict[str, Any]], business_event: BusinessEventLink | None = None
  ) -> list[dict[str, Any]]: ...

  async def create_draft_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    input_: dict[str, Any],
    options: Mapping[str, Any] | None = None,
    business_event: BusinessEventLink | None = None,
  ) -> dict[str, Any]: ...

  async def commit_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    commit_method: str | None = None,
    rubric_version: str | None = None,
  ) -> dict[str, Any]: ...

  async def reverse_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    reversal_date: str | None = None,
    options: Mapping[str, Any] | None = None,
    business_event: BusinessEventLink | None = None,
  ) -> dict[str, Any]: ...

  async def correct_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    correction: LinesCorrection | DateCorrection,
    business_events: CorrectionBusinessEvents | None = None,
  ) -> dict[str, Any]: ...

  async def commit_sql_posting(
    self, session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, fn: SqlPostingFunction, args: Sequence[Any]
  ) -> Any: ...
