"""Reading a company's attest policy (company_attest_policies), kept apart from the attest service so the worklist and
the payment paths read it without the service's writers: port of src/lib/supplier-invoices/attest-policy-read.ts
(ported early by purchasing.delta.02). The rules are attest_policy.py.

Every read raises when it fails: payment must not read "no policy" or "no limit" from an error. The TS's fallbacks for
a database the attest migrations have not reached are left out: the schema and the code ship together here.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.dimensions.resolver import DIM_PROJECT
from api.supplier_invoices.attest_policy import NO_ATTEST_POLICY, AttestLimits, invoice_projects, payment_waits_for_attest, policy_routes_projects
from api.supplier_invoices.lifecycle import company_attests_supplier_invoices

# What a limit row covers: supplier invoices now; booking_review is reserved for the review step of one-click booking.
type AttestLimitScope = Literal["supplier_invoice", "booking_review"]


async def read_rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  """A read whose failure raises, the request's transaction still usable (`if (error) throw error`)."""
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise result.error
  return result.rows


def invoice_facts(row: Mapping[str, Any]) -> dict[str, Any]:
  """An invoice row as the rules read it: PostgREST's texts for ids and dates, amounts kept as Decimal."""
  return {**pg_row(row), **{key: value for key, value in row.items() if isinstance(value, Decimal)}}


def _project_attesters(value: Any) -> dict[str, list[str]]:
  """The förattest per project as saved: code to attesters, only codes with someone named."""
  if not isinstance(value, Mapping):
    return {}
  return {code: [i for i in ids if isinstance(i, str)] for code, ids in value.items() if isinstance(ids, list) and ids}


def to_policy(row: Mapping[str, Any] | None) -> Mapping[str, Any]:
  """The policy row as the rules read it; no row reads as no policy. The förattest and substitute keys are set only
  when the row names someone for them."""
  if row is None:
    return NO_ATTEST_POLICY
  policy: dict[str, Any] = {
    "enabled": row["enabled"] is True,
    "threshold_amount": row["threshold_amount"],
    "mode": "all" if row["mode"] == "all" else "any",
    "attesters": [str(i) for i in row["attesters"] or []],
    "preparer_may_attest": row["preparer_may_attest"] is True,
    "two_step_from_sek": row["two_step_from_sek"],
  }
  if row["pre_attesters"]:
    policy["pre_attesters"] = [str(i) for i in row["pre_attesters"]]
  if project_attesters := _project_attesters(row["project_attesters"]):
    policy["project_attesters"] = project_attesters
  if row["substitutes"]:
    policy["substitutes"] = row["substitutes"]
  return policy | {"updated_by": pg_row(row)["updated_by"], "updated_at": pg_row(row)["updated_at"]}


