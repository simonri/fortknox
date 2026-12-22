"""Write actions of the account-keyed reconciliation surface (port of src/lib/reconciliation/actions.ts). Every door
(page route, v1, MCP commit executor) calls these; none of them links on its own.

Links never touch the ledger: they pair an outside row with an existing verifikat, so they are allowed in locked
periods and reversible by unmatch. Bookings (residual postings) are a separate action (residual.py).

Skattekonto links go through skatteverket's skattekonto-link (its stubs until skatteverket lands, RULINGS 14); bank
links through the bank engine (bank_reconciliation.py).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import link_basis_for_reconciliation_method
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.utils import chunk
from api.events.bus import event_bus
from api.events.types import ReconciliationMatched, ReconciliationUnmatched, event
from api.money import round_ore
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db, items, ledger_settlement, skattekonto_split
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.cash_account_scope import DEFAULT_SETTLEMENT_ACCOUNT
from api.reconciliation.schemas import parse_account_key
from api.skatteverket import service as skatteverket
from api.skatteverket.service import SkattekontoLinkError
from api.transactions import service as transactions_service
from api.transactions import voucher_bank_leg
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
  # Skattekonto: each carries its `lines` too, for the amount check.
  entries: dict[str, dict[str, Any]]
  # Outside rows by id: {is_ignored, linked, amount, settled}; `linked` folds in the live-pointer and junction rules,
  # `settled` is False on a kommande skattekonto row.
  rows: dict[str, dict[str, Any]]
  # Skattekonto only: amounts and ids of the rows already linked to each verifikat, in the same order.
  linked_amounts: dict[str, list[Any]] = field(default_factory=dict)
  linked_ids: dict[str, list[str]] = field(default_factory=dict)


async def _read_pair_facts(session: AsyncSession, company_id: Any, kind: str, pairs: Sequence[Mapping[str, Any]]) -> _PairFacts:
  """What the commit would refuse before it looks at amounts, for every pair of one verifikat: batched reads of the
  verifikat and the outside rows, and on the skattekonto (whose amounts the dry run checks too) the verifikat's lines and
  the rows already linked to it. The commit path re-validates all of it; this only stops a preview from offering a pair
  that can never be linked (feedback seq 740266, crm#1043). A malformed id is simply absent; a failed read raises."""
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
          SELECT t.id, t.journal_entry_id, t.is_ignored, t.amount,
                 COALESCE((SELECT json_agg(json_build_object('role', l.role)) FROM transaction_voucher_links l WHERE l.transaction_id = t.id), '[]'::json)
                   AS transaction_voucher_links
            FROM transactions t WHERE t.company_id = CAST(:c AS uuid) AND t.id = ANY(CAST(:ids AS uuid[]))
          """,
          {"c": str(company_id), "ids": part},
        )
      else:
        found = await db.rows(
          session,
          """
          SELECT id, journal_entry_id, is_ignored, belopp_skatteverket AS amount, status FROM skattekonto_transactions
           WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
          """,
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
          "amount": row.get("amount"),
          "settled": kind == "bank" or row.get("status") == "booked",
        }
      )
      # A bank row's pointer blocks a link only while its verifikat is posted (#988).
      if kind == "bank" and row.get("journal_entry_id") and is_uuid(row["journal_entry_id"]) and row["journal_entry_id"] not in entry_ids:
        entry_ids.append(row["journal_entry_id"])

  entries: dict[str, dict[str, Any]] = {}
  linked_amounts: dict[str, list[Any]] = {}
  linked_ids: dict[str, list[str]] = {}
  for part in chunk(entry_ids, FACT_READ_CHUNK):
    try:
      found = await db.rows(
        session,
        "SELECT id, status, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": str(company_id), "ids": part},
      )
      lines = (
        await db.rows(
          session,
          """
          SELECT journal_entry_id, account_number, debit_amount, credit_amount FROM journal_entry_lines
           WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY journal_entry_id, sort_order, id
          """,
          {"ids": [e["id"] for e in found]},
        )
        if kind == "skattekonto" and found
        else []
      )
    except Exception as err:
      raise db_error(err, "Kunde inte läsa verifikaten") from err
    for e in found:
      entries[e["id"]] = {**e, "lines": [line for line in lines if line["journal_entry_id"] == e["id"]]}
    if kind == "skattekonto":
      for linked in await skatteverket.fetch_rows_linked_to_entries(session, company_id, part):
        linked_amounts.setdefault(linked["journal_entry_id"], []).append(linked["amount"])
        linked_ids.setdefault(linked["journal_entry_id"], []).append(linked["id"])

  rows: dict[str, dict[str, Any]] = {}
  for r in row_facts:
    if kind == "bank":
      is_linked = r["bank_line"] or (r["journal_entry_id"] is not None and (entries.get(r["journal_entry_id"]) or {}).get("status") == "posted")
    else:
      is_linked = r["journal_entry_id"] is not None
    rows[r["id"]] = {"is_ignored": r["is_ignored"], "linked": bool(is_linked), "amount": r["amount"], "settled": r["settled"]}
  return _PairFacts(entries, rows, linked_amounts, linked_ids)


def _skattekonto_amount_check(facts: _PairFacts, external_ids: Sequence[str], journal_entry_id: str, allow_remainder: bool, account: str) -> dict[str, Any]:
  """skattekontoAmountCheck: the amount half of a skattekonto dry run, the same evaluation the live link makes over the
  facts already read. `{ok: True, via, remainder}`, or `{ok: False, code, message, linked_external_ids?}` as the live
  link would refuse."""
  if any(facts.rows[i]["settled"] is False for i in external_ids):
    return {"ok": False, "code": "PAIR_NOT_CLOSED", "message": "En kommande händelse kan inte kopplas ännu."}
  lines = facts.entries[journal_entry_id]["lines"]
  amounts = [db.num(facts.rows[i]["amount"]) for i in external_ids]
  linked = facts.linked_amounts.get(journal_entry_id, [])
  held_by = facts.linked_ids.get(journal_entry_id, [])
  evaluation = skatteverket.evaluate_skattekonto_link(lines, linked, amounts, allow_remainder=allow_remainder, account=account)
  if evaluation["ok"] and evaluation["via"]:
    return {"ok": True, "via": evaluation["via"], "remainder": evaluation["remainder"]}
  refusal = skatteverket.skattekonto_link_refusal(
    evaluation,
    entry_net=skatteverket.skattekonto_entry_net(lines, account)["net"],
    rows_total=round_ore(sum(amounts, Decimal(0))),
    row_count=len(amounts),
    already_linked=len(linked),
    linked_total=round_ore(sum((db.num(a) for a in linked), Decimal(0))),
    linked_ids=held_by,
    account=account,
  )
  held = held_by if refusal["code"] == "ENTRY_ALREADY_LINKED" else None
  return {"ok": False, **_skip_for(SkattekontoLinkError(refusal["message"], refusal["code"], held))}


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


def _bank_pair_link_basis(named: bool, proposal: Mapping[str, Any] | None) -> dict[str, Any]:
  """bankPairLinkBasis: why a bank pair is linked. A pair the caller named is their choice; a proposal applied in bulk was
  chosen by the matcher, whose method and score are the evidence. `{basis, evidence?}`."""
  if named or not proposal:
    return {"basis": "user_confirmed"}
  evidence: dict[str, Any] = {"rule_id": proposal["method"] if proposal["method"] is not None else "reconciliation_proposal"}
  if proposal["confidence"] is not None:
    evidence["score"] = proposal["confidence"]
  return {"basis": link_basis_for_reconciliation_method(proposal["method"]), "evidence": evidence}


async def _proposals_as_pairs(
  session: AsyncSession,
  company_id: Any,
  account_key: str,
  *,
  threshold: float,
  set_threshold: float,
  skattekonto_account: str | None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
  """proposalsAsPairs: the proposals the listing shows at or above `threshold`, as pairs, and per bank transaction the
  matcher's method and score (for the link basis). `set_threshold` floors a bank row's sum-matched sets as well."""
  parsed = parse_account_key(account_key)
  if parsed and parsed.kind == "skattekonto":
    status = await skattekonto.get_skattekonto_reconciliation_status(session, company_id, account=skattekonto_account)
    if not status:
      return [], {}
    # The rows of one combined proposal become ONE pair so the group is linked together (a single row alone does not
    # settle the verifikat).
    pairs_by_entry: dict[str, dict[str, Any]] = {}
    for item in status.items["proposed"]:
      proposal = item.get("proposal")
      if not proposal or proposal["confidence"] < threshold:
        continue
      entry_id = proposal["journal_entry_id"]
      group = proposal.get("external_ids")
      key = f"group:{entry_id}" if group else f"row:{item['item_id']}"
      pairs_by_entry.setdefault(key, {"external_ids": list(group or [item["item_id"]]), "journal_entry_ids": [entry_id]})
    return list(pairs_by_entry.values()), {}
  if parsed and parsed.kind == "bank":
    # The rows bucket `proposed` lists, by the listing's own rule (crm#1668): the matcher's 1:1 match, else a set of
    # verifikat summing exactly to the row, which becomes one 1:N pair.
    kept = sorted(
      (
        row
        for row in await items.read_proposed_bank_rows(session, company_id, parsed.cash_account_id) or []
        if row["proposal"]["confidence"] >= threshold and (not row["proposal"].get("vouchers") or row["proposal"]["confidence"] >= set_threshold)
      ),
      key=lambda row: (row["date"], row["transaction_id"]),
    )
    pairs = [
      {
        "external_ids": [row["transaction_id"]],
        "journal_entry_ids": [v["journal_entry_id"] for v in row["proposal"].get("vouchers") or [row["proposal"]]],
      }
      for row in kept
    ]
    return pairs, {row["transaction_id"]: {"method": row["method"], "confidence": row["proposal"]["confidence"]} for row in kept}
  return [], {}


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
  bank_leg_overrun: Decimal | None = None,
) -> MatchPairsResult | None:
  """matchPairs: link pairs on one account. A pair is one or many outside rows against exactly one verifikat (bank:
  independent links per transaction; skattekonto: all or nothing with the sum settling the verifikat, or with the pair's
  allow_remainder against a summarised verifikat that keeps the rest), or ONE outside row against SEVERAL verifikat (1:N,
  #1553 and crm#1183): all or nothing with the slices summing to the row, or on a bank account NO outside row and two or
  more verifikat that take each other out (ledger_settlement.py, reported in `settled`). Any other shape is
  UNSUPPORTED_PAIR_SHAPE. A dry run validates shapes, resolves proposals and checks every verifikat and row against the
  ledger without writing. Partial success is first-class: applied, settled and skipped cover every considered pair.

  `input_`: {pairs?, use_proposals?, confidence_threshold?, set_confidence_threshold?}; the last floors only the
  sum-matched sets of a bank account's proposals (crm#1668). `bank_leg_overrun`, bank N:1 only: a signed amount the rows
  may take beyond their verifikat's bank leg because the same act books it (residual.py); never a default and never from
  a request body. None for an unknown or manual account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None
  kind = parsed.kind

  # The skattekonto's ledger account (1630, or 2012 for an enskild firma that runs it there), resolved once for every
  # pair, proposal and check below.
  skattekonto_account = await skatteverket.resolve_skattekonto_account(session, company_id) if kind == "skattekonto" else None

  pairs: list[dict[str, Any]] = [_pair_dict(p) for p in (input_.get("pairs") or [])]
  # The pairs the caller named, as against the proposals applied in bulk: only a named bank pair takes the row's underlag
  # onto the verifikat.
  named_count = len(pairs)
  bank_proposals: dict[str, dict[str, Any]] = {}
  if input_.get("use_proposals"):
    proposed_pairs, bank_proposals = await _proposals_as_pairs(
      session,
      company_id,
      account_key,
      threshold=float(input_.get("confidence_threshold") or 0),
      set_threshold=float(input_.get("set_confidence_threshold") or 0),
      skattekonto_account=skattekonto_account,
    )
    pairs.extend(proposed_pairs)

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

  # Resolved once, lazily: only bank pairs need the ledger account.
  ledger_account: str | None = None
  ledger_currency = "SEK"

  async def resolve_ledger_account() -> str:
    nonlocal ledger_account, ledger_currency
    if ledger_account:
      return ledger_account
    if kind != "bank":
      return DEFAULT_SETTLEMENT_ACCOUNT
    found = await db.guarded(
      session,
      lambda: db.rows(
        session,
        "SELECT ledger_account, currency FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
        {"c": str(company_id), "id": parsed.cash_account_id},
      ),
      [],
    )
    account = found[0] if len(found) == 1 else {}
    ledger_account = account.get("ledger_account") or DEFAULT_SETTLEMENT_ACCOUNT
    ledger_currency = account.get("currency") or "SEK"
    return ledger_account

  # Dry run, bank N:1: what each verifikat's bank leg still has room for, read once per verifikat and taken down by the
  # run's own rows as they are applied, so the preview refuses what the live link would (GitHub #3507). None: no line on
  # the account to measure (the live link answers that one).
  bank_legs: dict[str, voucher_bank_leg.BankLegRoom | None] = {}

  async def bank_leg_for(journal_entry_id: str) -> voucher_bank_leg.BankLegRoom | None:
    if journal_entry_id in bank_legs:
      return bank_legs[journal_entry_id]
    ledger = await resolve_ledger_account()
    try:
      lines = await db.rows(
        session,
        """
        SELECT debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines
         WHERE journal_entry_id = CAST(:je AS uuid) AND account_number = :acct
        """,
        {"je": journal_entry_id, "acct": ledger},
      )
    except Exception as err:
      raise db_error(err, "Kunde inte läsa verifikatets rader") from err
    room = None
    if lines:
      held = await voucher_bank_leg.read_bank_leg_holders(session, company_id, [journal_entry_id])
      if held is None:
        raise RuntimeError("Kunde inte läsa verifikatets befintliga kopplingar")
      cash_account_id = parsed.cash_account_id if parsed.kind == "bank" else None
      holders = voucher_bank_leg.holders_on_account(held.get(journal_entry_id, []), cash_account_id=cash_account_id, currency=ledger_currency)
      room = voucher_bank_leg.bank_leg_room(lines, holders, ledger_currency)
    bank_legs[journal_entry_id] = room
    return room

  async def bank_leg_skip(facts: _PairFacts, journal_entry_id: str, external_id: str) -> tuple[PairSkipCode, str] | None:
    amount = facts.rows[external_id]["amount"]
    room = None if amount is None else await bank_leg_for(journal_entry_id)
    if room is None:
      return None
    named = {
      "voucher_label": format_voucher(facts.entries[journal_entry_id]),
      "account_number": await resolve_ledger_account(),
      "amount": amount,
    }
    # The bank-anchor guard refuses a row the verifikat books nothing for in its direction, whatever the room (crm#1583).
    if not voucher_bank_leg.books_direction(room, amount):
      return "BANK_ANCHOR_REFUSED", voucher_bank_leg.bank_leg_direction_message(**named)
    verdict = voucher_bank_leg.fits_bank_leg(room, amount)
    if not verdict.fits:
      return "VOUCHER_BANK_LEG_CONSUMED", voucher_bank_leg.bank_leg_consumed_message(**named, verdict=verdict)
    # The row is applied: a later row of the run finds it holding the leg.
    if amount > 0:
      room.held_in = round_ore(room.held_in + amount)
    else:
      room.held_out = round_ore(room.held_out + amount)
    return None

  def skip(pair: Mapping[str, Any], code: PairSkipCode, message: str) -> None:
    result.skipped.append({"pair": dict(pair), "code": code, "message": message})

  for index, pair in enumerate(pairs):
    # No outside row at all: verifikat that take each other out on the account. The whole policy, dry run included, is
    # ledger_settlement.py.
    if not pair["external_ids"]:
      if pair.get("allocations") is not None:
        skip(
          pair,
          "UNSUPPORTED_PAIR_SHAPE",
          "allocations hör till en händelse som delas på flera verifikat, inte till verifikat som kopplas mot varandra.",
        )
        continue
      try:
        # One savepoint per helper call: a failed statement skips this pair and the request's transaction goes on, as
        # each PostgREST call of the TS stood alone.
        async with session.begin_nested():
          r = await ledger_settlement.settle_ledger_entries(session, company_id, user_id, account_key, pair["journal_entry_ids"], dry_run=dry_run)
        if r["ok"]:
          result.settled.append(r["settlement"])
        else:
          skip(pair, r["code"], r["message"])
      except Exception as err:
        result.skipped.append({"pair": dict(pair), **_skip_for(err)})
      continue
    if len(pair["journal_entry_ids"]) != 1:
      journal_entry_ids = list(dict.fromkeys(pair["journal_entry_ids"]))
      is_split = len(pair["external_ids"]) == 1 and len(journal_entry_ids) >= 2
      if not is_split or (kind == "skattekonto" and pair.get("allow_remainder") is True):
        skip(
          pair,
          "UNSUPPORTED_PAIR_SHAPE",
          "allow_remainder hör till ett samlingsverifikat: en händelse mot flera verifikat kopplas bara när de tillsammans är exakt händelsens belopp."
          if is_split
          else "Ett par är en eller flera händelser mot ett verifikat, eller en händelse mot flera verifikat.",
        )
        continue
      if skattekonto_account:
        # The whole policy, dry run included, is skattekonto_split.py.
        external_id = pair["external_ids"][0]
        split_options = {"allocations": pair["allocations"]} if pair.get("allocations") is not None else {}
        try:
          async with session.begin_nested():
            r = await skattekonto_split.split_skattekonto_row(
              session, company_id, user_id, external_id, journal_entry_ids, dry_run=dry_run, account=skattekonto_account, **split_options
            )
          if not r["ok"]:
            skip(pair, r["code"], r["message"])
            continue
          for piece in r["slices"]:
            result.applied.append(
              {"external_id": external_id, "journal_entry_id": piece["journal_entry_id"], "via": "split", "allocated_amount": piece["amount"]}
            )
            if not dry_run:
              await emit_matched(external_id, piece["journal_entry_id"])
        except Exception as err:
          result.skipped.append({"pair": dict(pair), **_skip_for(err)})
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
      if skattekonto_account:
        # All or nothing, as link_skattekonto_rows: one bad row skips the group.
        row_problem = next((p for p in (_row_skip(facts, "skattekonto", i) for i in external_ids) if p is not None), None)
        if row_problem:
          skip(pair, *row_problem)
          continue
        # The amounts, as the live link checks them: a pair that cannot close is refused here, not after approval.
        amounts = _skattekonto_amount_check(facts, external_ids, journal_entry_id, pair.get("allow_remainder") is True, skattekonto_account)
        if not amounts.pop("ok"):
          result.skipped.append({"pair": dict(pair), **amounts})
          continue
        for external_id in external_ids:
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id, "via": amounts["via"], **_remainder_of(amounts)})
        # A later pair on the same verifikat sees these rows as linked.
        # New lists: an earlier refusal's linked_external_ids may be the old one.
        facts.linked_amounts[journal_entry_id] = [*facts.linked_amounts.get(journal_entry_id, []), *(facts.rows[i]["amount"] for i in external_ids)]
        facts.linked_ids[journal_entry_id] = [*facts.linked_ids.get(journal_entry_id, []), *external_ids]
        continue
      # Bank rows link one by one, so a bad row skips alone, reported the way the live run reports it, the room on the
      # verifikat's bank leg included.
      for external_id in external_ids:
        row_problem = _row_skip(facts, "bank", external_id) or await bank_leg_skip(facts, journal_entry_id, external_id)
        if row_problem:
          skip({"external_ids": [external_id], "journal_entry_ids": [journal_entry_id]}, *row_problem)
        else:
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id})
      continue

    try:
      if skattekonto_account:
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
        named = index < named_count
        overrun = {"bank_leg_overrun": bank_leg_overrun} if bank_leg_overrun else {}
        for external_id in external_ids:
          # Per transaction, so a later failure never rolls back a link already reported as applied.
          async with session.begin_nested():
            r = await bank.manual_link(
              session,
              company_id,
              external_id,
              journal_entry_id,
              user_id,
              account,
              anchor_underlag=named,
              link_basis=_bank_pair_link_basis(named, bank_proposals.get(external_id)),
              **overrun,
            )
          if not r["success"]:
            skip(
              {"external_ids": [external_id], "journal_entry_ids": [journal_entry_id]}, _bank_skip_code(r.get("code")), r.get("error") or "Kunde inte koppla"
            )
            continue
          result.applied.append({"external_id": external_id, "journal_entry_id": journal_entry_id})
          await emit_matched(external_id, journal_entry_id)
    except Exception as err:
      result.skipped.append({"pair": dict(pair), **_skip_for(err)})

  if not dry_run and (result.applied or result.settled):
    log.info(
      "reconciliation pairs linked",
      {
        "companyId": str(company_id),
        "accountKey": account_key,
        "applied": len(result.applied),
        "settled": len(result.settled),
        "skipped": len(result.skipped),
      },
    )
  result.considered = len(pairs)
  return result


