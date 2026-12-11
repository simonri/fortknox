"""The twin cash-account repair RPCs (db_objects: banking, python_service; called by src/lib/cash-accounts/heal-twins.ts),
ported by banking.api.05 from their final bodies in schema/accounted_public_schema.sql (migrations
20260921163420_heal_cash_account_twins_atomically, 20260921164424_stabilize_cash_account_twin_plan_snapshot,
20260921165822_verify_cash_account_twin_repairs and 20260921170356_verify_repaired_cash_account_connection):

- plan_cash_account_twins: the reviewed dry run and its fingerprint.
- heal_cash_account_twins: revalidates the plan under the promotion locks, merges every eligible group through
  promote_psd2_cash_account (api.cash_accounts.psd2) and records one immutable CashAccountTwinsMerged receipt.
- verify_cash_account_twin_repair: compares the receipt's expected state with the current rows and routes.

Their helpers move with them (PLAN 4.1 step 5): capture_cash_twin_expected_state, check_cash_twin_expected_state,
cash_repair_state_hash, cash_repair_transaction_state, cash_repair_journal_state and inspect_cash_account_routing.

Every state hash is sha256 over the jsonb text Postgres prints, so the state and its hash are built in the same SQL
statement and never pass through Python values (jsonb's key order and numeric text, `-25.00`, would not survive). The
plan reads everything it decides on in one statement, so a dry run sees one snapshot, as the STABLE function did.
The helpers that ran with `SET "TimeZone" TO 'UTC'` run their statements with that setting (`_utc`).

`RAISE EXCEPTION ... USING ERRCODE` is CashAccountRpcError(message, SQLSTATE). No gnubok.allow_* flag is involved:
the SQL set none.
"""

import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts import psd2
from api.cash_accounts.manage import RETIREMENT_DEPENDENCIES_SQL, CashAccountRpcError
from api.cash_accounts.psd2 import jbool, jtext

__all__ = [
  "capture_cash_twin_expected_state",
  "cash_repair_journal_state",
  "cash_repair_state_hash",
  "cash_repair_transaction_state",
  "check_cash_twin_expected_state",
  "heal_cash_account_twins",
  "inspect_cash_account_routing",
  "plan_cash_account_twins",
  "verify_cash_account_twin_repair",
]

# fullmatch: Python's `$` would also match before a final newline, which Postgres's `~ '^[0-9a-f]{64}$'` refuses.
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_ACTOR_TYPES = ("user", "system", "cron", "api_key", "llm")
# 20261028121000: the balance observation's columns, named once by cash_account_observation_keys().
_CASH_STATE_EXCLUDED = "public.cash_account_observation_keys()"


def _hash(expr: str) -> str:
  """cash_repair_state_hash(p_state) over a jsonb SQL expression: NULL for a NULL state."""
  return f"encode(sha256(convert_to(({expr})::text, 'UTF8')), 'hex')"


# cash_repair_transaction_state(p_company_id, t.id) over the transactions row `t` (the row without updated_at, and
# its voucher links, invoice payments and supplier invoice payments, each by id).
TRANSACTION_STATE_SQL = """jsonb_build_object('row', to_jsonb(t) - 'updated_at',
    'voucher_links', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM transaction_voucher_links a WHERE a.transaction_id = t.id),
    'invoice_payments', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM invoice_payments a WHERE a.transaction_id = t.id),
    'supplier_payments', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM supplier_invoice_payments a WHERE a.transaction_id = t.id))"""

# cash_repair_journal_state(p_company_id, e.id) over the journal_entries row `e` (the entry and its lines by id).
JOURNAL_STATE_SQL = """jsonb_build_object('entry', to_jsonb(e), 'lines', (
    SELECT coalesce(jsonb_agg(to_jsonb(l) ORDER BY l.id), '[]') FROM journal_entry_lines l WHERE l.journal_entry_id = e.id))"""


def _uuid(value: Any) -> str | None:
  """`(x)::uuid` of a jsonb `->>` text: None stays None, anything else must be a uuid (22P02)."""
  raw = jtext(value)
  if raw is None:
    return None
  try:
    return str(UUID(raw))
  except ValueError as e:
    raise CashAccountRpcError(f'invalid input syntax for type uuid: "{raw}"', "22P02") from e


def _canonical(value: UUID | str | None) -> str | None:
  """A uuid parameter of the RPC as Postgres holds it: None is SQL NULL, anything else its canonical text (the
  `p_company_id` / `p_operation_id` the SQL echoed), or 22P02 for text that is no uuid."""
  return None if value is None else _uuid(str(value))


def _array(value: Any) -> list[Any]:
  return list(value) if isinstance(value, list) else []


async def _one(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  found = (await session.execute(text(sql), dict(params))).mappings().first()
  return dict(found) if found is not None else None


async def _all(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), dict(params))).mappings().all()]


@asynccontextmanager
async def _utc(session: AsyncSession) -> AsyncIterator[None]:
  """The helpers' `SET "TimeZone" TO 'UTC'`: their timestamps print in UTC inside, the caller's setting after. The
  setting is restored on success only: after a failed statement the transaction is aborted, and the rollback that
  follows discards the local setting anyway (a restore there would replace the real error with 25P02)."""
  previous = (await session.execute(text("SELECT current_setting('TimeZone')"))).scalar_one()
  await session.execute(text("SELECT set_config('TimeZone', 'UTC', true)"))
  yield
  await session.execute(text("SELECT set_config('TimeZone', :tz, true)"), {"tz": previous})


async def cash_repair_state_hash(session: AsyncSession, state: str | None) -> str | None:
  """cash_repair_state_hash(p_state jsonb): sha256 hex of the jsonb text of `state` (given as JSON text); None for
  None. The repair itself hashes in SQL next to the state (`_hash`)."""
  return (await session.execute(text(f"SELECT {_hash('CAST(:s AS jsonb)')}"), {"s": state})).scalar_one()


