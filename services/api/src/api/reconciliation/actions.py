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

log = create_logger("reconciliation/actions")

type PairSkipCode = Literal[
  "UNSUPPORTED_PAIR_SHAPE", "ALREADY_LINKED", "ENTRY_NOT_FOUND", "ENTRY_REVERSED", "PAIR_NOT_CLOSED", "ROW_IGNORED", "NOT_FOUND", "LINK_RACE", "UNKNOWN"
]

FACT_READ_CHUNK = 100

_SKATTEKONTO_SKIP: dict[str, PairSkipCode] = {
  "TRANSACTION_NOT_FOUND": "NOT_FOUND",
  "ALREADY_BOOKED": "ALREADY_LINKED",
  "ROW_IGNORED": "ROW_IGNORED",
  "ENTRY_NOT_FOUND": "ENTRY_NOT_FOUND",
  "ENTRY_ALREADY_LINKED": "ALREADY_LINKED",
  "INVALID_CANDIDATE": "PAIR_NOT_CLOSED",
  "NOT_LINKED": "UNKNOWN",
  "LINK_RACE": "LINK_RACE",
}

BANK_SKIP_CODE: dict[str, PairSkipCode] = {
  "TRANSACTION_NOT_FOUND": "NOT_FOUND",
  "TRANSACTION_OTHER_ACCOUNT": "NOT_FOUND",
  "TRANSACTION_IGNORED": "ROW_IGNORED",
  "TRANSACTION_ALREADY_LINKED": "ALREADY_LINKED",
  "ENTRY_NOT_FOUND": "ENTRY_NOT_FOUND",
  "ENTRY_NOT_POSTED": "ENTRY_NOT_FOUND",
  "ENTRY_REVERSED": "ENTRY_REVERSED",
  "NOT_SETTLED": "PAIR_NOT_CLOSED",
  "INVALID_SPLIT": "UNSUPPORTED_PAIR_SHAPE",
  "LINK_RACE": "LINK_RACE",
  "WRITE_FAILED": "UNKNOWN",
}
"""The bank engine's refusals in this surface's vocabulary. PAIR_NOT_CLOSED is the amounts only (feedback seq 740266)."""


def _skip_code_for(err: BaseException) -> tuple[PairSkipCode, str]:
  if isinstance(err, SkattekontoLinkError):
    return _SKATTEKONTO_SKIP.get(err.code, "UNKNOWN"), err.message
  return "UNKNOWN", str(err)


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
  """The pair as the caller sent it (allocations only when given)."""
  out: dict[str, Any] = {"external_ids": list(pair.get("external_ids") or []), "journal_entry_ids": list(pair.get("journal_entry_ids") or [])}
  if pair.get("allocations") is not None:
    out["allocations"] = pair["allocations"]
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
      is_bank_split = kind == "bank" and len(pair["external_ids"]) == 1 and len(journal_entry_ids) >= 2
      if not is_bank_split:
        skip(
          pair,
          "UNSUPPORTED_PAIR_SHAPE",
          "Ett par är en eller flera händelser mot ett verifikat, eller en händelse mot flera verifikat."
          if kind == "bank"
          else "Flera verifikat i samma par stöds inte på skattekontot: ett par är en eller flera händelser mot ett verifikat.",
        )
        continue
      if len(journal_entry_ids) > 50:
        skip(pair, "UNSUPPORTED_PAIR_SHAPE", "En händelse kan delas på högst 50 verifikat.")
        continue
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
        code, message = _skip_code_for(err)
        skip(pair, code, message)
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
        if len(external_ids) == 1:
          async with session.begin_nested():
            r = await skatteverket.link_skattekonto_row(session, company_id, external_ids[0], journal_entry_id)
          result.applied.append({"external_id": external_ids[0], "journal_entry_id": journal_entry_id, "via": r.get("via")})
          await emit_matched(external_ids[0], journal_entry_id)
        else:
          async with session.begin_nested():
            r = await skatteverket.link_skattekonto_rows(session, company_id, external_ids, journal_entry_id)
          for external_id in r["skattekonto_transaction_ids"]:
            result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id, "via": r.get("via")})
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
      code, message = _skip_code_for(err)
      skip(pair, code, message)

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
      raise RuntimeError(r.get("error") or "Kunde inte koppla bort")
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


async def set_item_ignored(session: AsyncSession, company_id: Any, account_key: str, item_id: str, ignored: bool, user_id: Any = None) -> dict[str, Any] | None:
  """setItemIgnored: ignore / restore one outside row. A bank row that is booked (pointer or junction anchor) cannot be
  ignored. `user_id` is who decided; it is recorded with the dismissed suggestions once banking's set_transaction_ignored
  takes it (reconciliation.delta.04). `{external_id, is_ignored}`; None for an unknown or manual account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None
  if parsed.kind == "skattekonto":
    r = await skatteverket.set_skattekonto_row_ignored(session, company_id, item_id, ignored)
    return {"external_id": r["skattekonto_transaction_id"], "is_ignored": r["is_ignored"]}
  tx, error = await db.attempt(
    session,
    lambda: db.one(
      session,
      "SELECT id, journal_entry_id, is_ignored FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": item_id},
    ),
  )
  if error is not None:
    raise RuntimeError(f"Kunde inte hämta transaktionen: {error.orig}")
  if not tx:
    raise SkattekontoLinkError("Transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  if ignored and tx.get("journal_entry_id"):
    raise SkattekontoLinkError("En bokförd transaktion kan inte ignoreras.", "ALREADY_BOOKED")
  if ignored and not tx.get("journal_entry_id"):
    if item_id in await bank.fetch_junction_linked_tx_ids(session, company_id, [item_id]):
      raise SkattekontoLinkError("En bokförd transaktion kan inte ignoreras.", "ALREADY_BOOKED")
  if bool(tx.get("is_ignored")) != ignored:
    _, update_error = await db.attempt(
      session,
      lambda: db.execute(
        session,
        "UPDATE transactions SET is_ignored = :v WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
        {"v": ignored, "c": str(company_id), "id": item_id},
      ),
    )
    if update_error is not None:
      raise RuntimeError(f"Kunde inte uppdatera: {update_error.orig}")
  return {"external_id": item_id, "is_ignored": ignored}
