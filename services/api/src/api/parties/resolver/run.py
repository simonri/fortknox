# ruff: noqa: E501 (the reads keep their statements on single lines)
"""Counterpart resolver, the run (port of src/lib/parties/resolver/run.ts, ported early by parties.api.01): for one
company, every distinct transaction string without a live alias goes through the ladder and gets one.

  pre-pass  ->  document  ->  booked before  ->  directory  ->  legal name  ->  model  ->  verify  ->  alias row

The model sees only what the earlier rungs left, each line with the register parties that resemble it as candidates.
Readings the model was half sure of go through the verify pass before they are stored. Link-band model readings are
offered to the shared directory, which takes them only when a second company produced the same one.

Everything written is a display-time overlay. Turning the resolver off (FORTKNOX_COUNTERPARTY_RESOLVER_MODE=off) leaves
the ledger and the transactions exactly as they were. Accounted ran this with the service-role client because the
shared directory has no member policies; here the session's company scope does not reach counterparty_directory (it
has no company column), and every company table is filtered on the company explicitly.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.parties.classify import GENERIC_WORDS
from api.parties.collation import sv_key
from api.parties.directory import PromotionCandidate, lookup_directory, promote_if_shared
from api.parties.ledger_key import ledger_key
from api.parties.register import _num
from api.parties.resolver import model_reading
from api.parties.resolver.model_reading import ModelReading, ReaderCandidate, ReaderLine, VerifyLine
from api.parties.resolver.plan import AliasDecision, DirectoryHit, DocumentHit, IdentityHit, LedgerHit, PlanInput, RegisterMatch, plan_alias
from api.parties.resolver.preclean import Precleaned, preclean
from api.settings import settings
from api.workspace import service as workspace_service

_log = create_logger("parties.resolver")

type ResolverMode = Literal["off", "act"]


def resolver_mode() -> ResolverMode:
  return "off" if (settings.COUNTERPARTY_RESOLVER_MODE or "act").lower() == "off" else "act"


@dataclass(slots=True)
class RunSummary:
  company_id: str
  strings: int = 0
  already_resolved: int = 0
  planned: int = 0
  by_band: dict[str, int] = field(default_factory=lambda: {"link": 0, "tentative": 0, "nil": 0})
  by_source: dict[str, int] = field(default_factory=dict)
  model_lines: int = 0
  # Strings whose model batch failed: left without an alias, so the next run reads them again.
  model_failed: int = 0
  verified: int = 0
  promoted: int = 0
  written: int = 0
  # Only on a dry run.
  decisions: list[AliasDecision] | None = None

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {
      "companyId": self.company_id,
      "strings": self.strings,
      "alreadyResolved": self.already_resolved,
      "planned": self.planned,
      "byBand": dict(self.by_band),
      "bySource": dict(self.by_source),
      "modelLines": self.model_lines,
      "modelFailed": self.model_failed,
      "verified": self.verified,
      "promoted": self.promoted,
      "written": self.written,
    }
    if self.decisions is not None:
      out["decisions"] = [d.to_dict() for d in self.decisions]
    return out


@dataclass(slots=True)
class Group:
  raw: str
  pre: Precleaned
  tx_ids: list[str] = field(default_factory=list)
  count: int = 0
  amount_abs: Decimal = Decimal(0)
  # Signed sum, so the group's direction is the majority direction.
  amount_net: Decimal = Decimal(0)
  currency: str = "SEK"
  # ledger_key() of the text a booking of these rows carries, so a party whose vouchers already hold this text is
  # found without a model.
  ledger_keys: list[str] = field(default_factory=list)


_PAGE = 1000


async def _load_transactions(session: AsyncSession, company_id: str, since_days: int) -> list[dict[str, Any]]:
  since = (datetime.now(UTC) - timedelta(days=since_days)).date().isoformat()
  try:
    async with session.begin_nested():
      result = await session.execute(
        text(
          "SELECT id::text AS id, original_description, description, amount, currency, merchant_name FROM transactions WHERE company_id = CAST(:c AS uuid) AND date >= CAST(CAST(:since AS text) AS date) ORDER BY date DESC LIMIT :lim"
        ),
        {"c": company_id, "since": since, "lim": _PAGE * 20},
      )
  except DBAPIError as e:
    raise RuntimeError(f"transactions: {pg_error_message(e)}") from e
  return [dict(r) for r in result.mappings()]


def _utf16_slice(s: str, n: int) -> str:
  """s.slice(0, n) in UTF-16 code units (a split surrogate pair keeps its lone high half out of the result)."""
  units = s.encode("utf-16-le", "surrogatepass")
  if len(units) <= n * 2:
    return s
  return units[: n * 2].decode("utf-16-le", errors="ignore")


def group_strings(rows: Sequence[dict[str, Any]]) -> dict[str, Group]:
  groups: dict[str, Group] = {}
  for r in rows:
    raw = _utf16_slice(js_trim(r.get("original_description") or "") or js_trim(r.get("description") or "") or js_trim(r.get("merchant_name") or "") or "", 500)
    if len(raw.encode("utf-16-le", "surrogatepass")) < 4:
      continue
    pre = preclean(raw)
    key = pre.alias_key
    g = groups.get(key)
    if g is None:
      g = Group(raw=raw, pre=pre, currency=r.get("currency") or "SEK")
    for k in (ledger_key(raw), ledger_key(r.get("description"))):
      if k and k not in g.ledger_keys:
        g.ledger_keys.append(k)
    g.tx_ids.append(str(r["id"]))
    g.count += 1
    amount = _num(r.get("amount"))
    g.amount_abs += abs(amount)
    g.amount_net += amount
    groups[key] = g
  return groups


async def _load_live_alias_keys(session: AsyncSession, company_id: str, keys: list[str]) -> set[str]:
  live: set[str] = set()
  for i in range(0, len(keys), 200):
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text(
            "SELECT alias_key FROM counterparty_aliases WHERE company_id = CAST(:c AS uuid) AND superseded_at IS NULL AND alias_key = ANY(CAST(:keys AS text[]))"
          ),
          {"c": company_id, "keys": keys[i : i + 200]},
        )
    except DBAPIError as e:
      raise RuntimeError(f"counterparty_aliases: {pg_error_message(e)}") from e
    live.update(rows.scalars().all())
  return live


async def _load_document_hits(session: AsyncSession, company_id: str, tx_ids: list[str]) -> dict[str, DocumentHit]:
  hits: dict[str, DocumentHit] = {}
  for i in range(0, len(tx_ids), 200):
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text(
            "SELECT matched_transaction_id::text AS matched_transaction_id, extracted_data FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND matched_transaction_id = ANY(CAST(:ids AS text[])::uuid[])"
          ),
          {"c": company_id, "ids": tx_ids[i : i + 200]},
        )
    except DBAPIError as e:
      # The inbox is an extension; a deployment without it has no table.
      _log.info("invoice_inbox_items not readable, skipping document hits", {"message": pg_error_message(e)})
      return hits
    for r in rows.mappings():
      data = r["extracted_data"] if isinstance(r["extracted_data"], dict) else None
      supplier = data.get("supplier") if data and isinstance(data.get("supplier"), dict) else None
      name = js_trim(supplier["name"]) if supplier and isinstance(supplier.get("name"), str) else ""
      if r["matched_transaction_id"] and name:
        hits[r["matched_transaction_id"]] = DocumentHit(supplier_name=_utf16_slice(name, 200), country=supplier.get("country") if supplier else None)
  return hits


async def _load_parties(session: AsyncSession, company_id: str) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text(
          "SELECT id::text AS id, display_name, alias_keys, status FROM parties WHERE company_id = CAST(:c AS uuid) AND archived_at IS NULL AND merged_into IS NULL ORDER BY id"
        ),
        {"c": company_id},
      )
  except DBAPIError as e:
    raise RuntimeError(f"parties: {pg_error_message(e)}") from e
  return [dict(r) for r in rows.mappings()]


# Words that name a kind of thing, not a company: a candidate offered on "hotel" or "utlägg" alone misled the model.
_STOP = frozenset(
  {
    *GENERIC_WORDS,
    *("sverige", "sweden", "stockholm", "göteborg", "malmö", "group", "holding", "international", "online", "services", "service", "company"),
    *("hotel", "hotell", "restaurang", "restaurant", "cafe", "café", "bistro", "krog", "pizzeria", "bageri", "kiosk", "butik", "shop", "store"),
    *("test", "kund", "pris", "aktiebolag", "limited", "systems", "software", "solutions", "consulting", "media", "design", "digital", "studio", "partners"),
  }
)
_NOT_TOKEN = js_re(r"[^a-z0-9åäöé]+", "g")


def _name_tokens(s: str) -> list[str]:
  return [t for t in _NOT_TOKEN.sub(" ", s.lower()).split(" ") if len(t) >= 4 and t not in _STOP]


def candidates_for(text_: str, parties: Sequence[dict[str, Any]], rank: Callable[[str], int] | None = None) -> list[RegisterMatch]:
  """Register parties that share a token with the text, most overlap first, at most five. `rank` orders names as
  localeCompare(..., 'sv') does."""
  t = set(_name_tokens(text_))
  if not t:
    return []
  scored: list[tuple[dict[str, Any], int]] = []
  for p in parties:
    score = sum(1 for x in _name_tokens(p["display_name"]) if x in t)
    if score > 0:
      scored.append((p, score))
  scored.sort(key=lambda ps: (-ps[1], rank(ps[0]["display_name"]) if rank else 0))
  return [RegisterMatch(party_id=p["id"], name=p["display_name"]) for p, _ in scored[:5]]


_NON_DIGITS = js_re(r"\D", "g")
_LEADING_ZEROS = js_re(r"^0+")


def _giro_digits(value: str) -> str:
  return _LEADING_ZEROS.sub("", _NON_DIGITS.sub("", value), count=1)


async def _load_party_giros(session: AsyncSession, company_id: str) -> dict[str, str]:
  """Giro numbers the register already knows, by digits only."""
  out: dict[str, str] = {}
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text(
          "SELECT party_id::text AS party_id, scheme, value FROM party_identities WHERE company_id = CAST(:c AS uuid) AND scheme IN ('bankgiro', 'plusgiro') ORDER BY id"
        ),
        {"c": company_id},
      )
  except DBAPIError as e:
    _log.info("party_identities not readable, skipping giro anchors", {"message": pg_error_message(e)})
    return out
  for r in rows.mappings():
    digits = _giro_digits(r["value"])
    if digits:
      out[f"{'pg' if r['scheme'] == 'plusgiro' else 'bg'}:{digits}"] = r["party_id"]
  return out


def _party_by_ledger_key(parties: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """Parties by the ledger keys their vouchers carry; a confirmed party wins a shared key."""
  m: dict[str, dict[str, Any]] = {}
  for p in parties:
    for k in p.get("alias_keys") or []:
      if k not in m or p["status"] == "confirmed":
        m[k] = p
  return m


def _party_by_name(parties: Sequence[dict[str, Any]]) -> dict[str, str]:
  m: dict[str, str] = {}
  for p in parties:
    k = js_trim(p["display_name"]).lower()
    if k not in m or p["status"] == "confirmed":
      m[k] = p["id"]
  return m


_GIRO_KEY = js_re(r"^(bg|pg):")


@dataclass(slots=True)
class _ForModel:
  group: Group
  line: ReaderLine
  candidates_by_id: dict[str, RegisterMatch]


async def resolve_company_counterparts(
  session: AsyncSession, company_id: UUID | str, *, since_days: int = 400, max_model_lines: int = 400, use_model: bool = True, dry_run: bool = False
) -> RunSummary:
  c = str(company_id)
  # A company that switched AI off gets every rung but the model.
  use_model = use_model and not await workspace_service.is_ai_switched_off(session, c)
  summary = RunSummary(company_id=c)

  rows = await _load_transactions(session, c, since_days)
  groups = group_strings(rows)
  summary.strings = len(groups)
  if not groups:
    return summary

  live = set() if dry_run else await _load_live_alias_keys(session, c, list(groups))
  pending = [g for g in groups.values() if g.pre.alias_key not in live]
  summary.already_resolved = len(groups) - len(pending)
  if not pending:
    return summary

  doc_hits = await _load_document_hits(session, c, [tx for g in pending for tx in g.tx_ids])
  parties = await _load_parties(session, c)
  giros = await _load_party_giros(session, c)
  by_name = _party_by_name(parties)
  by_ledger_key = _party_by_ledger_key(parties)
  name_by_id = {p["id"]: p["display_name"] for p in parties}
  rank = await sv_key((p["display_name"] for p in parties), session)

  # Rungs one to four, per string.
  first_pass: list[tuple[Group, AliasDecision]] = []
  for_model: list[_ForModel] = []
  i = 0
  for group in pending:
    doc = next((doc_hits[t] for t in group.tx_ids if t in doc_hits), None)
    if doc is not None:
      doc.party_id = by_name.get(doc.supplier_name.lower())
    directory = await lookup_directory(session, group.pre)
    dir_hit = (
      DirectoryHit(
        name=directory.name,
        kind=directory.kind,
        confidence=directory.confidence,
        country=directory.country,
        what=directory.what,
        rail=directory.rail,
        party_id=by_name.get(directory.name.lower()),
        via_giro=bool(_GIRO_KEY.search(directory.key)),
      )
      if directory is not None
      else None
    )
    identity: IdentityHit | None = None
    if group.pre.giro:
      party_id = giros.get(f"{group.pre.giro.scheme}:{_giro_digits(group.pre.giro.value)}")
      name = name_by_id.get(party_id) if party_id else None
      if party_id and name:
        identity = IdentityHit(party_id=party_id, name=name)
    booked = next((by_ledger_key[k] for k in group.ledger_keys if k in by_ledger_key), None)
    ledger = LedgerHit(party_id=booked["id"], name=booked["display_name"], confirmed=booked["status"] == "confirmed") if booked else None
    decision = plan_alias(PlanInput(pre=group.pre, identity=identity, document=doc, directory=dir_hit, ledger=ledger))
    candidates = candidates_for(group.pre.text, parties, rank)
    first_pass.append((group, decision))
    needs_model = decision.band == "nil" and decision.source == "anchor" and group.pre.label in ("party", "unsure", "authority", "bank", "intermediary")
    if needs_model and use_model and len(for_model) < max_model_lines:
      i += 1
      candidates_by_id = {f"p{k + 1}": cand for k, cand in enumerate(candidates)}
      for_model.append(
        _ForModel(
          group=group,
          candidates_by_id=candidates_by_id,
          line=ReaderLine(
            i=i,
            text=group.pre.text,
            amount=float(group.amount_abs / group.count) if group.count else 0.0,
            currency=group.currency,
            seen_count=group.count,
            company_count=1,
            rail=group.pre.rail,
            direction="in" if group.amount_net > 0 else "out",
            candidates=[ReaderCandidate(id=cid, name=cand.name) for cid, cand in candidates_by_id.items()],
          ),
        )
      )

  # Rung five and six: the model, then the verify pass on the medium band.
  readings: dict[int, ModelReading] = {}
  verdicts: dict[int, Literal["yes", "no", "unsure"]] = {}
  # Lines whose model batch failed. Planned without a reading they would be stored as a live nil alias, and a string with
  # a live alias is never read again: one outage would leave nobody named behind them for good.
  unread: set[int] = set()
  if for_model and model_reading.reader_available():
    summary.model_lines = len(for_model)
    readings.update(await model_reading.read_counterparts([f.line for f in for_model], failed=unread))
    summary.model_failed = len(unread)
    if unread:
      _log.error(
        "counterpart model reading failed; the strings stay unresolved for the next run",
        {"companyId": c, "modelFailed": len(unread), "modelLines": len(for_model)},
      )
    to_verify: list[VerifyLine] = []
    for f in for_model:
      r = readings.get(f.line.i)
      if r is not None and plan_alias(PlanInput(pre=f.group.pre, model=r, candidates_by_id=f.candidates_by_id)).needs_verify:
        proposed = f.candidates_by_id[r.pick].name if r.pick else r.counterpart
        to_verify.append(VerifyLine(i=f.line.i, text=f.line.text, proposed=proposed or ""))
    if to_verify:
      v = await model_reading.verify_counterparts(to_verify)
      verdicts.update(v)
      summary.verified = len(v)

  decisions: list[AliasDecision] = []
  for group, decision in first_pass:
    m = next((f for f in for_model if f.group is group), None)
    if m is None:
      decisions.append(decision)
      continue
    if m.line.i in unread:
      continue
    final = plan_alias(PlanInput(pre=group.pre, model=readings.get(m.line.i), candidates_by_id=m.candidates_by_id, verify=verdicts.get(m.line.i)))
    if final.party_id is None and final.display_name:
      final.party_id = by_name.get(final.display_name.lower())
    decisions.append(final)

  summary.planned = len(decisions)
  for d in decisions:
    summary.by_band[d.band] += 1
    summary.by_source[d.source] = summary.by_source.get(d.source, 0) + 1

  if dry_run:
    summary.decisions = decisions
    return summary

  # Store, then offer link-band model readings to the shared directory.
  for k in range(0, len(decisions), 200):
    chunk = decisions[k : k + 200]
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            INSERT INTO counterparty_aliases (company_id, alias_key, sample_text, party_id, display_name, kind, rail, country, what, source, confidence, band, model, verified)
            VALUES (CAST(:c AS uuid), :alias_key, :sample_text, CAST(:party_id AS uuid), :display_name, :kind, :rail, :country, :what, :source, :confidence, :band, :model, :verified)
          """),
          [
            {
              "c": c,
              "alias_key": d.alias_key,
              "sample_text": d.sample_text,
              "party_id": d.party_id,
              "display_name": d.display_name,
              "kind": d.kind,
              "rail": d.rail,
              "country": d.country,
              "what": d.what,
              "source": d.source,
              "confidence": Decimal(repr(d.confidence)),
              "band": d.band,
              "model": d.model,
              "verified": d.verified,
            }
            for d in chunk
          ],
        )
    except DBAPIError as e:
      _log.warn("alias insert failed", {"companyId": c, "message": pg_error_message(e), "rows": len(chunk)})
      continue
    summary.written += len(chunk)

  # A company that opted out of pooling offers nothing to the shared directory; promote_if_shared also leaves it out of
  # every count.
  offers = [
    PromotionCandidate(alias_key=d.alias_key, display_name=d.display_name, kind=d.kind, rail=d.rail, country=d.country, what=d.what)
    for d in decisions
    if d.source == "model" and d.band == "link" and d.display_name
  ]
  if offers and await workspace_service.is_pooling_on(session, c):
    for offer in offers:
      if await promote_if_shared(session, offer):
        summary.promoted += 1

  _log.info("counterparts resolved", {**summary.to_dict(), "bySource": json.dumps(summary.by_source, ensure_ascii=False, separators=(",", ":"))})
  return summary
