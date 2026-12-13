"""Port of src/lib/bookkeeping/__tests__/booking-template-schemas.test.ts (2 cases)."""

from api.bookkeeping.booking_template_schemas import BookingTemplateLineSchema
from api.common.zod import safe_parse

LINE = {"account": "7533", "label": "Särskild löneskatt", "side": "debit", "type": "business"}


class TestBookingTemplateLineSchemaRatio:
  def test_accepts_a_four_decimal_share_such_as_sarskild_loneskatt_0_2426(self) -> None:
    # crm#1657
    parsed = safe_parse(BookingTemplateLineSchema, {**LINE, "ratio": 0.2426})
    assert parsed.success is True
    assert parsed.data is not None
    assert parsed.data.ratio == 0.2426

  def test_still_refuses_a_share_outside_0_to_10(self) -> None:
    assert safe_parse(BookingTemplateLineSchema, {**LINE, "ratio": -0.1}).success is False
    assert safe_parse(BookingTemplateLineSchema, {**LINE, "ratio": 10.5}).success is False
