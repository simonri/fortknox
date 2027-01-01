"""Accepting and revoking a grant (port of the RPCs create_company_grant and revoke_company_grant), the authority behind an approved
create_grant or revoke_grant. A grant row is a dated rule: a new decision on the same counterparty supersedes the live version, and the
trigger company_grants_immutable refuses any other change."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.company_decisions import lock_decision, record_decision, recorded_actor
from api.agent.grants.types import GRANT_ITEM_LINE, SUPPLIER_INVOICE_GRANT_OPERATION, SUPPLIER_INVOICE_VAT_TREATMENTS, SUPPLIER_REVERSE_CHARGE_KINDS
from api.bookkeeping.booking_review import grant_counterparty_key
from api.common.js_json import js_stringify, to_js_value
from api.companies.data_choices import service_account_actor_is_admin
from api.parties.supplier_grant_candidate import grant_item_account_allowed

_ACCOUNT: Final = re.compile(r"[0-9]{4}")

type _Terms = tuple[str, str, str | None, list[str] | None]
"""The rule's counterparty key, label, direction and item lines."""


def _invalid(field: str) -> dict[str, Any]:
  return {"ok": False, "code": "GRANT_INVALID", "field": field}


def _refused(code: str, **extra: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, **extra}


async def _inactive_account(session: AsyncSession, company_id: UUID | str, accounts: Sequence[str]) -> str | None:
  """The first of `accounts` the company's chart does not have active."""
  found = await session.execute(
    text("SELECT account_number FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:accounts) AND is_active"),
    {"c": str(company_id), "accounts": list(accounts)},
  )
  active = set(found.scalars())
  return next((account for account in sorted(accounts) if account not in active), None)


async def _bank_line_terms(
  session: AsyncSession, company_id: UUID | str, key: str | None, label: str | None, direction: str | None, account: str | None, lines: Sequence[str]
) -> _Terms | dict[str, Any]:
  # A key grant_counterparty_key can produce: a bank text that names someone, not only a payment rail.
  if key is None or grant_counterparty_key(key, None, None) != key:
    return _refused("GRANT_UNKNOWN_COUNTERPARTY")
  if account is None or not _ACCOUNT.fullmatch(account):
    return _invalid("account_number")
  if not all(_ACCOUNT.fullmatch(line) for line in lines) or account not in lines:
    return _invalid("line_accounts")
  if await _inactive_account(session, company_id, [account]):
    return _refused("GRANT_ACCOUNT_INACTIVE", account_number=account)
  return key, ((label or "").strip(" ") or key)[:200], direction or "", None


async def _supplier_terms(
  session: AsyncSession,
  company_id: UUID | str,
  key: str | None,
  label: str | None,
  supplier_id: UUID | str | None,
  *,
  booked_elsewhere: bool,
  vat_treatment: str | None,
  reverse_charge_kind: str | None,
  item_lines: Sequence[str] | None,
  lines: Sequence[str],
) -> _Terms | dict[str, Any]:
  # A known supplier, by id: never a name or a bank text.
  supplier = None
  if supplier_id is not None:
    read = await session.execute(
      text("SELECT id, name FROM suppliers WHERE id = CAST(:s AS uuid) AND company_id = CAST(:c AS uuid)"), {"s": str(supplier_id), "c": str(company_id)}
    )
    supplier = read.one_or_none()
  if supplier is None:
    return _refused("GRANT_UNKNOWN_SUPPLIER")
  own_key = f"supplier:{supplier.id}"
  if key is not None and key != own_key:
    return _invalid("counterparty_key")
  if booked_elsewhere:
    return _invalid("pattern")
  if (
    vat_treatment not in SUPPLIER_INVOICE_VAT_TREATMENTS
    or (reverse_charge_kind is not None) != (vat_treatment == "reverse_charge")
    or (reverse_charge_kind is not None and reverse_charge_kind not in SUPPLIER_REVERSE_CHARGE_KINDS)
  ):
    return _invalid("vat_treatment")
  items = sorted(set(item_lines or ()))
  accounts = sorted({item.split(":")[0] for item in items})
  if (
    not 1 <= len(items) <= 12 or not all(re.fullmatch(GRANT_ITEM_LINE, item, re.ASCII) for item in items) or not all(map(grant_item_account_allowed, accounts))
  ):
    return _invalid("item_lines")
  # The verifikat: every line account, 2440, and what VAT adds; nothing else.
  if not 2 <= len(lines) <= 16 or not all(_ACCOUNT.fullmatch(line) for line in lines) or not {"2440", *accounts} <= set(lines):
    return _invalid("line_accounts")
  if inactive := await _inactive_account(session, company_id, accounts):
    return _refused("GRANT_ACCOUNT_INACTIVE", account_number=inactive)
  return own_key, ((label or "").strip(" ") or supplier.name)[:200], "out", items


