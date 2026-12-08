"""The rot/rut payout and reclaim verifikat (port of lib/bookkeeping/rot-rut-entries.ts, ported early by
bookkeeping.api.06).

Payout: when Skatteverket pays out a begäran, the 1513 receivable booked at invoicing (fakturamodellen) clears
against the bank, one voucher per bank transfer and one 1513 leg per begäran it settles:

  Debit  19xx bank account (default 1930)  [paid]
  Debit  3740 Öresavrundning               [oreRounding, the öre the whole-kronor BegartBelopp left out]
  Credit 1513 Skattereduktion rot/rut      [paid + oreRounding]

Reclaim: the share Skatteverket refused is the buyer's again (HUSFL 2009:194), one 1510 and one 1513 leg per invoice:

  Debit  1510 Kundfordringar               [refused share]
  Credit 1513 Skattereduktion rot/rut      [refused share]

The params keep the TS's camelCase keys. Amounts are computed in the TS's doubles and booked as the Decimal of the
double's shortest digits; the engine is called through its module (`engine.find_fiscal_period`,
`engine.create_journal_entry`).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.common.js_json import js_number
from api.common.shared_types import CreateJournalEntryLineInput, DeductionType
from api.invoices import service as invoicing
from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, from_double, round_ore_double, to_double


class RotRutPayoutLegRecognition(TypedDict):
  amount: Decimal
  lines: list[CreateJournalEntryLineInput]


class RotRutPayoutLeg(TypedDict):
  """One begäran a payout voucher settles: the TS's RotRutPayoutLeg, with its camelCase keys.

  Typed stub, ported early by platform.delta.08 for src/types/skatteverket.ts (SkattekontoBookingSuggestion's
  rot_rut_payout.leg); bookkeeping.delta.22 brings the payout builder that reads it to the pin. `amount` is what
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


async def create_rot_rut_payout_set_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any]) -> dict[str, Any]:
  """createRotRutPayoutSetEntry: one payout voucher for a bank transfer settling one or more begäran.

  params: paymentDate, bankAccount (19xx, default 1930), legs [{requestId, requestName, deductionType, amount,
  oreRounding?, invoiceCount?}] (at least one)."""
  if len(params["legs"]) == 0:
    raise ValueError("A rot/rut payout voucher needs at least one begäran")
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, params["paymentDate"])
  if not fiscal_period_id:
    raise ValueError(f"No open fiscal period found for payment date {params['paymentDate']}")

  legs = [{**leg, "amount": _ore(leg["amount"]), "oreRounding": _ore(leg.get("oreRounding") or 0)} for leg in params["legs"]]
  # Rounding is the truncation remainder: under a krona per invoice, never negative.
  for leg in legs:
    count = leg.get("invoiceCount")
    bound = float(ORE_ROUNDING_SETTLEMENT_MAX) * max(to_double(count) if count is not None else 1.0, 1.0)
    if leg["oreRounding"] < 0 or leg["oreRounding"] >= bound:
      raise ValueError(f"Invalid öre rounding {js_number(leg['oreRounding'])} on begäran {leg['requestName']}")

  total_raw = 0.0
  for leg in legs:
    total_raw = total_raw + leg["amount"]
  total = round_ore_double(total_raw)
  bank_account = params.get("bankAccount")
  if bank_account is None:
    bank_account = "1930"
  description = _payout_description(_deduction_label(legs), [leg["requestName"] for leg in legs])

  lines: list[dict[str, Any]] = [
    {"account_number": bank_account, "debit_amount": from_double(total), "credit_amount": Decimal(0), "line_description": description},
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
  lines.extend(
    {
      "account_number": "1513",
      "debit_amount": Decimal(0),
      "credit_amount": from_double(round_ore_double(leg["amount"] + leg["oreRounding"])),
      # A single begäran keeps the voucher text on both legs; a bundle names its own begäran on each 1513 leg.
      "line_description": description if len(legs) == 1 else _payout_description(_deduction_label([leg]), [leg["requestName"]]),
    }
    for leg in legs
  )

  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": params["paymentDate"],
    "description": description,
    "source_type": "rot_rut_payout",
    "source_id": legs[0]["requestId"],
    "lines": lines,
  }
  return await engine.create_journal_entry(session, company_id, user_id, input_)


async def create_rot_rut_payout_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any]) -> dict[str, Any]:
  """createRotRutPayoutEntry: one begäran, the bundle voucher with a single 1513 leg.

  params: requestId, requestName, deductionType, paymentDate, amount, oreRounding?, invoiceCount?, bankAccount?."""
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
        }
      ],
    },
  )


async def create_rot_rut_reclaim_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, params: Mapping[str, Any]) -> dict[str, Any]:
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
  return await engine.create_journal_entry(session, company_id, user_id, input_)
