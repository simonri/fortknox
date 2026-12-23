"""The ledger adapter: the engine, called with the producer's own arguments (port of src/lib/posting/ledger-adapter.ts).

The input is passed through as the same object, never copied or rebuilt, and an argument the producer did not pass is
not passed either: with no event link and no producer options the engine sees exactly the call the producer makes
without the port. One exception, Accounted's own: create_journal_entry always passes the commit_method and
rubric_version positions.

commit_sql_posting hands a SQL posting function's engine door the producer's arguments as they came, so the function
gets the request a direct call sent.

Options are the engine functions' own: reverse_entry and the creates take the TS's option names in a mapping,
correct_entry and recordate_entry take keywords. The posting doors are read off their modules when they are called.
"""

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, journal_entry_batch, storno_service
from api.bookkeeping.business_event_link import BusinessEventLink
from api.bookkeeping.storno_service import CorrectionBusinessEvents

type SqlPostingFunction = Literal[
  "bulk_book_transactions",
  "match_batch_allocate",
  "link_invoice_to_voucher",
  "link_supplier_invoice_to_voucher",
  "create_expense_payout_batch",
  "commit_opening_balance_replacement",
  "commit_asset_depreciation",
  "commit_asset_disposal",
  "commit_asset_component_replacement",
  "commit_asset_value_adjustment",
  "commit_deferred_tax",
  "commit_contract_revenue",
  "commit_k3_transition",
  "commit_accrual_installment",
  "commit_accrual_dissolution",
  "book_counterparty_setoff",
]

# The engine door of each SQL posting function (SqlPostingDoors).
SQL_POSTING_DOORS: Mapping[SqlPostingFunction, str] = MappingProxyType(
  {
    "bulk_book_transactions": "commit_bulk_booking",
    "match_batch_allocate": "commit_match_batch_allocation",
    "link_invoice_to_voucher": "commit_invoice_voucher_link",
    "link_supplier_invoice_to_voucher": "commit_supplier_invoice_voucher_link",
    "create_expense_payout_batch": "commit_expense_payout_batch",
    "commit_opening_balance_replacement": "replace_opening_balance_entry",
    "commit_asset_depreciation": "commit_asset_depreciation",
    "commit_asset_disposal": "commit_asset_disposal",
    "commit_asset_component_replacement": "commit_asset_component_replacement",
    "commit_asset_value_adjustment": "commit_asset_value_adjustment",
    "commit_deferred_tax": "commit_deferred_tax",
    "commit_contract_revenue": "commit_contract_revenue",
    "commit_k3_transition": "commit_k3_transition",
    "commit_accrual_installment": "commit_accrual_installment",
    "commit_accrual_dissolution": "commit_accrual_dissolution",
    "book_counterparty_setoff": "commit_counterparty_setoff",
  }
)


class LinesCorrection(TypedDict):
  """New lines (correct_entry's); `options` are correct_entry's keywords without the event links."""

  lines: list[engine.LineInput]
  options: NotRequired[Mapping[str, Any]]


class DateCorrection(TypedDict):
  """The same lines on another date (recordate_entry's); `options` are recordate_entry's keywords."""

  new_date: str
  options: NotRequired[Mapping[str, Any]]


def _with_event(options: Mapping[str, Any] | None, business_event: BusinessEventLink | None) -> Mapping[str, Any] | None:
  return options if business_event is None else {**(options or {}), "businessEvent": business_event}


class LedgerAdapter:
  id: Literal["ledger"] = "ledger"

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
  ) -> engine.Entry:
    engine_options = _with_event(options, business_event)
    extra = () if engine_options is None else (engine_options,)
    return await engine.create_journal_entry(session, company_id, user_id, input_, commit_method, rubric_version, *extra)

  async def create_journal_entries(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    inputs: list[dict[str, Any]],
    business_event: BusinessEventLink | None = None,
  ) -> list[engine.Entry]:
    """The set, all or none."""
    engine_options = _with_event(None, business_event)
    extra = () if engine_options is None else (engine_options,)
    return await journal_entry_batch.create_journal_entries(session, company_id, user_id, inputs, *extra)

  async def create_draft_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    input_: dict[str, Any],
    options: Mapping[str, Any] | None = None,
    business_event: BusinessEventLink | None = None,
  ) -> engine.Entry:
    engine_options = _with_event(options, business_event)
    extra = () if engine_options is None else (engine_options,)
    return await engine.create_draft_entry(session, company_id, user_id, input_, *extra)

  async def commit_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    commit_method: str | None = None,
    rubric_version: str | None = None,
  ) -> engine.Entry:
    if rubric_version is not None:
      return await engine.commit_entry(session, company_id, user_id, entry_id, commit_method, rubric_version)
    extra = () if commit_method is None else (commit_method,)
    return await engine.commit_entry(session, company_id, user_id, entry_id, *extra)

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
  ) -> engine.Entry:
    engine_options = _with_event(options, business_event)
    if engine_options is not None:
      return await engine.reverse_entry(session, company_id, user_id, entry_id, reversal_date, engine_options)
    extra = () if reversal_date is None else (reversal_date,)
    return await engine.reverse_entry(session, company_id, user_id, entry_id, *extra)

  async def correct_entry(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    user_id: UUID | str,
    *,
    entry_id: str,
    correction: LinesCorrection | DateCorrection,
    business_events: CorrectionBusinessEvents | None = None,
  ) -> dict[str, Any]:
    """correct_entry or recordate_entry: the storno and the corrected verifikat."""
    options = dict(correction.get("options") or {})
    if business_events is not None:
      options["business_events"] = business_events
    if "new_date" in correction:
      return await storno_service.recordate_entry(session, company_id, user_id, entry_id, correction["new_date"], **options)
    return await storno_service.correct_entry(session, company_id, user_id, entry_id, correction["lines"], **options)

  async def commit_sql_posting(self, session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, fn: SqlPostingFunction, args: Sequence[Any]) -> Any:
    """The SQL posting function's engine door, called with exactly these arguments after the user."""
    return await getattr(engine, SQL_POSTING_DOORS[fn])(session, company_id, user_id, *args)


ledger_adapter = LedgerAdapter()