async def cash_repair_transaction_state(session: AsyncSession, company_id: UUID | str, transaction_id: UUID | str) -> Any:
  """cash_repair_transaction_state(p_company_id, p_transaction_id), decoded (None when there is no such row)."""
  async with _utc(session):
    return (
      await session.execute(
        text(f"SELECT {TRANSACTION_STATE_SQL} FROM transactions t WHERE t.company_id = CAST(:c AS uuid) AND t.id = CAST(:t AS uuid)"),
        {"c": str(company_id), "t": str(transaction_id)},
      )
    ).scalar_one_or_none()


async def cash_repair_journal_state(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> Any:
  """cash_repair_journal_state(p_company_id, p_entry_id), decoded (None when there is no such entry)."""
  async with _utc(session):
    return (
      await session.execute(
        text(f"SELECT {JOURNAL_STATE_SQL} FROM journal_entries e WHERE e.company_id = CAST(:c AS uuid) AND e.id = CAST(:e AS uuid)"),
        {"c": str(company_id), "e": str(entry_id)},
      )
    ).scalar_one_or_none()


# ── plan_cash_account_twins ──────────────────────────────────────────────────────────────────────────────────────────

# JSONB canonicalizes object keys; every array is explicitly ordered. Keep full relevant identity/configuration and
# reference sets in the hash, including transaction IDs (counts alone miss equal-count replacements). Balance
# observations and last-sync timestamps do not affect this plan.
_SNAPSHOT_SQL = """jsonb_build_object('version', 1, 'company', CAST(:c AS uuid),
    'cash', (SELECT coalesce(jsonb_agg(to_jsonb(c) - ARRAY['balance','available_balance','balance_updated_at','updated_at'] ORDER BY c.id), '[]')
      FROM cash_accounts c WHERE c.company_id = CAST(:c AS uuid)),
    'connections', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', b.id, 'session', b.session_id,
      'status', b.status, 'superseded', b.superseded_by, 'accounts', (
        SELECT coalesce(jsonb_agg(a - ARRAY['balance','available_balance','balance_updated_at','accepted_history_days'] ORDER BY a->>'uid'), '[]')
        FROM jsonb_array_elements(b.accounts_data) a)) ORDER BY b.id), '[]')
      FROM bank_connections b WHERE b.company_id = CAST(:c AS uuid)),
    'transactions', (SELECT coalesce(jsonb_agg(to_jsonb(t) - 'updated_at' ORDER BY t.id), '[]')
      FROM transactions t WHERE t.company_id = CAST(:c AS uuid) AND t.cash_account_id IS NOT NULL),
    'voucher_links', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM transaction_voucher_links a WHERE a.company_id = CAST(:c AS uuid)),
    'invoice_payments', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM invoice_payments a WHERE a.company_id = CAST(:c AS uuid)),
    'supplier_payments', (SELECT coalesce(jsonb_agg(to_jsonb(a) - 'updated_at' ORDER BY a.id), '[]')
      FROM supplier_invoice_payments a WHERE a.company_id = CAST(:c AS uuid)),
    'posted_lines', (SELECT coalesce(jsonb_agg(jsonb_build_array(e.id, e.status, l.id, l.account_number) ORDER BY e.id, l.id), '[]')
      FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
      WHERE e.company_id = CAST(:c AS uuid) AND e.status IN ('posted','reversed') AND EXISTS (
        SELECT 1 FROM cash_accounts c WHERE c.company_id = CAST(:c AS uuid) AND c.ledger_account = l.account_number)),
    'invoice_defaults', (SELECT coalesce(jsonb_agg(to_jsonb(d) - 'updated_at' ORDER BY d.id), '[]')
      FROM invoice_payee_defaults d WHERE d.company_id = CAST(:c AS uuid)),
    'invoice_references', (SELECT coalesce(jsonb_agg(jsonb_build_array(i.id, i.payment_cash_account_id) ORDER BY i.id), '[]')
      FROM invoices i WHERE i.company_id = CAST(:c AS uuid) AND i.payment_cash_account_id IS NOT NULL),
    'reconciliations', (SELECT coalesce(jsonb_agg(jsonb_build_array(r.id, r.account_key) ORDER BY r.id), '[]')
      FROM account_reconciliations r WHERE r.company_id = CAST(:c AS uuid)),
    'reconciliation_attachments', (SELECT coalesce(jsonb_agg(jsonb_build_array(r.id, r.account_key) ORDER BY r.id), '[]')
      FROM account_reconciliation_attachments r WHERE r.company_id = CAST(:c AS uuid))
  )"""

# The physical groups (IBAN:currency with more than one row) with their posted ledgers and the keeper the SQL's
# `ORDER BY (ledger_account = ANY(v_posted)) DESC, is_primary DESC, created_at, id LIMIT 1` picks.
_GROUPS_SQL = r"""
  WITH grp AS (
    SELECT upper(regexp_replace(iban, '\s', '', 'g')) || ':' || upper(currency) AS physical_key,
      array_agg(id ORDER BY id) AS ids, array_agg(ledger_account ORDER BY ledger_account) AS ledgers
    FROM cash_accounts WHERE company_id = CAST(:c AS uuid)
      AND nullif(regexp_replace(iban, '\s', '', 'g'), '') IS NOT NULL
    GROUP BY upper(regexp_replace(iban, '\s', '', 'g')) || ':' || upper(currency)
    HAVING count(*) > 1
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object('physicalKey', g.physical_key, 'ids', to_jsonb(g.ids), 'ledgers', to_jsonb(g.ledgers),
      'posted', to_jsonb(p.posted), 'keeperId', k.id) ORDER BY g.physical_key), '[]')
  FROM grp g
  CROSS JOIN LATERAL (
    SELECT coalesce(array_agg(DISTINCT l.account_number ORDER BY l.account_number), '{}') AS posted
    FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
    WHERE e.company_id = CAST(:c AS uuid) AND e.status IN ('posted', 'reversed') AND l.account_number = ANY(g.ledgers)
  ) p
  LEFT JOIN LATERAL (
    SELECT c.id FROM cash_accounts c WHERE c.company_id = CAST(:c AS uuid) AND c.id = ANY(g.ids)
    ORDER BY (c.ledger_account = ANY(p.posted)) DESC, c.is_primary DESC, c.created_at, c.id LIMIT 1
  ) k ON true"""

# Per twin row: what the plan reads about it. `liveEntries`, `liveLedger` and `identityMismatch` read its own
# connection's accounts_data entries for its uid; `ord` is the `ORDER BY ledger_account, id` of the retired list.
_MEMBERS_SQL = (
  r"""
  WITH members AS (
    SELECT c.* FROM cash_accounts c WHERE c.company_id = CAST(:c AS uuid)
      AND nullif(regexp_replace(c.iban, '\s', '', 'g'), '') IS NOT NULL
      AND (SELECT count(*) FROM cash_accounts o WHERE o.company_id = c.company_id
        AND nullif(regexp_replace(o.iban, '\s', '', 'g'), '') IS NOT NULL
        AND upper(regexp_replace(o.iban, '\s', '', 'g')) || ':' || upper(o.currency)
          = upper(regexp_replace(c.iban, '\s', '', 'g')) || ':' || upper(c.currency)) > 1
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
      'id', c.id, 'ledger_account', c.ledger_account, 'is_primary', c.is_primary,
      'bank_connection_id', c.bank_connection_id, 'external_uid', c.external_uid,
      'ord', (SELECT count(*) FROM members m WHERE (m.ledger_account, m.id) < (c.ledger_account, c.id)),
      'live', EXISTS (SELECT 1 FROM bank_connections b WHERE b.id = c.bank_connection_id AND b.company_id = c.company_id
        AND b.status = 'active' AND b.superseded_by IS NULL AND b.session_id IS NOT NULL
        AND EXISTS (SELECT 1 FROM jsonb_array_elements(b.accounts_data) a WHERE a->>'uid' = c.external_uid)),
      'liveEntries', (SELECT count(*) FROM bank_connections b, LATERAL jsonb_array_elements(b.accounts_data) a
        WHERE b.company_id = CAST(:c AS uuid) AND b.id = c.bank_connection_id AND a->>'uid' = c.external_uid),
      'liveLedger', (SELECT a->>'ledger_account' FROM bank_connections b, LATERAL jsonb_array_elements(b.accounts_data) a
        WHERE b.company_id = CAST(:c AS uuid) AND b.id = c.bank_connection_id AND a->>'uid' = c.external_uid LIMIT 1),
      'identityMismatch', EXISTS (SELECT 1 FROM bank_connections b, LATERAL jsonb_array_elements(b.accounts_data) a
        WHERE b.company_id = CAST(:c AS uuid) AND b.id = c.bank_connection_id AND a->>'uid' = c.external_uid
          AND (upper(a->>'currency') IS DISTINCT FROM c.currency OR
            (nullif(a->>'iban', '') IS NOT NULL AND upper(regexp_replace(a->>'iban', '\s', '', 'g'))
              IS DISTINCT FROM upper(regexp_replace(c.iban, '\s', '', 'g'))))),
      'total', (SELECT count(*) FROM transactions t WHERE t.company_id = CAST(:c AS uuid) AND t.cash_account_id = c.id),
      'movable', (SELECT count(*) FILTER (WHERE public.cash_transaction_is_movable(CAST(:c AS uuid), t.id)) FROM transactions t
        WHERE t.company_id = CAST(:c AS uuid) AND t.cash_account_id = c.id),
      'dependencies', to_jsonb("""
  + RETIREMENT_DEPENDENCIES_SQL
  + """)
    )), '[]')
  FROM members c"""
)

_PLAN_SQL = (
  "SELECT EXISTS (SELECT 1 FROM companies WHERE id = CAST(:c AS uuid)) AS found, "
  + _hash(_SNAPSHOT_SQL)
  + " AS fingerprint, ("
  + _GROUPS_SQL
  + ") AS groups, ("
  + _MEMBERS_SQL
  + ") AS members"
)


def _plan_group(group: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
  """One group's report, decided as the SQL loop body did."""
  skip: str | None = None
  retired: list[dict[str, Any]] = []
  keeper: Mapping[str, Any] | None = None
  live: Mapping[str, Any] | None = None
  ledger: str | None = None
  ledgers = list(group["ledgers"])
  posted = list(group["posted"])
  members = [rows[i] for i in group["ids"]]
  if len(posted) > 1:
    skip = "split-ledgers"
  else:
    keeper = rows[group["keeperId"]]
    live_ids = sorted((m["id"] for m in members if m["live"]), key=UUID)
    if len(live_ids) != 1:
      skip = "no-live-row" if not live_ids else "several-live-rows"
    else:
      live = rows[live_ids[0]]
      ledger = live["liveLedger"]
      if live["liveEntries"] != 1 or live["identityMismatch"]:
        skip = "identity-mismatch"
      elif ledger is not None and ledger not in ledgers:
        skip = "routing-outside-group"
  if skip is None and keeper is not None and live is not None:
    changes = live["id"] != keeper["id"] or ledger != keeper["ledger_account"]
    for row in sorted((m for m in members if m["id"] != keeper["id"]), key=lambda m: m["ord"]):
      total, movable = int(row["total"]), int(row["movable"])
      dependencies = row["dependencies"]
      if dependencies:
        skip = "retirement-dependencies"
      if row["bank_connection_id"] is None:
        outcome = "kept-manual"
      elif total > movable:
        outcome = "demoted-to-manual"
      else:
        outcome = "deleted"
      retired.append(
        {
          "id": row["id"],
          "ledger_account": row["ledger_account"],
          "movable": movable,
          "staying": total - movable,
          "dependencies": dependencies,
          "outcome": outcome,
        }
      )
      changes = changes or bool(row["is_primary"]) or movable > 0 or row["bank_connection_id"] is not None
    if skip is None and not changes:
      skip = "already-merged"
  keeper_ledger = keeper["ledger_account"] if keeper is not None else None
  return {
    "physicalKey": group["physicalKey"],
    "ledgers": ledgers,
    "postedLedgers": posted,
    "skipped": skip,
    "keeper": {"id": keeper["id"], "ledger_account": keeper["ledger_account"]} if keeper is not None else None,
    "liveRowId": live["id"] if live is not None else None,
    "accountsDataLedgerFrom": ledger if ledger != keeper_ledger else None,
    "retired": retired,
  }


async def plan_cash_account_twins(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The `plan_cash_account_twins(p_company_id)` RPC: `{companyId, dryRun: True, groups, fingerprint}`. Each group is
  one physical account (IBAN:currency) with several rows: its keeper, its one live provider row, the twins it would
  retire with their outcome, or the reason it is skipped. The fingerprint hashes the identity, configuration and
  reference state the plan depends on. An unknown company is CASH_ACCOUNT_COMPANY_NOT_FOUND (P0002)."""
  c = _canonical(company_id)
  found = (await session.execute(text(_PLAN_SQL), {"c": c})).mappings().one()
  if not found["found"]:
    raise CashAccountRpcError("CASH_ACCOUNT_COMPANY_NOT_FOUND", "P0002")
  rows = {m["id"]: m for m in found["members"]}
  groups = [_plan_group(g, rows) for g in found["groups"]]
  return {"companyId": c, "dryRun": True, "groups": groups, "fingerprint": found["fingerprint"]}


# ── capture / check of the expected state ────────────────────────────────────────────────────────────────────────────


async def _strict_row(session: AsyncSession, company_id: str, row_id: Any) -> dict[str, Any]:
  """`SELECT * INTO STRICT`: exactly one row (P0002 'query returned no rows' otherwise)."""
  found = await _one(
    session, "SELECT id, is_primary FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)", {"c": company_id, "id": row_id}
  )
  if found is None:
    raise CashAccountRpcError("query returned no rows", "P0002")
  return found


_CASH_ROW = f"(to_jsonb(x) - {_CASH_STATE_EXCLUDED})"
# The keeper as the promotion leaves it: the live row's provider binding and identity, the keeper's name first.
_KEEPER_EXPECTED = f"""{_CASH_ROW} || jsonb_build_object('bank_connection_id', l.bank_connection_id,
    'external_uid', l.external_uid, 'currency', upper(l.currency), 'iban', coalesce(l.iban, k.iban),
    'bban', coalesce(nullif(l.bban, ''), k.bban), 'name', coalesce(k.name, l.name),
    'enabled', l.enabled, 'source', 'enable_banking', 'is_primary', k.is_primary OR t.transfer)"""
_PRIMARY_EXPECTED = "CASE WHEN t.transfer THEN false ELSE x.is_primary END"
_MANUAL_EXPECTED = f"{_CASH_ROW} || jsonb_build_object('is_primary', {_PRIMARY_EXPECTED})"
_DEMOTED_EXPECTED = f"{_CASH_ROW} || jsonb_build_object('bank_connection_id', NULL, 'external_uid', NULL, 'is_primary', {_PRIMARY_EXPECTED})"

_CAPTURE_CASH_SQL = f"""
  SELECT x.id::text AS id, CASE
      WHEN x.id = k.id THEN {_hash(_KEEPER_EXPECTED)}
      WHEN x.id::text = ANY(CAST(:deleted AS text[])) THEN NULL
      WHEN x.bank_connection_id IS NULL THEN {_hash(_MANUAL_EXPECTED)}
      ELSE {_hash(_DEMOTED_EXPECTED)}
    END AS hash
  FROM cash_accounts x
  JOIN cash_accounts k ON k.company_id = x.company_id AND k.id = CAST(:keeper AS uuid)
  JOIN cash_accounts l ON l.company_id = x.company_id AND l.id = CAST(:live AS uuid)
  CROSS JOIN LATERAL (SELECT coalesce(bool_or(o.is_primary), false) AS transfer FROM cash_accounts o
    WHERE o.company_id = x.company_id AND o.id = ANY(CAST(:ids AS uuid[])) AND o.id <> k.id) t
  WHERE x.company_id = CAST(:c AS uuid) AND x.id = ANY(CAST(:ids AS uuid[])) ORDER BY x.id"""

# A transaction as the repair leaves it: moved to the keeper when it is movable, else where it is.
_CAPTURE_TX_SQL = f"""
  SELECT t.id::text AS id, x.target::text AS target,
    {_hash("jsonb_set(" + TRANSACTION_STATE_SQL + ", '{row,cash_account_id}', to_jsonb(x.target))")} AS hash
  FROM transactions t
  CROSS JOIN LATERAL (SELECT CASE WHEN t.cash_account_id <> CAST(:keeper AS uuid)
    AND public.cash_transaction_is_movable(CAST(:c AS uuid), t.id) THEN CAST(:keeper AS uuid) ELSE t.cash_account_id END AS target) x
  WHERE t.company_id = CAST(:c AS uuid) AND t.cash_account_id = ANY(CAST(:ids AS uuid[])) ORDER BY t.id"""

# Every journal entry anchoring a captured transaction. The UNION's order was unspecified; the entries come by id
# here. An anchored entry this company does not have hashes as NULL, as cash_repair_journal_state's empty answer did.
_CAPTURE_JOURNALS_SQL = f"""
  SELECT j.id::text AS id, CASE WHEN e.id IS NULL THEN NULL ELSE {_hash(JOURNAL_STATE_SQL)} END AS hash
  FROM (
    SELECT journal_entry_id AS id FROM transactions
      WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:t AS uuid[])) AND journal_entry_id IS NOT NULL
    UNION SELECT journal_entry_id FROM transaction_voucher_links
      WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:t AS uuid[]))
    UNION SELECT journal_entry_id FROM invoice_payments
      WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:t AS uuid[])) AND journal_entry_id IS NOT NULL
    UNION SELECT journal_entry_id FROM supplier_invoice_payments
      WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:t AS uuid[])) AND journal_entry_id IS NOT NULL
  ) j LEFT JOIN journal_entries e ON e.company_id = CAST(:c AS uuid) AND e.id = j.id
  ORDER BY j.id"""


async def capture_cash_twin_expected_state(session: AsyncSession, company_id: UUID | str, groups: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """capture_cash_twin_expected_state(p_company_id, p_groups): before the repair writes, the hash of every touched
  cash account, transaction (with its anchors) and journal entry as the repair must leave it. `{schemaVersion: 1,
  cashAccounts: [{id, deleted, hash}], transactions: [{id, cashAccountId, hash}], journals: [{id, hash}]}`."""
  c = _canonical(company_id)
  cash_proof: list[dict[str, Any]] = []
  tx_proof: list[dict[str, Any]] = []
  tx_ids: list[str] = []
  async with _utc(session):
    for group in groups:
      if group.get("skipped") is not None:
        continue
      keeper = await _strict_row(session, c, _uuid((group.get("keeper") or {}).get("id")))
      live = await _strict_row(session, c, _uuid(group.get("liveRowId")))
      keeper_id, live_id = str(keeper["id"]), str(live["id"])
      retired = [r for r in _array(group.get("retired")) if isinstance(r, Mapping)]
      ids = [i for i in (_uuid(r.get("id")) for r in retired) if i is not None] + [keeper_id]
      deleted = sorted(i for i in {jtext(r.get("id")) for r in retired if jtext(r.get("outcome")) == "deleted"} if i is not None)
      cash = await _all(session, _CAPTURE_CASH_SQL, {"c": c, "keeper": keeper_id, "live": live_id, "ids": ids, "deleted": deleted})
      cash_proof.extend({"id": r["id"], "deleted": r["hash"] is None, "hash": r["hash"]} for r in cash)
      txs = await _all(session, _CAPTURE_TX_SQL, {"c": c, "keeper": keeper_id, "ids": ids})
      tx_proof.extend({"id": r["id"], "cashAccountId": r["target"], "hash": r["hash"]} for r in txs)
      tx_ids.extend(r["id"] for r in txs)
    journals = await _all(session, _CAPTURE_JOURNALS_SQL, {"c": c, "t": tx_ids})
  journal_proof = [{"id": r["id"], "hash": r["hash"]} for r in journals]
  return {"schemaVersion": 1, "cashAccounts": cash_proof, "transactions": tx_proof, "journals": journal_proof}


def _ids_param(name: str) -> str:
  return f"CAST(:{name} AS uuid[])"


def _proof_ids(proof: str, key: str) -> str:
  """The ids of `proof -> key` (a jsonb array of objects) that are uuids, for the statement that reads the receipt
  itself. Malformed ids are refused in Python (`_uuid`, 22P02) from the same receipt."""
  return f"""ARRAY(SELECT CAST(i->>'id' AS uuid) FROM jsonb_array_elements(CASE WHEN jsonb_typeof(({proof})->'{key}') = 'array'
      THEN ({proof})->'{key}' ELSE '[]' END) i WHERE pg_input_is_valid(i->>'id', 'uuid'))"""


def _check_columns(cash_ids: str, tx_ids: str, journal_ids: str) -> str:
  """The current hashes check_cash_twin_expected_state compares, as three jsonb columns of one statement: `cash`
  {id: hash}, `txs` {id: [cash_account_id, hash]} and `journals` {id: hash}."""
  return f"""(SELECT coalesce(jsonb_object_agg(c.id::text, {_hash(f"to_jsonb(c) - {_CASH_STATE_EXCLUDED}")}), '{{}}') FROM cash_accounts c
      WHERE c.company_id = CAST(:c AS uuid) AND c.id = ANY({cash_ids})) AS cash,
    (SELECT coalesce(jsonb_object_agg(t.id::text, jsonb_build_array(t.cash_account_id, {_hash(TRANSACTION_STATE_SQL)})), '{{}}') FROM transactions t
      WHERE t.company_id = CAST(:c AS uuid) AND t.id = ANY({tx_ids})) AS txs,
    (SELECT coalesce(jsonb_object_agg(e.id::text, {_hash(JOURNAL_STATE_SQL)}), '{{}}') FROM journal_entries e
      WHERE e.company_id = CAST(:c AS uuid) AND e.id = ANY({journal_ids})) AS journals"""


type _ProofItems = tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[Mapping[str, Any]]]


def _proof_items(proof: Any) -> _ProofItems | None:
  """The proof's cash account, transaction and journal items, or None for a proof of another shape."""
  p = proof if isinstance(proof, Mapping) else {}
  if (
    jtext(p.get("schemaVersion")) != "1"
    or not isinstance(p.get("cashAccounts"), list)
    or not isinstance(p.get("transactions"), list)
    or not isinstance(p.get("journals"), list)
  ):
    return None
  cash, txs, journals = ([i if isinstance(i, Mapping) else {} for i in p[k]] for k in ("cashAccounts", "transactions", "journals"))
  return cash, txs, journals


