"""The booking review RPCs (python_service, migration 20261031150000, at 20261031231512): save_booking_review_rule and
archive_booking_review_rule, the only writers of booking_review_rules, and commit_reviewed_journal_entry, the only writer
of booking_review_stamps.

The signed-in person the SQL read from auth.uid() is the session's acting user. A refusal is an RpcError whose message
starts with its code (BOOKING_REVIEW_RULE_FORBIDDEN, ...), as the SQL's RAISEs.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.booking_review import (
  BOOKING_REVIEW_VAT_CLASSES,
  BookingReviewParty,
  booking_review_entry_matches,
  booking_review_entry_parties,
  grant_counterparty_key,
)
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, commit_journal_entry, context_user
from api.bookkeeping.rows import pg_value
from api.companies.permissions import caller_can_write_company, user_is_company_admin

_ACCOUNT = re.compile(r"[0-9]{4}")


async def _company_admin(session: AsyncSession, company_id: UUID | str) -> UUID:
  user_id = await context_user(session)
  if user_id is None or not await user_is_company_admin(session, UUID(str(company_id)), user_id):
    raise RpcError("BOOKING_REVIEW_RULE_FORBIDDEN", "42501")
  return user_id


async def _lock_active_rule(session: AsyncSession, company_id: UUID | str, rule_id: UUID | str) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""
          SELECT r.id, r.rule_id, r.version, to_jsonb(r)::text AS state FROM public.booking_review_rules r
           WHERE r.rule_id = :rule AND r.company_id = :c AND r.revoked_at IS NULL FOR UPDATE
        """),
        {"rule": str(rule_id), "c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    raise RpcError("BOOKING_REVIEW_RULE_NOT_FOUND", "P0002")
  return dict(row)


async def _revoke(session: AsyncSession, company_id: UUID | str, user_id: UUID, rule: dict[str, Any], reason: str, description: str) -> Any:
  """Revoke the active version and log it, in the old row's place; returns its revoked_at."""
  revoked_at = (
    await session.execute(
      text("UPDATE public.booking_review_rules SET revoked_at = now(), revoked_by = :u, revoked_reason = :reason WHERE id = :id RETURNING revoked_at"),
      {"u": user_id, "reason": reason, "id": rule["id"]},
    )
  ).scalar_one()
  await _audit(session, company_id, user_id, "UPDATE", rule["id"], rule["state"], description)
  return revoked_at


async def _audit(session: AsyncSession, company_id: UUID | str, user_id: UUID, action: str, row_id: UUID, old_state: str | None, description: str) -> None:
  await session.execute(
    text("""
      INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type)
      SELECT :u, :c, :action, 'booking_review_rules', r.id, :u, CAST(:old AS jsonb), to_jsonb(r), :description, 'user'
        FROM public.booking_review_rules r WHERE r.id = :id
    """),
    {"u": user_id, "c": str(company_id), "action": action, "old": old_state, "description": description, "id": row_id},
  )


@as_rpc_error
async def save_booking_review_rule(
  session: AsyncSession,
  company_id: UUID | str,
  accounts: Sequence[str] | None = None,
  counterparty: str | None = None,
  amount_from_sek: Decimal | int | None = None,
  vat_treatment: str | None = None,
  note: str | None = None,
  supersedes: UUID | str | None = None,
) -> dict[str, Any]:
  """`save_booking_review_rule(...)`: a new rule, or with `supersedes` the next version of an active one, which it
  revokes, by an owner or admin of the company, logged to audit_log. Returns `{ok, id, rule_id, version, valid_from,
  superseded_id}`."""
  user_id = await _company_admin(session, company_id)

  if accounts and any(not _ACCOUNT.fullmatch(a or "") for a in accounts):
    raise RpcError("BOOKING_REVIEW_RULE_INVALID: accounts are four digits", "22023")
  label = (counterparty or "").strip(" ")[:200] or None
  key = grant_counterparty_key(label, None, None) if label is not None else None
  if key == "":
    raise RpcError("BOOKING_REVIEW_RULE_UNKNOWN_COUNTERPARTY", "22023")
  if amount_from_sek is not None and not 0 < amount_from_sek <= 100_000_000:
    raise RpcError("BOOKING_REVIEW_RULE_INVALID: amount_from_sek", "22023")
  if vat_treatment is not None and vat_treatment not in BOOKING_REVIEW_VAT_CLASSES:
    raise RpcError("BOOKING_REVIEW_RULE_INVALID: vat_treatment", "22023")
  if not accounts and key is None and amount_from_sek is None and vat_treatment is None:
    raise RpcError("BOOKING_REVIEW_RULE_INVALID: a rule names at least one of accounts, counterparty, amount or VAT treatment", "22023")
  note = (note or "").strip(" ") or None
  if note is not None and len(note) > 500:
    raise RpcError("BOOKING_REVIEW_RULE_INVALID: note", "22023")

  new_id = uuid4()
  rule_id, version, superseded_id = new_id, 1, None
  if supersedes is not None:
    old = await _lock_active_rule(session, company_id, supersedes)
    rule_id, version, superseded_id = old["rule_id"], old["version"] + 1, old["id"]
    await _revoke(session, company_id, user_id, old, "superseded", f"Booking review rule superseded by version {version}")

  valid_from = (
    await session.execute(
      text("""
        INSERT INTO public.booking_review_rules (id, company_id, rule_id, version, accounts, counterparty_key, counterparty_label,
                                                 amount_from_sek, vat_treatment, note, created_by)
        VALUES (:id, :c, :rule, :version, CAST(:accounts AS text[]), :key, :label, CAST(:amount AS numeric), :vat, :note, :u)
        RETURNING valid_from
      """),
      {
        "id": new_id,
        "c": str(company_id),
        "rule": rule_id,
        "version": version,
        "accounts": sorted(set(accounts)) if accounts else None,
        "key": key,
        "label": label,
        "amount": amount_from_sek,
        "vat": vat_treatment,
        "note": note,
        "u": user_id,
      },
    )
  ).scalar_one()
  await _audit(session, company_id, user_id, "INSERT", new_id, None, f"Booking review rule created (version {version})")
  return pg_value({"ok": True, "id": new_id, "rule_id": rule_id, "version": version, "valid_from": valid_from, "superseded_id": superseded_id})


@as_rpc_error
async def archive_booking_review_rule(session: AsyncSession, company_id: UUID | str, rule_id: UUID | str) -> dict[str, Any]:
  """`archive_booking_review_rule(p_company_id, p_rule_id)`: the active version stops matching now and its history stays,
  by an owner or admin, logged to audit_log. Returns `{ok, id, rule_id, version, revoked_at}`."""
  user_id = await _company_admin(session, company_id)
  rule = await _lock_active_rule(session, company_id, rule_id)
  revoked_at = await _revoke(session, company_id, user_id, rule, "archived", f"Booking review rule archived (version {rule['version']})")
  return pg_value({"ok": True, "id": rule["id"], "rule_id": rule["rule_id"], "version": rule["version"], "revoked_at": revoked_at})


async def _reviewer(session: AsyncSession, company_id: UUID | str, reviewer_id: UUID | str | None) -> UUID:
  """The session's user, who may not name someone else; the user-less server path names the reviewer. Either is a member
  of the company who may write."""
  user_id = await context_user(session)
  named = UUID(str(reviewer_id)) if reviewer_id is not None else None
  reviewer = user_id if user_id is not None else named
  if reviewer is None or (named is not None and named != reviewer) or not await caller_can_write_company(session, UUID(str(company_id)), reviewer):
    raise RpcError("BOOKING_REVIEW_REVIEWER_DENIED", "42501")
  return reviewer


def _reviewed_amount(parties: Sequence[BookingReviewParty]) -> Decimal:
  """What the reviewer's limit is judged on: the bank rows' sum, else the largest party (the supplier invoice, the
  underlag)."""
  bank_rows = [p.amount_sek for p in parties if p.kind == "bank_row" and p.amount_sek is not None]
  others = [p.amount_sek for p in parties if p.amount_sek is not None]
  amount = sum(bank_rows, Decimal(0)) if any(p.kind == "bank_row" for p in parties) else max(others, default=Decimal(0))
  return amount.quantize(Decimal("0.01"), ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class BookingReviewLimitCover:
  """`limit_sek` is the person's own limit; None when it has no ceiling, the person has none or the company set none."""

  covered: bool
  limit_sek: Decimal | None
  has_limit: bool


async def booking_review_limit_cover(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, amount_sek: Decimal) -> BookingReviewLimitCover:
  """Whether the person's booking_review limit covers the amount. No limits set by the company: covered. Limits set, none
  for the person: not covered."""
  rows = await session.execute(
    text("SELECT user_id, max_amount_sek FROM public.company_attest_limits WHERE company_id = :c AND scope = 'booking_review'"), {"c": str(company_id)}
  )
  limits = {str(r.user_id): r.max_amount_sek for r in rows}
  has_limit = str(user_id) in limits
  limit = limits.get(str(user_id))
  return BookingReviewLimitCover(not limits or (has_limit and (limit is None or limit >= amount_sek)), limit, has_limit)


@as_rpc_error
async def commit_reviewed_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str,
  reviewer_id: UUID | str | None = None,
  rubric_version: str | None = None,
  actor_label: str | None = None,
) -> dict[str, int]:
  """`commit_reviewed_journal_entry(...)`: a person's reviewed commit, stamped in booking_review_stamps in the
  transaction that posts it when a rule matches the draft, within the reviewer's booking_review limit. Returns
  `{voucher_number}`."""
  reviewer = await _reviewer(session, company_id, reviewer_id)

  # The lock order of commit_journal_entry: the company, then the draft.
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": str(company_id)})
  params = {"id": str(entry_id), "c": str(company_id)}
  draft = await session.execute(
    text("SELECT 1 FROM public.journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft' FOR UPDATE"), params
  )
  if draft.first() is None:
    raise RpcError(f"Draft journal entry not found: {entry_id}")

  matches = await booking_review_entry_matches(session, company_id, entry_id)
  if matches:
    amount = _reviewed_amount(await booking_review_entry_parties(session, company_id, entry_id))
    limit = await booking_review_limit_cover(session, company_id, reviewer, amount)
    if not limit.covered:
      raise RpcError(
        f"BOOKING_REVIEW_LIMIT: {amount} SEK, limit {limit.limit_sek if limit.limit_sek is not None else 'none'}",
        "42501",
        details=json.dumps(pg_value({"amount_sek": amount, "limit_sek": limit.limit_sek, "has_limit": limit.has_limit})),
      )
    await session.execute(
      text("""
        INSERT INTO public.booking_review_stamps AS s (journal_entry_id, company_id, reviewed_by, reviewed_at, amount_sek, limit_sek, rules)
        VALUES (CAST(CAST(:id AS text) AS uuid), :c, :reviewer, now(), :amount, :limit, CAST(:rules AS jsonb))
        ON CONFLICT (journal_entry_id) DO UPDATE
          SET reviewed_by = EXCLUDED.reviewed_by, reviewed_at = EXCLUDED.reviewed_at, amount_sek = EXCLUDED.amount_sek,
              limit_sek = EXCLUDED.limit_sek, rules = EXCLUDED.rules
      """),
      {**params, "reviewer": reviewer, "amount": amount, "limit": limit.limit_sek, "rules": json.dumps(matches)},
    )

  return await run_with_actor(
    CommitActor(type="user", label=actor_label), lambda: commit_journal_entry(session, company_id, entry_id, "user_accept", rubric_version)
  )
