"""The journal source_type of a booking-template category (port of lib/bookkeeping/template-source-type.ts)."""

from api.bookkeeping.booking_template_schemas import BookingTemplateCategory
from api.common.shared_types import JournalEntrySourceType


def source_type_for_template_category(category: BookingTemplateCategory | None) -> JournalEntrySourceType | None:
  """sourceTypeForTemplateCategory: `vat_settlement` for the vat category, so a momsredovisning entry lands in the
  company's configured VAT voucher series (default_voucher_series_per_source_type.vat_settlement) instead of the
  shared `manual` series; None (the TS's undefined) for every category without a dedicated source type, where the
  entry keeps the source type the form was already using."""
  return "vat_settlement" if category == "vat" else None