def _compare(items: _ProofItems, current: Mapping[str, Any]) -> dict[str, Any]:
  """check_cash_twin_expected_state's comparison of the proof items with the current hashes (`_check_columns`)."""
  cash_items, tx_items, journal_items = items
  cash, txs, journals = current["cash"], current["txs"], current["journals"]
  issues: list[dict[str, Any]] = []
  for item in cash_items:
    item_id = _uuid(item.get("id"))
    present = item_id is not None and item_id in cash
    if jbool(item.get("deleted")):
      if present:
        issues.append({"kind": "retired-account-present", "id": jtext(item.get("id"))})
    elif not present or cash[item_id] != jtext(item.get("hash")):
      issues.append({"kind": "cash-account-changed", "id": jtext(item.get("id"))})
  for item in tx_items:
    item_id = _uuid(item.get("id"))
    found = txs.get(item_id) if item_id is not None else None
    if found is None or found[1] != jtext(item.get("hash")):
      issues.append(
        {
          "kind": "transaction-or-anchor-changed",
          "id": jtext(item.get("id")),
          "expectedCashAccountId": jtext(item.get("cashAccountId")),
          "currentCashAccountId": found[0] if found is not None else None,
        }
      )
  for item in journal_items:
    item_id = _uuid(item.get("id"))
    current_hash = journals.get(item_id) if item_id is not None else None
    if current_hash is None or current_hash != jtext(item.get("hash")):
      issues.append({"kind": "journal-changed", "id": jtext(item.get("id"))})
  return {
    "status": "consistent" if not issues else "changed",
    "issues": issues,
    "cashAccountsChecked": len(cash_items),
    "transactionsChecked": len(tx_items),
    "journalsChecked": len(journal_items),
  }