async def unmatch_link(session: AsyncSession, company_id: Any, user_id: Any, account_key: str, link_id: str) -> dict[str, Any] | None:
  """unmatchLink: remove one link. link id = the outside row's id, or the settlement_id of verifikat settled against each
  other: an id that is no outside row of the company is tried as one before it is reported missing. Unlinking a
  skattekonto row also undoes the settlement its verifikat is in. `{external_id, previous_journal_entry_id}`, with
  `settlement_id` and `journal_entry_ids` for a settlement; None for an unknown or manual account key."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind == "manual":
    return None

  def undone_settlement(undone: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "external_id": link_id,
      "previous_journal_entry_id": None,
      "settlement_id": undone["settlement_id"],
      "journal_entry_ids": undone["journal_entry_ids"],
    }

  previous: str | None
  if parsed.kind == "skattekonto":
    try:
      r = await skatteverket.unlink_skattekonto_row(session, company_id, link_id)
    except SkattekontoLinkError as err:
      # No row of the company: the id may be a settlement on the skattekonto account, as on the bank.
      undone = await skattekonto_split.undo_skattekonto_settlement(session, company_id, user_id, link_id) if err.code == "TRANSACTION_NOT_FOUND" else None
      if undone:
        return undone_settlement(undone)
      raise
    previous = r["previous_journal_entry_id"]
    # A 1:N link is the row on its primary verifikat plus a settlement of the rest: unlinking the row undoes both.
    released = await skattekonto_split.release_skattekonto_settlement_of(session, company_id, user_id, previous)
    if released:
      log.info("skattekonto split undone with its row link", {"companyId": str(company_id), "rowId": link_id, "settlementId": released})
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
    if not tx:
      undone = await ledger_settlement.undo_ledger_settlement(session, company_id, user_id, account_key, link_id)
      if undone:
        return undone_settlement(undone)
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
