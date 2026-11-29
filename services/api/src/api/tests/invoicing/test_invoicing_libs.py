"""Ports of the unit tests of the libs invoicing.api.01 ported early:

- src/lib/invoices/__tests__/deduction-personnummer.test.ts (4)
- src/lib/invoices/__tests__/delivery-recipient-statuses.test.ts (9)
- src/lib/invoices/__tests__/invoice-customer.test.ts (4)
- src/lib/invoices/__tests__/quote-status.test.ts (3)

ensure-invoice-number.test.ts and peppol-failed-invoices.test.ts touch the database: test_pg_invoice_numbering.py.
The personnummer cipher is salary's, faked with the TS's AES-256-GCM while it is a stub (conftest), so a ciphertext
encrypted here decrypts in the lib.
"""

import pytest
from api.common.port_stub import PortStub
from api.invoices.deduction_personnummer import masked_deduction_personnummer
from api.invoices.delivery_recipient_statuses import (
  annotate_unmatched_report_detail,
  is_destructive_delivery_status,
  mask_address_to_domain,
  unmatched_report_recipients,
)
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired
from api.salary import service as salary_service
from api.tests.invoicing.conftest import encrypt_personnummer

# ── deduction-personnummer.test.ts ───────────────────────────────────────────────────────────────────────────────


def test_masked_deduction_personnummer_shows_the_birth_date_and_hides_the_last_four_digits() -> None:
  encrypted = encrypt_personnummer("199001012385")
  assert masked_deduction_personnummer({"deduction_personnummer_encrypted": encrypted}) == "19900101-XXXX"


def test_masked_deduction_personnummer_returns_none_when_nothing_is_stored() -> None:
  assert masked_deduction_personnummer({"deduction_personnummer_encrypted": None}) is None
  assert masked_deduction_personnummer({}) is None
  assert masked_deduction_personnummer(None) is None


def test_masked_deduction_personnummer_returns_none_and_never_raises_on_an_undecryptable_ciphertext() -> None:
  assert masked_deduction_personnummer({"deduction_personnummer_encrypted": "deadbeef" * 10}) is None
  # Too short to even carry an IV + auth tag.
  assert masked_deduction_personnummer({"deduction_personnummer_encrypted": "abc"}) is None


def test_masked_deduction_personnummer_tolerates_a_legacy_plaintext_row() -> None:
  assert masked_deduction_personnummer({"deduction_personnummer_encrypted": "198507162389"}) == "19850716-XXXX"


def test_masked_deduction_personnummer_lets_a_port_stub_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
  """Not in the TS: an unported salary cipher is not an undecryptable row, so it fails loudly (ruling 14)."""

  def stub(_: str) -> str:
    raise PortStub("src/lib/salary/personnummer.ts:decryptPersonnummer")

  monkeypatch.setattr(salary_service, "decrypt_personnummer", stub)
  with pytest.raises(PortStub):
    masked_deduction_personnummer({"deduction_personnummer_encrypted": "deadbeef" * 10})


# ── delivery-recipient-statuses.test.ts ──────────────────────────────────────────────────────────────────────────

ROW = {"to_addresses": ["Customer@Example.com"], "cc_addresses": ["copy@example.com"], "bcc_addresses": ["archive@example.com"]}


def test_unmatched_report_recipients_matches_to_cc_and_bcc_case_insensitively() -> None:
  assert unmatched_report_recipients(ROW, [" customer@example.com ", "COPY@example.com", "archive@example.com"]) == []


def test_unmatched_report_recipients_returns_the_addresses_outside_the_send() -> None:
  assert unmatched_report_recipients(ROW, ["customer@example.com", "forward@other.se"]) == ["forward@other.se"]


def test_mask_address_to_domain_keeps_only_the_domain() -> None:
  assert mask_address_to_domain("Linnea.Forward@Other.SE") == "***@other.se"


