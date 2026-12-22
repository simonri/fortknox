"""Write actions of the account-keyed reconciliation surface (port of src/lib/reconciliation/actions.ts). Every door
(page route, v1, MCP commit executor) calls these; none of them links on its own.

Links never touch the ledger: they pair an outside row with an existing verifikat, so they are allowed in locked
periods and reversible by unmatch. Bookings (residual postings) are a separate action (residual.py).

Skattekonto links go through skatteverket's skattekonto-link (its stubs until skatteverket lands, RULINGS 14); bank
links through the bank engine (bank_reconciliation.py).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.utils import chunk
from api.events.bus import event_bus
from api.events.types import ReconciliationMatched, ReconciliationUnmatched, event
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.schemas import parse_account_key
from api.skatteverket import service as skatteverket
from api.skatteverket.service import SkattekontoLinkError
from api.transactions import service as transactions_service
from api.transactions.ignore import set_transaction_ignored

log = create_logger("reconciliation/actions")

type PairSkipCode = Literal[
  "UNSUPPORTED_PAIR_SHAPE",
  "ALREADY_LINKED",
  "ENTRY_NOT_FOUND",
  "ENTRY_REVERSED",
  "PAIR_NOT_CLOSED",
  # Skattekonto: a row goes the opposite way to everything the verifikat books on the account; no remainder turns a
  # pair around (crm#1846). The remedy is another verifikat, or booking the row.
  "WRONG_DIRECTION",
  "ROW_IGNORED",
  "NOT_FOUND",
  "LINK_RACE",
  "BANK_ANCHOR_REFUSED",
  # Ledger-only pair: a verifikat is not in the account's list of verifikat without a bank row.
  "ENTRY_NOT_OPEN",
  # Ledger-only pair: a verifikat is already settled against another verifikat.
  "ALREADY_SETTLED",
  # Bank: other rows already hold the verifikat's bank leg in the row's direction (GitHub #3507): book the row, or
  # unlink the other one first.
  "VOUCHER_BANK_LEG_CONSUMED",
  "UNKNOWN",
]

FACT_READ_CHUNK = 100

_SKATTEKONTO_SKIP: dict[str, PairSkipCode] = {
  "TRANSACTION_NOT_FOUND": "NOT_FOUND",
  "ALREADY_BOOKED": "ALREADY_LINKED",
  "ROW_IGNORED": "ROW_IGNORED",
  "ENTRY_NOT_FOUND": "ENTRY_NOT_FOUND",
  "ENTRY_ALREADY_LINKED": "ALREADY_LINKED",
  "INVALID_CANDIDATE": "PAIR_NOT_CLOSED",
  "WRONG_DIRECTION": "WRONG_DIRECTION",
  "NOT_LINKED": "UNKNOWN",
  "LINK_RACE": "LINK_RACE",
}

BANK_SKIP_CODE: dict[str, PairSkipCode] = {
  "TRANSACTION_NOT_FOUND": "NOT_FOUND",
  "TRANSACTION_OTHER_ACCOUNT": "NOT_FOUND",
  "TRANSACTION_IGNORED": "ROW_IGNORED",
  "TRANSACTION_ALREADY_LINKED": "ALREADY_LINKED",
  # Only the row's-own-account link asks it; the bank-anchor guard refuses the same row at the write.
  "CURRENCY_MISMATCH": "BANK_ANCHOR_REFUSED",
  "ENTRY_NOT_FOUND": "ENTRY_NOT_FOUND",
  "ENTRY_NOT_POSTED": "ENTRY_NOT_FOUND",
  "ENTRY_REVERSED": "ENTRY_REVERSED",
  "ENTRY_NOT_BANK_MOVEMENT": "ENTRY_NOT_OPEN",
  "NOT_SETTLED": "PAIR_NOT_CLOSED",
  "INVALID_SPLIT": "UNSUPPORTED_PAIR_SHAPE",
  "LINK_RACE": "LINK_RACE",
  # Its own code, not UNKNOWN: that one invited retries of a refusal that repeats (feedback seq 853921, 877706).
  "BANK_ANCHOR_REFUSED": "BANK_ANCHOR_REFUSED",
  # The verifikat has less left than the slice asks for.
  "OVER_ALLOCATED": "PAIR_NOT_CLOSED",
  # Its own code, not PAIR_NOT_CLOSED: the remedy is a verifikat of the row's own, not a residual (GitHub #3507).
  "VOUCHER_BANK_LEG_CONSUMED": "VOUCHER_BANK_LEG_CONSUMED",
  "WRITE_FAILED": "UNKNOWN",
}
"""The bank engine's refusals in this surface's vocabulary. PAIR_NOT_CLOSED is the amounts only (feedback seq 740266)."""


def _skip_for(err: BaseException) -> dict[str, Any]:
  """skipCodeFor: `{code, message, linked_external_ids?}`; a verifikat held by other rows names them."""
  if isinstance(err, SkattekontoLinkError):
    return {
      "code": _SKATTEKONTO_SKIP.get(err.code, "UNKNOWN"),
      "message": err.message,
      **({"linked_external_ids": err.linked_row_ids} if err.linked_row_ids else {}),
    }
  return {"code": "UNKNOWN", "message": str(err)}


def _bank_skip_code(code: str | None) -> PairSkipCode:
  return BANK_SKIP_CODE.get(code, "UNKNOWN") if code else "UNKNOWN"


@dataclass
class MatchPairsResult:
  dry_run: bool
  applied: list[dict[str, Any]] = field(default_factory=list)
  # Ledger-only pairs: verifikat settled against each other ({settlement_id, account_number, entries}).
  settled: list[dict[str, Any]] = field(default_factory=list)
  skipped: list[dict[str, Any]] = field(default_factory=list)
  considered: int = 0

  def as_dict(self) -> dict[str, Any]:
    return {"dry_run": self.dry_run, "applied": self.applied, "settled": self.settled, "skipped": self.skipped, "considered": self.considered}


def _pair_dict(pair: Mapping[str, Any]) -> dict[str, Any]:
  """The pair as the caller sent it (allocations and allow_remainder only when given)."""
  out: dict[str, Any] = {"external_ids": list(pair.get("external_ids") or []), "journal_entry_ids": list(pair.get("journal_entry_ids") or [])}
  if pair.get("allocations") is not None:
    out["allocations"] = pair["allocations"]
  if pair.get("allow_remainder") is not None:
    out["allow_remainder"] = pair["allow_remainder"]
  return out


@dataclass
class _PairFacts:
  entries: dict[str, dict[str, Any]]
  rows: dict[str, dict[str, bool]]


async def _read_pair_facts(session: AsyncSession, company_id: Any, kind: str, pairs: Sequence[Mapping[str, Any]]) -> _PairFacts:
  """What the commit would refuse before it looks at amounts, for every pair of one verifikat: batched reads of the
  verifikat and the outside rows. A malformed id is simply absent; a failed read raises."""
  entry_ids: list[str] = []
  row_ids: list[str] = []
  for pair in pairs:
    if len(pair["journal_entry_ids"]) != 1:
      continue
    if is_uuid(pair["journal_entry_ids"][0]) and pair["journal_entry_ids"][0] not in entry_ids:
      entry_ids.append(pair["journal_entry_ids"][0])
    for i in pair["external_ids"]:
      if is_uuid(i) and i not in row_ids:
        row_ids.append(i)

  row_facts: list[dict[str, Any]] = []
  for part in chunk(row_ids, FACT_READ_CHUNK):
    try:
      if kind == "bank":
        found = await db.rows(
          session,
          """
          SELECT t.id, t.journal_entry_id, t.is_ignored,
                 COALESCE((SELECT json_agg(json_build_object('role', l.role)) FROM transaction_voucher_links l WHERE l.transaction_id = t.id), '[]'::json)
                   AS transaction_voucher_links
            FROM transactions t WHERE t.company_id = CAST(:c AS uuid) AND t.id = ANY(CAST(:ids AS uuid[]))
          """,
          {"c": str(company_id), "ids": part},
        )
      else:
        found = await db.rows(
          session,
          "SELECT id, journal_entry_id, is_ignored FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
          {"c": str(company_id), "ids": part},
        )
    except Exception as err:
      raise db_error(err, "Kunde inte läsa raderna") from err
    for row in found:
      row_facts.append(
        {
          "id": row["id"],
          "journal_entry_id": row.get("journal_entry_id"),
          "is_ignored": row.get("is_ignored") is True,
          "bank_line": transactions_service.has_bank_line_junction_row(row.get("transaction_voucher_links")) if kind == "bank" else False,
        }
      )
      # A bank row's pointer blocks a link only while its verifikat is posted (#988).
      if kind == "bank" and row.get("journal_entry_id") and is_uuid(row["journal_entry_id"]) and row["journal_entry_id"] not in entry_ids:
        entry_ids.append(row["journal_entry_id"])

  entries: dict[str, dict[str, Any]] = {}
  for part in chunk(entry_ids, FACT_READ_CHUNK):
    try:
      found = await db.rows(
        session,
        "SELECT id, status, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": str(company_id), "ids": part},
      )
    except Exception as err:
      raise db_error(err, "Kunde inte läsa verifikaten") from err
    for e in found:
      entries[e["id"]] = e

  rows: dict[str, dict[str, bool]] = {}
  for r in row_facts:
    if kind == "bank":
      linked = r["bank_line"] or (r["journal_entry_id"] is not None and (entries.get(r["journal_entry_id"]) or {}).get("status") == "posted")
    else:
      linked = r["journal_entry_id"] is not None
    rows[r["id"]] = {"is_ignored": r["is_ignored"], "linked": bool(linked)}
  return _PairFacts(entries, rows)


def _entry_skip(facts: _PairFacts, journal_entry_id: str) -> tuple[PairSkipCode, str] | None:
  entry = facts.entries.get(journal_entry_id)
  if not entry:
    return "ENTRY_NOT_FOUND", f"Verifikationen {journal_entry_id} finns inte i företaget. Kontrollera id:t."
  if entry["status"] == "reversed":
    return "ENTRY_REVERSED", f"Verifikat {format_voucher(entry)} ({journal_entry_id}) är makulerat och kan inte kopplas."
  if entry["status"] != "posted":
    return "ENTRY_NOT_FOUND", f"Verifikationen {journal_entry_id} är inte bokförd."
  return None


def _row_skip(facts: _PairFacts, kind: str, external_id: str) -> tuple[PairSkipCode, str] | None:
  row = facts.rows.get(external_id)
  noun = "Transaktionen" if kind == "bank" else "Skattekonto-transaktionen"
  if not row:
    return "NOT_FOUND", f"{noun} {external_id} finns inte i företaget. Kontrollera id:t."
  if row["is_ignored"]:
    return "ROW_IGNORED", f"{noun} {external_id} är ignorerad. Återställ den innan du kopplar."
  if row["linked"]:
    return "ALREADY_LINKED", f"{noun} {external_id} är redan kopplad till en verifikation."
  return None


async def proposals_as_pairs(session: AsyncSession, company_id: Any, account_key: str, threshold: float) -> list[dict[str, Any]]:
  """proposalsAsPairs: the persisted proposals (skattekonto) or potential matches (bank) at or above `threshold`, as
  pairs. The rows of one combined skattekonto proposal become ONE pair (crm#128)."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return []
  if parsed.kind == "skattekonto":
    status = await skattekonto.get_skattekonto_reconciliation_status(session, company_id)
    if not status:
      return []
    pairs_by_entry: dict[str, dict[str, Any]] = {}
    for item in status.items["proposed"]:
      proposal = item.get("proposal")
      if not proposal or proposal["confidence"] < threshold:
        continue
      entry_id = proposal["journal_entry_id"]
      ids = proposal.get("external_ids") or [item["item_id"]]
      key = f"group:{entry_id}" if proposal.get("external_ids") else f"row:{item['item_id']}"
      if key not in pairs_by_entry:
        pairs_by_entry[key] = {"external_ids": list(ids), "journal_entry_ids": [entry_id]}
    return list(pairs_by_entry.values())
  if parsed.kind == "bank":

    async def run() -> list[dict[str, Any]]:
      return await db.rows(
        session,
        """
        SELECT id, potential_journal_entry_id, potential_match_confidence FROM transactions
         WHERE company_id = CAST(:c AS uuid) AND cash_account_id = CAST(:ca AS uuid) AND journal_entry_id IS NULL
           AND is_ignored = false AND potential_journal_entry_id IS NOT NULL
        """,
        {"c": str(company_id), "ca": parsed.cash_account_id},
      )

    found = await db.guarded(session, run, [])
    return [
      {"external_ids": [r["id"]], "journal_entry_ids": [r["potential_journal_entry_id"]]}
      for r in found
      if float(db.num(r.get("potential_match_confidence"))) >= threshold
    ]
  return []


def _remainder_of(link: Mapping[str, Any]) -> dict[str, Any]:
  """What the verifikat holds on the skattekonto account beyond the rows linked to it, only when it holds something."""
  return {"remainder_amount": link["remainder"]} if link.get("remainder") else {}


async def match_pairs(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  account_key: str,
  input_: Mapping[str, Any],
  *,
  dry_run: bool = False,
) -> MatchPairsResult | None:
  """matchPairs: link pairs on one account. A pair is one or many outside rows against exactly one verifikat (bank:
  independent links per transaction; skattekonto: all or nothing with the sum settling the verifikat), or on a bank
  account ONE transaction against SEVERAL verifikat (1:N, #1553): all or nothing. Any other shape is
  UNSUPPORTED_PAIR_SHAPE. A dry run validates shapes, resolves proposals and checks every verifikat and row against
  the ledger without writing. `input_`: {pairs?, use_proposals?, confidence_threshold?}. None for an unknown or manual
  account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None
  kind = parsed.kind

  pairs: list[dict[str, Any]] = [_pair_dict(p) for p in (input_.get("pairs") or [])]
  if input_.get("use_proposals"):
    pairs.extend(await proposals_as_pairs(session, company_id, account_key, float(input_.get("confidence_threshold") or 0)))

  # The skattekonto's ledger account (1630, or 2012 for an enskild firma that runs it there), once for every pair.
  skattekonto_account = await skatteverket.resolve_skattekonto_account(session, company_id) if kind == "skattekonto" else None
  result = MatchPairsResult(dry_run=dry_run)
  facts = await _read_pair_facts(session, company_id, kind, pairs) if dry_run else None
  method: Literal["manual", "proposal"] = "proposal" if input_.get("use_proposals") else "manual"

  async def emit_matched(external_id: str, journal_entry_id: str) -> None:
    await event_bus.emit(
      event(
        ReconciliationMatched(
          account_key=account_key, external_id=external_id, journal_entry_id=journal_entry_id, method=method, user_id=str(user_id), company_id=str(company_id)
        )
      ),
      session=session,
    )

  ledger_account: str | None = None

  async def resolve_ledger_account() -> str:
    nonlocal ledger_account
    if ledger_account:
      return ledger_account
    if kind != "bank":
      return "1930"
    found = await db.guarded(
      session,
      lambda: db.rows(
        session,
        "SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
        {"c": str(company_id), "id": parsed.cash_account_id},
      ),
      [],
    )
    ledger_account = (found[0].get("ledger_account") if len(found) == 1 else None) or "1930"
    return ledger_account

  def skip(pair: Mapping[str, Any], code: PairSkipCode, message: str) -> None:
    result.skipped.append({"pair": dict(pair), "code": code, "message": message})

  for pair in pairs:
    if len(pair["journal_entry_ids"]) != 1:
      journal_entry_ids = list(dict.fromkeys(pair["journal_entry_ids"]))
      is_split = len(pair["external_ids"]) == 1 and len(journal_entry_ids) >= 2
      if not is_split or kind != "bank":
        skip(
          pair,
          "UNSUPPORTED_PAIR_SHAPE",
          "Ett par är en eller flera händelser mot ett verifikat, eller en händelse mot flera verifikat."
          if kind == "bank" or not is_split
          else "allow_remainder hör till ett samlingsverifikat: en händelse mot flera verifikat kopplas bara när de tillsammans är exakt händelsens belopp."
          if pair.get("allow_remainder") is True
          else "Flera verifikat i samma par stöds inte på skattekontot: ett par är en eller flera händelser mot ett verifikat.",
        )
        continue
      # How many verifikat one row may split across is the engine's rule (refused as INVALID_SPLIT), not repeated here.
      given = pair.get("allocations")
      if given is not None:
        named = [a["journal_entry_id"] for a in given]
        named_set = set(named)
        covers = len(named_set) == len(named) and len(named_set) == len(journal_entry_ids) and all(i in named_set for i in journal_entry_ids)
        if not covers:
          skip(pair, "UNSUPPORTED_PAIR_SHAPE", "allocations måste ange ett belopp för varje verifikat i paret, och inga andra.")
          continue
      external_id = pair["external_ids"][0]
      allocation_input = [
        {"journal_entry_id": i, "amount": next((a["amount"] for a in (given or []) if a["journal_entry_id"] == i), None)} for i in journal_entry_ids
      ]
      try:
        account = await resolve_ledger_account()
        # One savepoint per helper call: a failed statement skips this pair and the request's transaction goes on,
        # as each PostgREST call of the TS stood alone.
        async with session.begin_nested():
          r = await bank.link_transaction_to_vouchers(session, company_id, external_id, allocation_input, user_id, account, dry_run=dry_run)
        if not r["success"] or r.get("allocations") is None:
          skip(pair, _bank_skip_code(r.get("code")), r.get("error") or "Kunde inte koppla")
          continue
        for a in r["allocations"]:
          result.applied.append({"external_id": external_id, "journal_entry_id": a["journal_entry_id"], "allocated_amount": a["amount"]})
          if not dry_run:
            await emit_matched(external_id, a["journal_entry_id"])
      except Exception as err:
        result.skipped.append({"pair": dict(pair), **_skip_for(err)})
      continue

    external_ids = list(dict.fromkeys(pair["external_ids"]))
    if not external_ids or len(external_ids) > 50:
      skip(pair, "UNSUPPORTED_PAIR_SHAPE", "Ett par kopplar mellan 1 och 50 händelser mot ett verifikat.")
      continue
    journal_entry_id = pair["journal_entry_ids"][0]

    if facts is not None:
      entry_problem = _entry_skip(facts, journal_entry_id)
      if entry_problem:
        skip(pair, *entry_problem)
        continue
      if kind == "skattekonto":
        row_problem = next((p for p in (_row_skip(facts, "skattekonto", i) for i in external_ids) if p is not None), None)
        if row_problem:
          skip(pair, *row_problem)
          continue
        for external_id in external_ids:
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id})
        continue
      for external_id in external_ids:
        row_problem = _row_skip(facts, "bank", external_id)
        if row_problem:
          skip({"external_ids": [external_id], "journal_entry_ids": [journal_entry_id]}, *row_problem)
        else:
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id})
      continue

    try:
      if kind == "skattekonto":
        # Only an explicit allow_remainder allows a remainder.
        link_options: dict[str, Any] = {"account": skattekonto_account, **({"allow_remainder": True} if pair.get("allow_remainder") is True else {})}
        if len(external_ids) == 1:
          async with session.begin_nested():
            r = await skatteverket.link_skattekonto_row(session, company_id, external_ids[0], journal_entry_id, **link_options)
          result.applied.append({"external_id": external_ids[0], "journal_entry_id": journal_entry_id, "via": r.get("via"), **_remainder_of(r)})
          await emit_matched(external_ids[0], journal_entry_id)
        else:
          async with session.begin_nested():
            r = await skatteverket.link_skattekonto_rows(session, company_id, external_ids, journal_entry_id, **link_options)
          for external_id in r["skattekonto_transaction_ids"]:
            result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id, "via": r.get("via"), **_remainder_of(r)})
            await emit_matched(external_id, journal_entry_id)
      else:
        account = await resolve_ledger_account()
        for external_id in external_ids:
          # Per transaction, so a later failure never rolls back a link already reported as applied.
          async with session.begin_nested():
            r = await bank.manual_link(session, company_id, external_id, journal_entry_id, user_id, account)
          if not r["success"]:
            skip(
              {"external_ids": [external_id], "journal_entry_ids": [journal_entry_id]}, _bank_skip_code(r.get("code")), r.get("error") or "Kunde inte koppla"
            )
            continue
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id})
          await emit_matched(external_id, journal_entry_id)
    except Exception as err:
      result.skipped.append({"pair": dict(pair), **_skip_for(err)})

  if not dry_run and result.applied:
    log.info(
      "reconciliation pairs linked", {"companyId": str(company_id), "accountKey": account_key, "applied": len(result.applied), "skipped": len(result.skipped)}
    )
  result.considered = len(pairs)
  return result


async def unmatch_link(session: AsyncSession, company_id: Any, user_id: Any, account_key: str, link_id: str) -> dict[str, Any] | None:
  """unmatchLink: remove one link (link id = the outside row's id). `{external_id, previous_journal_entry_id}`; None
  for an unknown or manual account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None
  previous: str | None
  if parsed.kind == "skattekonto":
    r = await skatteverket.unlink_skattekonto_row(session, company_id, link_id)
    previous = r["previous_journal_entry_id"]
  else:
    tx = await db.guarded(
      session,
      lambda: db.one(
        session,
        "SELECT journal_entry_id FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
        {"c": str(company_id), "id": link_id},
      ),
      None,
    )
    r = await bank.unlink_reconciliation(session, company_id, link_id, user_id)
    if not r["success"]:
      raise _bank_unlink_refusal(r)
    previous = (tx or {}).get("journal_entry_id") or (r.get("previousJournalEntryIds") or [None])[0]
  await event_bus.emit(
    event(
      ReconciliationUnmatched(
        account_key=account_key, external_id=link_id, previous_journal_entry_id=previous, user_id=str(user_id), company_id=str(company_id)
      )
    ),
    session=session,
  )
  return {"external_id": link_id, "previous_journal_entry_id": previous}


def _bank_unlink_refusal(r: Mapping[str, Any]) -> Exception:
  """bankUnlinkRefusal: the engine's refusal as the surface's typed one; a failed write stays a database error."""
  match r.get("code"):
    case "TRANSACTION_NOT_FOUND":
      return SkattekontoLinkError("Transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
    case "NOT_LINKED":
      return SkattekontoLinkError("Transaktionen är inte kopplad till något verifikat.", "NOT_LINKED")
    case "LINK_IS_BOOKING":
      return SkattekontoLinkError(
        "Transaktionen är bokförd med verifikatet, inte bara kopplad till det, så kopplingen kan inte tas bort. "
        + "Återför verifikatet med storno i stället, så kommer transaktionen tillbaka till Att bokföra.",
        "LINK_IS_BOOKING",
      )
    case _:
      return db_error(r.get("cause") or {"message": r.get("error") or "Kunde inte koppla bort transaktionen"})


def reconciliation_refusal_code(err: SkattekontoLinkError) -> str | None:
  """reconciliationRefusalCode: the registered code the v1 API answers a refusal of this surface with, or None for one
  that is no business refusal (a failed write), which stays a server error."""
  return {
    "TRANSACTION_NOT_FOUND": "NOT_FOUND",
    "NOT_LINKED": "RECONCILIATION_NOT_LINKED",
    "LINK_IS_BOOKING": "RECONCILIATION_UNLINK_IS_BOOKING",
    "ALREADY_BOOKED": "TX_IGNORE_ALREADY_BOOKED",
  }.get(err.code)


async def set_item_ignored(session: AsyncSession, company_id: Any, account_key: str, item_id: str, ignored: bool, user_id: Any = None) -> dict[str, Any] | None:
  """setItemIgnored: ignore / restore one outside row. A bank row goes through the one ignore rule every other door uses
  (set_transaction_ignored), which refuses a row booked through any of the three anchors: journal_entry_id, a voucher
  link or a payment allocation (crm#1183). `user_id` is who decided; it is recorded with the dismissed suggestions once
  set_transaction_ignored takes it (banking.delta.18). `{external_id, is_ignored}`; None for an unknown or manual
  account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None
  if parsed.kind == "skattekonto":
    r = await skatteverket.set_skattekonto_row_ignored(session, company_id, item_id, ignored)
    return {"external_id": r["skattekonto_transaction_id"], "is_ignored": r["is_ignored"]}
  outcome = await set_transaction_ignored(session, company_id, item_id, ignored)
  if not outcome.ok:
    if outcome.code == "TX_IGNORE_ALREADY_BOOKED":
      raise SkattekontoLinkError("En bokförd transaktion kan inte ignoreras.", "ALREADY_BOOKED")
    raise SkattekontoLinkError("Transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  return {"external_id": item_id, "is_ignored": ignored}
