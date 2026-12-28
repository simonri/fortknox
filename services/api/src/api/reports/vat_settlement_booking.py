"""The momsredovisning verifikat over the machine doors (port of src/lib/reports/vat-settlement-booking.ts): read the settlement
proposal (api.reports.vat_settlement) and book exactly the lines it gives.

The dashboard books the same proposal through the journal entry form after the user may have edited the lines. The API has no edit
step, so this booking takes no lines from the caller, only the period, and posts the proposal the server computes. Rules, in order:
  - a fiscal_period_id (helårsmoms) must be the company's;
  - a posted settlement in the period, tagged or recognised by shape, refuses: booking twice would corrupt the 26xx balances;
  - an empty period refuses;
  - when the caller pins the fingerprint of the proposal they reviewed, a proposal that changed since refuses;
  - the entry date must not be in a locked or closed period nor behind the company lock date, and an open fiscal year must cover
    it. The proposal already picks a date the books accept; this check is the race guard.

The "already posted" read and the write are separate calls, so the verifikat carries source_id = vat_settlement_source_id(company,
period) and journal_entries_vat_settlement_live_unique lets one live settlement per key exist: a booking racing another for the
same period fails at the draft insert and answers VAT_SETTLEMENT_ALREADY_BOOKED. A dry run writes nothing.
"""

import hashlib
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from api.accounts.ops import LedgerOperationContext
from api.bookkeeping import engine, posting_port
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.service import is_bookkeeping_error
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.js_json import js_stringify, to_js_value
from api.public_v1 import service as public_v1
from api.reports import vat_settlement
from api.reports.filing_report_service import load_report_period, no_helarsmoms_period_failure
from api.reports.period_dates import PeriodType
from api.reports.repository import VatSettlementRepository
from api.reports.vat_settlement import VatSettlementProposal, find_draft_vat_settlement, posted_vat_settlements, vat_settlement_booking_status

type SettlementContext = OperationContext | LedgerOperationContext

_LIVE_UNIQUE_INDEX = "journal_entries_vat_settlement_live_unique"

_DRAFT_EXISTS = {
  "code": "VAT_SETTLEMENT_DRAFT_EXISTS",
  "message_sv": "Det fanns redan ett utkast för momsen i perioden. Utkastet påverkas inte; ta bort det om det inte behövs.",
  "message_en": "A draft settlement already existed for the period. It is left untouched; delete it if it is not needed.",
}


class VatPeriodInput(TypedDict):
  period_type: PeriodType
  year: int
  period: int
  fiscal_period_id: NotRequired[str | None]


class BookVatSettlementInput(VatPeriodInput):
  expected_fingerprint: NotRequired[str | None]


class VatSettlementProposalView(VatSettlementProposal):
  booking_status: Literal["booked", "draft", "none"]
  # Pass it back as expected_fingerprint when booking to refuse a proposal that changed after it was reviewed.
  fingerprint: str


def _refused(code: str, details: Any = None, error: BaseException | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, error=error)


def proposal_fingerprint(proposal: VatSettlementProposal) -> str:
  """proposalFingerprint: SHA-256 over the period and the proposed lines, the bytes JSON.stringify gives them."""
  canonical = {
    "start": proposal["period"]["start"],
    "end": proposal["period"]["end"],
    "entry_date": proposal["entry_date"],
    "lines": [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in proposal["lines"]],
  }
  return hashlib.sha256(js_stringify(to_js_value(canonical)).encode()).hexdigest()


def vat_settlement_source_id(company_id: UUID | str, period: Mapping[str, Any]) -> str:
  """vatSettlementSourceId: the settlement verifikat's source_id, a name based UUID (RFC 9562 version 5 layout) over the company
  and the period bounds. Two bookings of the same period compute the same id, so the second fails at the draft insert instead of
  clearing the 26xx accounts twice (accounted#58)."""
  name = f"accounted:vat-settlement:{company_id}:{period['start']}:{period['end']}"
  return str(UUID(bytes=hashlib.sha1(name.encode(), usedforsecurity=False).digest()[:16], version=5))


def _is_live_unique_error(err: BaseException) -> bool:
  """The engine keeps the Postgres message of the draft insert's 23505, which names the index."""
  return _LIVE_UNIQUE_INDEX in str(err)