def test_mask_address_to_domain_never_echoes_a_value_without_a_domain() -> None:
  assert mask_address_to_domain("not-an-address") == "***"
  assert mask_address_to_domain("trailing@") == "***"


def test_annotate_names_the_domain_when_a_bounce_is_for_nobody_in_the_send() -> None:
  assert (
    annotate_unmatched_report_detail("bounced", "General bounce", ["forward@other.se"], ["forward@other.se"]) == "General bounce (reported for ***@other.se)"
  )


def test_annotate_says_so_when_the_bounce_named_no_recipient() -> None:
  assert annotate_unmatched_report_detail("bounced", None, [], []) == "(reported without a recipient)"


def test_annotate_leaves_the_detail_alone_when_a_named_address_is_in_the_send() -> None:
  assert annotate_unmatched_report_detail("bounced", "General bounce", ["customer@example.com", "x@y.se"], ["x@y.se"]) == "General bounce"


def test_annotate_leaves_non_destructive_outcomes_alone() -> None:
  assert annotate_unmatched_report_detail("delivered", None, ["forward@other.se"], ["forward@other.se"]) is None
  assert annotate_unmatched_report_detail("delayed", "Retrying", [], []) == "Retrying"


def test_is_destructive_delivery_status_only_for_outcomes_where_the_invoice_did_not_arrive() -> None:
  assert is_destructive_delivery_status("bounced") is True
  assert is_destructive_delivery_status("failed") is True
  assert is_destructive_delivery_status("suppressed") is True
  assert is_destructive_delivery_status("delivered") is False
  assert is_destructive_delivery_status("sent") is False
  assert is_destructive_delivery_status(None) is False


# ── invoice-customer.test.ts ─────────────────────────────────────────────────────────────────────────────────────


def test_invoice_lacks_customer_when_customer_id_is_null() -> None:
  assert invoice_lacks_customer({"customer_id": None}) is True


def test_invoice_lacks_customer_when_the_customer_join_came_back_null() -> None:
  assert invoice_lacks_customer({"customer_id": "cust-1", "customer": None}) is True


def test_invoice_lacks_customer_is_false_for_an_invoice_with_its_customer() -> None:
  assert invoice_lacks_customer({"customer_id": "cust-1", "customer": {"id": "cust-1"}}) is False


def test_invoice_lacks_customer_treats_unselected_fields_as_unknown() -> None:
  assert invoice_lacks_customer({}) is False
  assert invoice_lacks_customer({"customer_id": "cust-1"}) is False


# ── quote-status.test.ts ─────────────────────────────────────────────────────────────────────────────────────────


def test_is_quote_expired_only_for_an_open_quote_past_valid_until() -> None:
  assert is_quote_expired({"quote_status": "open", "valid_until": "2026-05-31"}, "2026-06-01") is True
  assert is_quote_expired({"quote_status": "open", "valid_until": "2026-06-01"}, "2026-06-01") is False
  assert is_quote_expired({"quote_status": "accepted", "valid_until": "2026-05-31"}, "2026-06-01") is False
  assert is_quote_expired({"quote_status": "declined", "valid_until": "2026-05-31"}, "2026-06-01") is False
  assert is_quote_expired({"quote_status": "open", "valid_until": None}, "2026-06-01") is False


def test_effective_quote_status_reports_the_decision_expired_or_none() -> None:
  assert effective_quote_status({"quote_status": "open", "valid_until": "2026-05-31"}, "2026-06-01") == "expired"
  assert effective_quote_status({"quote_status": "open", "valid_until": "2026-06-30"}, "2026-06-01") == "open"
  assert effective_quote_status({"quote_status": "accepted", "valid_until": "2026-05-31"}, "2026-06-01") == "accepted"
  assert effective_quote_status({"quote_status": None, "valid_until": None}) is None


def test_format_quote_number_like_generate_quote_number() -> None:
  assert format_quote_number(1) == "OF-001"
  assert format_quote_number(42) == "OF-042"
  assert format_quote_number(1234) == "OF-1234"