async def check_cash_twin_expected_state(session: AsyncSession, company_id: UUID | str, proof: Any) -> dict[str, Any]:
  """check_cash_twin_expected_state(p_company_id, p_proof): compare a captured proof with the current rows, read in
  one statement (one snapshot, as the STABLE function read). `{status: 'consistent' | 'changed', issues,
  cashAccountsChecked, transactionsChecked, journalsChecked}`, or `{status: 'insufficient-evidence', issues: []}` for a
  proof of another shape."""
  c = _canonical(company_id)
  items = _proof_items(proof)
  if items is None:
    return {"status": "insufficient-evidence", "issues": []}
  cash_ids, tx_ids, journal_ids = ([i for i in (_uuid(item.get("id")) for item in part) if i is not None] for part in items)
  async with _utc(session):
    current = await _one(
      session,
      "SELECT " + _check_columns(_ids_param("cash_ids"), _ids_param("tx_ids"), _ids_param("journal_ids")),
      {"c": c, "cash_ids": cash_ids, "tx_ids": tx_ids, "journal_ids": journal_ids},
    )
  assert current is not None
  return _compare(items, current)


# ── heal_cash_account_twins ──────────────────────────────────────────────────────────────────────────────────────────


async def heal_cash_account_twins(
  session: AsyncSession, company_id: UUID | str, expected_fingerprint: str | None, operation_id: UUID | str | None, actor: Any
) -> dict[str, Any]:
  """The `heal_cash_account_twins(p_company_id, p_expected_fingerprint, p_operation_id, p_actor)` RPC, in the caller's
  transaction: merges every eligible group of the plan the operator reviewed (its fingerprint), or refuses with
  CASH_ACCOUNT_PLAN_CHANGED (PT409) before writing. Each group goes through promote_psd2_cash_account; the result is
  checked against the expected state captured first (CASH_ACCOUNT_HEAL_VERIFICATION_FAILED, 23514) and recorded as
  one immutable CashAccountTwinsMerged processing_history row whose event id is the operation id. A retry with the
  same operation, fingerprint and actor answers that receipt; any other reuse is CASH_ACCOUNT_OPERATION_ID_CONFLICT
  (23505).

  It runs in a savepoint: a refusal after a group was merged leaves nothing written, as the failed statement did."""
  async with session.begin_nested():
    return await _heal(session, company_id, expected_fingerprint, operation_id, actor)


