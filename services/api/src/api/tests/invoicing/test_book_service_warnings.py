"""Port of src/lib/invoices/__tests__/book-service-warnings.test.ts (2 cases): the deferred Bokför step answers its
warnings in Swedish and English (to_operation_warnings)."""

from api.bookkeeping.accruals_from_invoices import ACCRUAL_RELEASE_FAILED_WARNING
from api.invoices.book_service import to_operation_warnings


def test_gives_the_release_warning_its_english_twin() -> None:
  warning = {"code": ACCRUAL_RELEASE_FAILED_WARNING["code"], "message": ACCRUAL_RELEASE_FAILED_WARNING["message_sv"]}
  assert to_operation_warnings([warning]) == [
    {
      "code": "ACCRUAL_RELEASE_FAILED",
      "message_sv": ACCRUAL_RELEASE_FAILED_WARNING["message_sv"],
      "message_en": ACCRUAL_RELEASE_FAILED_WARNING["message_en"],
    }
  ]


def test_keeps_the_existing_twins_and_falls_back_to_the_swedish_text() -> None:
  schedule, unknown = to_operation_warnings([{"code": "ACCRUAL_SCHEDULE_FAILED", "message": "sv"}, {"code": "SOMETHING_NEW", "message": "bara svenska"}])
  assert "accrual schedules" in schedule["message_en"]
  assert unknown["message_en"] == "bara svenska"
