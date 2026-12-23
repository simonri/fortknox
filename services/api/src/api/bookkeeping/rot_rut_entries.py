"""The rot/rut payout and reclaim verifikat (port of lib/bookkeeping/rot-rut-entries.ts, ported early by
bookkeeping.api.06).

Payout: when Skatteverket pays out a begäran, the 1513 receivable booked at invoicing (fakturamodellen) clears
against the bank, one voucher per bank transfer and one 1513 leg per begäran it settles:

  Debit  19xx bank account                 [paid]
  Debit  3740 Öresavrundning               [oreRounding, the öre the whole-kronor BegartBelopp left out]
  Credit 1513 Skattereduktion rot/rut      [paid + oreRounding]

Reclaim: the share Skatteverket refused is the buyer's again (HUSFL 2009:194), one 1510 and one 1513 leg per invoice:

  Debit  1510 Kundfordringar               [refused share]
  Credit 1513 Skattereduktion rot/rut      [refused share]

Kontantmetoden (bokslutsmetoden) books a ROT/RUT invoice in two steps (ML 2023:200 7 kap. 16 §): the customer's payment
booked only the customer's share, so the payout is the moment Skatteverket's share is received. For those invoices a
leg's `recognition` replaces the 1513 credit with the share's försäljning and utgående moms, for what was paid:

  Debit  19xx bank account                 [paid]
  Credit 30xx Försäljning                  [paid, excl. moms]
  Credit 26xx Utgående moms                [moms in paid]

The entries go through the posting port, which hands the engine the input unchanged and, while POSTING_EVENTS is on,
records the business event first. The doors' `posting` callback says what the door saw; it is read only then.

The params keep the TS's camelCase keys. Amounts are computed in the TS's doubles and booked as the Decimal of the
double's shortest digits; the engine is called through its module (`engine.find_fiscal_period`,
`engine.create_journal_entry`).
"""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port, settlement_account
from api.bookkeeping.invoice_lines import installment_output_vat
from api.bookkeeping.rot_rut_business_events import rot_rut_payout_business_event, rot_rut_reclaim_business_event, rot_rut_reclassification_business_event
from api.common.js_json import js_number
from api.common.shared_types import CreateJournalEntryLineInput, DeductionType
from api.invoices import service as invoicing
from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, from_double, round_ore_double, to_double

log = structlog.get_logger("bookkeeping/rot-rut-entries")

type Posting = Callable[[], Mapping[str, Any]]
"""What a door saw (its link basis, whether a bank line carried the payout), for the posting port's business event."""


class RotRutPayoutLegRecognition(TypedDict):
  amount: Decimal
  lines: list[CreateJournalEntryLineInput]


class RotRutPayoutLeg(TypedDict):
  """One begäran a payout voucher settles: the TS's RotRutPayoutLeg, with its camelCase keys.

  `amount` is what
  Skatteverket paid for this begäran (kr); `oreRounding` the öre the invoices carry on 1513 beyond the paid kronor,
  under a krona per invoice (credited to 1513 on top of amount and debited to 3740; omit or 0 for none);
  `invoiceCount` bounds oreRounding (< 1 kr each, default 1); `recognition` is kontantmetoden's second step, the part
  of `amount` paid on invoices whose deduction share was never put on 1513, booked as that share's försäljning and
  utgående moms (`lines`, credits adding up to `amount`) instead of a 1513 credit.
  """

  requestId: str
  requestName: str
  deductionType: DeductionType
  amount: Decimal
  oreRounding: NotRequired[Decimal]
  invoiceCount: NotRequired[int]
  recognition: NotRequired[RotRutPayoutLegRecognition]


def _labels(deduction_type: Any) -> Mapping[str, str]:
  """`DEDUCTION_TYPE_LABELS[type] ?? DEDUCTION_TYPE_LABELS.rot`."""
  return invoicing.DEDUCTION_TYPE_LABELS.get(deduction_type) or invoicing.DEDUCTION_TYPE_LABELS["rot"]


def _deduction_label(legs: Sequence[Mapping[str, Any]]) -> str:
  """The deduction as named inside the voucher text: one kind reads as its own noun ('ROT-avdrag', 'RUT-avdrag',
  'skattereduktion grön teknik'); ROT and RUT together 'ROT/RUT-avdrag'; any other mix 'skattereduktion'."""
  types = list(dict.fromkeys(leg["deductionType"] for leg in legs))
  if len(types) == 1:
    return _labels(types[0])["noun"]
  if all(t in ("rot", "rut") for t in types):
    return "ROT/RUT-avdrag"
  return "skattereduktion"


def _payout_description(label: str, names: Sequence[str]) -> str:
  return f"Utbetalning {label} från Skatteverket ({', '.join(names)})"


def _ore(value: Any) -> float:
  """`roundOre(value)` in doubles."""
  return round_ore_double(to_double(value))


class RotRutPayoutLines(TypedDict):
  description: str
  total: Decimal
  lines: list[dict[str, Any]]
  recognisedVatSek: Decimal