_CREDENTIALS: Final = {
  "api_key": text("""
    SELECT 1 FROM api_keys k
     WHERE k.id = CAST(:id AS uuid) AND k.revoked_at IS NULL
       AND (k.company_id = CAST(:c AS uuid)
            OR (k.service_account_id IS NULL
                AND EXISTS (SELECT 1 FROM company_members cm WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = k.user_id)))
  """),
  "service_account": text("SELECT 1 FROM service_accounts s WHERE s.id = CAST(:id AS uuid) AND s.company_id = CAST(:c AS uuid) AND s.revoked_at IS NULL"),
}


async def _credential_refusal(session: AsyncSession, company_id: UUID | str, scope: str | None, credential_id: UUID | str | None) -> dict[str, Any] | None:
  if scope in _CREDENTIALS:
    found = credential_id is not None and (await session.execute(_CREDENTIALS[scope], {"id": str(credential_id), "c": str(company_id)})).first()
    return None if found else _refused("GRANT_CREDENTIAL_UNKNOWN")
  return _invalid("credential") if scope != "any" or credential_id is not None else None


_LIVE = text("""
  SELECT g.id, to_jsonb(g) AS state FROM company_grants g
   WHERE company_id = CAST(:c AS uuid) AND operation_type = :type AND counterparty_key = :key AND revoked_at IS NULL FOR UPDATE
""")
_REVOKE = text("""
  UPDATE company_grants g
     SET revoked_at = now(), revoked_by = CAST(:by AS uuid), revoked_reason = :reason, revoked_pending_operation_id = CAST(:operation AS uuid)
   WHERE g.id = :id
  RETURNING to_jsonb(g) AS state
""")
_INSERT = text("""
  INSERT INTO company_grants AS g (
    company_id, operation_type, counterparty_key, counterparty_label, version, direction, category, vat_treatment, reverse_charge_kind, account_number,
    line_accounts, amount_limit_sek, monthly_limit_sek, credential_scope, credential_id, accepted_by, accepted_actor_type, accepted_actor_label,
    pending_operation_id, evidence, supplier_id, item_lines
  )
  VALUES (
    CAST(:c AS uuid), :type, :key, :label,
    (SELECT coalesce(max(version), 0) + 1 FROM company_grants WHERE company_id = CAST(:c AS uuid) AND operation_type = :type AND counterparty_key = :key),
    :direction, :category, :vat_treatment, :reverse_charge_kind, :account_number, CAST(:lines AS text[]), round(CAST(:amount_limit AS numeric), 2),
    round(CAST(:monthly_limit AS numeric), 2), :scope, CAST(:credential AS uuid), CAST(:by AS uuid), :actor_type, :actor_label, CAST(:operation AS uuid),
    CAST(:evidence AS jsonb), CAST(:supplier AS uuid), CAST(:items AS text[])
  )
  RETURNING g.id, g.version, CAST(g.amount_limit_sek AS text) AS amount_limit, to_jsonb(g) AS state
""")


def _optional(value: Any) -> str | None:
  return None if value is None else str(value)