async def _heal(session: AsyncSession, company_id: UUID | str, expected_fingerprint: str | None, operation_id: UUID | str | None, actor: Any) -> dict[str, Any]:
  # The parameters are uuids before the body runs: malformed text is 22P02 ahead of the input check.
  c = _canonical(company_id)
  operation = _canonical(operation_id)
  if (
    operation_id is None
    or expected_fingerprint is None
    or not _FINGERPRINT.fullmatch(expected_fingerprint)
    or not isinstance(actor, Mapping)
    or jtext(actor.get("type")) is None
    or jtext(actor.get("type")) not in _ACTOR_TYPES
  ):
    raise CashAccountRpcError("CASH_ACCOUNT_HEAL_INVALID_INPUT", "22023")
  actor_json = json.dumps(actor)
  if await _one(session, "SELECT 1 AS x FROM companies WHERE id = CAST(:c AS uuid) FOR NO KEY UPDATE", {"c": c}) is None:
    raise CashAccountRpcError("CASH_ACCOUNT_COMPANY_NOT_FOUND", "P0002")
  prior = await _one(
    session,
    """SELECT company_id::text AS company_id, event_type, payload->>'plan_fingerprint' AS plan_fingerprint, payload->>'phase' AS phase,
         actor IS DISTINCT FROM CAST(:a AS jsonb) AS actor_differs, payload->'result' AS result
       FROM processing_history WHERE event_id = CAST(:op AS uuid)""",
    {"op": operation, "a": actor_json},
  )
  if prior is not None:
    if (
      prior["company_id"] != c
      or prior["event_type"] != "CashAccountTwinsMerged"
      or prior["plan_fingerprint"] != expected_fingerprint
      or prior["phase"] != "completed"
      or prior["actor_differs"]
    ):
      raise CashAccountRpcError("CASH_ACCOUNT_OPERATION_ID_CONFLICT", "23505")
    return prior["result"]
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = CAST(:c AS uuid) ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM transactions WHERE company_id = CAST(:c AS uuid) AND cash_account_id IS NOT NULL ORDER BY id FOR UPDATE"), {"c": c})
  plan = await plan_cash_account_twins(session, c)
  if plan["fingerprint"] != expected_fingerprint:
    raise CashAccountRpcError("CASH_ACCOUNT_PLAN_CHANGED: nothing written, review the new dry run", "PT409")
  expected_state = await capture_cash_twin_expected_state(session, c, plan["groups"])
  for group in plan["groups"]:
    if group["skipped"] is not None:
      continue
    source = await _one(
      session,
      """SELECT l.bank_connection_id::text AS bank_connection_id, l.external_uid, l.currency, k.ledger_account, l.iban, l.bban,
           coalesce(k.name, l.name) AS name, l.enabled, k.id::text AS keeper_id, b.session_id,
           l.balance::text AS balance, l.available_balance::text AS available_balance,
           to_jsonb(l.balance_updated_at) #>> '{}' AS balance_updated_at
         FROM (SELECT 1) one
         LEFT JOIN cash_accounts l ON l.company_id = CAST(:c AS uuid) AND l.id = CAST(:live AS uuid)
         LEFT JOIN cash_accounts k ON k.company_id = CAST(:c AS uuid) AND k.id = CAST(:keeper AS uuid)
         LEFT JOIN bank_connections b ON b.company_id = CAST(:c AS uuid) AND b.id = l.bank_connection_id""",
      {"c": c, "live": group["liveRowId"], "keeper": group["keeper"]["id"]},
    )
    assert source is not None
    payload = {
      "bank_connection_id": source["bank_connection_id"],
      "external_uid": source["external_uid"],
      "currency": source["currency"],
      "ledger_account": source["ledger_account"],
      "iban": source["iban"],
      "bban": source["bban"],
      "name": source["name"],
      "enabled": source["enabled"],
      "reuse_cash_account_id": source["keeper_id"],
      "expected_session_id": source["session_id"],
      "balance": source["balance"],
      "available_balance": source["available_balance"],
      "balance_updated_at": source["balance_updated_at"],
    }
    await psd2.promote_psd2_cash_account(session, c, payload, [r["id"] for r in group["retired"]])
  verification = await check_cash_twin_expected_state(session, c, expected_state)
  if verification["status"] != "consistent":
    raise CashAccountRpcError("CASH_ACCOUNT_HEAL_VERIFICATION_FAILED", "23514", detail=json.dumps(verification))
  # A receipt contains IDs and ledger identifiers, never an IBAN. It remains discoverable by operation ID after the
  # final twin is gone.
  receipt_groups = [{k: v for k, v in g.items() if k != "physicalKey"} for g in plan["groups"]]
  result = {
    "companyId": plan["companyId"],
    "fingerprint": plan["fingerprint"],
    "dryRun": False,
    "groups": receipt_groups,
    "operationId": operation,
    "verification": verification,
  }
  await session.execute(
    text("""INSERT INTO processing_history(event_id, company_id, correlation_id, aggregate_type, aggregate_id,
              event_type, payload, payload_schema_version, actor, occurred_at)
            VALUES (CAST(:op AS uuid), CAST(:c AS uuid), CAST(:op AS uuid), 'System', CAST(:c AS uuid), 'CashAccountTwinsMerged',
              CAST(:payload AS jsonb), 3, CAST(:a AS jsonb), clock_timestamp())"""),
    {
      "op": operation,
      "c": c,
      "a": actor_json,
      "payload": json.dumps({"phase": "completed", "plan_fingerprint": expected_fingerprint, "result": result, "verification": expected_state}),
    },
  )
  return result