def build_rot_rut_payout_lines(params: Mapping[str, Any]) -> RotRutPayoutLines:
  """buildRotRutPayoutLines: the payout voucher's lines, pure: what create_rot_rut_payout_set_entry books, and what a
  set-off on the skattekonto books (the payout received there instead of the bank: `bankAccount` is then the skattekonto
  account). The first line is the money in. Raises on a leg the voucher cannot carry (bad öre rounding, a recognition its
  lines do not add up to).

  params: bankAccount (the account the payout landed on), legs (RotRutPayoutLeg, at least one)."""
  if len(params["legs"]) == 0:
    raise ValueError("A rot/rut payout voucher needs at least one begäran")
  legs = [{**leg, "amount": _ore(leg["amount"]), "oreRounding": _ore(leg.get("oreRounding") or 0)} for leg in params["legs"]]
  # Rounding is the truncation remainder: under a krona per invoice, never negative.
  for leg in legs:
    count = leg.get("invoiceCount")
    bound = float(ORE_ROUNDING_SETTLEMENT_MAX) * max(to_double(count) if count is not None else 1.0, 1.0)
    if leg["oreRounding"] < 0 or leg["oreRounding"] >= bound:
      raise ValueError(f"Invalid öre rounding {js_number(leg['oreRounding'])} on begäran {leg['requestName']}")

  # A recognised part is never more than the leg, and its lines carry it exactly: what is left of the leg (plus its öre)
  # clears 1513.
  for leg in legs:
    recognition = leg.get("recognition")
    if not recognition:
      continue
    recognised = _ore(recognition["amount"])
    lines_total = 0.0
    for line in recognition["lines"]:
      lines_total = lines_total + to_double(line["credit_amount"]) - to_double(line["debit_amount"])
    if recognised < 0 or recognised > leg["amount"] or round_ore_double(lines_total) != recognised:
      raise ValueError(f"Invalid revenue recognition {js_number(recognised)} on begäran {leg['requestName']}")

  total_raw = 0.0
  for leg in legs:
    total_raw = total_raw + leg["amount"]
  total = round_ore_double(total_raw)
  description = _payout_description(_deduction_label(legs), [leg["requestName"] for leg in legs])

  lines: list[dict[str, Any]] = [
    {"account_number": params["bankAccount"], "debit_amount": from_double(total), "credit_amount": Decimal(0), "line_description": description},
  ]
  lines.extend(
    {
      "account_number": ORE_ROUNDING_ACCOUNT,
      "debit_amount": from_double(leg["oreRounding"]),
      "credit_amount": Decimal(0),
      "line_description": f"Öresavrundning {_deduction_label([leg])} ({leg['requestName']})",
    }
    for leg in legs
    if leg["oreRounding"] > 0
  )
  for leg in legs:
    receivable = round_ore_double(leg["amount"] - _ore((leg.get("recognition") or {}).get("amount") or 0) + leg["oreRounding"])
    if receivable > 0:
      lines.append(
        {
          "account_number": "1513",
          "debit_amount": Decimal(0),
          "credit_amount": from_double(receivable),
          # A single begäran keeps the voucher text on both legs; a bundle names its own begäran on each 1513 leg.
          "line_description": description if len(legs) == 1 else _payout_description(_deduction_label([leg]), [leg["requestName"]]),
        }
      )
  recognition_lines = [line for leg in legs for line in (leg.get("recognition") or {}).get("lines") or []]
  lines.extend(recognition_lines)
  return {"description": description, "total": from_double(total), "lines": lines, "recognisedVatSek": installment_output_vat(recognition_lines)}


async def create_rot_rut_payout_set_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any], posting: Posting | None = None
) -> dict[str, Any]:
  """createRotRutPayoutSetEntry: one payout voucher for a bank transfer settling one or more begäran.

  params: paymentDate, bankAccount? (19xx; the company's primary bank account when nothing names one), legs
  (RotRutPayoutLeg, at least one)."""
  if len(params["legs"]) == 0:
    raise ValueError("A rot/rut payout voucher needs at least one begäran")
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, params["paymentDate"])
  if not fiscal_period_id:
    raise ValueError(f"No open fiscal period found for payment date {params['paymentDate']}")

  bank_account = params.get("bankAccount")
  if bank_account is None:
    bank_account = await settlement_account.resolve_primary_bank_account(session, company_id, log)
  built = build_rot_rut_payout_lines({"bankAccount": bank_account, "legs": params["legs"]})
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": params["paymentDate"],
    "description": built["description"],
    "source_type": "rot_rut_payout",
    "source_id": params["legs"][0]["requestId"],
    "lines": built["lines"],
  }
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: rot_rut_payout_business_event(
      payment_date=params["paymentDate"], amount=built["total"], recognised_vat_sek=built["recognisedVatSek"], context=posting() if posting else None
    ),
    input_=input_,
  )