async def _revoke(
  session: AsyncSession,
  company_id: UUID | str,
  decided_by: UUID | str,
  grant: Any,
  *,
  reason: str,
  operation: str | None,
  description: str,
  actor: dict[str, str | None],
) -> dict[str, Any]:
  """The live version closed, with its audit row; its new state."""
  state = (await session.execute(_REVOKE, {"id": grant.id, "by": str(decided_by), "reason": reason, "operation": operation})).scalar_one()
  await record_decision(session, company_id, decided_by, "company_grants", old=grant.state, new=state, description=description, actor=actor)
  return state


async def create_company_grant(
  session: AsyncSession,
  company_id: UUID | str,
  decided_by: UUID | str | None,
  actor_type: str | None,
  actor_label: str | None,
  pending_operation_id: UUID | str | None,
  operation_type: str | None,
  counterparty_key: str | None,
  counterparty_label: str | None,
  direction: str | None,
  category: str | None,
  vat_treatment: str | None,
  reverse_charge_kind: str | None,
  account_number: str | None,
  line_accounts: Sequence[str] | None,
  amount_limit_sek: Decimal | float,
  monthly_limit_sek: Decimal | float | None = None,
  credential_scope: str | None = "any",
  credential_id: UUID | str | None = None,
  evidence: Mapping[str, Any] | None = None,
  supplier_id: UUID | str | None = None,
  item_lines: Sequence[str] | None = None,
) -> dict[str, Any]:
  """A new version of the rule for the counterparty, superseding the live one, with the audit rows: `{ok: True, grant_id, version,
  superseded_grant_id, valid_from, accepted_at}` or `{ok: False, code[, field | account_number]}`."""
  if decided_by is None or not await service_account_actor_is_admin(session, company_id, decided_by):
    return _refused("GRANT_ADMIN_REQUIRED")
  # Accepting a grant is a person's decision in the app: an agent never accepts its own authority, whichever credential relays it.
  if actor_type != "user":
    return _refused("GRANT_NEEDS_PERSON")
  if operation_type not in ("categorize_transaction", SUPPLIER_INVOICE_GRANT_OPERATION):
    return _invalid("operation_type")

  lines = sorted(set(line_accounts or ()))
  if operation_type == SUPPLIER_INVOICE_GRANT_OPERATION:
    terms = await _supplier_terms(
      session,
      company_id,
      counterparty_key,
      counterparty_label,
      supplier_id,
      booked_elsewhere=category is not None or account_number is not None or (direction or "out") != "out",
      vat_treatment=vat_treatment,
      reverse_charge_kind=reverse_charge_kind,
      item_lines=item_lines,
      lines=lines,
    )
  elif supplier_id is not None or item_lines is not None:
    return _invalid("supplier_id")
  else:
    terms = await _bank_line_terms(session, company_id, counterparty_key, counterparty_label, direction, account_number, lines)
  if isinstance(terms, dict):
    return terms
  if refused := await _credential_refusal(session, company_id, credential_scope, credential_id):
    return refused

  key, label, rule_direction, items = terms
  actor, operation = recorded_actor(actor_type, actor_label), _optional(pending_operation_id)
  await lock_decision(session, f"company-grant:{company_id}:{operation_type}:{key}")
  rule = {"c": str(company_id), "type": operation_type, "key": key}
  old = (await session.execute(_LIVE, rule)).one_or_none()
  if old is not None:
    # The live version is the latest: only a superseded or revoked one precedes it.
    superseded = f"Grant superseded by version {old.state['version'] + 1}: {old.state['counterparty_label']}"
    await _revoke(session, company_id, decided_by, old, reason="superseded", operation=operation, description=superseded, actor=actor)
  new = (
    await session.execute(
      _INSERT,
      {
        **rule,
        **actor,
        "label": label,
        "direction": rule_direction or None,
        "category": category,
        "vat_treatment": vat_treatment,
        "reverse_charge_kind": reverse_charge_kind,
        "account_number": account_number,
        "lines": lines,
        "amount_limit": _optional(amount_limit_sek),
        "monthly_limit": _optional(monthly_limit_sek),
        "scope": credential_scope,
        "credential": _optional(credential_id),
        "by": str(decided_by),
        "operation": operation,
        "evidence": js_stringify(to_js_value(dict(evidence or {}))),
        "supplier": _optional(supplier_id),
        "items": items,
      },
    )
  ).one()
  created = f"Grant created: {label}, up to {new.amount_limit} SEK"
  await record_decision(session, company_id, decided_by, "company_grants", old=None, new=new.state, description=created, actor=actor)
  return {
    "ok": True,
    "grant_id": new.id,
    "version": new.version,
    "superseded_grant_id": old.id if old else None,
    "valid_from": new.state["valid_from"],
    "accepted_at": new.state["accepted_at"],
  }


