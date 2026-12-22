# ruff: noqa: E501 (the reads keep their statements on single lines)
"""Motparter, the list: one row per counterpart, whoever named it (port of src/lib/parties/list.ts, ported early by
parties.api.01).

A row is a party (confirmed or still a suggestion) or, until a party exists, a name the resolver read out of the bank
strings. Money comes from the bank side when the counterpart has bank strings tied to it, and from the ledger
otherwise. Nothing here asks to be confirmed: a suggested party is a row like any other, marked quietly, and unnamed
spend stays off the list.

Money is summed as Decimal and rounded with roundOre (api.money.round_ore); rows are the TS's JSON objects.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.bookkeeping.rows import pg_value
from api.common.zod import js_trim
from api.money import round_ore
from api.parties.collation import sv_key
from api.parties.directory import match_seed_text
from api.parties.ledger_key import has_legal_form, strip_trailing_when_and_who
from api.parties.name_extract import has_country_word
from api.parties.register import RegisterPeriod, _num, get_register, json_number, period_start
from api.parties.scb.config import is_scb_configured

_OFF_LIST_KINDS = frozenset({"payroll", "transfer", "category", "unsure"})


@dataclass(slots=True)
class BankStats:
  count: int = 0
  in_sek: Decimal = Decimal(0)
  out_sek: Decimal = Decimal(0)
  last_seen: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {"count": self.count, "inSek": json_number(self.in_sek), "outSek": json_number(self.out_sek), "lastSeen": self.last_seen}


def alias_key_of(tx: Mapping[str, Any]) -> str:
  raw = js_trim(tx.get("original_description") or "") or js_trim(tx.get("description") or "") or js_trim(tx.get("merchant_name") or "") or ""
  return (normalize_counterparty_name(raw) or raw.lower()) if raw else ""


def bank_stats_by_key(rows: Sequence[Mapping[str, Any]]) -> dict[str, BankStats]:
  """Bank-side money per alias key."""
  out: dict[str, BankStats] = {}
  for r in rows:
    key = alias_key_of(r)
    if not key:
      continue
    amount = _num(r.get("amount_sek") if r.get("amount_sek") is not None else r.get("amount"))
    s = out.setdefault(key, BankStats())
    s.count += 1
    if amount > 0:
      s.in_sek += amount
    else:
      s.out_sek += abs(amount)
    date = pg_value(r.get("date"))
    if not s.last_seen or date > s.last_seen:
      s.last_seen = date
  for s in out.values():
    s.in_sek = round_ore(s.in_sek)
    s.out_sek = round_ore(s.out_sek)
  return out


def _sum(keys: Sequence[str], stats: Mapping[str, BankStats]) -> BankStats:
  s = BankStats()
  for k in keys:
    b = stats.get(k)
    if b is None:
      continue
    s.count += b.count
    s.in_sek += b.in_sek
    s.out_sek += b.out_sek
    if b.last_seen and (not s.last_seen or b.last_seen > s.last_seen):
      s.last_seen = b.last_seen
  s.in_sek = round_ore(s.in_sek)
  s.out_sek = round_ore(s.out_sek)
  return s


def _coalesce(*values: Any) -> Any:
  """`a ?? b ?? null`: the first value that is not null or undefined."""
  return next((v for v in values if v is not None), None)


def _role_list(row: Mapping[str, Any]) -> list[str]:
  roles: list[str] = []
  if row["roles"]["supplierId"]:
    roles.append("supplier")
  if row["roles"]["customerId"]:
    roles.append("customer")
  return roles


def _matches(q: str, *fields: str | None) -> bool:
  if not q:
    return True
  needle = q.lower()
  return any(f and needle in f.lower() for f in fields)


def compose_counterparts(
  *,
  parties: Sequence[Mapping[str, Any]],
  aliases: Sequence[Mapping[str, Any]],
  bank: Mapping[str, BankStats],
  q: str | None = None,
  rank: Callable[[str], int] | None = None,
) -> dict[str, Any]:
  """Pure composition of the list from its three sources; the loaders sit below. `rank` orders names as
  localeCompare(..., 'sv') does (api.parties.collation.sv_key over the row names)."""
  query = js_trim(q or "")
  by_party: dict[str, list[Mapping[str, Any]]] = {}
  unowned: list[Mapping[str, Any]] = []
  for a in aliases:
    if a.get("party_id"):
      by_party.setdefault(str(a["party_id"]), []).append(a)
    else:
      unowned.append(a)

  rows: list[dict[str, Any]] = []
  money: dict[int, tuple[Decimal, Decimal]] = {}
  for p in parties:
    owned = by_party.get(p["id"], [])
    keys = [a["alias_key"] for a in owned]
    b = _sum(keys, bank)
    known = next((a for a in owned if a.get("what")), owned[0] if owned else None)
    seed = match_seed_text(p["displayName"])
    use_bank = b.count > 0
    ledger = p.get("stats")
    # A suggestion still carries the ledger's head-of-text name; when the directory knows the brand behind it, the
    # brand is the name. Not when the stored name is a legal entity: one brand can be several. A confirmed record
    # keeps the name the person gave it.
    is_entity = has_legal_form(p["displayName"]) or has_country_word(p["displayName"])
    seed_name = seed.name if p["status"] == "suggested" and seed and not is_entity and seed.name.lower() != p["displayName"].lower() else None
    shown = seed_name if seed_name is not None else (strip_trailing_when_and_who(p["displayName"]) if p["status"] == "suggested" else p["displayName"])
    in_sek = b.in_sek if use_bank else round_ore(_num(ledger["revenueSek"]) if ledger else Decimal(0))
    out_sek = b.out_sek if use_bank else round_ore(_num(ledger["expenseSek"]) if ledger else Decimal(0))
    row = {
      "id": p["id"],
      "partyId": p["id"],
      "name": shown,
      "what": _coalesce(known.get("what") if known else None, seed.what if seed else None),
      "kind": _coalesce(known.get("kind") if known else None, "person" if p["kind"] == "person" else "merchant"),
      "rail": _coalesce(known.get("rail") if known else None),
      "country": _coalesce(p.get("country"), known.get("country") if known else None),
      "logoDomain": seed.logo_domain if seed else None,
      "status": p["status"],
      "roles": _role_list(p),
      "defaultRoles": p["defaultRoles"],
      "orgNumber": p.get("orgNumber"),
      "account": ledger.get("dominantAccount") if ledger else None,
      "accountName": ledger.get("dominantAccountName") if ledger else None,
      "count": b.count if use_bank else (ledger["occurrences"] if ledger else 0),
      "inSek": None,
      "outSek": None,
      "lastSeen": b.last_seen if use_bank else (ledger.get("lastSeen") if ledger else None),
      "aliasKeys": keys,
      "statsSource": "bank" if use_bank else "ledger" if ledger else "none",
      "reason": p.get("reason") if p["status"] == "suggested" else None,
      "rhythm": ledger.get("rhythm") if ledger else None,
      "source": known.get("source") if known else None,
    }
    money[id(row)] = (in_sek, out_sek)
    rows.append(row)

  # Readings with no party yet, grouped by the name the resolver gave them.
  by_name: dict[str, list[Mapping[str, Any]]] = {}
  unnamed = 0
  for a in unowned:
    nameable = a.get("band") != "nil" and bool(a.get("display_name")) and a.get("kind") not in _OFF_LIST_KINDS
    if not nameable:
      unnamed += bank[a["alias_key"]].count if a["alias_key"] in bank else 0
      continue
    by_name.setdefault(js_trim(a["display_name"]).lower(), []).append(a)
  party_names = {js_trim(p["displayName"]).lower() for p in parties}
  for name_key, group in by_name.items():
    if name_key in party_names:
      # Same name as a party the resolver did not link: count it there.
      party = next((r for r in rows if r["partyId"] and js_trim(r["name"]).lower() == name_key), None)
      if party is not None:
        extra = _sum([a["alias_key"] for a in group], bank)
        party["aliasKeys"].extend(a["alias_key"] for a in group)
        party["count"] += extra.count
        in_sek, out_sek = money[id(party)]
        money[id(party)] = (round_ore(in_sek + extra.in_sek), round_ore(out_sek + extra.out_sek))
        if extra.last_seen and (not party["lastSeen"] or extra.last_seen > party["lastSeen"]):
          party["lastSeen"] = extra.last_seen
        if party["statsSource"] == "none" and extra.count:
          party["statsSource"] = "bank"
        continue
    keys = [a["alias_key"] for a in group]
    b = _sum(keys, bank)
    first = group[0]
    known = next((a for a in group if a.get("what")), first)
    seed = match_seed_text(first["display_name"])
    row = {
      "id": f"alias:{first['alias_key']}",
      "partyId": None,
      "name": first["display_name"],
      "what": known.get("what"),
      "kind": known.get("kind"),
      "rail": known.get("rail"),
      "country": known.get("country"),
      "logoDomain": seed.logo_domain if seed else None,
      "status": "tentative" if any(a.get("band") == "tentative" for a in group) else "read",
      "roles": [],
      "defaultRoles": ["customer"] if b.in_sek > b.out_sek else ["supplier"],
      "orgNumber": None,
      "account": None,
      "accountName": None,
      "count": b.count,
      "inSek": None,
      "outSek": None,
      "lastSeen": b.last_seen,
      "aliasKeys": keys,
      "statsSource": "bank" if b.count else "none",
      "reason": None,
      "rhythm": None,
      "source": known.get("source"),
    }
    money[id(row)] = (b.in_sek, b.out_sek)
    rows.append(row)

  # Bank strings nobody has read yet count as unnamed too.
  seen = {a["alias_key"] for a in aliases}
  for key, s in bank.items():
    if key not in seen:
      unnamed += s.count

  for row in rows:
    in_sek, out_sek = money[id(row)]
    row["inSek"], row["outSek"] = json_number(in_sek), json_number(out_sek)

  # Your counterparts first, then the ones the ledger recognised but nobody has adopted. Sorted by money inside each
  # group, so the page reads as the register it is rather than as a queue of proposals.
  filtered = [r for r in rows if _matches(query, r["name"], r["orgNumber"], r["what"])]
  filtered.sort(key=lambda r: (-int(r["status"] == "confirmed"), -(_num(r["inSek"]) + _num(r["outSek"])), rank(r["name"]) if rank else 0))

  return {
    "rows": filtered,
    "counts": {
      "total": len(rows),
      "confirmed": sum(1 for r in rows if r["status"] == "confirmed"),
      "suggested": sum(1 for r in rows if r["status"] == "suggested"),
      "read": sum(1 for r in rows if r["status"] == "read"),
      "tentative": sum(1 for r in rows if r["status"] == "tentative"),
      "unnamedTransactions": unnamed,
    },
  }


async def get_counterpart_list(session: AsyncSession, company_id: UUID | str, *, q: str | None = None, period: RegisterPeriod | None = None) -> dict[str, Any]:
  period_ = period or "12m"
  since = period_start(period_)
  register = await get_register(session, company_id, view="all", period=period_)
  # `.catch(() => [])`: an unreadable alias table reads as none.
  try:
    async with session.begin_nested():
      aliases = [
        dict(r)
        for r in (
          await session.execute(
            text(
              "SELECT alias_key, party_id::text AS party_id, display_name, kind, rail, country, what, band, source FROM counterparty_aliases WHERE company_id = CAST(:c AS uuid) AND superseded_at IS NULL ORDER BY alias_key ASC"
            ),
            {"c": str(company_id)},
          )
        ).mappings()
      ]
  except Exception:
    aliases = []
  transactions = [
    dict(r)
    for r in (
      await session.execute(
        text(
          "SELECT amount, amount_sek, date, original_description, description, merchant_name FROM transactions WHERE company_id = CAST(:c AS uuid) AND is_ignored = false AND (CAST(:since AS text) IS NULL OR date >= CAST(CAST(:since AS text) AS date)) ORDER BY date ASC, id ASC"
        ),
        {"c": str(company_id), "since": since},
      )
    ).mappings()
  ]
  bank = bank_stats_by_key(transactions)
  names = [r["displayName"] for r in register["rows"]] + [a["display_name"] for a in aliases if a.get("display_name")]
  names += [strip_trailing_when_and_who(n) for n in names]
  seeds = [s.name for s in (match_seed_text(n) for n in names) if s]
  rank = await sv_key([*names, *seeds], session)
  composed = compose_counterparts(parties=register["rows"], aliases=aliases, bank=bank, q=q, rank=rank)
  return {**composed, "period": period_, "scbConfigured": is_scb_configured()}
