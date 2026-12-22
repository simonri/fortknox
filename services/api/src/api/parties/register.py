# ruff: noqa: E501 (the reads keep their statements on single lines)
"""Parties, phase 1: the read model behind "Förslag från bokföringen" (port of src/lib/parties/register.ts, ported
early by parties.api.01).

The user's registers are Leverantörer and Kunder. This model serves the queue in front of them: suggested parties with
a reason per row and the role each will become, and observed parties the ledger names but nothing owns yet. Money,
rhythm and the dominant account come from get_observed_parties joined through the party's alias keys. Confirmed
parties are read here only for counts and for the dossier.

Rows and the dossier are the TS's JSON objects (camelCase). Money is summed as Decimal and rounded with roundOre
(api.money.round_ore); the observed amounts are the RPC's whole kronor. The reads are single SELECTs (fetchAllRows
paged PostgREST's 1000-row cap), run in turn where the TS ran them in Promise.all (one AsyncSession runs one statement
at a time; all of them only read).
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.bookkeeping.rows import pg_error_message, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import round_ore
from api.parties import rpc
from api.parties.collation import sv_key
from api.parties.ledger_key import core_key
from api.parties.observed import OBSERVED_PARTIES_MAX, ObservedParty, get_observed_parties
from api.parties.scb.config import is_scb_configured

type RegisterView = Literal["suggested", "observed", "all"]
type RegisterPeriod = Literal["12m", "all"]
type PartyRole = Literal["supplier", "customer"]


def json_number(x: Decimal | int | float) -> int | float:
  """A JSON number as JS prints it: an integral value without '.0'."""
  d = x if isinstance(x, Decimal) else Decimal(str(x))
  if d == d.to_integral_value():
    return int(d)
  return float(d)


def _num(value: Any) -> Decimal:
  """`Number(x) || 0` on a JSON number or numeric text."""
  if value is None or isinstance(value, bool):
    return Decimal(int(value)) if isinstance(value, bool) else Decimal(0)
  try:
    d = Decimal(str(value))
  except ArithmeticError:
    return Decimal(0)
  return d if d.is_finite() else Decimal(0)


def stats_from(o: ObservedParty) -> dict[str, Any]:
  account = o.get("dominant_account_number")
  ref = get_bas_reference(account) if account else None
  return {
    "occurrences": o["occurrences"],
    "expenseSek": json_number(_num(o.get("expense_sek"))),
    "revenueSek": json_number(_num(o.get("revenue_sek"))),
    "firstSeen": o.get("first_seen"),
    "lastSeen": o.get("last_seen"),
    "cadenceDays": o.get("cadence_days"),
    "rhythm": o.get("rhythm"),
    "dominantAccount": account,
    "dominantAccountName": ref["account_name"] if ref else None,
    "dominantShare": o.get("dominant_account_share"),
    "variants": list(o.get("variants") or []),
  }


def merge_stats(parts: Sequence[ObservedParty]) -> dict[str, Any] | None:
  """Sum the observed keys a party owns into one stats block."""
  if not parts:
    return None
  # Array.prototype.sort is stable: equal occurrences keep the alias-key order.
  ordered = sorted(parts, key=lambda p: -p["occurrences"])
  lead = stats_from(ordered[0])
  out = {**lead, "variants": []}
  expense, revenue = _num(lead["expenseSek"]), _num(lead["revenueSek"])
  first: str | None = None
  last: str | None = None
  for i, p in enumerate(ordered):
    if i > 0:
      out["occurrences"] += p["occurrences"]
      expense += _num(p.get("expense_sek"))
      revenue += _num(p.get("revenue_sek"))
    if p.get("first_seen") and (not first or p["first_seen"] < first):
      first = p["first_seen"]
    if p.get("last_seen") and (not last or p["last_seen"] > last):
      last = p["last_seen"]
    for v in p.get("variants") or []:
      if v not in out["variants"]:
        out["variants"].append(v)
  out["firstSeen"] = first
  out["lastSeen"] = last
  out["expenseSek"] = json_number(round_ore(expense))
  out["revenueSek"] = json_number(round_ore(revenue))
  return out


def similar_among(parties: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, str]]]:
  """Same-core parties among the live rows. Read-time, never stored: the selection eval measured 9% false merges on
  shared trade names, so this only ever asks."""
  by_core: dict[str, list[dict[str, str]]] = {}
  cores_of: dict[str, list[str]] = {}
  for p in parties:
    cores: list[str] = []
    c = core_key(p["display_name"])
    if c:
      cores.append(c)
    for a in p.get("alias_keys") or []:
      ac = core_key(a)
      if ac and ac not in cores:
        cores.append(ac)
    cores_of[str(p["id"])] = cores
    for core in cores:
      by_core.setdefault(core, []).append({"id": str(p["id"]), "displayName": p["display_name"]})
  # Cores that extend another core by whole words share its first word: "fortnox finans" reaches "fortnox".
  by_first_word: dict[str, list[str]] = {}
  for core in by_core:
    by_first_word.setdefault(core.split(" ")[0], []).append(core)

  def extends_core(a: str, b: str) -> bool:
    return a == b or a.startswith(b + " ") or b.startswith(a + " ")

  out: dict[str, list[dict[str, str]]] = {}
  for p in parties:
    pid = str(p["id"])
    seen = {pid}
    similar: list[dict[str, str]] = []
    for core in cores_of.get(pid, []):
      for candidate in by_first_word.get(core.split(" ")[0], []):
        if not extends_core(core, candidate):
          continue
        for other in by_core.get(candidate, []):
          if other["id"] in seen:
            continue
          seen.add(other["id"])
          similar.append(other)
    out[pid] = similar
  return out


def default_roles(stats: Mapping[str, Any] | None) -> list[PartyRole]:
  """Expense side becomes a supplier, revenue side a customer, both sides both. A row with no money at all
  (documents only) is a supplier: the documents that carry hard keys are supplier invoices."""
  if not stats:
    return ["supplier"]
  roles: list[PartyRole] = []
  if _num(stats["expenseSek"]) > 0:
    roles.append("supplier")
  if _num(stats["revenueSek"]) > 0:
    roles.append("customer")
  if not roles:
    if stats.get("dominantAccount") and str(stats["dominantAccount"]).startswith("3"):
      return ["customer"]
    return ["supplier"]
  return roles


def period_start(period: RegisterPeriod, now: datetime | None = None) -> str | None:
  """First day of a register period: twelve months before the Swedish calendar day, or None for all time."""
  if period == "all":
    return None
  return add_months_iso(today_iso_stockholm(now), -12)


def _normalize_query(q: str | None) -> str:
  return js_trim(q or "").lower()


_NON_DIGIT = js_re(r"[^0-9]", "g")


def _matches(q: str, *fields: str | None) -> bool:
  if not q:
    return True
  digits = _NON_DIGIT.sub("", q)
  for f in fields:
    if not f:
      continue
    s = f.lower()
    if q in s:
      return True
    if len(digits) >= 4 and digits in _NON_DIGIT.sub("", s):
      return True
  return False


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any], what: str = "parties lookup failed") -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      result = await session.execute(text(sql), dict(params))
  except DBAPIError as e:
    raise RuntimeError(f"{what}: {pg_error_message(e)}") from e
  return [dict(r) for r in result.mappings()]


def _money(row: Mapping[str, Any]) -> Decimal:
  stats = row.get("stats")
  return _num(stats["expenseSek"]) + _num(stats["revenueSek"]) if stats else Decimal(0)


async def get_register(
  session: AsyncSession, company_id: UUID | str, *, view: RegisterView | None = None, q: str | None = None, period: RegisterPeriod | None = None
) -> dict[str, Any]:
  """Load the register for one company. Reads only; the pipeline that fills the suggested tier is
  suggest_parties_for_company."""
  period_ = period or "12m"
  query = _normalize_query(q)
  c = {"c": str(company_id)}

  # Archived (dismissed) parties stay out of the list but keep their keys claimed, so a dismissed suggestion does not
  # resurface as observed. PostgREST ordered display_name by the database's collation, as this does.
  parties = await _rows(
    session,
    "SELECT id, display_name, org_number, kind, status, alias_keys, suggested_reason, created_at, archived_at, origin FROM parties WHERE company_id = CAST(:c AS uuid) AND merged_into IS NULL ORDER BY display_name ASC, id ASC",
    c,
  )
  customers = await _rows(session, "SELECT id, party_id FROM customers WHERE company_id = CAST(:c AS uuid) AND party_id IS NOT NULL ORDER BY id", c)
  suppliers = await _rows(session, "SELECT id, party_id FROM suppliers WHERE company_id = CAST(:c AS uuid) AND party_id IS NOT NULL ORDER BY id", c)
  # The ranked list feeds the observed queue and stops at OBSERVED_PARTIES_MAX keys. Every live party's stats come from
  # the same call by its alias keys, so those keys are named: a party ranked below the cut would otherwise get no stats,
  # sort last and default to the supplier role whatever side of the ledger it sits on (accounted#16).
  observed = await get_observed_parties(
    session,
    company_id,
    from_date=period_start(period_),
    limit=OBSERVED_PARTIES_MAX,
    keys=[k for p in parties if not p["archived_at"] for k in p["alias_keys"] or []],
  )
  country_facts = await _rows(
    session,
    "SELECT party_id, value, recorded_at FROM party_facts WHERE company_id = CAST(:c AS uuid) AND field = 'country' AND superseded_at IS NULL ORDER BY recorded_at DESC, id ASC",
    c,
  )

  country_by_party: dict[str, str] = {}
  for f in country_facts:
    code = js_trim(f["value"]).upper() if isinstance(f["value"], str) else ""
    pid = str(f["party_id"])
    if len(code) == 2 and "A" <= code[0] <= "Z" and "A" <= code[1] <= "Z" and pid not in country_by_party:
      country_by_party[pid] = code

  customer_by_party: dict[str, str] = {}
  for r in customers:
    customer_by_party.setdefault(str(r["party_id"]), str(r["id"]))
  supplier_by_party: dict[str, str] = {}
  for r in suppliers:
    supplier_by_party.setdefault(str(r["party_id"]), str(r["id"]))

  observed_by_key = {o["key"]: o for o in observed}
  claimed: set[str] = set()
  similar_by_id = similar_among([p for p in parties if not p["archived_at"]])
  rows: list[dict[str, Any]] = []
  for p in parties:
    parts: list[ObservedParty] = []
    for k in p["alias_keys"] or []:
      o = observed_by_key.get(k)
      if o is not None:
        parts.append(o)
        claimed.add(k)
    if p["archived_at"]:
      continue
    pid = str(p["id"])
    customer_id = customer_by_party.get(pid)
    supplier_id = supplier_by_party.get(pid)
    # A board member or shareholder from the Bolaget registers is no counterparty: Motparter shows them only once they
    # are a customer or a supplier too, or the books name them.
    if p["origin"] == "bolaget" and not customer_id and not supplier_id and not parts:
      continue
    stats = merge_stats(parts)
    rows.append(
      {
        "id": pid,
        "displayName": p["display_name"],
        "orgNumber": p["org_number"],
        "kind": p["kind"],
        "status": p["status"],
        "roles": {"customerId": customer_id, "supplierId": supplier_id},
        "stats": stats,
        "reason": p["suggested_reason"] if p["status"] == "suggested" else None,
        "similar": similar_by_id.get(pid, []),
        "defaultRoles": ["customer"] if p["kind"] == "person" else default_roles(stats),
        "createdAt": pg_value(p["created_at"]),
        "country": country_by_party.get(pid),
      }
    )

  observed_rows: list[dict[str, Any]] = []
  generic_count, generic_expense, examples = 0, Decimal(0), []
  for o in observed:
    if o["key"] in claimed:
      continue
    if o["label"] in ("party", "unsure"):
      observed_rows.append({"key": o["key"], "name": o.get("name") or o["key"], "stats": stats_from(o), "label": o["label"]})
    elif o["label"] == "category":
      generic_count += 1
      generic_expense += _num(o.get("expense_sek"))
      if len(examples) < 3:
        examples.append(o.get("name") or o["key"])
  generic = {"count": generic_count, "expenseSek": json_number(round_ore(generic_expense)), "examples": examples}

  suggested_rows = [r for r in rows if r["status"] == "suggested"]
  counts = {
    "suggested": len(suggested_rows),
    "suggestedSuppliers": sum(1 for r in suggested_rows if "supplier" in r["defaultRoles"]),
    "suggestedCustomers": sum(1 for r in suggested_rows if "customer" in r["defaultRoles"]),
    "observed": len(observed_rows),
    "confirmed": len(rows) - len(suggested_rows),
  }

  view_ = view or "suggested"
  # 'all' is the flat counterpart list: every live party, confirmed or not.
  pool = rows if view_ == "all" else suggested_rows if view_ == "suggested" else []
  selected = [r for r in pool if _matches(query, r["displayName"], r["orgNumber"])]
  rank = await sv_key((r["displayName"] for r in selected), session)
  selected.sort(key=lambda r: (-_money(r), rank(r["displayName"])))
  observed_selected = (
    sorted((r for r in observed_rows if _matches(query, r["name"], r["key"])), key=lambda r: -(_num(r["stats"]["expenseSek"]) + _num(r["stats"]["revenueSek"])))
    if view_ == "observed"
    else []
  )
  return {"counts": counts, "rows": selected, "observed": observed_selected, "generic": generic, "period": period_, "scbConfigured": is_scb_configured()}


# ── Dossier ─────────────────────────────────────────────────────────────────

_RESULT_ACCOUNT = js_re(r"^[3-8][0-9]{3}$")


async def get_dossier(session: AsyncSession, company_id: UUID | str, party_id: str, hops: int = 0, *, period: RegisterPeriod = "all") -> dict[str, Any] | None:
  """The dossier for one party. A dismissed (archived) party is hidden here as it is in the register; a merged party
  resolves to its survivor, so a stale link lands on the right dossier instead of a dead one.

  `period` is the window of the ledger stats, the one the register list is looking at: Parter opens a party from its
  12-month view and labels the money "senaste 12 mån". 'all' is the whole history."""
  c = str(company_id)
  found = await _rows(
    session,
    "SELECT id, display_name, legal_name, org_number, vat_number, kind, status, alias_keys, suggested_reason, created_at, merged_into, archived_at FROM parties WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:p AS text) AS uuid)",
    {"c": c, "p": party_id},
  )
  if not found:
    return None
  p = found[0]
  if p["merged_into"]:
    if hops >= 16:
      return None
    try:
      survivor = await rpc.canonical_party_id(session, p["id"])
    except rpc.RpcError as e:
      raise RuntimeError(f"canonical_party_id failed: {e.message}") from e
    if not survivor or survivor == str(p["id"]):
      return None
    return await get_dossier(session, company_id, survivor, hops + 1, period=period)
  if p["archived_at"]:
    return None

  pid = str(p["id"])
  params = {"c": c, "p": pid}
  facts = await _rows(
    session,
    "SELECT id, field, value, rank, source, reference, fetched_at, recorded_at FROM party_facts WHERE company_id = CAST(:c AS uuid) AND party_id = CAST(:p AS uuid) AND superseded_at IS NULL ORDER BY recorded_at DESC",
    params,
    "dossier read failed",
  )
  identities = await _rows(
    session,
    "SELECT id, scheme, value, status, source, first_seen, last_seen, seen_count FROM party_identities WHERE company_id = CAST(:c AS uuid) AND party_id = CAST(:p AS uuid) ORDER BY seen_count DESC",
    params,
    "dossier read failed",
  )
  decisions = await _rows(
    session,
    'SELECT id, kind, note, created_at, "before", "after" FROM party_decisions WHERE company_id = CAST(:c AS uuid) AND party_id = CAST(:p AS uuid) ORDER BY created_at DESC LIMIT 50',
    params,
    "dossier read failed",
  )
  # `.limit(1).maybeSingle()`, whose error the TS did not read.
  customer = await _rows(session, "SELECT id FROM customers WHERE company_id = CAST(:c AS uuid) AND party_id = CAST(:p AS uuid) LIMIT 1", params)
  supplier = await _rows(session, "SELECT id FROM suppliers WHERE company_id = CAST(:c AS uuid) AND party_id = CAST(:p AS uuid) LIMIT 1", params)
  # This party's keys by name, whatever their rank, and no ranked key: the RPC then reads only these keys' vouchers.
  alias_keys = list(p["alias_keys"] or [])
  observed = await get_observed_parties(session, company_id, from_date=period_start(period), limit=0, keys=alias_keys)
  stats = merge_stats([o for o in observed if o["key"] in alias_keys])

  # Recent vouchers: the observed variants are the raw descriptions.
  vouchers: list[dict[str, Any]] = []
  if stats and stats["variants"]:
    entries = await _rows(
      session,
      """
        SELECT je.id, je.entry_date, je.description, je.voucher_series, je.voucher_number,
               (SELECT coalesce(json_agg(json_build_object('debit_amount', l.debit_amount, 'account_number', l.account_number)), '[]'::json)::text
                FROM journal_entry_lines l WHERE l.journal_entry_id = je.id) AS lines
        FROM journal_entries je
        WHERE je.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND je.description = ANY(CAST(:variants AS text[]))
        ORDER BY je.entry_date DESC
        LIMIT 12
      """,
      {"c": c, "variants": stats["variants"][:200]},
    )
    for e in entries:
      lines = json.loads(e["lines"]) if e["lines"] else []
      total = sum((_num(line.get("debit_amount")) for line in lines if _RESULT_ACCOUNT.search(str(line.get("account_number") or ""))), Decimal(0))
      vouchers.append(
        {
          "id": str(e["id"]),
          "entryDate": pg_value(e["entry_date"]),
          "description": e["description"],
          "voucher": format_voucher(e) if e["voucher_series"] and e["voucher_number"] is not None else "",
          "amount": json_number(round_ore(total)),
        }
      )

  reason = p["suggested_reason"] if p["status"] == "suggested" else None
  live = await _rows(
    session,
    "SELECT id, display_name, org_number, status, alias_keys FROM parties WHERE company_id = CAST(:c AS uuid) AND merged_into IS NULL AND archived_at IS NULL ORDER BY id ASC",
    {"c": c},
  )
  live_by_id = {str(row["id"]): row for row in live}
  similar_ids: list[str] = [s["id"] for s in similar_among(live).get(pid, [])]
  similar_to = reason.get("similar_to") if isinstance(reason, Mapping) else None
  for s in similar_to if isinstance(similar_to, list) else []:
    sid = str(s.get("party_id")) if isinstance(s, Mapping) else None
    if sid and sid in live_by_id and sid != pid and sid not in similar_ids:
      similar_ids.append(sid)
  similar = [
    {"id": str(live_by_id[i]["id"]), "displayName": live_by_id[i]["display_name"], "orgNumber": live_by_id[i]["org_number"], "status": live_by_id[i]["status"]}
    for i in similar_ids
  ]

  country = next((f["value"] for f in facts if f["field"] == "country" and isinstance(f["value"], str)), None)
  return {
    "party": {
      "id": pid,
      "displayName": p["display_name"],
      "legalName": p["legal_name"],
      "vatNumber": p["vat_number"],
      "orgNumber": p["org_number"],
      "kind": p["kind"],
      "status": p["status"],
      "aliasKeys": alias_keys,
      "roles": {"customerId": str(customer[0]["id"]) if customer else None, "supplierId": str(supplier[0]["id"]) if supplier else None},
      "stats": stats,
      "reason": reason,
      "similar": [{"id": s["id"], "displayName": s["displayName"]} for s in similar],
      "defaultRoles": ["customer"] if p["kind"] == "person" else default_roles(stats),
      "createdAt": pg_value(p["created_at"]),
      "country": country,
    },
    "facts": [
      {
        "id": str(f["id"]),
        "field": f["field"],
        "value": pg_value(f["value"]),
        "rank": f["rank"],
        "source": f["source"],
        "reference": pg_value(f["reference"]),
        "fetchedAt": pg_value(f["fetched_at"]),
        "recordedAt": pg_value(f["recorded_at"]),
      }
      for f in facts
    ],
    "identities": [
      {
        "id": str(i["id"]),
        "scheme": i["scheme"],
        "value": i["value"],
        "status": i["status"],
        "source": i["source"],
        "firstSeen": pg_value(i["first_seen"]),
        "lastSeen": pg_value(i["last_seen"]),
        "seenCount": int(_num(i["seen_count"])),
      }
      for i in identities
    ],
    "decisions": [
      {
        "id": str(d["id"]),
        "kind": d["kind"],
        "note": d["note"],
        "createdAt": pg_value(d["created_at"]),
        "before": pg_value(d["before"]),
        "after": pg_value(d["after"]),
      }
      for d in decisions
    ],
    "vouchers": vouchers,
    "similar": similar,
  }


__all__ = ["default_roles", "get_dossier", "get_register", "json_number", "merge_stats", "period_start", "similar_among", "stats_from"]
