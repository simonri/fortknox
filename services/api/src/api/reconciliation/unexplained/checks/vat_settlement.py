"""The VAT check: a momsperiod the company has declared whose VAT accounts were never moved to the redovisningskonto (port
of src/lib/unexplained/checks/vat-settlement.ts).

The declared periods are the filing records (lib/vat/filing-record-store, the completed moms deadline every filing path
leaves: the Skatteverket kvittens or a person marking it filed). Per period the check builds the momsredovisning
proposal the momsdeklaration page builds (build_vat_settlement_proposal): every 26xx account the declaration reads, with
its period balance, and the settlements already booked (tagged vat_settlement or recognised by shape). A declared period
whose accounts still carry a balance and that has no posted settlement is unexplained; the difference is ruta 49 as
filed, the net that should sit on 2650 (att betala) or 1650 (att återfå).

A momsredovisning is often dated outside the period it settles: on the day Skatteverket debits the net on the
skattekonto, or on the first open day after a closed year. A yearly filer's due date is months after the period (SFL 26
kap. 33-33b §§). The proposal ties such a verifikat to the period it settles by amount (api.reports.vat_settlement_match,
crm#1316), so the check, the momsdeklaration page and the booking guard give one answer. A verifikat dated after the
period that does not clear its balances is named, not counted.

Basis: at period end all 261x-264x accounts are cleared into 2650; residual balances cause reconciliation failures
(swedish-vat, period-end clearing). 2650 then meets the skattekonto (swedish-accounting-compliance, BAS moms workflow);
BAS is not legally mandated, and a verifikat clearing 26xx straight against the skattekonto leaves the same balances, so
the declaration already reads it as a momsredovisning (tax_account_shape, #2805). The moms accounts are reconciled
against the declared and transferred amounts in Phase 1 of the bokslut (swedish-year-end-closing).
"""

# ruff: noqa: E501 - the user-visible and agent-visible sentences are kept on one line, verbatim from the TS

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.common.handles import to_handle
from api.money import round_ore
from api.reconciliation.unexplained.shared import cannot_check, company_facts, js_amount, kronor, source_failed, sum_ore
from api.reconciliation.unexplained.types import (
  CheckBreakdown,
  CheckContext,
  CheckDefinition,
  CheckItem,
  CheckPart,
  CheckRun,
  CheckSide,
  CheckSource,
  CheckSubject,
)
from api.reports import vat_settlement, vat_settlement_match
from api.reports.period_dates import format_period_label
from api.reports.vat_settlement import NET_LINE_ACCOUNTS, VatSettlementProposal, find_draft_vat_settlement, find_posted_vat_settlement, proposal_balance
from api.reports.vat_settlement_match import FILED_ROUNDING, LATE_LOOKAHEAD_DAYS, SettlementVerifikat, late_settlement_lookup_end, settles_period
from api.vat import service as vat

# Each 26xx balance is cleared at exact öre; the proposal lists an account only above that.
TOLERANCE = Decimal("0.005")

# The most recently declared periods the check reads, newest first.
MAX_DECLARED_PERIODS = 6

DECLARATION_SOURCE: CheckSource = {
  "report": "Momsdeklaration, ruta 49 som deklarerad (hela kronor)",
  "v1_path": "/reports/vat-declaration",
  "mcp_tool": "gnubok_get_vat_report",
  "screen": "/reports/vat-declaration",
}

SETTLEMENT_SOURCE: CheckSource = {
  "report": "Momsredovisning (förslag och bokförda momsredovisningar för perioden)",
  "v1_path": "/reports/vat-declaration/settlement-proposal",
  "mcp_tool": "gnubok_get_vat_settlement_proposal",
  "screen": "/reports/vat-declaration",
}


@dataclass(frozen=True, slots=True)
class VatSource:
  proposal: VatSettlementProposal
  # Momsredovisningar dated after the period that do not clear its balances: named, not counted.
  late: list[SettlementVerifikat]


@dataclass(slots=True)
class _Period:
  record: dict[str, Any]
  proposal: VatSettlementProposal | None = None
  error: Exception | None = None
  late: list[SettlementVerifikat] = field(default_factory=list)
  late_error: Exception | None = None


def _subject_of(record: dict[str, Any], proposal: VatSettlementProposal | None = None) -> CheckSubject:
  return {
    "kind": "vat_period",
    "period_type": record["period_type"],
    "year": record["year"],
    "period": record["period"],
    "start": proposal["period"]["start"] if proposal else record["period_start"],
    "end": proposal["period"]["end"] if proposal else record["period_end"],
    "label": proposal["period_label"] if proposal else format_period_label(record["period_type"], record["year"], record["period"]),
  }


