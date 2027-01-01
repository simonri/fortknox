"""Port of src/lib/agent/categorize/read.ts: the assistant's read of one transaction, done before anyone opens it.

`read_transaction` is the categorize cascade end to end (underlag, the deterministic candidates, the model's pick) minus the
write; `store_read` keeps the result in transaction_assistant_reads, one row per transaction, so the list and the review open
with it. A read is fresh while the transaction's document_id is the one it was made with.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.client_account_names import get_account_name
from api.agent.categorize import gather, select_account
from api.agent.categorize.read_shape import first_sentence, read_is_fresh, read_leaves_moms_unknown
from api.agent.categorize.select_account import AccountSelection
from api.bookkeeping.proposal import account_proposal, category_for_account, with_unknown_vat
from api.common.zod import js_trim
from api.companies.capabilities import has_capability
from api.models.banking import TransactionAssistantRead
from api.onboarding import service as onboarding
from api.reconciliation import db
from api.transactions.underlag_key import underlag_key_for

log = structlog.get_logger("agent/categorize/read")

_reads = TransactionAssistantRead.__table__

_READ_COLUMNS: Final = (
  "transaction_id",
  "underlag_key",
  "has_underlag",
  "account",
  "category",
  "vat_treatment",
  "reverse_charge",
  "reverse_charge_kind",
  "confidence",
  "model_confidence",
  "agreement",
  "from_candidate",
  "reasoning",
  "candidates",
  "model",
  "prompt_sha256",
)


@dataclass(frozen=True, slots=True)
class TransactionRead:
  selection: AccountSelection
  candidates: list[dict[str, Any]]
  read: dict[str, Any]


async def read_transaction(
  session: AsyncSession,
  company_id: str,
  tx: Mapping[str, Any],
  *,
  entity_type: str,
  vat_registered: bool,
  underlag: str | None = None,
  document_id: str | None = None,
  samples: int | None = None,
) -> TransactionRead:
  """`underlag` is the receipt text when the caller already has it. `document_id` is a document attached for this read ahead
  of the row's own document_id: what is uploaded in the review dialog is not linked to the transaction until the booking
  exists, so the read is keyed on it instead."""
  if underlag is None:
    underlag = await gather.gather_underlag(session, company_id, tx["id"], document_id if document_id is not None else tx.get("document_id"))
  candidates = await gather.gather_candidates(session, company_id, tx)
  selection = await select_account.select_account(
    company_id=company_id,
    transaction={key: tx.get(key) for key in ("merchant_name", "description", "amount", "date", "currency")},
    underlag=underlag,
    candidates=candidates,
    entity_type=entity_type,
    vat_registered=vat_registered,
    samples=samples,
  )
  read: dict[str, Any] = {
    "transaction_id": tx["id"],
    "underlag_key": document_id if document_id is not None else underlag_key_for(tx),
    "has_underlag": len(js_trim(underlag)) > 0,
    "account": selection.account,
    "category": selection.category,
    "vat_treatment": selection.vat_treatment,
    "reverse_charge": selection.reverse_charge,
    "reverse_charge_kind": selection.reverse_charge_kind,
    "confidence": selection.confidence,
    "model_confidence": selection.model_confidence,
    "agreement": selection.agreement,
    "from_candidate": selection.from_candidate,
    "reasoning": selection.reasoning,
    "candidates": candidates,
    "model": selection.model,
    "prompt_sha256": selection.prompt_sha256,
  }
  return TransactionRead(selection=selection, candidates=candidates, read=read)


async def store_read(session: AsyncSession, company_id: str, read: Mapping[str, Any]) -> None:
  """Keeps the read as the transaction's one stored read. Raises when the database refuses it."""
  values = {column: read.get(column) for column in _READ_COLUMNS}
  statement = insert(_reads).values(company_id=company_id, **values)
  async with session.begin_nested():
    await session.execute(
      statement.on_conflict_do_update(
        index_elements=[_reads.c.transaction_id],
        set_={column: statement.excluded[column] for column in ("company_id", *_READ_COLUMNS[1:])},
      )
    )


