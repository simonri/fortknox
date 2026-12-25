"""The VAT advice for a rättelse whose storno moved out of a locked period (src/lib/vat/moved-correction-vat.ts).

A verifikat whose own date is in a locked or closed year, or on or before the company lock date, is corrected with a storno and a
corrected verifikat dated in the first open period (api.bookkeeping.storno_target). In the books the VAT difference then lands in
the momsperiod of the correction's date, but the error belongs to the original's period: moms reported in another period than the
one it belongs to is a period error with skattetillägg (SFL 49 kap. 13 §), and a voluntary correction of the declaration (egen
rättelse) is what keeps it away (SFL 49 kap. 10 §). So when the pair changes a VAT account (26xx), the person and the agent are
told which momsperiod the error belongs to, whether that declaration is on record as filed, and that a filed one is corrected
instead.

Advice, never a refusal: it rides the confirm-before-posting guard in the app (code VAT_OF_MOVED_CORRECTION) and the staging
preview and answer in MCP and v1.
"""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import storno_target
from api.bookkeeping.line_side import js_number_or_zero
from api.money import round_ore
from api.reports.vat_declaration import is_moms_account
from api.vat import voucher_vat_impact

type Line = Mapping[str, Any]


def vat_account_change(original_lines: Sequence[Line], corrected_lines: Sequence[Line]) -> dict[str, Decimal]:
  """vatAccountChange: what the pair does to each VAT account (26xx): the corrected lines in, the original's out, net debit minus
  credit, only the accounts that move."""
  net: dict[str, Decimal] = {}
  for lines, sign in ((corrected_lines, 1), (original_lines, -1)):
    for line in lines:
      account = line["account_number"]
      if is_moms_account(account):
        amount = round_ore(js_number_or_zero(line.get("debit_amount")) - js_number_or_zero(line.get("credit_amount")))
        net[account] = round_ore(net.get(account, Decimal(0)) + sign * amount)
  return {account: amount for account, amount in net.items() if amount != 0}


async def moved_correction_vat_warning(
  session: AsyncSession,
  company_id: Any,
  *,
  original_date: str,
  correction_date: str,
  original_lines: Sequence[Line],
  corrected_lines: Sequence[Line],
) -> dict[str, Any] | None:
  """movedCorrectionVatWarning: the VoucherWarning, or None when the pair moves no VAT account or the company files no
  momsdeklaration. Never raises: an unread VAT period is named by the original's date instead."""
  change = vat_account_change(original_lines, corrected_lines)
  if not change:
    return None

  # The original's momsperiod and whether it is on record as filed: the same read the staged voucher preview shows.
  impact = await voucher_vat_impact.preview_voucher_vat_declaration(
    session, company_id, entry_date=original_date, lines=original_lines, is_opening_balance=False
  )
  if impact["status"] == "not_vat_registered":
    return None
  period = impact["vat_period"] if impact["status"] == "ok" else None
  label_sv = period["label"] if period else f"momsperioden för {original_date}"
  label_en = period["label"] if period else f"the VAT period of {original_date}"
  filed_on = period["filed_on"] if period else None

  lands_sv = (
    f"Rättelsen ändrar momsen. Den bokförs {correction_date}, så i bokföringen hamnar skillnaden i den " + f"momsperioden, men felet hör till {label_sv}."
  )
  lands_en = (
    f"The correction changes VAT. It is posted on {correction_date}, so in the books the difference lands in "
    + f"that VAT period, but the error belongs to {label_en}."
  )
  if filed_on:
    message_sv = (
      f"{lands_sv} Deklarationen för {label_sv} är redan inlämnad ({filed_on}): rätta den i stället, med en egen "
      + "rättelse hos Skatteverket, och deklarera inte skillnaden igen i den senare perioden. Moms i fel period "
      + "ger skattetillägg (SFL 49 kap. 13 §)."
    )
    message_en = (
      f"{lands_en} The return for {label_en} is already filed ({filed_on}): correct that return instead, with a "
      + "voluntary correction to Skatteverket, and do not declare the difference again in the later period. VAT "
      + "in the wrong period carries a tax surcharge (SFL 49 kap. 13 §)."
    )
  else:
    message_sv = (
      f"{lands_sv} Den perioden är inte deklarerad här: ta med skillnaden i deklarationen för {label_sv} och inte "
      + "i den senare perioden. Moms i fel period ger skattetillägg (SFL 49 kap. 13 §)."
    )
    message_en = (
      f"{lands_en} That period is not on record as filed: include the difference in the return for {label_en}, "
      + "not in the later period. VAT in the wrong period carries a tax surcharge (SFL 49 kap. 13 §)."
    )
  return {
    "code": "VAT_OF_MOVED_CORRECTION",
    "message_sv": message_sv,
    "message_en": message_en,
    "details": {
      "original_entry_date": original_date,
      "correction_date": correction_date,
      "original_vat_period": period["label"] if period else None,
      "original_vat_period_filed_on": filed_on,
      "vat_account_change": change,
    },
  }


async def correction_landing(
  session: AsyncSession, company_id: Any, original: Mapping[str, Any], corrected_lines: Sequence[Line], correction_date: str | None = None
) -> dict[str, Any]:
  """correctionLanding: where a person's rättelse lands (assert_storno_target with in_first_open_period_when_locked, the check
  correct_entry runs at commit), and, when the storno moved out of a locked period, the VAT advice for it: {target: StornoTarget
  ({date, fiscal_period_id, moved}), vatWarning: VoucherWarning | None}. One read for every door that previews or confirms a
  rättelse: the app's confirm-before-posting guard, the v1 dry run and answer, the MCP staging preview. Raises
  assert_storno_target's refusals. `original` is {id, fiscal_period_id, entry_date, source_type, lines}."""
  target = await storno_target.assert_storno_target(session, company_id, dict(original), in_first_open_period_when_locked=True)
  if not target.moved:
    return {"target": asdict(target), "vatWarning": None}
  warning = await moved_correction_vat_warning(
    session,
    company_id,
    original_date=original["entry_date"],
    correction_date=correction_date or target.date,
    original_lines=original.get("lines") or [],
    corrected_lines=corrected_lines,
  )
  return {"target": asdict(target), "vatWarning": warning}
