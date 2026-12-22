# ruff: noqa: E501 (the ported SQL keeps its statements on single lines)
"""The party decision RPCs (db_objects parties/python_service), ported from their plpgsql bodies:
decide_parties, undo_party_decisions, merge_parties, undo_party_merge, promote_parties, undo_party_promotions and
record_party_facts.

Each runs whole in a savepoint, as the RPC ran as one statement: a RAISE becomes RpcError (message and SQLSTATE, as
PostgREST's error carried them) and the caller's transaction goes on. The SQL's `auth.uid() <> p_user_id` guard reads
the session's acting user (api.common.db context); a session without one is the trusted service path.
"""

import functools
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context

__all__ = [
  "RpcError",
  "apply_party_suggestions",
  "as_rpc",
  "canonical_party_id",
  "decide_parties",
  "merge_parties",
  "promote_parties",
  "record_party_facts",
  "undo_party_decisions",
  "undo_party_merge",
  "undo_party_promotions",
]


class RpcError(Exception):
  """A RAISE EXCEPTION of a ported function: its message and SQLSTATE (PostgREST's error.message / error.code)."""

  def __init__(self, message: str, code: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code


def as_rpc[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
  @functools.wraps(fn)
  async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
    session = args[0]
    assert isinstance(session, AsyncSession)
    try:
      async with session.begin_nested():
        return await fn(*args, **kwargs)
    except DBAPIError as e:
      raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e

  return wrapper


def _guard_caller(session: AsyncSession, name: str, user_id: UUID | str) -> None:
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None and str(ctx.user_id) != str(user_id):
    raise RpcError(f"{name}: p_user_id must be the caller", "42501")


async def _caller_sees(session: AsyncSession, company_id: UUID | str) -> bool:
  """Accounted ran these RPCs as the caller under RLS: a signed-in user who is not a member of the company saw none of
  its rows (updates matched nothing, lookups found nothing, inserts were refused). A session without an acting user
  is the trusted service path and sees everything."""
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return True
  member = await session.execute(
    text("SELECT 1 FROM company_members WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND user_id = CAST(CAST(:u AS text) AS uuid)"),
    {"c": str(company_id), "u": str(ctx.user_id)},
  )
  return member.first() is not None


def _ids(values: Sequence[UUID | str]) -> list[str]:
  return [str(v) for v in values]


@as_rpc
async def decide_parties(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, party_ids: Sequence[UUID | str], kind: str, note: str | None = None
) -> int:
  """Bulk confirm or dismiss suggested parties; one party_decisions row per party that changed. Dismiss is the
  queue's "not a party" answer and only touches live suggested rows."""
  _guard_caller(session, "decide_parties", user_id)
  if not await _caller_sees(session, company_id):
    return 0
  if kind not in ("confirm", "dismiss"):
    raise RpcError(f"decide_parties: kind must be confirm or dismiss, got {kind}", "22023")
  params = {"c": str(company_id), "u": str(user_id), "ids": _ids(party_ids), "note": note}
  if kind == "confirm":
    sql = """
      WITH target AS (
        SELECT p.id, p.suggested_reason
        FROM parties p
        WHERE p.company_id = CAST(:c AS uuid) AND p.id = ANY(CAST(:ids AS text[])::uuid[]) AND p.merged_into IS NULL
          AND (p.status <> 'confirmed' OR p.archived_at IS NOT NULL)
        FOR UPDATE
      ), changed AS (
        UPDATE parties p
        SET status = 'confirmed', suggested_reason = NULL, archived_at = NULL
        FROM target t
        WHERE p.id = t.id
        RETURNING p.id, t.suggested_reason AS old_reason
      ), logged AS (
        INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
        SELECT c.id, CAST(:c AS uuid), CAST(:u AS uuid), 'confirm',
               jsonb_build_object('status', 'suggested', 'suggested_reason', c.old_reason),
               jsonb_build_object('status', 'confirmed'), CAST(:note AS text)
        FROM changed c
        RETURNING 1
      )
      SELECT count(*) FROM logged
    """
  else:
    sql = """
      WITH changed AS (
        UPDATE parties p
        SET archived_at = now()
        WHERE p.company_id = CAST(:c AS uuid) AND p.id = ANY(CAST(:ids AS text[])::uuid[]) AND p.merged_into IS NULL
          AND p.status = 'suggested' AND p.archived_at IS NULL
        RETURNING p.id, p.status
      ), logged AS (
        INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
        SELECT c.id, CAST(:c AS uuid), CAST(:u AS uuid), 'dismiss',
               jsonb_build_object('status', c.status, 'archived', false), jsonb_build_object('status', c.status, 'archived', true),
               CAST(:note AS text)
        FROM changed c
        RETURNING 1
      )
      SELECT count(*) FROM logged
    """
  return int((await session.execute(text(sql), params)).scalar_one())


@as_rpc
async def undo_party_decisions(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, party_ids: Sequence[UUID | str]) -> int:
  """Reverse the latest confirm or dismiss per party (30 days), unless a later decision of any kind followed it."""
  _guard_caller(session, "undo_party_decisions", user_id)
  if not await _caller_sees(session, company_id):
    return 0
  sql = """
    WITH latest AS (
      SELECT DISTINCT ON (d.party_id) d.id, d.party_id, d.kind, d.before, d.created_at
      FROM party_decisions d
      WHERE d.company_id = CAST(:c AS uuid) AND d.party_id = ANY(CAST(:ids AS text[])::uuid[])
      ORDER BY d.party_id, d.created_at DESC, d.id DESC
    ),
    eligible AS (
      SELECT l.* FROM latest l
      WHERE l.kind IN ('confirm', 'dismiss') AND l.created_at >= now() - interval '30 days'
    ),
    reverted AS (
      UPDATE parties p
      SET status = CASE WHEN e.kind = 'confirm' THEN 'suggested' ELSE p.status END,
          suggested_reason = CASE WHEN e.kind = 'confirm' THEN e.before->'suggested_reason' ELSE p.suggested_reason END,
          archived_at = CASE WHEN e.kind = 'dismiss' THEN NULL ELSE p.archived_at END
      FROM eligible e
      WHERE p.id = e.party_id AND p.company_id = CAST(:c AS uuid) AND p.merged_into IS NULL
      RETURNING p.id, e.id AS decision_id, e.kind
    ),
    logged AS (
      INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
      SELECT r.id, CAST(:c AS uuid), CAST(:u AS uuid), 'undo',
             jsonb_build_object('decision_id', r.decision_id, 'kind', r.kind),
             jsonb_build_object('status', 'suggested', 'archived', false),
             'undo ' || r.kind
      FROM reverted r
      RETURNING 1
    )
    SELECT count(*) FROM logged
  """
  return int((await session.execute(text(sql), {"c": str(company_id), "u": str(user_id), "ids": _ids(party_ids)})).scalar_one())


@as_rpc
async def merge_parties(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, survivor: UUID | str, merged: Sequence[UUID | str], note: str | None = None
) -> str:
  """Soft-merge live parties into a survivor: the merged rows point at it and are archived, the survivor takes the
  union of their alias keys and the first org number. Returns the 'merge' decision id (undo_party_merge)."""
  _guard_caller(session, "merge_parties", user_id)
  if not await _caller_sees(session, company_id):
    raise RpcError("merge_parties: survivor is not a live party of this company", "23503")
  c = str(company_id)
  v_survivor = (
    (
      await session.execute(
        text("SELECT * FROM parties WHERE id = CAST(:s AS uuid) AND company_id = CAST(:c AS uuid) AND merged_into IS NULL FOR UPDATE"),
        {"s": str(survivor), "c": c},
      )
    )
    .mappings()
    .first()
  )
  if v_survivor is None:
    raise RpcError("merge_parties: survivor is not a live party of this company", "23503")

  # Only live parties of this company, never the survivor, each once.
  check = (
    await session.execute(
      text("""
        SELECT
          (SELECT coalesce(array_agg(p.id::text ORDER BY p.created_at, p.id), '{}') FROM parties p
           WHERE p.company_id = CAST(:c AS uuid) AND p.id = ANY(CAST(:m AS text[])::uuid[]) AND p.id <> CAST(:s AS uuid)
             AND p.merged_into IS NULL) AS ids,
          (SELECT count(DISTINCT x) FROM unnest(CAST(:m AS text[])::uuid[]) AS x WHERE x <> CAST(:s AS uuid)) AS wanted
      """),
      {"c": c, "m": _ids(merged), "s": str(survivor)},
    )
  ).one()
  v_ids: list[str] = list(check.ids)
  if len(v_ids) != check.wanted:
    raise RpcError("merge_parties: every merged id must be a live party of this company", "23503")
  if not v_ids:
    raise RpcError("merge_parties: nothing to merge", "22023")

  params = {"c": c, "s": str(survivor), "ids": v_ids, "u": str(user_id), "note": note}
  await session.execute(text("SELECT 1 FROM parties WHERE id = ANY(CAST(:ids AS text[])::uuid[]) FOR UPDATE"), params)
  decision = (
    await session.execute(
      text("""
        WITH sv AS (
          SELECT * FROM parties WHERE id = CAST(:s AS uuid)
        ), merged AS (
          SELECT ARRAY(SELECT DISTINCT x FROM (
                   SELECT unnest((SELECT alias_keys FROM sv)) AS x
                   UNION ALL
                   SELECT unnest(p.alias_keys) FROM parties p WHERE p.id = ANY(CAST(:ids AS text[])::uuid[])
                 ) a) AS alias,
                 coalesce((SELECT org_number FROM sv), (
                   SELECT p.org_number FROM parties p
                   WHERE p.id = ANY(CAST(:ids AS text[])::uuid[]) AND p.org_number IS NOT NULL
                   ORDER BY p.created_at, p.id LIMIT 1)) AS org,
                 jsonb_build_object(
                   'survivor', (SELECT jsonb_build_object('id', id, 'alias_keys', to_jsonb(alias_keys), 'org_number', org_number) FROM sv),
                   'merged', (SELECT jsonb_agg(jsonb_build_object('id', p.id, 'display_name', p.display_name, 'status', p.status, 'archived_at', p.archived_at)
                                               ORDER BY p.created_at, p.id)
                              FROM parties p WHERE p.id = ANY(CAST(:ids AS text[])::uuid[]))
                 ) AS before
        )
        SELECT alias, org, before FROM merged
      """),
      params,
    )
  ).one()
  await session.execute(
    text("UPDATE parties SET merged_into = CAST(:s AS uuid), archived_at = coalesce(archived_at, now()) WHERE id = ANY(CAST(:ids AS text[])::uuid[])"), params
  )
  await session.execute(
    text("UPDATE parties SET alias_keys = CAST(:alias AS text[]), org_number = :org WHERE id = CAST(:s AS uuid)"),
    {**params, "alias": list(decision.alias), "org": decision.org},
  )
  decision_id = (
    await session.execute(
      text("""
        INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
        VALUES (CAST(:s AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), 'merge', CAST(:before AS jsonb),
                jsonb_build_object('survivor', jsonb_build_object('id', CAST(:s AS uuid), 'alias_keys', to_jsonb(CAST(:alias AS text[])), 'org_number', CAST(:org AS text)),
                                   'merged', to_jsonb(CAST(:ids AS text[])::uuid[])),
                CAST(:note AS text))
        RETURNING id
      """),
      {**params, "before": json.dumps(decision.before), "alias": list(decision.alias), "org": decision.org},
    )
  ).scalar_one()
  return str(decision_id)


@as_rpc
async def undo_party_merge(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, decision_id: UUID | str) -> int:
  """Restore the parties one merge decision folded, within 30 days; a 'split' decision records the undo."""
  _guard_caller(session, "undo_party_merge", user_id)
  if not await _caller_sees(session, company_id):
    raise RpcError(f"undo_party_merge: no merge decision {decision_id} in this company", "23503")
  c = str(company_id)
  d = (
    (
      await session.execute(
        text("""
          SELECT *, created_at < now() - interval '30 days' AS expired FROM party_decisions
          WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid) AND kind = 'merge' FOR UPDATE
        """),
        {"d": str(decision_id), "c": c},
      )
    )
    .mappings()
    .first()
  )
  if d is None:
    raise RpcError(f"undo_party_merge: no merge decision {decision_id} in this company", "23503")
  if d["expired"]:
    raise RpcError("undo_party_merge: the 30-day undo window has passed", "22023")
  undone = (
    await session.execute(
      text("SELECT 1 FROM party_decisions u WHERE u.company_id = CAST(:c AS uuid) AND u.kind = 'split' AND u.before->>'decision_id' = :d LIMIT 1"),
      {"c": c, "d": str(d["id"])},
    )
  ).first()
  if undone is not None:
    raise RpcError(f"undo_party_merge: merge {decision_id} is already undone", "22023")

  params = {"c": c, "d": str(d["id"]), "survivor": str(d["party_id"]), "u": str(user_id)}
  # Survivor first: it may carry an org number copied from a merged row, and that row cannot become live again while
  # the survivor still holds it.
  await session.execute(
    text("""
      UPDATE parties
      SET alias_keys = ARRAY(SELECT jsonb_array_elements_text(d.before->'survivor'->'alias_keys')),
          org_number = nullif(d.before->'survivor'->>'org_number', '')
      FROM party_decisions d
      WHERE d.id = CAST(:d AS uuid) AND parties.id = CAST(:survivor AS uuid) AND parties.company_id = CAST(:c AS uuid)
    """),
    params,
  )
  # Only rows still merged into this survivor come back; a party merged onward since belongs to a later decision.
  row = (
    await session.execute(
      text("""
        WITH d AS (
          SELECT before, after FROM party_decisions WHERE id = CAST(:d AS uuid)
        ), ids AS (
          SELECT ARRAY(SELECT (x)::uuid FROM jsonb_array_elements_text((SELECT after FROM d)->'merged') AS x) AS v
        ), restored AS (
          UPDATE parties p
          SET merged_into = NULL,
              archived_at = (SELECT nullif(m->>'archived_at', '')::timestamptz
                             FROM jsonb_array_elements((SELECT before FROM d)->'merged') m WHERE (m->>'id')::uuid = p.id)
          WHERE p.id = ANY(CAST((SELECT v FROM ids) AS uuid[])) AND p.company_id = CAST(:c AS uuid) AND p.merged_into = CAST(:survivor AS uuid)
          RETURNING p.id
        )
        SELECT (SELECT count(*) FROM restored) AS restored, (SELECT v FROM ids) AS ids
      """),
      params,
    )
  ).one()
  restored = int(row.restored)
  await session.execute(
    text("""
      INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
      VALUES (CAST(:survivor AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), 'split',
              jsonb_build_object('decision_id', CAST(:d AS uuid), 'merged', to_jsonb(CAST(:ids AS uuid[]))),
              jsonb_build_object('restored', CAST(:restored AS integer)),
              'undo merge')
    """),
    {**params, "ids": [str(i) for i in row.ids], "restored": restored},
  )
  return restored


def _format_bankgiro(value: str | None) -> str | None:
  # length IN (7, 8): left(v, len - 4) || '-' || right(v, 4)
  if value is None:
    return None
  return f"{value[:-4]}-{value[-4:]}" if len(value) in (7, 8) else value


def _format_plusgiro(value: str | None) -> str | None:
  if value is None:
    return None
  return f"{value[:-1]}-{value[-1:]}" if len(value) >= 2 else value


@as_rpc
async def promote_parties(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, items: Any) -> dict[str, int]:
  """Confirm suggestions into roles: each item {party_id, roles} becomes a supplier and/or customer row filled from
  the party's facts (unless one already points at it), and the party is confirmed. Undo via undo_party_promotions."""
  _guard_caller(session, "promote_parties", user_id)
  if not isinstance(items, list):
    raise RpcError("promote_parties: p_items must be a JSON array", "22023")
  c = str(company_id)
  u = str(user_id)
  counts = {"parties": 0, "suppliers": 0, "customers": 0}
  sees = await _caller_sees(session, company_id)

  for item in items:
    raw_roles = item.get("roles") if isinstance(item, dict) else None
    roles_source = raw_roles if raw_roles is not None else []
    # jsonb_array_elements_text on a non-array raises, as the RPC did.
    if not isinstance(roles_source, list):
      raise RpcError("cannot extract elements from an object" if isinstance(roles_source, dict) else "cannot extract elements from a scalar", "22023")
    roles = sorted({r for r in (_jsonb_text(r) for r in roles_source) if r in ("supplier", "customer")})
    if not roles:
      raise RpcError("promote_parties: every item needs at least one of supplier, customer", "22023")

    party_ref = _jsonb_text(item.get("party_id")) if isinstance(item, dict) else None
    party = (
      (
        await session.execute(
          text("""
            SELECT * FROM parties
            WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid) AND merged_into IS NULL AND archived_at IS NULL
            FOR UPDATE
          """),
          {"p": party_ref, "c": c},
        )
      )
      .mappings()
      .first()
    )
    if party is None or not sees:
      raise RpcError(f"promote_parties: party {party_ref if party_ref is not None else '<NULL>'} is not a live party of this company", "23503")

    created: list[str] = []
    ref = {"c": c, "p": str(party["id"])}
    supplier_id = (
      await session.execute(
        text(
          "SELECT s.id FROM suppliers s WHERE s.company_id = CAST(:c AS uuid) AND s.party_id = CAST(:p AS uuid) AND s.archived_at IS NULL ORDER BY s.created_at LIMIT 1"
        ),
        ref,
      )
    ).scalar_one_or_none()
    customer_id = (
      await session.execute(
        text(
          "SELECT c.id FROM customers c WHERE c.company_id = CAST(:c AS uuid) AND c.party_id = CAST(:p AS uuid) AND c.archived_at IS NULL ORDER BY c.created_at LIMIT 1"
        ),
        ref,
      )
    ).scalar_one_or_none()

    # Identities are stored as digits; the supplier form writes them the way they are printed.
    bankgiro = _format_bankgiro(
      (
        await session.execute(
          text(
            "SELECT i.value FROM party_identities i WHERE i.party_id = CAST(:p AS uuid) AND i.scheme = 'bankgiro' ORDER BY i.seen_count DESC, i.last_seen DESC NULLS LAST LIMIT 1"
          ),
          ref,
        )
      ).scalar_one_or_none()
    )
    plusgiro = _format_plusgiro(
      (
        await session.execute(
          text(
            "SELECT i.value FROM party_identities i WHERE i.party_id = CAST(:p AS uuid) AND i.scheme = 'plusgiro' ORDER BY i.seen_count DESC, i.last_seen DESC NULLS LAST LIMIT 1"
          ),
          ref,
        )
      ).scalar_one_or_none()
    )

    # Type from the numbers we hold: a Swedish org number means a Swedish business; an EU VAT number without one means
    # an EU business; nothing means we do not know, and swedish_business is the form's own default.
    vat = party["vat_number"]
    if party["org_number"] is not None:
      supplier_type = "swedish_business"
    elif vat is not None and not vat[:2].upper() == "SE":
      supplier_type = "eu_business"
    else:
      supplier_type = "swedish_business"
    # A party that holds an org number is a business, whatever its kind says: typically a sole trader, whose org number
    # is the owner's personnummer. A private person's card holds none (customers_individual_no_org_number).
    customer_type = "individual" if party["kind"] == "person" and party["org_number"] is None else supplier_type

    common = {"c": c, "u": u, "name": party["display_name"], "org": party["org_number"], "vat": vat, "p": str(party["id"])}
    if "supplier" in roles and supplier_id is None:
      supplier_id = (
        await session.execute(
          text("""
            INSERT INTO suppliers (company_id, user_id, name, supplier_type, org_number, vat_number, bankgiro, plusgiro, party_id)
            VALUES (CAST(:c AS uuid), CAST(:u AS uuid), :name, :t, :org, :vat, :bg, :pg, CAST(:p AS uuid))
            RETURNING id
          """),
          {**common, "t": supplier_type, "bg": bankgiro, "pg": plusgiro},
        )
      ).scalar_one()
      created.append("supplier")
      counts["suppliers"] += 1
    if "customer" in roles and customer_id is None:
      customer_id = (
        await session.execute(
          text("""
            INSERT INTO customers (company_id, user_id, name, customer_type, org_number, vat_number, party_id)
            VALUES (CAST(:c AS uuid), CAST(:u AS uuid), :name, :t, :org, :vat, CAST(:p AS uuid))
            RETURNING id
          """),
          {**common, "t": customer_type},
        )
      ).scalar_one()
      created.append("customer")
      counts["customers"] += 1

    await session.execute(text("UPDATE parties SET status = 'confirmed', suggested_reason = NULL WHERE id = CAST(:p AS uuid)"), ref)
    counts["parties"] += 1

    await session.execute(
      text("""
        INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
        VALUES (CAST(:p AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), 'role',
                jsonb_build_object('status', CAST(:status AS text), 'suggested_reason', CAST(:reason AS jsonb)),
                jsonb_build_object('status', 'confirmed', 'roles', to_jsonb(CAST(:roles AS text[])), 'created', to_jsonb(CAST(:created AS text[])),
                                   'supplier_id', CAST(:sid AS uuid), 'customer_id', CAST(:cid AS uuid)),
                NULL)
      """),
      {
        **ref,
        "u": u,
        "status": party["status"],
        "reason": json.dumps(party["suggested_reason"]) if party["suggested_reason"] is not None else None,
        "roles": roles,
        "created": created,
        "sid": str(supplier_id) if supplier_id is not None else None,
        "cid": str(customer_id) if customer_id is not None else None,
      },
    )

  return counts


def _jsonb_text(value: Any) -> str | None:
  """A jsonb element as ->> / jsonb_array_elements_text read it: a string as is, null as NULL, anything else as its
  JSON text."""
  if value is None or isinstance(value, str):
    return value
  if isinstance(value, bool):
    return "true" if value else "false"
  return json.dumps(value, separators=(", ", ": "))


@as_rpc
async def undo_party_promotions(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, party_ids: Sequence[UUID | str]) -> int:
  """Reverse the latest promotion per party (30 days): the rows it created are archived unless an invoice already
  points at them, and the party goes back to suggested."""
  _guard_caller(session, "undo_party_promotions", user_id)
  if not await _caller_sees(session, company_id):
    return 0
  sql = """
    WITH latest AS (
      SELECT DISTINCT ON (d.party_id) d.id, d.party_id, d.kind, d.before, d.after, d.created_at
      FROM party_decisions d
      WHERE d.company_id = CAST(:c AS uuid) AND d.party_id = ANY(CAST(:ids AS text[])::uuid[])
      ORDER BY d.party_id, d.created_at DESC, d.id DESC
    ),
    eligible AS (
      SELECT l.* FROM latest l WHERE l.kind = 'role' AND l.created_at >= now() - interval '30 days'
    ),
    archived_suppliers AS (
      UPDATE suppliers s
      SET archived_at = now(), is_active = false
      FROM eligible e
      WHERE s.company_id = CAST(:c AS uuid) AND s.id = (e.after->>'supplier_id')::uuid
        AND e.after->'created' ? 'supplier' AND s.archived_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM supplier_invoices si WHERE si.supplier_id = s.id)
      RETURNING s.id
    ),
    archived_customers AS (
      UPDATE customers c
      SET archived_at = now()
      FROM eligible e
      WHERE c.company_id = CAST(:c AS uuid) AND c.id = (e.after->>'customer_id')::uuid
        AND e.after->'created' ? 'customer' AND c.archived_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM invoices i WHERE i.customer_id = c.id)
      RETURNING c.id
    ),
    reverted AS (
      UPDATE parties p
      SET status = 'suggested', suggested_reason = e.before->'suggested_reason'
      FROM eligible e
      WHERE p.id = e.party_id AND p.company_id = CAST(:c AS uuid) AND p.merged_into IS NULL
      RETURNING p.id, e.id AS decision_id
    ),
    logged AS (
      INSERT INTO party_decisions (party_id, company_id, user_id, kind, before, after, note)
      SELECT r.id, CAST(:c AS uuid), CAST(:u AS uuid), 'undo',
             jsonb_build_object('decision_id', r.decision_id, 'kind', 'role'),
             jsonb_build_object('status', 'suggested',
                                'archived_suppliers', (SELECT count(*) FROM archived_suppliers),
                                'archived_customers', (SELECT count(*) FROM archived_customers)),
             'undo role'
      FROM reverted r
      RETURNING 1
    )
    SELECT count(*) FROM logged
  """
  return int((await session.execute(text(sql), {"c": str(company_id), "u": str(user_id), "ids": _ids(party_ids)})).scalar_one())


_FACT_SOURCES = ("user", "registry_scb", "registry_tic", "vies", "peppol", "document", "bank", "ledger", "model")


@as_rpc
async def record_party_facts(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  party_id: UUID | str,
  source: str,
  facts: Any,
  fetched_at: datetime | str | None = None,
) -> dict[str, int]:
  """Record facts about a party with provenance: an unchanged live fact of the same field and source is refreshed
  (fetched_at, reference), a changed one is superseded by a new row. Returns {inserted, superseded, refreshed}."""
  _guard_caller(session, "record_party_facts", user_id)
  if not await _caller_sees(session, company_id):
    raise RpcError(f"record_party_facts: party {party_id} is not a live party of this company", "23503")
  if source not in _FACT_SOURCES:
    raise RpcError(f"record_party_facts: unknown source {source}", "22023")
  if not isinstance(facts, list):
    raise RpcError("record_party_facts: p_facts must be a JSON array", "22023")
  c = str(company_id)
  p = str(party_id)
  live = (
    await session.execute(
      text("SELECT 1 FROM parties p WHERE p.id = CAST(:p AS uuid) AND p.company_id = CAST(:c AS uuid) AND p.merged_into IS NULL"),
      {"p": p, "c": c},
    )
  ).first()
  if live is None:
    raise RpcError(f"record_party_facts: party {party_id} is not a live party of this company", "23503")

  # p_fetched_at DEFAULT now(): the transaction's timestamp.
  at = fetched_at if fetched_at is not None else (await session.execute(text("SELECT now()"))).scalar_one()
  at_param = at.isoformat() if isinstance(at, datetime) else at
  counts = {"inserted": 0, "superseded": 0, "refreshed": 0}
  for fact in facts:
    field_raw = _jsonb_text(fact.get("field")) if isinstance(fact, dict) else None
    field = (field_raw or "").strip(" ") or None
    if field is None or len(field) > 64:
      raise RpcError("record_party_facts: every fact needs a field of at most 64 characters", "22023")
    fact_json = json.dumps(fact)

    existing = (
      await session.execute(
        text("""
          SELECT f.id, f.value = (CAST(:fact AS jsonb)->'value') AS same
          FROM party_facts f
          WHERE f.party_id = CAST(:p AS uuid) AND f.company_id = CAST(:c AS uuid) AND f.field = :field AND f.source = :source
            AND f.superseded_at IS NULL
          ORDER BY f.recorded_at DESC LIMIT 1
        """),
        {"p": p, "c": c, "field": field, "source": source, "fact": fact_json},
      )
    ).first()

    if existing is not None and existing.same:
      await session.execute(
        text(
          "UPDATE party_facts SET fetched_at = CAST(CAST(:at AS text) AS timestamptz), reference = coalesce(CAST(:fact AS jsonb)->'reference', reference) WHERE id = :id"
        ),
        {"at": at_param, "fact": fact_json, "id": existing.id},
      )
      counts["refreshed"] += 1
      continue

    if existing is not None:
      await session.execute(
        text("UPDATE party_facts SET superseded_at = CAST(CAST(:at AS text) AS timestamptz) WHERE id = :id"), {"at": at_param, "id": existing.id}
      )
      counts["superseded"] += 1

    await session.execute(
      text("""
        INSERT INTO party_facts (party_id, company_id, user_id, field, value, source, reference, fetched_at, valid_from, valid_to, recorded_at)
        SELECT CAST(:p AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), :field, f->'value', :source, f->'reference', CAST(CAST(:at AS text) AS timestamptz),
               (f->>'valid_from')::date, (f->>'valid_to')::date, CAST(CAST(:at AS text) AS timestamptz)
        FROM (SELECT CAST(:fact AS jsonb) AS f) x
      """),
      {"p": p, "c": c, "u": str(user_id), "field": field, "source": source, "at": at_param, "fact": fact_json},
    )
    counts["inserted"] += 1

  return counts


@as_rpc
async def canonical_party_id(session: AsyncSession, party_id: UUID | str) -> str | None:
  """Follows merged_into to the surviving party (at most 16 hops). Returns the input id for a live party, None for an
  unknown one. The SQL copy stays for link_party_on_role_write (0003_reviewed_functions); this is the RPC the dossier
  called through PostgREST, the same recursive statement."""
  survivor = (
    await session.execute(
      text("""
        WITH RECURSIVE chain AS (
          SELECT p.id, p.merged_into, 1 AS depth FROM parties p WHERE p.id = CAST(CAST(:p AS text) AS uuid)
          UNION ALL
          SELECT p.id, p.merged_into, c.depth + 1 FROM chain c JOIN parties p ON p.id = c.merged_into
          WHERE c.merged_into IS NOT NULL AND c.depth < 16
        )
        SELECT id FROM chain ORDER BY depth DESC LIMIT 1
      """),
      {"p": str(party_id)},
    )
  ).scalar_one_or_none()
  return str(survivor) if survivor is not None else None


def _btrim_or_none(value: Any) -> str | None:
  """nullif(btrim(v), ''): Postgres btrim strips spaces only."""
  if value is None:
    return None
  s = _jsonb_text(value)
  if s is None:
    return None
  s = s.strip(" ")
  return s or None


@as_rpc
async def apply_party_suggestions(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, items: Any) -> dict[str, int]:
  """Upserts pipeline suggestions: attaches by explicit party_id, org number, VAT number or exact ledger key,
  otherwise inserts a suggested party. Never merges on name. Idempotent. Returns {created, attached, identities,
  facts, renamed}."""
  _guard_caller(session, "apply_party_suggestions", user_id)
  # Under RLS a non-member's first write (every item writes) was refused; an empty list wrote nothing.
  if items and isinstance(items, list) and not await _caller_sees(session, company_id):
    raise RpcError('new row violates row-level security policy for table "parties"', "42501")
  if not isinstance(items, list):
    raise RpcError("apply_party_suggestions: p_items must be a JSON array", "22023")
  c, u = str(company_id), str(user_id)
  counts = {"created": 0, "attached": 0, "identities": 0, "facts": 0, "renamed": 0}

  async def one(sql: str, **params: Any) -> Any:
    return (await session.execute(text(sql), params)).scalar_one_or_none()

  for item in items:
    item = item if isinstance(item, dict) else {}
    key = _btrim_or_none(item.get("key", ""))
    if key is None:
      raise RpcError("apply_party_suggestions: every item needs a key", "22023")
    org = await one("SELECT normalize_org_number(CAST(:o AS text))", o=_jsonb_text(item.get("org_number")))
    vat = await one("SELECT nullif(upper(regexp_replace(coalesce(CAST(:v AS text), ''), '[^0-9A-Za-z]', '', 'g')), '')", v=_jsonb_text(item.get("vat_number")))
    raw_aliases = item.get("alias_keys") if isinstance(item.get("alias_keys"), list) else []
    aliases: list[str] = list(
      (
        await session.execute(
          text("""
            SELECT ARRAY(SELECT DISTINCT x FROM (SELECT CAST(:k AS text) AS x UNION ALL SELECT jsonb_array_elements_text(CAST(:a AS jsonb))) a
                         WHERE x IS NOT NULL AND btrim(x) <> '')
          """),
          {"k": key, "a": json.dumps(raw_aliases)},
        )
      ).scalar_one()
    )

    party_id: Any = None
    explicit = _jsonb_text(item.get("party_id"))
    if explicit is not None:
      party_id = await one("SELECT id FROM parties WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND merged_into IS NULL", id=explicit, c=c)
      if party_id is None:
        raise RpcError(f"apply_party_suggestions: party {explicit} is not a live party of this company", "23503")
    if party_id is None and org is not None:
      party_id = await one("SELECT id FROM parties WHERE company_id = CAST(:c AS uuid) AND org_number = :o AND merged_into IS NULL", c=c, o=org)
    # A VAT number is a hard key too: foreign suppliers never carry a Swedish org number.
    if party_id is None and vat is not None:
      party_id = await one(
        """
          SELECT id FROM parties
          WHERE company_id = CAST(:c AS uuid) AND merged_into IS NULL
            AND upper(regexp_replace(coalesce(vat_number, ''), '[^0-9A-Za-z]', '', 'g')) = :v
          ORDER BY (status = 'confirmed') DESC, created_at
          LIMIT 1
        """,
        c=c,
        v=vat,
      )
    if party_id is None:
      party_id = await one(
        """
          SELECT id FROM parties
          WHERE company_id = CAST(:c AS uuid) AND merged_into IS NULL AND alias_keys @> ARRAY[CAST(:k AS text)]
          ORDER BY (status = 'confirmed') DESC, created_at
          LIMIT 1
        """,
        c=c,
        k=key,
      )

    item_json = json.dumps(item)
    if party_id is None:
      party_id = await one(
        """
          INSERT INTO parties (company_id, user_id, display_name, legal_name, kind, status, org_number, vat_number, alias_keys, origin, suggested_reason)
          SELECT CAST(:c AS uuid), CAST(:u AS uuid),
                 coalesce(nullif(btrim(i->>'display_name'), ''), CAST(:k AS text)),
                 nullif(btrim(i->>'legal_name'), ''),
                 coalesce(i->>'kind', 'company'),
                 'suggested',
                 CAST(:o AS text),
                 nullif(btrim(i->>'vat_number'), ''),
                 CAST(:aliases AS text[]),
                 coalesce(i->>'origin', 'ledger'),
                 i->'reason'
          FROM (SELECT CAST(:item AS jsonb) AS i) x
          ON CONFLICT DO NOTHING
          RETURNING id
        """,
        c=c,
        u=u,
        k=key,
        o=org,
        aliases=aliases,
        item=item_json,
      )
      if party_id is None:
        # Lost a race on (company_id, org_number): attach to the winner.
        party_id = await one("SELECT id FROM parties WHERE company_id = CAST(:c AS uuid) AND org_number = :o AND merged_into IS NULL", c=c, o=org)
        counts["attached"] += 1
      else:
        counts["created"] += 1
    else:
      counts["attached"] += 1
      # An untouched suggestion (no decision, no user or registry fact) takes a better name from a later run when
      # that name is anchored on a legal form read out of the voucher text; a cleaned bank memo never replaces
      # anything. Names a person or a register gave stay.
      rename = bool(
        await one(
          """
            SELECT coalesce((i->>'name_anchored')::boolean, false)
              AND nullif(btrim(i->>'display_name'), '') IS NOT NULL
              AND EXISTS (
                SELECT 1 FROM parties p
                WHERE p.id = CAST(:p AS uuid) AND p.status = 'suggested'
                  AND p.display_name IS DISTINCT FROM btrim(i->>'display_name')
                  AND NOT EXISTS (SELECT 1 FROM party_decisions d WHERE d.party_id = p.id)
                  AND NOT EXISTS (SELECT 1 FROM party_facts f WHERE f.party_id = p.id AND f.source IN ('user', 'registry_scb', 'registry_tic', 'vies', 'peppol'))
              )
            FROM (SELECT CAST(:item AS jsonb) AS i) x
          """,
          p=str(party_id),
          item=item_json,
        )
      )
      await session.execute(
        text("""
          UPDATE parties
          SET alias_keys = ARRAY(SELECT DISTINCT x FROM unnest(alias_keys || CAST(:aliases AS text[])) AS x),
              vat_number = coalesce(vat_number, nullif(btrim(x.i->>'vat_number'), '')),
              legal_name = coalesce(legal_name, nullif(btrim(x.i->>'legal_name'), '')),
              org_number = coalesce(org_number, CAST(:o AS text)),
              display_name = CASE WHEN CAST(:rename AS boolean) THEN btrim(x.i->>'display_name') ELSE display_name END
          FROM (SELECT CAST(:item AS jsonb) AS i) x
          WHERE id = CAST(:p AS uuid)
            AND (NOT (alias_keys @> CAST(:aliases AS text[]))
                 OR CAST(:rename AS boolean)
                 OR (vat_number IS NULL AND nullif(btrim(x.i->>'vat_number'), '') IS NOT NULL)
                 OR (legal_name IS NULL AND nullif(btrim(x.i->>'legal_name'), '') IS NOT NULL)
                 OR (org_number IS NULL AND CAST(:o AS text) IS NOT NULL))
        """),
        {"aliases": aliases, "o": org, "rename": rename, "item": item_json, "p": str(party_id)},
      )
      if rename:
        counts["renamed"] += 1

    for ident in item.get("identities") or []:
      await session.execute(
        text("""
          INSERT INTO party_identities (party_id, company_id, user_id, scheme, value, status, source, first_seen, last_seen, seen_count)
          SELECT CAST(:p AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), v->>'scheme', v->>'value',
                 CASE WHEN greatest(coalesce((v->>'seen_count')::integer, 1), 1) >= 2 THEN 'known' ELSE 'unverified' END,
                 coalesce(v->>'source', 'document'),
                 (v->>'first_seen')::date, (v->>'last_seen')::date, greatest(coalesce((v->>'seen_count')::integer, 1), 1)
          FROM (SELECT CAST(:v AS jsonb) AS v) x
          ON CONFLICT (party_id, scheme, value) DO UPDATE
            SET seen_count = greatest(party_identities.seen_count, EXCLUDED.seen_count),
                first_seen = least(party_identities.first_seen, EXCLUDED.first_seen),
                last_seen = greatest(party_identities.last_seen, EXCLUDED.last_seen),
                status = CASE WHEN greatest(party_identities.seen_count, EXCLUDED.seen_count) >= 2 THEN 'known' ELSE party_identities.status END
            WHERE party_identities.seen_count < EXCLUDED.seen_count
               OR party_identities.last_seen IS DISTINCT FROM greatest(party_identities.last_seen, EXCLUDED.last_seen)
               OR party_identities.first_seen IS DISTINCT FROM least(party_identities.first_seen, EXCLUDED.first_seen)
        """),
        {"p": str(party_id), "c": c, "u": u, "v": json.dumps(ident)},
      )
      counts["identities"] += 1

    for fact in item.get("facts") or []:
      inserted = await session.execute(
        text("""
          INSERT INTO party_facts (party_id, company_id, user_id, field, value, source, reference)
          SELECT CAST(:p AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), v->>'field', v->'value', v->>'source', v->'reference'
          FROM (SELECT CAST(:v AS jsonb) AS v) x
          WHERE NOT EXISTS (
            SELECT 1 FROM party_facts f
            WHERE f.party_id = CAST(:p AS uuid) AND f.field = x.v->>'field' AND f.source = x.v->>'source'
              AND f.value = x.v->'value' AND f.superseded_at IS NULL
          )
          RETURNING 1
        """),
        {"p": str(party_id), "c": c, "u": u, "v": json.dumps(fact)},
      )
      if inserted.first() is not None:
        counts["facts"] += 1

  return counts
