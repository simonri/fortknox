"""Parties, phase 1c: the suggestion pipeline (port of src/lib/parties/suggest.ts, ported early by parties.api.01).

Turns what the ledger already knows about a company into suggested parties so a migrant's register is full on
arrival. Inputs are the observed parties (posted vouchers grouped by ledger key, get_observed_parties) and the hard
keys read from documents linked to those vouchers (get_ledger_key_evidence, reports' RPC). Output is a list of items
for apply_party_suggestions, which writes parties with status 'suggested' and never merges on name.

Items, reasons and facts are the TS's JSON objects (the RPC reads them as jsonb). Money in a grouped reason is summed
as Decimal and rounded with roundOre.
"""

import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.money import round_ore
from api.parties import rpc
from api.parties.ledger_key import core_key, display_name_from_voucher_text, legacy_ledger_key
from api.parties.name_extract import extract_name_candidates, extract_vat_numbers
from api.parties.observed import OBSERVED_PARTIES_MAX, ObservedParty, get_observed_parties
from api.parties.register import _num, json_number
from api.reports import service as reports


def _voucher_texts(observed: Mapping[str, Any]) -> list[str]:
  """The voucher texts under a key, most common first, at most three."""
  out: list[str] = []
  for t in [observed.get("name"), *(observed.get("variants") or [])]:
    v = js_trim(t or "")
    if v and v not in out:
      out.append(v)
    if len(out) == 3:
      break
  return out


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _pick_name(observed: Mapping[str, Any], evidence: Mapping[str, Any] | None) -> dict[str, Any]:
  # A printed supplier name from a document beats the voucher text, which is upper-cased, truncated and prefixed by
  # whatever the source system did.
  names = evidence.get("names") if evidence else None
  printed = names[0].get("name") if names else None
  if printed and _utf16_len(printed) >= 2:
    return {"display": printed, "legal": printed}
  # Assistant-written descriptions bury the company in a sentence; a legal form or a country word in the text names it
  # better than the head does.
  candidates = [c for t in _voucher_texts(observed) for c in extract_name_candidates(t)]
  anchored = (
    next((c for c in candidates if c.source == "legal_form" and not c.foreign), None)
    or next((c for c in candidates if c.source == "legal_form"), None)
    or next((c for c in candidates if c.source == "country"), None)
  )
  if anchored is not None:
    out: dict[str, Any] = {"display": anchored.name}
    if anchored.country:
      out["country"] = anchored.country
    out["foreign"] = anchored.foreign
    out["anchored"] = anchored.source == "legal_form"
    return out
  head = next((c for c in candidates if c.source == "head"), None)
  picked: dict[str, Any] = {"display": display_name_from_voucher_text(observed.get("name") or observed["key"])}
  if head is not None and head.country:
    picked["country"] = head.country
  if head is not None and head.foreign:
    picked["foreign"] = True
  return picked


def _identities_from(evidence: Mapping[str, Any] | None) -> list[dict[str, Any]]:
  if not evidence:
    return []
  out: list[dict[str, Any]] = []
  for scheme in ("bankgiro", "plusgiro"):
    for e in evidence.get(scheme) or []:
      out.append({"scheme": scheme, "value": e["value"], "first_seen": e.get("first_seen"), "last_seen": e.get("last_seen"), "seen_count": e.get("n")})
  return out