# ── verify_cash_account_twin_repair ──────────────────────────────────────────────────────────────────────────────────

# inspect_cash_account_routing's issue rows, unordered and unfiltered (`kind` NULL is no issue); `conn, part, ord_text,
# ord_id` is its order.
_ROUTING_ROWS = r"""
    SELECT b.id AS conn, 0 AS part, e.a->>'uid' AS ord_text, NULL::uuid AS ord_id,
      CASE
        WHEN b.session_id IS NULL THEN 'missing-session'
        WHEN e.a->>'uid' IS NULL OR (SELECT count(*) FROM jsonb_array_elements(b.accounts_data) x WHERE x->>'uid' = e.a->>'uid') <> 1 THEN 'ambiguous-uid'
        WHEN c.id IS NULL THEN 'missing-cash-account'
        WHEN NOT c.enabled THEN 'disabled-cash-account'
        WHEN upper(e.a->>'currency') IS DISTINCT FROM c.currency THEN 'currency-mismatch'
        WHEN e.a->>'ledger_account' IS DISTINCT FROM c.ledger_account THEN 'ledger-mismatch'
        WHEN nullif(e.a->>'iban', '') IS NOT NULL AND
          nullif(upper(regexp_replace(e.a->>'iban', '\s', '', 'g')), '') IS DISTINCT FROM
          nullif(upper(regexp_replace(c.iban, '\s', '', 'g')), '') THEN 'identity-mismatch'
      END AS kind,
      b.id::text AS connection_id, c.id::text AS cash_account_id,
      encode(sha256(convert_to((to_jsonb(e.a->>'uid'))::text, 'UTF8')), 'hex') AS uid_hash
    FROM bank_connections b
    CROSS JOIN LATERAL (SELECT a FROM jsonb_array_elements(b.accounts_data) a WHERE coalesce((a->>'enabled')::boolean, true)) e
    LEFT JOIN LATERAL (SELECT * FROM cash_accounts c WHERE c.company_id = CAST(:c AS uuid)
      AND c.bank_connection_id = b.id AND c.external_uid = e.a->>'uid' LIMIT 1) c ON true
    WHERE b.company_id = CAST(:c AS uuid) AND b.status IN ('active','error') AND b.superseded_by IS NULL
    UNION ALL
    SELECT b.id, 1, NULL, c.id, 'cash-account-not-selected', b.id::text, c.id::text,
      encode(sha256(convert_to((to_jsonb(c.external_uid))::text, 'UTF8')), 'hex')
    FROM bank_connections b JOIN cash_accounts c ON c.company_id = CAST(:c AS uuid) AND c.bank_connection_id = b.id AND c.enabled
    WHERE b.company_id = CAST(:c AS uuid) AND b.status IN ('active','error') AND b.superseded_by IS NULL
      AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(b.accounts_data) a
        WHERE a->>'uid' = c.external_uid AND coalesce((a->>'enabled')::boolean, true))"""