# What a grant let through: every committed use, newest first.
_POSTINGS = text("""
  SELECT u.id AS use_id, u.journal_entry_id, u.transaction_id, u.inbox_item_id,
         CASE WHEN g.operation_type = 'create_supplier_invoice_from_inbox'
              THEN CAST(nullif(po.result_data->>'supplier_invoice_id', '') AS uuid) END AS supplier_invoice_id,
         CASE WHEN je.voucher_number IS NULL THEN NULL ELSE coalesce(je.voucher_series, '') || je.voucher_number END AS voucher,
         je.status AS entry_status, CAST(u.entry_date AS text) AS entry_date, u.amount_sek,
         to_jsonb(u.committed_at) AS committed_at, to_jsonb(u.reviewed_at) AS reviewed_at
    FROM company_grant_uses u
    JOIN company_grants g ON g.id = u.grant_id
    LEFT JOIN journal_entries je ON je.id = u.journal_entry_id
    LEFT JOIN pending_operations po ON po.id = u.pending_operation_id
   WHERE u.grant_id = :id AND u.status = 'committed'
   ORDER BY u.committed_at DESC
   LIMIT 500
""")


async def revoke_company_grant(
  session: AsyncSession,
  company_id: UUID | str,
  grant_id: UUID | str,
  decided_by: UUID | str | None,
  actor_type: str | None = None,
  actor_label: str | None = None,
  pending_operation_id: UUID | str | None = None,
) -> dict[str, Any]:
  """The rule ended, with its audit row, and every posting it let through (at most 500 listed, newest first); `unchanged` when it was revoked
  already. `{ok: False, code}` for a decider who is no owner or admin, or an unknown grant."""
  if decided_by is None or not await service_account_actor_is_admin(session, company_id, decided_by):
    return _refused("GRANT_ADMIN_REQUIRED")
  found = text("SELECT g.id, to_jsonb(g) AS state FROM company_grants g WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE")
  old = (await session.execute(found, {"id": str(grant_id), "c": str(company_id)})).one_or_none()
  if old is None:
    return _refused("GRANT_NOT_FOUND")
  unchanged = old.state["revoked_at"] is not None
  grant = old.state
  if not unchanged:
    grant = await _revoke(
      session,
      company_id,
      decided_by,
      old,
      reason="revoked",
      operation=_optional(pending_operation_id),
      description=f"Grant revoked: {old.state['counterparty_label']}",
      actor=recorded_actor(actor_type, actor_label),
    )
  counted = text("SELECT count(*) FROM company_grant_uses WHERE grant_id = :id AND status = 'committed'")
  count = (await session.execute(counted, {"id": old.id})).scalar_one()
  postings = [dict(row) for row in (await session.execute(_POSTINGS, {"id": old.id})).mappings()]
  return {
    "ok": True,
    "unchanged": unchanged,
    "grant_id": old.id,
    **{name: grant[name] for name in ("version", "operation_type", "counterparty_label", "revoked_at", "revoked_reason")},
    "postings_count": count,
    "postings": postings,
  }
