"""Ports of the unit tests of the libs invoicing.api.01 ported early:

- src/lib/invoices/__tests__/deduction-personnummer.test.ts (4)
- src/lib/invoices/__tests__/delivery-recipient-statuses.test.ts (9)
- src/lib/invoices/__tests__/invoice-customer.test.ts (4)
- src/lib/invoices/__tests__/quote-status.test.ts (7)
- src/lib/invoices/__tests__/quote-invoicing-progress.test.ts (3, invoicing.delta.10)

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
  shows_recipient_breakdown,
  unmatched_report_recipients,
)
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.quote_status import (
  QuoteInvoicingProgress,
  effective_quote_status,
  format_quote_number,
  is_quote_expired,
  is_unsent_quote,
  quote_awaits_sending,
  quote_display_status,
  quote_has_live_follow_up,
  quote_invoicing_progress,
)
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


_DELIVERED = {"status": "delivered", "status_at": "2026-11-16T10:00:00Z"}


def test_shows_recipient_breakdown_hides_it_for_one_recipient_whose_result_is_the_overall_status() -> None:
  assert shows_recipient_breakdown("delivered", {"to:1": _DELIVERED}, 1) is False


def test_shows_recipient_breakdown_for_one_recipient_whose_result_differs_from_the_overall_status() -> None:
  # A forward target bounced: the send reads bounced, the listed recipient delivered.
  assert shows_recipient_breakdown("bounced", {"to:1": _DELIVERED}, 1) is True


def test_shows_recipient_breakdown_whenever_there_are_several_recipients() -> None:
  assert shows_recipient_breakdown("delivered", {"to:1": _DELIVERED, "cc:1": _DELIVERED}, 2) is True


def test_shows_recipient_breakdown_hides_it_when_the_provider_reported_no_recipient() -> None:
  assert shows_recipient_breakdown("delivered", {}, 2) is False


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


def test_quote_has_live_follow_up_once_fully_invoiced_or_while_a_kundorder_lives() -> None:
  def done(**rows: object) -> bool:
    return quote_has_live_follow_up({"subtotal": 1000, **rows})

  assert quote_has_live_follow_up({}) is False
  assert done(conversions=None, orders=None) is False
  assert done(conversions=[{"status": "draft", "subtotal": 1000}]) is True
  assert done(conversions=[{"status": "paid", "subtotal": 1000}]) is True
  assert done(orders=[{"status": "confirmed"}]) is True
  # A part invoice (crm#1196) leaves the rest to invoice: not done yet.
  assert done(conversions=[{"status": "sent", "subtotal": 500}]) is False
  assert done(conversions=[{"status": "sent", "subtotal": 500}, {"status": "draft", "subtotal": 500}]) is True
  # A cancelled follow-up frees the quote again, as convert_to_invoice does.
  assert done(conversions=[{"status": "cancelled", "subtotal": 1000}], orders=[{"status": "cancelled"}]) is False
  assert done(conversions=[{"status": "cancelled", "subtotal": 1000}, {"status": "sent", "subtotal": 1000}]) is True


@pytest.mark.parametrize(
  ("document_type", "status", "quote_status", "unsent", "awaits"),
  [
    ("quote", "draft", "open", True, True),
    ("quote", "draft", "declined", True, True),
    ("quote", "draft", "accepted", True, False),
    ("quote", "sent", "open", False, False),
    ("quote", "cancelled", "open", False, False),
    ("invoice", "draft", None, False, False),
    ("proforma", "draft", None, False, False),
  ],
)
def test_a_quote_is_unsent_while_draft_and_awaits_sending_until_the_customer_says_yes(
  document_type: str, status: str, quote_status: str | None, unsent: bool, awaits: bool
) -> None:
  quote = {"document_type": document_type, "status": status, "quote_status": quote_status}
  assert is_unsent_quote(quote) is unsent
  assert quote_awaits_sending(quote) is awaits


@pytest.mark.parametrize(
  ("status", "quote_status", "valid_until", "shown"),
  [
    ("draft", "open", "2026-06-30", "unsent"),
    ("sent", "open", "2026-06-30", "open"),
    ("draft", "accepted", "2026-06-30", "accepted"),
    ("draft", "declined", "2026-06-30", "declined"),
    # An expired offer needs a new date before it is worth sending.
    ("draft", "open", "2026-05-31", "expired"),
    ("draft", None, None, None),
  ],
)
def test_quote_display_status_shows_an_open_quote_that_never_left_as_unsent(
  status: str, quote_status: str | None, valid_until: str | None, shown: str | None
) -> None:
  document_type = "quote" if quote_status else "invoice"
  quote = {"document_type": document_type, "status": status, "quote_status": quote_status, "valid_until": valid_until}
  assert quote_display_status(quote, "2026-06-01") == shown


# crm#1196: a quote can be invoiced in parts, so "done" means fully invoiced, derived from the live invoices made from it.


def test_quote_invoicing_progress_derives_invoiced_so_far_and_remaining_from_the_live_invoices() -> None:
  assert quote_invoicing_progress({"subtotal": 25000}, []) == QuoteInvoicingProgress(
    quote_subtotal=25000, invoiced=0, remaining=25000, invoice_count=0, fully_invoiced=False
  )
  half = quote_invoicing_progress({"subtotal": 25000}, [{"status": "sent", "subtotal": 12500}, {"status": "cancelled", "subtotal": 12500}])
  assert (half.invoiced, half.remaining, half.invoice_count, half.fully_invoiced) == (12500, 12500, 1, False)


def test_a_quote_is_done_once_fully_invoiced_not_once_an_invoice_exists() -> None:
  parts = [{"status": "paid", "subtotal": "30.00"}, {"status": "sent", "subtotal": 30}, {"status": "draft", "subtotal": 40.01}]
  progress = quote_invoicing_progress({"subtotal": "100.01"}, parts)
  assert (progress.invoiced, progress.remaining, progress.invoice_count, progress.fully_invoiced) == (100.01, 0, 3, True)


def test_quote_invoicing_progress_never_reports_a_negative_remainder_and_a_zero_quote_is_done_only_once_converted() -> None:
  # A converted draft edited upwards.
  over = quote_invoicing_progress({"subtotal": 1000}, [{"status": "draft", "subtotal": 1200}])
  assert (over.remaining, over.fully_invoiced) == (0, True)
  assert quote_invoicing_progress({"subtotal": 0}, [{"status": "sent", "subtotal": 0}]).fully_invoiced is True
  assert quote_invoicing_progress({"subtotal": 0}, []).fully_invoiced is False