# The routing issues as one jsonb array `[{kind, connectionId, cashAccountId, uidHash}]` in the function's order.
_ROUTING_JSON = f"""(SELECT coalesce(jsonb_agg(jsonb_build_object('kind', kind, 'connectionId', connection_id,
      'cashAccountId', cash_account_id, 'uidHash', uid_hash) ORDER BY conn, part, ord_text, ord_id), '[]')
    FROM ({_ROUTING_ROWS}) issues WHERE kind IS NOT NULL)"""


async def inspect_cash_account_routing(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """inspect_cash_account_routing(p_company_id): every enabled provider account of an active (or erroring) connection
  that does not route to exactly its own enabled cash account with the same currency, ledger and IBAN, and every
  enabled cash account its connection no longer selects. `[{kind, connectionId, cashAccountId, uidHash}]`; the uid
  is only ever a hash."""
  return list((await session.execute(text(f"SELECT {_ROUTING_JSON}"), {"c": _canonical(company_id)})).scalar_one())


# The receipt's kept accounts on a connection that is no longer active (or superseded) or has no session, in receipt
# order, with the function's `v_kind` CASE (a NULL status is neither NOT IN nor IN, so it gives 'missing-session').
_AFFECTED_JSON = """(SELECT coalesce(jsonb_agg(jsonb_build_object(
      'kind', CASE WHEN b.status NOT IN ('active','error') OR b.superseded_by IS NOT NULL THEN 'inactive-connection' ELSE 'missing-session' END,
      'connectionId', c.bank_connection_id, 'cashAccountId', c.id,
      'uidHash', encode(sha256(convert_to((to_jsonb(c.external_uid))::text, 'UTF8')), 'hex')) ORDER BY expected.n), '[]')
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(r.proof->'cashAccounts') = 'array' THEN r.proof->'cashAccounts' ELSE '[]' END)
      WITH ORDINALITY expected(item, n)
    JOIN cash_accounts c ON c.company_id = CAST(:c AS uuid)
      AND c.id = CASE WHEN pg_input_is_valid(expected.item->>'id', 'uuid') THEN CAST(expected.item->>'id' AS uuid) END
    JOIN bank_connections b ON b.id = c.bank_connection_id AND b.company_id = CAST(:c AS uuid)
    WHERE b.status NOT IN ('active','error') OR b.superseded_by IS NOT NULL OR b.session_id IS NULL)"""

# Everything verify reads, in one statement: the receipt, the current hashes of its proof's rows, the company's routing
# issues and the kept accounts on unusable connections. The STABLE function saw one snapshot; so does this.
_VERIFY_SQL = f"""
  WITH r AS (SELECT payload, payload->'verification' AS proof FROM processing_history
    WHERE company_id = CAST(:c AS uuid) AND event_id = CAST(:op AS uuid) AND event_type = 'CashAccountTwinsMerged' LIMIT 1)
  SELECT r.payload, {_check_columns(_proof_ids("r.proof", "cashAccounts"), _proof_ids("r.proof", "transactions"), _proof_ids("r.proof", "journals"))},
    {_ROUTING_JSON} AS routing, {_AFFECTED_JSON} AS affected
  FROM r"""


async def verify_cash_account_twin_repair(session: AsyncSession, company_id: UUID | str, operation_id: UUID | str) -> dict[str, Any]:
  """The `verify_cash_account_twin_repair(p_company_id, p_operation_id)` RPC: the receipt's expected state checked
  against the current rows, plus the company's routing issues and any kept account left on an inactive connection or
  without a session. `status` is 'insufficient-evidence' for a receipt that is not a completed one with a proof,
  'changed' for any issue, else 'consistent'. An unknown receipt (in this company) is CASH_ACCOUNT_RECEIPT_NOT_FOUND
  (P0002).

  All of it is read by one statement (`_VERIFY_SQL`), so a writer committing meanwhile cannot mix states into the
  report. `verifiedAt` is the statement_timestamp() of the statement just before it, printed in the caller's TimeZone
  (the hashes are printed in UTC, as the helpers' `SET "TimeZone"` did)."""
  c = _canonical(company_id)
  operation = _canonical(operation_id)
  verified_at = (await session.execute(text("SELECT to_jsonb(statement_timestamp()) #>> '{}'"))).scalar_one()
  async with _utc(session):
    found = await _one(session, _VERIFY_SQL, {"c": c, "op": operation})
  if found is None:
    raise CashAccountRpcError("CASH_ACCOUNT_RECEIPT_NOT_FOUND", "P0002")
  payload = found["payload"] if isinstance(found["payload"], Mapping) else {}
  items = _proof_items(payload.get("verification"))
  check = {"status": "insufficient-evidence", "issues": []} if items is None else _compare(items, found)
  routing: list[dict[str, Any]] = list(found["routing"])
  # The company scan checks active routes. A receipt also expects its kept accounts to have usable connections,
  # including accounts disabled at repair.
  if check["status"] != "insufficient-evidence":
    for row in found["affected"]:
      if not any(r["cashAccountId"] == row["cashAccountId"] and r["kind"] == row["kind"] for r in routing):
        routing.append(row)
  phase = jtext(payload.get("phase"))
  if phase != "completed" or check["status"] == "insufficient-evidence":
    status = "insufficient-evidence"
  elif check["status"] == "changed" or routing:
    status = "changed"
  else:
    status = "consistent"
  return {
    **check,
    "companyId": c,
    "operationId": operation,
    "receiptPhase": phase,
    "routingIssues": routing,
    "verifiedAt": verified_at,
    "status": status,
  }