async def load_attest_policy(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> Mapping[str, Any]:
  """The company's attest policy, with its förattest and the substitutions that run today (Stockholm)."""
  rows = await read_rows(
    session,
    """SELECT p.enabled, p.threshold_amount, p.mode, p.attesters, p.preparer_may_attest, p.two_step_from_sek, p.pre_attesters,
              p.project_attesters, p.updated_by, p.updated_at,
              COALESCE((SELECT json_agg(json_build_object('user_id', s.user_id, 'substitute_user_id', s.substitute_user_id) ORDER BY s.starts_on, s.id)
                          FROM company_attest_substitutes s
                         WHERE s.company_id = p.company_id AND CAST(:today AS date) BETWEEN s.starts_on AND s.ends_on), '[]'::json) AS substitutes
         FROM company_attest_policies p WHERE p.company_id = CAST(:c AS uuid)""",
    {"c": str(company_id), "today": date.fromisoformat(today or today_iso_stockholm())},
  )
  return to_policy(rows[0] if rows else None)


async def load_attest_substitutes(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> list[dict[str, Any]]:
  """The company's substitutions that have not ended (today or later, Stockholm dates), soonest first."""
  rows = await read_rows(
    session,
    """SELECT id, user_id, substitute_user_id, starts_on, ends_on, created_by, created_at FROM company_attest_substitutes
        WHERE company_id = CAST(:c AS uuid) AND ends_on >= :today ORDER BY starts_on, id""",
    {"c": str(company_id), "today": date.fromisoformat(today or today_iso_stockholm())},
  )
  return [pg_row(row) for row in rows]


async def load_attest_policy_on(session: AsyncSession, company_id: UUID | str) -> bool:
  """The half of company_attests_supplier_invoices the accounting method does not answer; no row reads as off."""
  rows = await read_rows(session, "SELECT enabled FROM company_attest_policies WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  return bool(rows) and rows[0]["enabled"] is True


async def load_accounting_method(session: AsyncSession, company_id: UUID | str) -> str | None:
  rows = await read_rows(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  return rows[0]["accounting_method"] if rows else None


async def load_project_values(session: AsyncSession, company_id: UUID | str, codes: Sequence[str] | None = None) -> list[dict[str, Any]]:
  """The company's projects (dimension 6 values: code, name, is_active), by code; only `codes` when given."""
  if codes is not None and not codes:
    return []
  only = "" if codes is None else " AND v.code = ANY(:codes)"
  return await read_rows(
    session,
    f"""SELECT v.code, v.name, v.is_active FROM dimension_values v JOIN dimensions d ON d.id = v.dimension_id AND d.company_id = v.company_id
         WHERE v.company_id = CAST(:c AS uuid) AND d.sie_dim_no = :dim{only} ORDER BY v.code""",
    {"c": str(company_id), "dim": int(DIM_PROJECT), **({} if codes is None else {"codes": list(codes)})},
  )


async def load_project_names(session: AsyncSession, company_id: UUID | str, codes: Sequence[str]) -> dict[str, str]:
  """The names of projects by code, for the förattest's labels."""
  return {row["code"]: row["name"] for row in await load_project_values(session, company_id, codes)}


async def load_invoice_projects(
  session: AsyncSession, company_id: UUID | str, policy: Mapping[str, Any], invoice_ids: Sequence[str]
) -> dict[str, list[str | None]]:
  """The projects of each invoice for the förattest (invoice_projects). Read only when the policy routes projects;
  otherwise empty, and the invoices are judged as they are."""
  if not policy_routes_projects(policy) or not invoice_ids:
    return {}
  rows = await read_rows(
    session,
    """SELECT si.id, si.default_dimensions,
              COALESCE((SELECT json_agg(json_build_object('dimensions', i.dimensions)) FROM supplier_invoice_items i
                         WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
         FROM supplier_invoices si WHERE si.company_id = CAST(:c AS uuid) AND si.id = ANY(CAST(:ids AS uuid[]))""",
    {"c": str(company_id), "ids": list(invoice_ids)},
  )
  return {str(row["id"]): invoice_projects(row["default_dimensions"], row["items"]) for row in rows}


def with_projects(invoice: Mapping[str, Any], projects: Mapping[str, list[str | None]]) -> Mapping[str, Any]:
  """The invoice with its projects (load_invoice_projects), or as it is when the policy routes none."""
  found = projects.get(str(invoice["id"]))
  return {**invoice, "projects": found} if found is not None else invoice


async def load_attest_limits(session: AsyncSession, company_id: UUID | str) -> AttestLimits:
  """The attesters' limits for supplier invoices (company_attest_limits): user id to limit in SEK, None = no limit.
  Someone without a row has no limit."""
  rows = await read_rows(
    session,
    "SELECT user_id, max_amount_sek FROM company_attest_limits WHERE company_id = CAST(:c AS uuid) AND scope = 'supplier_invoice'",
    {"c": str(company_id)},
  )
  return {str(row["user_id"]): row["max_amount_sek"] for row in rows}


async def load_attest_blocked_invoice_ids(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[str]) -> set[str]:
  """The invoices among `invoice_ids` that payment must leave out: the policy requires attest for them and it has not
  been given. Empty when the policy is off or the company keeps kontantmetoden."""
  if not invoice_ids:
    return set()
  policy = await load_attest_policy(session, company_id)
  if not policy["enabled"]:
    return set()
  accounting_method = await load_accounting_method(session, company_id)
  rows = await read_rows(
    session,
    """SELECT id, user_id, approved_at, is_credit_note, currency, total, total_sek, exchange_rate FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))""",
    {"c": str(company_id), "ids": [str(i) for i in invoice_ids]},
  )
  return {str(row["id"]) for row in rows if payment_waits_for_attest(policy, accounting_method, invoice_facts(row))}


async def load_company_attests_supplier_invoices(session: AsyncSession, company_id: UUID | str) -> bool:
  """The company has an attest step for supplier invoices at all. The payment paths ask it before they warn that an
  invoice is not attested; a failed read answers True, the warning as it always was: a warning never blocks a payment."""
  try:
    return company_attests_supplier_invoices(await load_accounting_method(session, company_id), await load_attest_policy_on(session, company_id))
  except DBAPIError:
    return True


async def load_attest_trails(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
  """Every decision on the invoices, by invoice id, oldest first."""
  if not invoice_ids:
    return {}
  rows = await read_rows(
    session,
    """SELECT id, supplier_invoice_id, user_id, decision, comment, source, decided_at, step, stage, on_behalf_of FROM supplier_invoice_attestations
        WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) ORDER BY decided_at, id""",
    {"c": str(company_id), "ids": [str(i) for i in invoice_ids]},
  )
  trails: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    trails.setdefault(str(row["supplier_invoice_id"]), []).append(pg_row(row))
  return trails
