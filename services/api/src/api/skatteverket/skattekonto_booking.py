"""Booking skattekonto rows (extensions/general/skatteverket/lib/skattekonto-booking.ts). A row becomes a DRAFT verifikat for review, or in
a batch a posted one, through the posting port and the bookkeeping engine.

A positive amount is money into the skattekonto: debit 1630 (2012 for an enskild firma that runs it there), credit the counter account
the rules name (skattekonto_rules.py). A negative one is the reverse. A row whose event the ledger already holds is refused
(skattekonto_ledger_guard.py) unless the caller states why it is to be booked anyway."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.invoice_lines import installment_output_vat
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.period_service import get_earliest_fiscal_period_start
from api.bookkeeping.rot_rut_entries import RotRutPayoutLeg, build_rot_rut_payout_lines
from api.common.port_stub import PortStub
from api.common.skatteverket_types import SkattekontoBatchResult, SkattekontoBatchRowResult, SkattekontoLedgerCoverInfo, SkattekontoLedgerTwin
from api.invoices import service as invoices
from api.money import round_ore
from api.reconciliation import db
from api.reports.vat_settlement import VAT_ROUNDING_ACCOUNT
from api.skatteverket import skattekonto_ledger_guard as guard
from api.skatteverket.skattekonto_direct import CounterLine, DirectHolders, DirectProbe, find_direct_ledger_holders, find_direct_ledger_holders_for_ids
from api.skatteverket.skattekonto_link import error_text
from api.skatteverket.skattekonto_match import find_ledger_twin_candidates, find_ledger_twin_candidates_for_ids, open_row
from api.skatteverket.skattekonto_rules import CounterAccount, SkattekontoRuleContext, event_of, load_rule_context

type SkattekontoBookingErrorCode = Literal[
  "NO_COUNTER_ACCOUNT",
  "NO_FISCAL_PERIOD",
  "PERIOD_LOCKED",
  "ALREADY_BOOKED",
  "NOT_SETTLED",
  "ROW_IGNORED",
  "TRANSACTION_NOT_FOUND",
  "LEDGER_TWIN_EXISTS",
  "LEDGER_COVER_EXISTS",
  "LEDGER_DIRECT_EXISTS",
]

_ALREADY_BOOKED = "Transaktionen är redan bokförd."

_SOURCE_LIVE_UNIQUE_INDEX = "journal_entries_system_source_live_unique"
"""One live verifikat per skattekonto row: a second Bokför racing the first fails on it at the draft's insert."""


