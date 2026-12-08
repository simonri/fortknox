"""The blocks' warnings on a voucher, in the order the voucher guard asks them (port of
src/lib/composition/voucher-block-warnings.ts; contract api.bookkeeping.voucher_block_warnings). Each warning lives with
the block whose records it reads."""

from api.bookkeeping.voucher_block_warnings import VoucherBlockWarning
from api.invoices import voucher_open_invoice_warning
from api.vat import voucher_filed_period_warning, voucher_rc_basis_twice_warning

VOUCHER_BLOCK_WARNINGS: tuple[VoucherBlockWarning, ...] = (
  VoucherBlockWarning(
    id="vat-period-already-filed",
    module="vat",
    warn=lambda session, company_id, entry: voucher_filed_period_warning.filed_period_voucher_warning(session, company_id, entry),
  ),
  VoucherBlockWarning(
    id="open-invoice-covers-posting",
    module="invoicing",
    warn=lambda session, company_id, entry: voucher_open_invoice_warning.open_invoice_voucher_warning(session, company_id, entry),
  ),
  VoucherBlockWarning(
    id="reverse-charge-basis-twice",
    module="vat",
    warn=lambda session, company_id, entry: voucher_rc_basis_twice_warning.rc_basis_twice_voucher_warning(session, company_id, entry),
  ),
)