async def _load_proposal(ctx: SettlementContext, input_: VatPeriodInput) -> OperationOutcome:
  fiscal_period_id = input_.get("fiscal_period_id")
  if fiscal_period_id:
    period = await load_report_period(ctx, fiscal_period_id)  # type: ignore[arg-type]
    if not period.ok:
      return period
  try:
    proposal = await vat_settlement.build_vat_settlement_proposal(
      ctx.session, ctx.company_id, input_["period_type"], input_["year"], input_["period"], fiscal_period_id=fiscal_period_id
    )
  except Exception as err:
    # A yearly `year` no räkenskapsår ends in has no helårsmoms period to settle.
    if no_period := no_helarsmoms_period_failure(err):
      return no_period
    ctx.log.error("vat settlement proposal failed", error=str(err), **input_)  # noqa: TRY400 - log.error, as the TS logged it
    reason = get_error_message(err)
    return _refused("VAT_REPORT_GENERATION_FAILED", {} if reason is UNDEFINED else {"reason": reason})
  return OperationOutcome(ok=True, data=proposal)


async def get_vat_settlement_proposal(ctx: SettlementContext, input_: VatPeriodInput) -> OperationOutcome:
  """getVatSettlementProposal: the proposal as GET /reports/vat-declaration/settlement-proposal answers it, plus its booking
  status and fingerprint (a VatSettlementProposalView)."""
  loaded = await _load_proposal(ctx, input_)
  if not loaded.ok:
    return loaded
  proposal: VatSettlementProposal = loaded.data
  view: VatSettlementProposalView = {
    **proposal,
    "booking_status": vat_settlement_booking_status(proposal["existing_entries"]),
    "fingerprint": proposal_fingerprint(proposal),
  }
  return OperationOutcome(ok=True, data=view)