def _sides_of(declared: Decimal | None, moved: Decimal | None) -> list[CheckSide]:
  return [
    {"key": "declared", "label_sv": "Deklarerad moms (ruta 49)", "label_en": "Declared VAT (ruta 49)", "amount": declared, "source": DECLARATION_SOURCE},
    {
      "key": "settled",
      "label_sv": "Förd till redovisningskontot för moms",
      "label_en": "Moved to the VAT settlement account",
      "amount": moved,
      "source": SETTLEMENT_SOURCE,
    },
  ]


async def _run(ctx: CheckContext) -> list[CheckRun[VatSource]]:
  company: CheckSubject = {"kind": "company"}
  try:
    async with ctx.session.begin_nested():
      facts = await company_facts(ctx)
      filings = await vat.list_vat_filings(ctx.session, ctx.company_id) if facts.vat_registered else []
  except Exception as err:
    return [cannot_check(company, ctx.today, source_failed("vat_declared_not_settled", "Deklarerade momsperioder", err))]
  if not facts.vat_registered:
    return [
      cannot_check(
        company,
        ctx.today,
        {
          "code": "NOT_VAT_REGISTERED",
          "message_sv": "Bolaget är inte registrerat för moms, så det finns ingen deklarerad moms att föra över.",
          "message_en": "The company is not registered for VAT, so there is no declared VAT to settle.",
        },
      )
    ]
  declared = sorted((f for f in filings if f["period_end"] <= ctx.today), key=lambda f: f["period_end"], reverse=True)[:MAX_DECLARED_PERIODS]
  if not declared:
    return [
      cannot_check(
        company,
        ctx.today,
        {
          "code": "NO_DECLARED_PERIODS",
          "message_sv": "Ingen momsperiod är markerad som deklarerad, så det går inte att veta vilka perioder som ska vara förda till redovisningskontot. Markera inlämnade momsdeklarationer som deklarerade.",
          "message_en": "No momsperiod is recorded as declared, so it is unknown which periods should have been moved to the settlement account. Mark filed VAT declarations as filed.",
        },
      )
    ]
  # Phase one: each declared period's proposal, as the momsdeklaration page builds it. The proposal decides which
  # momsredovisning settles the period, one dated after it included (crm#1316).
  periods = [_Period(record) for record in declared]
  for p in periods:
    try:
      async with ctx.session.begin_nested():
        p.proposal = await vat_settlement.build_vat_settlement_proposal(
          ctx.session, ctx.company_id, p.record["period_type"], p.record["year"], p.record["period"]
        )
    except Exception as err:
      p.error = err
  # A posted momsredovisning a declared period lists is that period's.
  listed = {e["id"] for p in periods if p.proposal for e in p.proposal["existing_entries"] if e["status"] == "posted"}

  # Phase two: for a period still open, the verifikat dated after it that move moms but do not clear its balances, named
  # for a person to judge. One that clears them exactly and still is not the period's is another period's own
  # momsredovisning (the proposal's judgement), never named.
  for p in periods:
    if p.proposal is None or p.proposal["is_empty"] or find_posted_vat_settlement(p.proposal["existing_entries"]):
      continue
    balance = proposal_balance(p.proposal)
    end = p.proposal["period"]["end"]
    try:
      async with ctx.session.begin_nested():
        late = await vat_settlement_match.settlements_dated(
          ctx.session, ctx.company_id, add_days_iso(end, 1), late_settlement_lookup_end(end, p.proposal["entry_date"])
        )
      p.late = [entry for entry in late if entry["journal_entry_id"] not in listed and not settles_period(entry, balance)]
    except Exception as err:
      p.late_error = err

  # Phase three: the result per period.
  return [_result_of(p) for p in periods]


