"""Pins the owner-module values tenancy.api.01 copied before their owners land (RULINGS 1): each must stay equal to
Accounted's TS source until the owner replaces it with its port.

- lib/invoices/branding-constants.ts: LOGO_UPLOAD_MAX_MB = 10, INVOICE_FONT_UPLOAD_MAX_MB = 5 (bytes = MB * 1024 * 1024)
- lib/company-lookup/types.ts: COMPANY_SUGGEST_MAX = 6
- lib/deadlines/status-engine.ts: ACTION_NEEDED_THRESHOLD_DAYS = 14
- lib/packs/schema.ts: PACK_CATEGORIES, PACK_ENTITY_TYPES, PACK_LINE_TYPES
- lib/bookkeeping/booking-template-schemas.ts: BookingTemplateLineSchema
"""

from typing import get_args

import pytest
from api.bookkeeping.service import BookingTemplateCategory, BookingTemplateEntityType, BookingTemplateLineSchema, BookingTemplateLineType
from api.common.zod import ZodValidationError, parse
from api.company_lookup.service import COMPANY_SUGGEST_MAX
from api.deadlines.service import ACTION_NEEDED_THRESHOLD_DAYS
from api.invoices import service as invoices


def test_branding_constants() -> None:
  assert (invoices.LOGO_UPLOAD_MAX_MB, invoices.LOGO_UPLOAD_MAX_BYTES) == (10, 10 * 1024 * 1024)
  assert (invoices.INVOICE_FONT_UPLOAD_MAX_MB, invoices.INVOICE_FONT_UPLOAD_MAX_BYTES) == (5, 5 * 1024 * 1024)


def test_company_suggest_max() -> None:
  assert COMPANY_SUGGEST_MAX == 6


def test_action_needed_threshold_days() -> None:
  assert ACTION_NEEDED_THRESHOLD_DAYS == 14


def test_pack_enums() -> None:
  assert get_args(BookingTemplateCategory.__value__) == (
    "eu_trade",
    "tax_account",
    "private_transfer",
    "salary",
    "representation",
    "year_end",
    "vat",
    "financial",
    "other",
  )
  assert get_args(BookingTemplateEntityType.__value__) == ("all", "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening")
  assert get_args(BookingTemplateLineType.__value__) == ("business", "vat", "settlement")


@pytest.mark.parametrize(
  ("line", "ok"),
  [
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business"}, True),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "ratio": 10, "vat_rate": 1}, True),
    ({"account": "501", "label": "Hyra", "side": "debit", "type": "business"}, False),
    ({"account": "5010", "label": "", "side": "debit", "type": "business"}, False),
    ({"account": "5010", "label": "Hyra", "side": "both", "type": "business"}, False),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "ratio": 10.5}, False),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "vat_rate": -0.1}, False),
  ],
)
def test_booking_template_line_schema(line: dict[str, object], ok: bool) -> None:
  if ok:
    parse(BookingTemplateLineSchema, line)
  else:
    with pytest.raises(ZodValidationError):
      parse(BookingTemplateLineSchema, line)
