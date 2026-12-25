"""The VAT block's booking-time warning for typed lines that declare one reverse-charge purchase twice in the
momsdeklaration (src/lib/vat/voucher-rc-basis-twice-warning.ts; contract api.bookkeeping.voucher_block_warnings): a
45xx/4598 basis pair beside a line on an account that reports ruta 20-24 itself, so rutor 20-24 carry the purchase twice
while ruta 30-32 carries its moms once. The rule is api.reports.rc_basis_gaps.rc_basis_counted_twice, read with the
declaration's own account resolution.

The producers never book this shape; typed lines can, and a rättelse is typed lines: the confirm-before-posting guard asks
every typed door, and gnubok_correct_entry and the v1 rättelse, which stage or post without that guard, show the same
warning beside their preview.

A warning, never a refusal: the person may know better (a basis that belongs to an earlier purchase, booked here on
purpose). A verifikat without a 4598 line costs no query, and an ingående balans is not asked.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.vat_entries import RC_BASIS_OFFSET_ACCOUNT
from api.bookkeeping.voucher_block_warnings import VoucherBlockWarningInput
from api.common.format import format_amount
from api.reports import rc_basis_gaps, vat_revenue_accounts


def rc_basis_twice_warning(found: rc_basis_gaps.RcBasisCountedTwice, rattelse: bool) -> dict[str, Any]:
  """rcBasisTwiceWarning: the warning for what rc_basis_counted_twice found; `rattelse` when the lines replace a posted
  verifikat."""
  # The cost booked on a BAS basis account itself (4531) has no other account to name.
  own = found["own_ruta_accounts"] or found["basis_accounts"]
  several = len(own) > 1
  accounts = ", ".join(own)
  reported = f"{format_amount(found['reported_basis_amount'])} kr"
  expected = f"{format_amount(found['expected_basis_amount'])} kr"
  return {
    "code": "REVERSE_CHARGE_BASIS_TWICE",
    "message_sv": f"{'Rättelsen' if rattelse else 'Verifikationen'} skulle räkna samma inköp två gånger i momsdeklarationen: "
    + f"{'kontona' if several else 'konto'} {accounts} redovisar själv underlaget i ruta 20-24, och ett basbeloppspar mot 4598 redovisar det en gång till. "
    + f"Ruta 20-24 får {reported}, men den fiktiva momsen är beräknad på {expected}. "
    + "Ta bort basbeloppsparet, eller bokför kostnaden på ett konto utan egen momsruta.",
    "message_en": f"The {'correction' if rattelse else 'voucher'} would count the purchase twice in the momsdeklaration: "
    + f"{'accounts' if several else 'account'} {accounts} {'report' if several else 'reports'} ruta 20-24 itself, "
    + "and a basis pair against 4598 declares it again. "
    + f"Rutor 20-24 get {reported} while the fiktiv moms is computed on {expected}. "
    + "Remove the basis pair, or book the cost on an account without a ruta of its own.",
    "details": {
      "own_ruta_accounts": found["own_ruta_accounts"],
      "basis_accounts": found["basis_accounts"],
      "reported_basis": found["reported_basis_amount"],
      "expected_basis": found["expected_basis_amount"],
    },
  }


async def rc_basis_twice_voucher_warning(
  session: AsyncSession,
  company_id: UUID | str,
  input: VoucherBlockWarningInput,  # noqa: A002 (the TS name)
) -> dict[str, Any] | None:
  """rcBasisTwiceVoucherWarning. Raises when the read fails; the guard never lets that stop a booking."""
  if input.get("opening_balance"):
    return None
  if not any(line["account_number"] == RC_BASIS_OFFSET_ACCOUNT for line in input["lines"]):
    return None
  found = rc_basis_gaps.rc_basis_counted_twice(input["lines"], await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id))
  return rc_basis_twice_warning(found, bool(input.get("replaces"))) if found else None