def _result_of(p: _Period) -> CheckRun[VatSource]:
  record, proposal, late = p.record, p.proposal, p.late
  if proposal is None:
    assert p.error is not None
    return cannot_check(_subject_of(record), record["period_end"], source_failed("vat_declared_not_settled", "Momsredovisningens förslag", p.error))
  subject = _subject_of(record, proposal)
  posted = find_posted_vat_settlement(proposal["existing_entries"])
  draft = find_draft_vat_settlement(proposal["existing_entries"])
  label, end, filed_net = proposal["period_label"], proposal["period"]["end"], proposal["filed_net"]
  if posted and posted.get("late_settlement"):
    where = "direkt mot skattekontot" if posted["late_settlement"]["via"] == "tax_account" else "till redovisningskontot"
    return {
      "subject": subject,
      "status": "ok",
      "difference": Decimal(0),
      "as_of": end,
      "summary_sv": f"Momsen för {label} är förd {where} med verifikat {format_voucher(posted)} ({posted['entry_date']}), daterat efter perioden.",
      "sides": _sides_of(filed_net, filed_net),
      "refusal": None,
      "facts": {
        "filed_on": record["filed_on"],
        "settlement_journal_entry_handle": to_handle("journal_entry", posted["id"]),
        "settlement_dated_after_period": True,
      },
      "source": VatSource(proposal, []),
    }
  if proposal["is_empty"] or posted:
    return {
      "subject": subject,
      "status": "ok",
      "difference": Decimal(0),
      "as_of": end,
      "summary_sv": f"Momsen för {label} är förd till redovisningskontot." if posted else f"{label} har inga saldon på momskontona att föra över.",
      "sides": _sides_of(filed_net, filed_net if posted else Decimal(0)),
      "refusal": None,
      "facts": {
        "filed_on": record["filed_on"],
        **({"settlement_journal_entry_handle": to_handle("journal_entry", posted["id"])} if posted else {}),
      },
      "source": VatSource(proposal, []),
    }
  if p.late_error:
    # Without the look-ahead the period cannot be called unsettled safely.
    return cannot_check(subject, end, source_failed("vat_declared_not_settled", "Verifikat efter perioden", p.late_error))
  late_sentence = (
    f" Verifikat {', '.join(f'{entry["label"].split(" ")[0]} ({entry["entry_date"]})' for entry in late)} daterat efter perioden för moms till redovisningskontot eller skattekontot men stämmer inte med periodens belopp: kontrollera om det är periodens momsredovisning innan något bokförs."
    if late
    else ""
  )
  return {
    "subject": subject,
    "status": "unexplained",
    "difference": filed_net,
    "as_of": end,
    "summary_sv": f"{label} är deklarerad {record['filed_on']} men momskontona är inte förda till redovisningskontot: {kronor(filed_net)} {'att betala' if filed_net >= 0 else 'att få tillbaka'} saknas där.{' Ett utkast till momsredovisning finns men är inte bokfört.' if draft else ''}{late_sentence}",
    "sides": _sides_of(filed_net, Decimal(0)),
    "refusal": None,
    "facts": {
      "filed_on": record["filed_on"],
      **({"draft_settlement_journal_entry_handle": to_handle("journal_entry", draft["id"])} if draft else {}),
      **({"possible_late_settlement_handles": [to_handle("journal_entry", entry["journal_entry_id"]) for entry in late]} if late else {}),
    },
    "source": VatSource(proposal, late),
  }


async def _explain(_ctx: CheckContext, run: CheckRun[VatSource]) -> CheckBreakdown:
  source, difference = run["source"], run["difference"]
  if source is None or difference is None:
    return {"parts": [], "items": [], "residual": None, "reconciles": False}
  proposal, late = source.proposal, source.late
  if run["status"] == "ok":
    settled: CheckBreakdown = {"parts": [], "items": [], "residual": Decimal(0), "reconciles": True}
    posted = find_posted_vat_settlement(proposal["existing_entries"])
    if posted:
      by = f"Booked by the settlement verifikat {to_handle('journal_entry', posted['id'])} on {posted['entry_date']}"
      moved = posted.get("late_settlement")
      settled["note"] = (
        f"{by}, dated after the period: it clears the period's VAT balances ({js_amount(moved['cleared'])}) and moves {js_amount(moved['net'])} {'straight to the skattekonto' if moved['via'] == 'tax_account' else 'to the settlement account'}."
        if moved
        else f"{by}."
      )
    return settled
  # The clearing lines of the proposal: debit an output VAT account by its credit balance, credit an input VAT account by
  # its debit balance. As contributions to the net that should reach 2650/1650: debit minus credit.
  items: list[CheckItem] = [
    {
      "part": "vat_accounts",
      "item_type": "vat_account",
      "account_number": line["account_number"],
      "handle": None,
      "date": proposal["period"]["end"],
      "label": f"Konto {line['account_number']}: saldo för {proposal['period_label']}",
      "amount": round_ore(line["debit_amount"] - line["credit_amount"]),
    }
    for line in proposal["lines"]
    if line["account_number"] not in NET_LINE_ACCOUNTS
  ]
  explained = sum_ore(i["amount"] for i in items)
  residual = round_ore(difference - explained)
  draft = find_draft_vat_settlement(proposal["existing_entries"])
  notes: list[str] = []
  if abs(residual) > TOLERANCE:
    notes.append(
      f"The residual {js_amount(residual)} is the öre the whole-krona filing drops (öretal faller bort); the momsredovisning books it on the rounding account."
    )
  if draft:
    notes.append(f"A draft settlement exists ({to_handle('journal_entry', draft['id'])}): review and post it instead of booking a new one.")
  if late:
    notes.append(
      "Verifikat dated after the period move moms to the settlement account or the skattekonto (possible_late_settlement), but none clears exactly this period's balances: one may still be its momsredovisning, dated late or covering more than the period. Check them before booking a settlement, which would book the period twice."
    )
  parts: list[CheckPart] = [
    {
      "key": "vat_accounts",
      "label_sv": f"Momskontonas saldo för {proposal['period_label']}",
      "label_en": f"VAT account balances for {proposal['period_label']}",
      "amount": explained,
      "count": len(items),
    }
  ]
  if late:
    parts.append(
      {
        "key": "possible_late_settlement",
        "label_sv": "Verifikat efter perioden som kan vara momsredovisningen (räknas inte)",
        "label_en": "Vouchers after the period that may be the settlement (not counted)",
        "amount": Decimal(0),
        "count": len(late),
      }
    )
  late_items: list[CheckItem] = [
    {
      "part": "possible_late_settlement",
      "item_type": "journal_line",
      "journal_entry_id": entry["journal_entry_id"],
      "handle": to_handle("journal_entry", entry["journal_entry_id"]),
      "date": entry["entry_date"],
      "label": entry["label"],
      # Not counted: whether it settles this period is what the reader decides.
      "amount": Decimal(0),
    }
    for entry in late
  ]
  breakdown: CheckBreakdown = {
    "parts": parts,
    "items": [*items, *late_items],
    "residual": residual,
    "reconciles": abs(residual) < FILED_ROUNDING,
  }
  if notes:
    breakdown["note"] = " ".join(notes)
  return breakdown