class SkattekontoBookingError(Exception):
  """A row that is not booked, and why. `holders` names what the ledger already holds the event in: ledger_twins, ledger_cover or
  ledger_direct, by the code."""

  def __init__(self, message: str, code: SkattekontoBookingErrorCode, holders: Mapping[str, Any] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.holders = dict(holders or {})


def _line(account: str, debit: Decimal, credit: Decimal, description: str) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": description}


def build_skattekonto_entry(tx: Mapping[str, Any], counter: CounterAccount, account: str, voucher_series: str | None = None) -> dict[str, Any]:
  """The verifikat one row books, all but its fiscal period: what the booking posts and the staged preview shows. A rot/rut set-off with a
  payout books the payout's lines, the skattekonto as the money in, in place of the one counter line."""
  belopp, text, zero = db.num(tx["belopp_skatteverket"]), tx["transaktionstext"], Decimal(0)
  amount = abs(belopp)
  if belopp <= 0:
    lines = [_line(counter.account, amount, zero, counter.label), _line(account, zero, amount, text)]
  elif counter.rot_rut_payout:
    payout = build_rot_rut_payout_lines({"bankAccount": account, "legs": [counter.rot_rut_payout]})
    if payout["total"] != round_ore(amount):
      raise ValueError(f"Rot/rut-utbetalningen {payout['total']} stämmer inte med skattekontohändelsen {amount}")
    lines = [{**payout["lines"][0], "line_description": text}, *payout["lines"][1:]]
  else:
    gap = counter.ore_rounding
    lines = [_line(account, amount, zero, text), _line(counter.account, zero, round_ore(amount - gap), counter.label)]
    if gap:
      lines.append(_line(VAT_ROUNDING_ACCOUNT, max(-gap, zero), max(gap, zero), "Öres- och kronutjämning"))
  identity = tx.get("transaktionsidentitet")
  return {
    "entry_date": tx["transaktionsdatum"],
    "description": f"Skattekonto: {text}",
    "source_type": "tax_account",
    "source_id": tx["id"],
    "notes": f"Genererad från skattekonto-synk. Skatteverket-id: {'-' if identity is None else identity}",
    **({"voucher_series": voucher_series} if voucher_series else {}),
    "lines": lines,
  }


def skattekonto_business_event(tx: Mapping[str, Any], link_basis: Mapping[str, Any], recognised_vat_sek: Decimal = Decimal(0)) -> dict[str, Any]:
  """The business event of a booked row (se.tax_account.booked), recorded while POSTING_EVENTS is on. Skatteverket is no party: the
  verifikat's source_id names the row. `recognised_vat_sek`: the utgående moms a rot/rut set-off books as its begäran's payout."""
  belopp, vat, evidence = db.num(tx["belopp_skatteverket"]), abs(recognised_vat_sek), link_basis["link_evidence"]
  return {
    **({"taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": vat}]} if vat else {}),
    "kind": "se.tax_account.booked",
    "category": "se.tax.settlement",
    "occurredOn": tx["transaktionsdatum"],
    "currency": "SEK",
    "amount": abs(belopp),
    "amountSek": abs(belopp),
    "evidence": {
      **({"direction": "in" if belopp > 0 else "out"} if belopp else {}),
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": evidence} if evidence is not None else {}),
    },
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version("taxAccountRules"),
    "jurisdiction": "SE",
  }


def counter_line_of(entry: Mapping[str, Any], account: str) -> CounterLine | None:
  """The line that is neither on the skattekonto account nor the öresavrundning: what the direct-booking check looks for."""
  line = next((line for line in entry["lines"] if line["account_number"] not in (account, VAT_ROUNDING_ACCOUNT)), None)
  return CounterLine(line["account_number"], round_ore(line["debit_amount"] - line["credit_amount"])) if line else None


@dataclass
class _Ledger:
  """What the ledger already holds: of one row, searched when asked, or of a whole batch, searched once up front."""

  session: AsyncSession
  company_id: str
  account: str
  twins: dict[str, list[SkattekontoLedgerTwin]] = field(default_factory=dict)
  direct: dict[str, DirectHolders] = field(default_factory=dict)
  _holding: list[guard.LedgerHolding | None] = field(default_factory=list)

  async def twins_of(self, tx: Mapping[str, Any]) -> list[SkattekontoLedgerTwin]:
    if tx["id"] not in self.twins:
      found = await find_ledger_twin_candidates(self.session, self.company_id, [open_row(tx)], self.account)
      self.twins[tx["id"]] = [guard.ledger_twin_of(candidate) for candidate in found[tx["id"]]]
    return self.twins[tx["id"]]

  async def hold_of(self, row_id: str) -> SkattekontoLedgerCoverInfo | None:
    """Read once: booking a row moves both sides of its date by the same amount, so the holding stands while a batch books the rest."""
    if not self._holding:
      self._holding.append(await guard.find_ledger_holding(self.session, self.company_id, self.account))
    holding = self._holding[0]
    return holding.hold_of(row_id) if holding else None

  async def direct_of(self, tx: Mapping[str, Any], counter: CounterLine) -> list[SkattekontoLedgerTwin]:
    """A batch's answer holds only while the counter line is the one it searched for: a refund booked earlier in the batch can move the
    next from 1650 to 2650."""
    known = self.direct.get(tx["id"])
    if known and known.counter.same_as(counter):
      return known.holders
    probe = DirectProbe(tx["id"], tx["transaktionsdatum"], counter)
    return (await find_direct_ledger_holders(self.session, self.company_id, [probe], self.account))[tx["id"]]