def build_suggestions(
  *,
  observed: Sequence[ObservedParty],
  evidence: Sequence[Mapping[str, Any]],
  existing: Sequence[Mapping[str, Any]],
  archived_org_holders: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
  """Pure: decide what each observed party key becomes. Only keys the pre-classifier calls 'party' continue; the rest
  are returned as skipped so callers can show why "Inköp av varor" is not a supplier.

  `archived_org_holders` are the archived parties that still hold an org number. They are out of every name and alias
  lookup, but the unique index on (company, org number) counts them until they are merged away, so the hard key is
  still theirs."""
  evidence_by_key = {e["key"]: e for e in evidence}
  by_org: dict[str, Mapping[str, Any]] = {}
  by_alias: dict[str, Mapping[str, Any]] = {}
  by_core: dict[str, list[Mapping[str, Any]]] = {}
  # Exact legal names, legal form included: registered company names are unique in Sweden. Never a fuzzy match;
  # never without the form.
  by_legal_name: dict[str, Mapping[str, Any]] = {}
  for p in existing:
    if p.get("org_number") and p["org_number"] not in by_org:
      by_org[p["org_number"]] = p
    for n in (p.get("display_name"), p.get("legal_name")):
      k = js_trim(n or "").lower()
      if k and k not in by_legal_name:
        by_legal_name[k] = p
    for a in p.get("alias_keys") or []:
      by_alias.setdefault(a, p)
    c = core_key(p["display_name"])
    if c:
      by_core.setdefault(c, []).append(p)
    for a in p.get("alias_keys") or []:
      ac = core_key(a)
      if ac and ac != c:
        by_core.setdefault(ac, []).append(p)

  # Who holds each org number, archived holders included, and which party an id is: _settle_org_numbers needs both to
  # keep one org number on one party.
  org_holder = {o: str(p["id"]) for o, p in by_org.items()}
  for p in archived_org_holders:
    if p.get("org_number"):
      org_holder.setdefault(p["org_number"], str(p["id"]))
  existing_by_id = {str(p["id"]): p for p in existing}

  items: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []
  for o in observed:
    if o["label"] != "party":
      skipped.append({"key": o["key"], "label": o["label"]})
      continue
    ev = evidence_by_key.get(o["key"])
    orgs = (ev.get("orgs") if ev else None) or []
    org = orgs[0]["org"] if len(orgs) == 1 else None
    name = _pick_name(o, ev)
    existing_party = (by_org.get(org) if org else None) or by_alias.get(o["key"])
    if existing_party is None:
      # A party claimed under the pre-2026-09-04 key keeps its vouchers: the old key is still an alias on it, and the
      # same texts now produce the new key.
      for t in _voucher_texts(o):
        legacy = by_alias.get(legacy_ledger_key(t))
        if legacy is not None:
          existing_party = legacy
          break
    attach = ("org_number" if org and by_org.get(org) is existing_party else "alias_key") if existing_party is not None else "new"
    if existing_party is None and name.get("anchored"):
      by_name = by_legal_name.get(js_trim(name["display"]).lower())
      # A different org number on either side means a different company with a confusable name.
      if by_name is not None and (not org or not by_name.get("org_number") or by_name["org_number"] == org):
        existing_party = by_name
        attach = "legal_name"
    reason: dict[str, Any] = {
      "attach": attach,
      "occurrences": o["occurrences"],
      "expense_sek": o["expense_sek"],
      "revenue_sek": o["revenue_sek"],
      "first_seen": o["first_seen"],
      "last_seen": o["last_seen"],
      "docs": ev.get("docs", 0) if ev else 0,
      "self_docs": ev.get("self_docs", 0) if ev else 0,
      "dominant_account": o.get("dominant_account_number"),
    }
    if org:
      reason["org_number"] = org
    if len(orgs) > 1:
      reason["ambiguous_orgs"] = [x["org"] for x in orgs]
    if existing_party is None:
      similar = [p for p in by_core.get(core_key(o["key"]), []) if not org or p.get("org_number") != org]
      if similar:
        reason["similar_to"] = [{"party_id": str(p["id"]), "display_name": p["display_name"]} for p in similar[:6]]

    facts: list[dict[str, Any]] = []
    if o.get("dominant_account_number"):
      facts.append(
        {
          "field": "dominant_account",
          "value": {"account": o["dominant_account_number"], "share": o.get("dominant_account_share"), "count": o.get("dominant_account_count")},
          "source": "ledger",
          "reference": {"occurrences": o["occurrences"], "first_seen": o["first_seen"], "last_seen": o["last_seen"]},
        }
      )
    if o.get("cadence_days") is not None:
      facts.append({"field": "cadence_days", "value": o["cadence_days"], "source": "ledger", "reference": {"occurrences": o["occurrences"]}})
    if org:
      facts.append({"field": "org_number", "value": org, "source": "document", "reference": {"docs": orgs[0]["n"]}})
    if name.get("legal"):
      names = ev.get("names") if ev else None
      facts.append({"field": "legal_name", "value": name["legal"], "source": "document", "reference": {"docs": names[0]["n"] if names else 0}})
    # The texts themselves, so the registry picker can read a name out of them later without scanning the ledger.
    texts = _voucher_texts(o)
    if texts:
      facts.append({"field": "voucher_text", "value": texts, "source": "ledger", "reference": {"occurrences": o["occurrences"]}})
    if name.get("country"):
      facts.append({"field": "country", "value": name["country"], "source": "ledger", "reference": {"occurrences": o["occurrences"]}})
    # A single foreign VAT number written in the text is the counterpart's. Only on the expense side: a customer's
    # steers reverse charge on outgoing invoices and must come from a document or the person.
    text_vats = list(dict.fromkeys(v.vat for t in texts for v in extract_vat_numbers(t) if v.country != "SE"))
    expense, revenue = _num(o["expense_sek"]), _num(o["revenue_sek"])
    text_vat = text_vats[0] if len(text_vats) == 1 and expense >= revenue and expense > 0 else None
    vat_numbers = (ev.get("vat_numbers") if ev else None) or []
    document_vat = vat_numbers[0].get("vat") if vat_numbers else None
    if text_vat and not document_vat:
      facts.append({"field": "vat_number", "value": text_vat, "source": "ledger", "reference": {"occurrences": o["occurrences"]}})

    # Identities only when the hard key is unambiguous: a key that mixes two org numbers would otherwise attach one
    # supplier's bankgiro to another.
    identities = [] if len(orgs) > 1 else _identities_from(ev)
    vat = document_vat if document_vat is not None else text_vat

    item: dict[str, Any] = {"key": o["key"], "display_name": name["display"]}
    if name.get("legal"):
      item["legal_name"] = name["legal"]
    if name.get("anchored"):
      item["name_anchored"] = True
    item["kind"] = "company"
    item["origin"] = "document" if org else "ledger"
    if org:
      item["org_number"] = org
    if vat and len(orgs) <= 1:
      item["vat_number"] = vat
    if existing_party is not None:
      item["party_id"] = str(existing_party["id"])
    item.update({"alias_keys": [o["key"]], "reason": reason, "facts": facts, "identities": identities})
    items.append(item)
  return {"items": _group_by_legal_name(_settle_org_numbers(items, org_holder, existing_by_id)), "skipped": skipped}


def _settle_org_numbers(items: list[dict[str, Any]], org_holder: Mapping[str, str], existing_by_id: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
  """One org number, one party, settled before anything is written. An item reaches a party through an alias key or an
  exact legal name and brings an org number that party lacks; apply_party_suggestions then writes the number onto it,
  and the unique index refuses when another party of the company holds the number already (an archived one, or one this
  same run creates from another key). The org number is the harder key, so:

  - a number somebody holds sends the item to its holder;
  - a number nobody holds goes to the first existing party an item brings it to, and every other item with that number
    follows it there;
  - an existing party that already has a different number keeps it (the RPC never overwrites one), and claims nothing."""
  holder = dict(org_holder)
  for item in items:
    org, party_id = item.get("org_number"), item.get("party_id")
    if not org or not party_id or org in holder:
      continue
    party = existing_by_id.get(party_id)
    if party is not None and not party.get("org_number"):
      holder[org] = party_id
  for item in items:
    org, party_id = item.get("org_number"), item.get("party_id")
    holder_id = holder.get(org) if org else None
    if not holder_id or holder_id == party_id:
      continue
    if party_id and existing_by_id.get(party_id, {}).get("org_number"):
      continue
    item["party_id"] = holder_id
    item["reason"]["attach"] = "org_number"
    item["reason"].pop("similar_to", None)
  return items


def _group_by_legal_name(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Two keys that name the same legal person, legal form included, become one suggestion with both keys as aliases.
  Only for new items whose name is anchored on a legal form; hard keys and existing parties are already settled."""
  heads: dict[str, dict[str, Any]] = {}
  out: list[dict[str, Any]] = []
  for item in items:
    groupable = item.get("name_anchored") and not item.get("party_id") and not item.get("org_number")
    k = js_trim(item["display_name"]).lower() if groupable else None
    head = heads.get(k) if k else None
    if head is None:
      if k:
        heads[k] = item
      out.append(item)
      continue
    head["alias_keys"] = list(dict.fromkeys([*head["alias_keys"], *item["alias_keys"]]))
    hr, ir = head["reason"], item["reason"]
    hr["occurrences"] += ir["occurrences"]
    hr["expense_sek"] = json_number(round_ore(_num(hr["expense_sek"]) + _num(ir["expense_sek"])))
    hr["revenue_sek"] = json_number(round_ore(_num(hr["revenue_sek"]) + _num(ir["revenue_sek"])))
    hr["docs"] += ir["docs"]
    hr["self_docs"] += ir["self_docs"]
    if ir["first_seen"] < hr["first_seen"]:
      hr["first_seen"] = ir["first_seen"]
    if ir["last_seen"] > hr["last_seen"]:
      hr["last_seen"] = ir["last_seen"]
    if not head.get("vat_number") and item.get("vat_number"):
      head["vat_number"] = item["vat_number"]
    head["identities"].extend(item["identities"])
    head_texts = next((f for f in head["facts"] if f["field"] == "voucher_text"), None)
    item_texts = next((f for f in item["facts"] if f["field"] == "voucher_text"), None)
    if head_texts and item_texts and isinstance(head_texts["value"], list) and isinstance(item_texts["value"], list):
      head_texts["value"] = list(dict.fromkeys([*head_texts["value"], *item_texts["value"]]))[:3]
    for f in item["facts"]:
      if f["field"] != "voucher_text" and not any(h["field"] == f["field"] for h in head["facts"]):
        head["facts"].append(f)
  return out


def _letters_and_numbers(s: str) -> str:
  """`s.replace(/[^\\p{L}\\p{N}]+/gu, ' ')`: every run of anything but letters and numbers becomes one space."""
  out: list[str] = []
  in_run = False
  for ch in s:
    if ch.isalpha() or unicodedata.category(ch).startswith("N"):
      out.append(ch)
      in_run = False
    elif not in_run:
      out.append(" ")
      in_run = True
  return "".join(out)


# merge_parties raises this when no id but the survivor's is left to merge.
_NOTHING_TO_MERGE = "nothing to merge"


def plan_duplicate_merges(parties: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """Live parties that are the same counterpart written the same way, and which of them survives. Exact name only,
  after case, whitespace and punctuation. The survivor is the one with an org number, then a confirmed one, then the
  oldest, so nothing a person recorded is lost."""
  groups: dict[str, list[Mapping[str, Any]]] = {}
  # One row per party: the same party listed twice is not its own namesake, and a plan to merge a party into itself is
  # what merge_parties refuses with "nothing to merge".
  seen: set[str] = set()
  for p in parties:
    if str(p["id"]) in seen:
      continue
    seen.add(str(p["id"]))
    k = js_trim(_letters_and_numbers(p["display_name"].lower()))
    if _utf16_len(k) < 2:
      continue
    groups.setdefault(k, []).append(p)
  plans: list[dict[str, Any]] = []
  for group in groups.values():
    if len(group) < 2:
      continue
    # Two different org numbers with one name are two companies: leave them.
    if len({p["org_number"] for p in group if p.get("org_number")}) > 1:
      continue

    def rank(p: Mapping[str, Any]) -> int:
      return 0 if p.get("org_number") else 1 if p["status"] == "confirmed" else 2

    ordered = sorted(group, key=lambda p: (rank(p), p["created_at"]))
    plans.append({"survivorId": str(ordered[0]["id"]), "mergedIds": [str(p["id"]) for p in ordered[1:]]})
  return plans


async def _unmerged_parties(session: AsyncSession, company_id: UUID | str, columns: str) -> list[dict[str, Any]]:
  # created_at alone is not a total order: every party one run creates shares a timestamp. The id settles it.
  rows = await session.execute(
    text(f"SELECT {columns} FROM parties WHERE company_id = CAST(:c AS uuid) AND merged_into IS NULL ORDER BY created_at ASC, id ASC"),
    {"c": str(company_id)},
  )
  return [dict(r) for r in rows.mappings()]


async def suggest_parties_for_company(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, from_date: str | None = None, limit: int | None = None, chunk_size: int | None = None
) -> dict[str, int]:
  """Run the pipeline for one company and persist the result. Safe to re-run: apply_party_suggestions is
  idempotent."""
  observed = await get_observed_parties(session, company_id, from_date=from_date, limit=limit if limit is not None else OBSERVED_PARTIES_MAX)
  evidence_data = await reports.get_ledger_key_evidence(session, company_id)
  evidence = evidence_data if isinstance(evidence_data, list) else []

  unmerged = await _unmerged_parties(session, company_id, "id, display_name, legal_name, org_number, alias_keys, status, archived_at")
  existing = [p for p in unmerged if not p["archived_at"]]
  archived_org_holders = [p for p in unmerged if p["archived_at"] and p["org_number"]]

  built = build_suggestions(observed=observed, evidence=evidence, existing=existing, archived_org_holders=archived_org_holders)
  items, skipped = built["items"], built["skipped"]
  summary = {"observed": len(observed), "suggested": len(items), "skipped": len(skipped), "created": 0, "attached": 0, "identities": 0, "facts": 0, "merged": 0}
  chunk = max(1, chunk_size if chunk_size is not None else 200)
  for i in range(0, len(items), chunk):
    try:
      r = await rpc.apply_party_suggestions(session, company_id, user_id, items[i : i + chunk])
    except rpc.RpcError as e:
      raise RuntimeError(f"apply_party_suggestions failed: {e.message}") from e
    for k in ("created", "attached", "identities", "facts"):
      summary[k] += (r or {}).get(k) or 0
  # The same name written the same way is one counterpart: fold the copies into the survivor the way a person would
  # with Slå ihop, undoable in the same way (merge_parties records a decision).
  live = [p for p in await _unmerged_parties(session, company_id, "id, display_name, org_number, status, created_at, archived_at") if not p["archived_at"]]
  for plan in plan_duplicate_merges(live):
    try:
      await rpc.merge_parties(session, company_id, user_id, plan["survivorId"], plan["mergedIds"], "Samma namn")
    except rpc.RpcError as e:
      # Nothing left to fold in (another run got there first) is the state this loop is after, not a failure.
      if _NOTHING_TO_MERGE in e.message.lower():
        continue
      raise RuntimeError(f"merge_parties failed: {e.message}") from e
    summary["merged"] += len(plan["mergedIds"])
  return summary
