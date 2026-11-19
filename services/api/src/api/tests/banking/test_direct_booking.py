"""Port of src/lib/transactions/__tests__/direct-booking.test.ts (5): books_without_review."""

from api.transactions.direct_booking import books_without_review


def test_books_a_matched_rule_of_the_companys_own_not_a_system_default_or_one_asking_for_review() -> None:
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": True}) is True
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": False}) is False
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": True, "rule_requires_review": True}) is False


def test_never_books_a_template_merely_used_lately() -> None:
  assert books_without_review({"source": "recent", "confidence": 0.45}) is False


def test_books_a_counterpart_on_auto_or_a_confirmed_one_once_it_is_a_habit() -> None:
  assert books_without_review({"source": "counterparty", "seen_count": 1, "confidence": 0.9, "rule_mode": "auto"}) is True
  assert books_without_review({"source": "counterparty", "seen_count": 2, "confidence": 0.9, "rule_mode": "propose"}) is False
  assert books_without_review({"source": "counterparty", "seen_count": 3, "confidence": 0.9, "rule_mode": "propose"}) is True
  assert books_without_review({"source": "counterparty", "seen_count": 9, "confidence": 0.9, "rule_mode": "proposed"}) is False


def test_books_the_assistant_only_when_sure_and_a_receipt_was_read() -> None:
  assert books_without_review({"source": "assistant", "confidence": 0.9, "has_underlag": False}) is False
  assert books_without_review({"source": "assistant", "confidence": 0.7, "has_underlag": True}) is False
  assert books_without_review({"source": "assistant", "confidence": 0.85, "has_underlag": True}) is True


def test_never_books_a_catalog_keyword_match_without_a_review() -> None:
  assert books_without_review({"source": "catalog", "confidence": 0.95}) is False
  assert books_without_review({"source": "manual", "confidence": 1}) is False