def vat_settlement_business_event(proposal: VatSettlementProposal, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """vatSettlementBusinessEvent: the business event of a booked momsredovisning (kind vat.settled). The act is the settlement of
  the period, so it is dated the period's last day even when the verifikat moved past a closed year; the amount is ruta 49 as
  filed, its direction out when it is moms att betala and in when it is moms att återfå. Skatteverket is no party and a VAT period
  has no typed handle, so neither is named."""
  net = proposal["filed_net"]
  evidence = link_basis["link_evidence"]
  return {
    "kind": "vat.settled",
    "category": "se.tax.settlement",
    "occurredOn": proposal["period"]["end"],
    # Ruta 49 is in the ledger currency.
    "currency": "SEK",
    "amount": abs(net),
    "amountSek": abs(net),
    "evidence": {
      **({"direction": "out" if net > 0 else "in"} if net != 0 else {}),
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": evidence} if evidence is not None else {}),
    },
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version("vatSettlement"),
    "jurisdiction": "SE",
  }


def _named(entry: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "journal_entry_id": entry["id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "entry_date": entry["entry_date"],
  }


async def _already_booked_by_key(ctx: SettlementContext, source_id: str) -> OperationOutcome:
  """The 409 for a booking that lost the race on the live-unique index: the winner's verifikat in details when it can be read, the
  bare code when it cannot. The winner may still be a draft here, so no posted_settlements list."""
  try:
    winner = await VatSettlementRepository(ctx.session, ctx.company_id).live_settlement_keyed(source_id)
  except RuntimeError as error:
    ctx.log.warning("vat settlement winner lookup failed", error=str(error))
    winner = None
  return _refused("VAT_SETTLEMENT_ALREADY_BOOKED", _named(winner) if winner else None)


def _already_posted_refusal(proposal: VatSettlementProposal) -> OperationOutcome | None:
  """The period already has a posted settlement, tagged or recognised by shape. The details name the first listed and, in
  posted_settlements, every one: each gates on its own, so reversing only the one named leaves the period booked (#3646)."""
  named = [_named(entry) for entry in posted_vat_settlements(proposal["existing_entries"])]
  return _refused("VAT_SETTLEMENT_ALREADY_BOOKED", {**named[0], "posted_settlements": named}) if named else None


def _entry_input(company_id: UUID | str, fiscal_period_id: str, proposal: VatSettlementProposal) -> dict[str, Any]:
  return {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": proposal["entry_date"],
    "description": proposal["description"],
    "source_type": "vat_settlement",
    "source_id": vat_settlement_source_id(company_id, proposal["period"]),
    "lines": [dict(line) for line in proposal["lines"]],
  }


async def book_vat_settlement(ctx: SettlementContext, input_: BookVatSettlementInput, *, dry_run: bool = False) -> OperationOutcome:
  """bookVatSettlement: ok with {journal_entry_id, voucher_series, voucher_number, entry_date, period_label, filed_net,
  rounding_amount}, or on a dry run the verifikat's preview."""
  loaded = await _load_proposal(ctx, input_)
  if not loaded.ok:
    return loaded
  proposal: VatSettlementProposal = loaded.data

  if already_posted := _already_posted_refusal(proposal):
    return already_posted
  if proposal["is_empty"]:
    return _refused("VAT_SETTLEMENT_EMPTY")
  fingerprint = proposal_fingerprint(proposal)
  if (expected := input_.get("expected_fingerprint")) and expected != fingerprint:
    return _refused("VAT_SETTLEMENT_PROPOSAL_CHANGED", {"fingerprint": fingerprint})

  entry_date = proposal["entry_date"]
  verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, entry_date)
  if verdict["locked"]:
    covering = {"fiscal_period_id": verdict["fiscal_period_id"]} if verdict.get("fiscal_period_id") else {}
    return _refused("PERIOD_LOCKED", {"reason": verdict["reason"], **covering, "entry_date": entry_date})
  fiscal_period_id = await engine.find_fiscal_period(ctx.session, ctx.company_id, entry_date)
  if not fiscal_period_id:
    return _refused("VAT_SETTLEMENT_NO_FISCAL_PERIOD", {"entry_date": entry_date})

  entry_input = _entry_input(ctx.company_id, fiscal_period_id, proposal)
  draft = find_draft_vat_settlement(proposal["existing_entries"])
  if dry_run:
    preview = {
      "period": proposal["period"],
      "period_label": proposal["period_label"],
      "filed_net": proposal["filed_net"],
      "rounding_amount": proposal["rounding_amount"],
      "fingerprint": fingerprint,
      "draft_settlement_journal_entry_id": draft["id"] if draft else None,
      "journal_entry": to_entry_preview(entry_input),
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  try:
    # Built only while the port is on: off, the engine's call is the one it was.
    entry = await posting_port.post_journal_entry(
      ctx.session,
      ctx.company_id,
      ctx.user_id,  # type: ignore[arg-type]
      event=lambda: vat_settlement_business_event(proposal, link_basis_columns("user_created")),
      input_=entry_input,
    )
  except Exception as err:
    # Another booking of the same period got there first (the read above passed for both).
    if _is_live_unique_error(err):
      return await _already_booked_by_key(ctx, entry_input["source_id"])
    if is_bookkeeping_error(err):
      return _refused("VAT_SETTLEMENT_FAILED", error=err)
    ctx.log.error("vat settlement booking failed", error=str(err), **input_)  # noqa: TRY400 - log.error, as the TS logged it
    return _refused("VAT_SETTLEMENT_FAILED")

  booked = {
    "journal_entry_id": entry["id"],
    "voucher_series": entry.get("voucher_series"),
    "voucher_number": entry.get("voucher_number"),
    "entry_date": entry["entry_date"],
    "period_label": proposal["period_label"],
    "filed_net": proposal["filed_net"],
    "rounding_amount": proposal["rounding_amount"],
  }
  return OperationOutcome(ok=True, created=True, data=booked, warnings=[_DRAFT_EXISTS] if draft else [])


def _gate_failure(outcome: OperationOutcome) -> dict[str, Any]:
  return {"ok": False, "code": outcome.code, "details": outcome.details}


async def gate_reviewed_vat_settlement(ctx: SettlementContext, period: VatPeriodInput) -> dict[str, Any]:
  """gateReviewedVatSettlement: the dashboard door of the momsredovisning, whose lines stay the caller's, given the same two gates
  as book_vat_settlement: a settlement already posted in the period refuses, and the verifikat carries the period's source_id, so
  a booking racing another for the period from either door fails at the draft insert. `{ok: True, sourceId}`, or the Failure
  (`{ok: False, code, details}`)."""
  loaded = await _load_proposal(ctx, period)
  if not loaded.ok:
    return _gate_failure(loaded)
  if already_posted := _already_posted_refusal(loaded.data):
    return _gate_failure(already_posted)
  return {"ok": True, "sourceId": vat_settlement_source_id(ctx.company_id, loaded.data["period"])}


async def reviewed_vat_settlement_race_lost(ctx: SettlementContext, err: BaseException, source_id: str) -> dict[str, Any] | None:
  """reviewedVatSettlementRaceLost: a reviewed settlement that lost the race on the live-unique index, answered as
  book_vat_settlement answers it; None for any other failure."""
  return _gate_failure(await _already_booked_by_key(ctx, source_id)) if _is_live_unique_error(err) else None