async def _read_bookable_row(session: AsyncSession, company_id: str, transaction_id: str, require_settled: bool) -> dict[str, Any]:
  sql = "SELECT * FROM skattekonto_transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
  tx = await db.guarded(session, lambda: db.one(session, sql, {"id": transaction_id, "c": company_id}), None)
  if tx is None:
    raise SkattekontoBookingError("Skattekonto-transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  if tx["journal_entry_id"]:
    raise SkattekontoBookingError(_ALREADY_BOOKED, "ALREADY_BOOKED")
  if tx["is_ignored"]:
    raise SkattekontoBookingError("Transaktionen är ignorerad. Återställ den innan du bokför.", "ROW_IGNORED")
  if require_settled and tx["status"] != "booked":
    raise SkattekontoBookingError("Händelsen är inte genomförd hos Skatteverket ännu och kan inte bokföras.", "NOT_SETTLED")
  return tx


async def _resolve_counter(ctx: SkattekontoRuleContext, tx: Mapping[str, Any]) -> CounterAccount:
  counter = await ctx.resolve(event_of(tx))
  text = tx["transaktionstext"]
  if counter == "employer_gated":
    message = " ".join(
      [
        f'"{text}" på en enskild firmas skattekonto är oftast skatt som en arbetsgivare dragit från din privata lön och ingen affärshändelse i firman:',
        "bokför manuellt om den ändå gäller firmans anställda, annars kan raden ignoreras.",
      ]
    )
    raise SkattekontoBookingError(message, "NO_COUNTER_ACCOUNT")
  if isinstance(counter, str):
    raise SkattekontoBookingError(f'Vi kunde inte gissa motkontot för "{text}". Skapa verifikatet manuellt.', "NO_COUNTER_ACCOUNT")
  return counter


async def _fiscal_period_of(session: AsyncSession, company_id: str, day: str) -> str:
  period_id = await engine.find_fiscal_period(session, company_id, day)
  if period_id:
    return period_id
  first = await get_earliest_fiscal_period_start(session, company_id)
  if first and day < first:
    # An enskild firma's personal skattekonto is older than its books: no period will ever cover the row, so ignoring is the way out.
    message = " ".join(
      [
        f"Datumet {day} ligger före företagets första räkenskapsår (som börjar {first}).",
        "Händelsen gäller sannolikt tiden före bokföringens start och kan ignoreras.",
      ]
    )
    raise SkattekontoBookingError(message, "PERIOD_LOCKED")
  message = f"Datumet {day} ligger i en låst eller saknad räkenskapsperiod. Lås upp perioden eller hoppa över raden."
  raise SkattekontoBookingError(message, "PERIOD_LOCKED")


async def _settle_payout_request(session: AsyncSession, company_id: str, payout: RotRutPayoutLeg, entry_id: str) -> None:
  """A set-off booked as its begäran's payout marks the begäran paid. One settled meanwhile refuses the row instead."""
  attached = await invoices.attach_rot_rut_payout_voucher(session, company_id, payout["requestId"], entry_id, payout["amount"])
  if attached["ok"]:
    return
  name = payout["requestName"]
  if attached["kind"] == "error":
    raise RuntimeError(f"Rot/rut-begäran {name} kunde inte markeras som utbetald.")
  raise SkattekontoBookingError(f"Rot/rut-begäran {name} har redan bokförts som utbetald. Ladda om och försök igen.", "ALREADY_BOOKED")


async def _claim_row(session: AsyncSession, company_id: str, row_id: str, entry_id: str) -> None:
  """Point the row at its draft. Conditional, so a concurrent Koppla that took the row first wins and this booking is undone."""
  claimed, _ = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      UPDATE skattekonto_transactions SET journal_entry_id = CAST(:je AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL RETURNING id
      """,
      {"id": row_id, "c": company_id, "je": entry_id},
    ),
  )
  if not claimed:
    raise SkattekontoBookingError(_ALREADY_BOOKED, "ALREADY_BOOKED")


async def _book_row(
  ctx: SkattekontoRuleContext, ledger: _Ledger, user_id: str, transaction_id: str, *, require_settled: bool, voucher_series: str | None, reason: str | None
) -> engine.Entry:
  session, company_id, account = ctx.session, ctx.company_id, ctx.account
  tx = await _read_bookable_row(session, company_id, transaction_id, require_settled)
  settled = tx["status"] == "booked"

  # Before the rules on purpose: for a twin the answer is Koppla, never "skapa verifikatet manuellt", which would double it by hand.
  twins = await ledger.twins_of(tx)
  if twins and not reason:
    raise SkattekontoBookingError(guard.ledger_twin_message(twins, settled=settled, account=account), "LEDGER_TWIN_EXISTS", {"ledger_twins": twins})
  # A kommande row is in no saldo yet, so nothing holds it.
  held = await ledger.hold_of(tx["id"]) if settled and not twins else None
  if held and not reason:
    raise SkattekontoBookingError(guard.ledger_cover_message(held), "LEDGER_COVER_EXISTS", {"ledger_cover": held})

  counter = await _resolve_counter(ctx, tx)
  built = build_skattekonto_entry(tx, counter, account, voucher_series)
  # A payout has no single counter line; the open begäran it matched is its duplicate guard.
  counter_line = None if counter.rot_rut_payout else counter_line_of(built, account)
  direct = await ledger.direct_of(tx, counter_line) if counter_line and not twins and not held else []
  if direct and counter_line and not reason:
    raise SkattekontoBookingError(guard.ledger_direct_message(direct, counter_line, account), "LEDGER_DIRECT_EXISTS", {"ledger_direct": direct})

  held_in = twins or (held["entries"] if held else direct)
  if reason and held_in:
    built["notes"] = f"{built['notes']} {guard.duplicate_override_note(reason, held_in, account)}"
  input_ = {**built, "fiscal_period_id": await _fiscal_period_of(session, company_id, tx["transaktionsdatum"])}
  payout = counter.rot_rut_payout
  output_vat = installment_output_vat((payout.get("recognition") or {}).get("lines") or []) if payout else Decimal(0)
  try:
    # The draft, the begäran and the row's pointer land together or not at all.
    async with session.begin_nested():
      entry = await posting_port.draft_journal_entry(
        session, company_id, user_id, event=lambda: skattekonto_business_event(tx, link_basis_columns("user_created"), output_vat), input_=input_
      )
      if payout:
        await _settle_payout_request(session, company_id, payout, entry["id"])
      await _claim_row(session, company_id, tx["id"], entry["id"])
  except SkattekontoBookingError:
    raise
  except Exception as err:
    if _SOURCE_LIVE_UNIQUE_INDEX in str(err):
      raise SkattekontoBookingError(_ALREADY_BOOKED, "ALREADY_BOOKED") from err
    raise
  return entry


async def bokfor_skattekonto_transaction(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  transaction_id: str,
  *,
  voucher_series: str | None = None,
  duplicate_reason: str | None = None,
) -> engine.Entry:
  """One row as a draft verifikat for the user to review, the row linked to it. Raises SkattekontoBookingError when it is not booked.

  `voucher_series`: company settings decide when omitted. `duplicate_reason`: book although the ledger already holds the event, for this
  reason. Only an explicit decision about this row sets it, and an empty one is no override."""
  ctx = await load_rule_context(session, company_id)
  ledger = _Ledger(session, str(company_id), ctx.account)
  reason = guard.normalise_duplicate_reason(duplicate_reason)
  return await _book_row(ctx, ledger, str(user_id), transaction_id, require_settled=False, voucher_series=voucher_series, reason=reason)


async def _search_batch(ctx: SkattekontoRuleContext, ids: Sequence[str]) -> _Ledger:
  """One search of the ledger for all rows, the overridden ones too: their verifikat names what they were booked over. A row it leaves out
  (booked, ignored or gone) searches for itself if it can still be booked when its turn comes."""
  ledger = _Ledger(ctx.session, ctx.company_id, ctx.account)
  found = await find_ledger_twin_candidates_for_ids(ctx.session, ctx.company_id, ids, ctx.account)
  ledger.twins = {row_id: [guard.ledger_twin_of(candidate) for candidate in candidates] for row_id, candidates in found.items()}
  unheld = [row_id for row_id in ids if not ledger.twins.get(row_id) and not await ledger.hold_of(row_id)]

  async def counter_of(row: dict[str, Any]) -> CounterLine | None:
    counter = await ctx.resolve(event_of(row))
    if isinstance(counter, str) or counter.rot_rut_payout:
      return None
    return counter_line_of(build_skattekonto_entry(row, counter, ctx.account), ctx.account)

  ledger.direct = await find_direct_ledger_holders_for_ids(ctx.session, ctx.company_id, unheld, ctx.account, counter_of)
  return ledger


async def bokfor_skattekonto_transactions_batch(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  ids: Sequence[str],
  *,
  allow_duplicate_ids: Collection[str] = (),
  duplicate_reason: str | None = None,
  voucher_series: str | None = None,
) -> SkattekontoBatchResult:
  """Draft and post each row: {results, summary}. A row that fails says why in its result and never stops the others. When the draft was
  made but its posting refused, the draft stays, linked to the row, for review. `allow_duplicate_ids`: the rows `duplicate_reason` books
  over a guard."""
  ctx = await load_rule_context(session, company_id)
  reason = guard.normalise_duplicate_reason(duplicate_reason)
  ledger = await _search_batch(ctx, ids)
  commit_method = "user_accept" if len(ids) == 1 else "bulk_accept"
  results: list[SkattekontoBatchRowResult] = []
  for row_id in ids:
    try:
      async with session.begin_nested():
        entry = await _book_row(
          ctx,
          ledger,
          str(user_id),
          row_id,
          # An event Skatteverket has not carried out must never land in a posted verifikat.
          require_settled=True,
          voucher_series=voucher_series,
          reason=reason if row_id in allow_duplicate_ids else None,
        )
    except PortStub:
      raise
    except Exception as err:
      results.append(_failed_row(row_id, err))
      continue
    try:
      async with session.begin_nested():
        committed = await posting_port.commit_journal_entry(session, company_id, user_id, entry_id=entry["id"], commit_method=commit_method)
    except Exception as err:
      results.append({"id": row_id, "ok": False, "journal_entry_id": entry["id"], "error_code": "COMMIT_FAILED", "error_message": error_text(err)})
      continue
    voucher = {"voucher_number": committed.get("voucher_number"), "voucher_series": committed.get("voucher_series")}
    results.append({"id": row_id, "ok": True, "journal_entry_id": committed["id"], **voucher})  # type: ignore[typeddict-item]
  succeeded = sum(1 for result in results if result["ok"])
  return {"results": results, "summary": {"total": len(results), "succeeded": succeeded, "failed": len(results) - succeeded}}


def _failed_row(row_id: str, err: Exception) -> SkattekontoBatchRowResult:
  if isinstance(err, SkattekontoBookingError):
    return {"id": row_id, "ok": False, "error_code": err.code, "error_message": err.message, **err.holders}  # type: ignore[typeddict-item]
  if "locked/closed fiscal period" in str(err):
    # The period lock trigger: a locked period that is not closed passes find_fiscal_period.
    message = "Raden ligger i en låst räkenskapsperiod. Lås upp perioden eller hoppa över raden."
    return {"id": row_id, "ok": False, "error_code": "PERIOD_LOCKED", "error_message": message}
  return {"id": row_id, "ok": False, "error_code": "UNKNOWN", "error_message": error_text(err)}