VAT_DECLARED_NOT_SETTLED: CheckDefinition[VatSource] = CheckDefinition(
  id="vat_declared_not_settled",
  name_sv="Deklarerad moms som inte förts till redovisningskontot",
  name_en="Declared VAT not moved to the settlement account",
  definition=f"Per declared momsperiod (the {MAX_DECLARED_PERIODS} most recent periods recorded as filed, by Skatteverket's kvittens or marked by hand): unexplained when the period's VAT accounts (every 26xx account the momsdeklaration reads, output and input, own momsrutor included) still carry a balance for the period and no momsredovisning settles it, exactly as the momsredovisning proposal reads it. The difference is ruta 49 as filed in whole kronor (positive = to pay): the net that should sit on the VAT settlement account (vat_settlement role, BAS 2650) or the VAT receivable (vat_receivable role, BAS 1650). Tolerance: öre per account. A momsredovisning is a posted verifikat tagged vat_settlement or with either settlement shape the declaration excludes (a declaration account and a 2650/1650 line, or a pure 26xx movement against the skattekonto). Which period one settles is read by amount, as the momsredovisning proposal reads it: one inside the period settles it unless it clears exactly the previous period's balances instead (booked on that period's filing or debit day); one dated after it, up to {LATE_LOOKAHEAD_DAYS} days, settles it when it clears exactly the period's VAT balances and moves the filed net, and it is not the own momsredovisning of the period it is dated in or of one between. Any other late one is named as a possible late momsredovisning; the period stays unexplained until a person decides.",
  definition_sv=f"Per deklarerad momsperiod (de {MAX_DECLARED_PERIODS} senast deklarerade): oförklarad när periodens momskonton (alla 26xx-konton momsdeklarationen läser) fortfarande har saldo för perioden och ingen momsredovisning för över dem, precis som förslaget till momsredovisning läser det. Differensen är ruta 49 som deklarerad i hela kronor (positivt = att betala): det belopp som ska ligga på redovisningskontot för moms (BAS 2650) eller momsfordran (BAS 1650). En momsredovisning förs mot 2650/1650 eller direkt mot skattekontot. Ett bokfört verifikat daterat efter perioden, upp till {LATE_LOOKAHEAD_DAYS} dagar, räknas som periodens momsredovisning när det nollar exakt periodens momssaldon och för över det deklarerade beloppet, och ett verifikat i perioden som i stället nollar exakt föregående periods saldon räknas som den periodens; andra sådana verifikat nämns som en möjlig sent daterad momsredovisning.",
  basis="At period end all 261x-264x accounts are cleared into 2650; residual balances cause reconciliation failures (swedish-vat, period-end clearing). 2650 then meets the skattekonto 1630 (swedish-accounting-compliance, BAS moms workflow); BAS is not legally mandated, and clearing 26xx straight against the skattekonto leaves the same balances. The moms accounts 2610-2650 are reconciled against declared and transferred amounts in Phase 1 of the bokslut (swedish-year-end-closing). Helårsmoms is due months after the räkenskapsår (SFL 26 kap. 33-33b §§), so its momsredovisning is often dated long after the period.",
  unit="SEK",
  tolerance=TOLERANCE,
  subject_kind="vat_period",
  compares=(DECLARATION_SOURCE, SETTLEMENT_SOURCE),
  next_action={
    "message_sv": "Hämta förslaget till momsredovisning för perioden och bokför det, eller bokför utkastet om ett finns.",
    "tool": "gnubok_get_vat_settlement_proposal",
    "screen": "/reports/vat-declaration",
  },
  run=_run,
  explain=_explain,
)