async def load_reads(session: AsyncSession, company_id: Any, transaction_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
  """The stored reads of these transactions, keyed by transaction id; none when the read fails."""
  if not transaction_ids:
    return {}
  rows, _ = await db.attempt(
    session,
    lambda: db.rows(
      session,
      "SELECT * FROM transaction_assistant_reads WHERE company_id = CAST(:company_id AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))",
      {"company_id": str(company_id), "ids": [str(id_) for id_ in transaction_ids]},
    ),
  )
  return {row["transaction_id"]: {**row, "confidence": float(row["confidence"]), "candidates": row["candidates"] or []} for row in rows or []}


def assistant_suggestion_from_read(read: Mapping[str, Any], tx: Mapping[str, Any], entity_type: str | None = None) -> dict[str, Any] | None:
  """The read as a row proposal: the account with its name, booked as one account with an explicit VAT, the first sentence
  of the reasoning as the description. None when the assistant found nothing that fits."""
  account = read.get("account")
  if not account:
    return None
  candidate = next((c for c in read["candidates"] if c["account"] == account), None)
  proposal = account_proposal(
    {
      "id": f"assistant:{tx['id']}",
      "source": "assistant",
      "account": account,
      "label": candidate["label"] if candidate else get_account_name(account),
      "category": category_for_account(account, entity_type, read["category"]),
      # The read's moms is already resolved: None there means the account books none. Passed on as None it would take the
      # category's default.
      "vat_treatment": read["vat_treatment"] if read["vat_treatment"] is not None else "exempt",
      "reverse_charge_kind": read.get("reverse_charge_kind"),
      "amount": tx["amount"],
      "confidence": read["confidence"],
      "description": first_sentence(read["reasoning"]),
      "has_underlag": read["has_underlag"],
    }
  )
  # A pick of a candidate whose moms is unknown: the review states the underlag's moms.
  return with_unknown_vat(proposal) if read_leaves_moms_unknown(read) else proposal


@dataclass(frozen=True, slots=True)
class PlannedRead:
  company_id: str
  entity_type: str
  vat_registered: bool
  tx: dict[str, Any]


_TX_COLUMNS: Final = (
  "id, company_id, document_id, merchant_name, description, original_description, amount, amount_sek, date, currency, category, "
  + "is_business, is_ignored, mcc_code, cash_account_id, journal_entry_id"
)


async def _read_or_raise(session: AsyncSession, failure: str, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  try:
    return await db.rows(session, sql, params)
  except SQLAlchemyError as error:
    raise RuntimeError(f"{failure}: {error}") from error


async def _unread_by_company(session: AsyncSession, *, per_run: int, per_company: int, since: str) -> dict[str, list[dict[str, Any]]]:
  """The newest unbooked transactions without a fresh read, at most `per_company` of each company, newest first."""
  # A failed read is a failed run, never an empty plan: this one query spans every company, so its timeout would otherwise
  # answer "nothing to read" every ten minutes.
  rows = await _read_or_raise(
    session,
    "assistant read candidates failed",
    f"""
    SELECT {_TX_COLUMNS} FROM transactions
     WHERE is_business IS NULL AND journal_entry_id IS NULL AND is_ignored = false AND date >= CAST(CAST(:since AS text) AS date)
     ORDER BY date DESC LIMIT :limit
    """,
    {"since": since, "limit": max(per_run * 8, 50)},
  )
  by_id = {row["id"]: row for row in rows if row["amount"] != 0}
  if not by_id:
    return {}
  stored = await _read_or_raise(
    session,
    "assistant read freshness failed",
    "SELECT transaction_id, underlag_key FROM transaction_assistant_reads WHERE transaction_id = ANY(CAST(:ids AS uuid[]))",
    {"ids": list(by_id)},
  )
  fresh = {row["transaction_id"] for row in stored if read_is_fresh(row, by_id[row["transaction_id"]])}
  unread: dict[str, list[dict[str, Any]]] = {}
  for tx in by_id.values():
    if tx["id"] in fresh:
      continue
    chosen = unread.setdefault(tx["company_id"], [])
    if len(chosen) < per_company:
      chosen.append(tx)
  return unread


async def _company_facts(session: AsyncSession, company_id: str) -> tuple[str, bool] | None:
  """The company's legal form and VAT status, or None when they could not be read."""
  params = {"company_id": company_id}
  found, error = await db.attempt(
    session,
    lambda: db.one(
      session,
      """
      SELECT (SELECT entity_type FROM companies WHERE id = CAST(:company_id AS uuid)) AS entity_type,
             (SELECT vat_registered FROM company_settings WHERE company_id = CAST(:company_id AS uuid)) AS vat_registered
      """,
      params,
    ),
  )
  if error is not None or found is None:
    log.error("assistant reads skipped a company: its legal form or VAT status could not be read", companyId=company_id, message=str(error) if error else None)
    return None
  return found["entity_type"] or "enskild_firma", bool(found["vat_registered"])


async def plan_assistant_reads(session: AsyncSession, *, per_run: int, per_company: int, window_days: int, now: datetime | None = None) -> list[PlannedRead]:
  """The next unbooked transactions worth a read: newest first, without a fresh read, in companies that are not sandboxes and
  have the AI capability. Crosses companies: `per_run` reads fleet-wide, `per_company` of each so one backlog cannot starve
  the rest."""
  since = ((now or datetime.now(UTC)).astimezone(UTC) - timedelta(days=window_days)).date().isoformat()
  planned: list[PlannedRead] = []
  for company_id, unread in (await _unread_by_company(session, per_run=per_run, per_company=per_company, since=since)).items():
    if len(planned) >= per_run:
      break
    if await onboarding.is_sandbox_company(session, UUID(company_id)):
      continue
    if not await has_capability(session, company_id, "ai"):
      continue
    # Never guess the legal form or the VAT status: a read made as an unregistered enskild firma is stored as fresh, and a
    # sure one with a receipt behind it books with one click. The company waits for the next run.
    facts = await _company_facts(session, company_id)
    if facts is None:
      continue
    entity_type, vat_registered = facts
    for tx in unread[: per_run - len(planned)]:
      planned.append(PlannedRead(company_id=company_id, entity_type=entity_type, vat_registered=vat_registered, tx=tx))
  return planned