async def create_rot_rut_payout_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any], posting: Posting | None = None
) -> dict[str, Any]:
  """createRotRutPayoutEntry: one begäran, the bundle voucher with a single 1513 leg.

  params: requestId, requestName, deductionType, paymentDate, amount, oreRounding?, invoiceCount?, bankAccount?,
  recognition?."""
  return await create_rot_rut_payout_set_entry(
    session,
    company_id,
    user_id,
    {
      "paymentDate": params["paymentDate"],
      "bankAccount": params.get("bankAccount"),
      "legs": [
        {
          "requestId": params["requestId"],
          "requestName": params["requestName"],
          "deductionType": params["deductionType"],
          "amount": params["amount"],
          "oreRounding": params.get("oreRounding"),
          "invoiceCount": params.get("invoiceCount"),
          "recognition": params.get("recognition"),
        }
      ],
    },
    posting,
  )


async def create_rot_rut_reclaim_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any], posting: Posting | None = None
) -> dict[str, Any]:
  """createRotRutReclaimEntry: the voucher moving the share of a begäran Skatteverket refused back onto the customer.

  params: requestId, requestName, deductionType, bookingDate, legs [{invoiceId, invoiceNumber, amount}] (the
  refused share per invoice; legs that round to 0 or less are dropped, at least one must remain). One voucher per
  begäran (source_id = request id, guarded by journal_entries_rot_rut_reclaim_live_unique)."""
  legs = [leg for leg in ({**leg, "amount": _ore(leg["amount"])} for leg in params["legs"]) if leg["amount"] > 0]
  if len(legs) == 0:
    raise ValueError("A rot/rut reclaim voucher needs at least one refused share")
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, params["bookingDate"])
  if not fiscal_period_id:
    raise ValueError(f"No open fiscal period found for booking date {params['bookingDate']}")

  # 'Nekat ROT-avdrag', 'Nekat RUT-avdrag' or 'Nekad skattereduktion grön teknik'.
  refused = _labels(params["deductionType"])["refused"]
  description = f"{refused} från Skatteverket ({params['requestName']})"

  def leg_description(leg: Mapping[str, Any]) -> str:
    number = leg.get("invoiceNumber")
    return f"{refused} faktura {number if number is not None else leg['invoiceId']}"

  lines: list[dict[str, Any]] = [
    {"account_number": "1510", "debit_amount": from_double(leg["amount"]), "credit_amount": Decimal(0), "line_description": leg_description(leg)}
    for leg in legs
  ]
  lines.extend(
    {"account_number": "1513", "debit_amount": Decimal(0), "credit_amount": from_double(leg["amount"]), "line_description": leg_description(leg)}
    for leg in legs
  )

  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": params["bookingDate"],
    "description": description,
    "source_type": "rot_rut_reclaim",
    "source_id": params["requestId"],
    "lines": lines,
  }
  total = 0.0
  for leg in legs:
    total = total + leg["amount"]
  refused_total = from_double(round_ore_double(total))
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: rot_rut_reclaim_business_event(booking_date=params["bookingDate"], amount=refused_total, context=posting() if posting else None),
    input_=input_,
  )


async def create_migrated_deduction_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any], posting: Posting | None = None
) -> dict[str, Any]:
  """createMigratedDeductionEntry: the reclassification voucher for the household deduction of a migrated invoice. Visma
  books the whole invoice on 1510; an invoice issued here books the deduction on 1513 from day one (fakturamodellen).

    Debit  1513 Skattereduktion rot/rut      [deduction]
    Credit 1510 Kundfordringar               [deduction]

  One voucher per invoice (source_id = invoice id, guarded by journal_entries_rot_rut_reclassification_live_unique). Both
  accounts carry SRU 7251, so no balance sheet, INK2 or VAT figure moves.

  params: invoiceId, invoiceNumber (or None), deductionType, amount (kr, > 0), bookingDate."""
  amount = _ore(params["amount"])
  if not amount > 0:
    raise ValueError("A deduction reclassification voucher needs a positive amount")
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, params["bookingDate"])
  if not fiscal_period_id:
    raise ValueError(f"No open fiscal period found for booking date {params['bookingDate']}")

  # 'RUT-avdrag faktura 1042, omföring vid systembyte'.
  number = params.get("invoiceNumber")
  description = f"{_labels(params['deductionType'])['ledger']} faktura {number if number is not None else params['invoiceId']}, omföring vid systembyte"
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": params["bookingDate"],
    "description": description,
    "source_type": "rot_rut_reclassification",
    "source_id": params["invoiceId"],
    "lines": [
      {"account_number": "1513", "debit_amount": from_double(amount), "credit_amount": Decimal(0), "line_description": description},
      {"account_number": "1510", "debit_amount": Decimal(0), "credit_amount": from_double(amount), "line_description": description},
    ],
  }
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: rot_rut_reclassification_business_event(
      invoice_id=params["invoiceId"], booking_date=params["bookingDate"], amount=from_double(amount), context=posting() if posting else None
    ),
    input_=input_,
  )
